"""Run paired dynamic planning, checkpoint each HTTP response, and recycle the registry."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import re
import subprocess
from threading import Event
from uuid import uuid4

from course_dynamic.retriever import LIBRARY, retrieve
from course_dynamic.worker import EXPERIMENT, ROOT, digest, public_sample, save, stamp
from run_course_dynamic import backend_jar, load, request, serve

ARMS = ('without', 'retrieved')
SUITES = ('repair-87', 'stratified-85')
TRANSIENT = re.compile(r'\b(?:TLS|SSL|EOF|timeout|timed out|broken pipe|reset|connection aborted|'
                       r'remote end closed connection without response|incompleteread|remotedisconnected|'
                       r'winerror (?:5|32|10053|10054|10060)|HTTP (?:429|502|503|504|524)|worker exited)\b', re.I)


def frozen_samples(suite_dir):
    suites = {name: load(suite_dir / (name + '.json')) for name in SUITES}
    samples = {}
    for suite in suites.values():
        for pair in suite['selection']:
            for side, sample in pair['samples'].items():
                if (not re.fullmatch(r'[A-Za-z0-9_]+-\d{5}-(?:pre|post)', sample)
                        or sample != f"{pair['pair_id']}-{side}"):
                    raise ValueError(f'Invalid sample identity: {sample}')
                current = (pair['pair_id'], side)
                if sample in samples and samples[sample] != current:
                    raise ValueError(f'Conflicting sample identity: {sample}')
                samples[sample] = current
    return suites, samples


def arm_path(output, sample, arm):
    return output / 'trials' / sample / f'{arm}.json'


def failure_type(envelope):
    response = envelope['response']
    status = response.get('http')
    error = str(response.get('error', ''))
    if re.search(r'HTTP (?:402|403|429).*?(?:额度不足|insufficient quota|insufficient_quota)', error, re.I):
        return 'quota'
    if status in (429, 502, 503, 504, 524) or TRANSIENT.search(error):
        return 'transient'
    if response.get('result', {}).get('status') != 'finished':
        return 'failed'
    return None


def preserve_quota_attempts(output, samples):
    count = 0
    for sample in samples:
        for arm in ARMS:
            path = arm_path(output, sample, arm)
            if path.is_file() and failure_type(load(path)) == 'quota':
                history = output / 'quota-attempts' / sample
                history.mkdir(parents=True, exist_ok=True)
                path.replace(history / f'{arm}-{uuid4().hex}.json')
                count += 1
    return count


def run_sample(sample, output, shard, url, public_index, stop=None):
    if stop is not None and stop.is_set():
        return
    directory = output / 'trials' / sample
    directory.mkdir(parents=True, exist_ok=True)
    decision_path = directory / 'retrieval.json'
    if decision_path.exists():
        decision = load(decision_path)
    else:
        public, _ = public_sample(public_index, sample)
        decision = retrieve(public['question'], public['schema'])
        save(decision_path, decision)
    index = int(sample.rsplit('-', 2)[1])
    order = ARMS if (index + int(sample.endswith('-post'))) % 2 else ARMS[::-1]
    for arm in order:
        if stop is not None and stop.is_set():
            return
        path = arm_path(output, sample, arm)
        if path.exists():
            continue
        body = {'action': 'run', 'sample_id': sample,
                'structure': decision['structure'] if arm == 'retrieved' else None}
        response = request(url, body)
        envelope = {'sample_id': sample, 'arm': arm, 'shard': shard.name, 'observed_utc': stamp(),
                    'response': response}
        save(path, envelope)
        print(f"{sample}/{arm}: {response.get('result', {}).get('status', 'request_error')}", flush=True)
        if stop is not None and failure_type(envelope) == 'quota':
            stop.set()


def run(suite_dir, output, build, java, workers, shard_size, resume, recover_from, retry_quota):
    metadata = load(build / 'build.json')
    public_index = build / 'dataset/public-samples.json'
    if digest(backend_jar(build)) != metadata['backend_sha256']:
        raise ValueError('Built backend differs from its receipt')
    suites, samples = frozen_samples(suite_dir)
    public_hash = digest(public_index)
    if any(suite['public_index_sha256'] != public_hash for suite in suites.values()):
        raise ValueError('Frozen suites require another public sample index')
    recovery_pairs = set()
    if recover_from:
        for sample, (pair, _) in samples.items():
            if any(failure_type(load(arm_path(recover_from, sample, arm))) == 'transient' for arm in ARMS):
                recovery_pairs.add(pair)
        samples = {sample: info for sample, info in samples.items() if info[0] in recovery_pairs}
    sources = [Path(__file__), EXPERIMENT / 'run_course_dynamic.py', EXPERIMENT / 'prepare_retrieval_suites.py',
               EXPERIMENT / 'score_retrieved_dynamic.py', LIBRARY, *(EXPERIMENT / 'course_dynamic').glob('*.py')]
    manifest = {'build': metadata, 'public_index_sha256': public_hash,
                'dataset': load(build / 'dataset/dataset-manifest.json'),
                'source_commit': subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip(),
                'source_sha256': {path.relative_to(ROOT).as_posix(): digest(path) for path in sorted(sources)},
                'suite_sha256': {name: digest(suite_dir / (name + '.json')) for name in SUITES},
                'sample_ids': sorted(samples), 'recovery_pairs': sorted(recovery_pairs),
                'model': 'gpt-6-sol', 'reasoning_effort': 'high', 'stream': False,
                'execution_policy': 'One run per exact sample ID and arm, shared by both suites. '
                                    'NONE still receives a separate no-structure model run.'}
    output.mkdir(parents=True, exist_ok=resume)
    receipt = output / 'manifest.json'
    if resume:
        previous = load(receipt)
        receipt_keys = manifest.keys() - ({'source_commit', 'source_sha256'} if retry_quota else set())
        if any(previous[key] != manifest[key] for key in receipt_keys):
            raise ValueError('Resume inputs, code, or backend differ from the checkpoint')
        if retry_quota:
            # Recovery orchestration may change, while model inputs and engine runtime stay pinned.
            recovery_tools = {'run_retrieved_dynamic.py', 'score_retrieved_dynamic.py'}
            runtime_before = {p: sha for p, sha in previous['source_sha256'].items() if Path(p).name not in recovery_tools}
            runtime_now = {p: sha for p, sha in manifest['source_sha256'].items() if Path(p).name not in recovery_tools}
            if runtime_before != runtime_now:
                raise ValueError('Quota retry requires the original model runtime and library')
            carried = preserve_quota_attempts(output, samples)
            continuations = output / 'continuations'
            continuations.mkdir(exist_ok=True)
            save(continuations / (uuid4().hex + '.json'), {'resumed_utc': stamp(),
                 'prior_quota_attempts_preserved': carried, 'build': metadata, 'workers': workers,
                 'source_commit': manifest['source_commit'], 'source_sha256': manifest['source_sha256']})
        elif any(arm_path(output, sample, arm).is_file() and
                 failure_type(load(arm_path(output, sample, arm))) == 'quota' for sample in samples for arm in ARMS):
            raise ValueError('Use --resume --retry-quota after restoring the model quota')
    else:
        save(receipt, {**manifest, 'started_utc': stamp(), 'initial_workers': workers,
                       'initial_shard_size': shard_size})
    pending = [sample for sample in sorted(samples)
               if not all(arm_path(output, sample, arm).exists() for arm in ARMS)]
    print(f'{len(pending)}/{len(samples)} pending sample sides', flush=True)
    shards = output / 'shards'
    shards.mkdir(exist_ok=True)
    stop = Event()
    for offset in range(0, len(pending), shard_size):
        selected = pending[offset:offset + shard_size]
        shard = shards / ('batch-' + uuid4().hex[:12])
        shard.mkdir()
        save(shard / 'manifest.json', {'planned_sample_ids': selected, 'started_utc': stamp(),
                                      'model_settings': {'name': 'gpt-6-sol', 'reasoning_effort': 'high'},
                                      'workers': workers, 'maximum_registrations': 2 * len(selected)})
        with serve(build, shard, java) as url, ThreadPoolExecutor(max_workers=workers) as pool:
            jobs = [pool.submit(run_sample, sample, output, shard, url, public_index, stop) for sample in selected]
            for job in as_completed(jobs):
                job.result()
        if stop.is_set():
            print('Paused due to model quota. Resume with --resume --retry-quota after restoring access.', flush=True)
            return False
    return True


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('suites', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--build', type=Path, default=ROOT / 'runs/course-dynamic/optional-build')
    parser.add_argument('--java', default='D:/IntelliJ-IDEA/jbr/bin/java.exe')
    parser.add_argument('--workers', type=int, default=6, choices=range(1, 25))
    parser.add_argument('--shard-size', type=int, default=96, choices=range(1, 121), metavar='1..120')
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--recover-from', type=Path)
    parser.add_argument('--retry-quota', action='store_true')
    args = parser.parse_args()
    if args.retry_quota and not args.resume:
        parser.error('--retry-quota requires --resume')
    completed = run(args.suites.resolve(), args.output.resolve(), args.build.resolve(), args.java,
                    args.workers, args.shard_size, args.resume, args.recover_from, args.retry_quota)
    raise SystemExit(0 if completed else 2)
