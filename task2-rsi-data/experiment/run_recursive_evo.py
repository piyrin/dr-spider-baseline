"""Run the two-stage course evolution with one isolated engine per sample."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess

from course_dynamic.worker import EXPERIMENT, ROOT, digest, save, stamp
from run_course_dynamic import backend_jar, inputs, load, request, serve

SAMPLES = {'NLQ_value_synonym-00198-post': 3, 'NLQ_value_synonym-00162-post': 3,
           'NLQ_column_carrier-00499-post': 1}
RETRIEVE = '@course/FLOW_RETRIEVE'


def trial(sample, output, build, java, index):
    sample_dir = output / sample
    sample_dir.mkdir()
    hint = inputs(SAMPLES[sample])[1][3]
    trace = {'sample_id': sample, 'arms': {}, 'snapshots': {}}
    path = sample_dir / 'sequence.json'
    with serve(build, sample_dir, java) as url:
        def snapshot(label):
            response = request(url, {}, entry=RETRIEVE)
            skills = response.get('result', {}).get('skills', [])
            trace['snapshots'][label] = response
            save(path, trace)
            return {item['id'] for item in skills}

        before = snapshot('before_seed')
        if len(before) != 9:
            raise RuntimeError(f'{sample}: initial Skill inventory differs from nine')
        trace['seed'] = request(url, {'action': 'evo_seed', 'sample_id': sample, 'structure': hint})
        save(path, trace)
        after = snapshot('after_seed')
        seed = trace['seed'].get('result', {})
        if seed.get('status') != 'finished':
            raise RuntimeError(f'{sample}: seed failed; see {path}')
        seed_id = seed['registration']['id']
        if after - before != {seed_id} or before - after:
            raise RuntimeError(f'{sample}: FLOW_RETRIEVE did not grow by the seed')
        order = ('without', 'with') if index % 2 == 0 else ('with', 'without')
        for arm in order:
            control = {'action': 'evo_extend', 'sample_id': sample, 'seed_id': seed_id,
                       'structure': hint if arm == 'with' else None}
            trace['arms'][arm] = request(url, control)
            save(path, trace)
            expanded = snapshot(f'after_{arm}')
            response = trace['arms'][arm].get('result', {})
            if response.get('status') != 'finished' or expanded - after != {response['registration']['id']}:
                raise RuntimeError(f'{sample}/{arm}: extension failed; see {path}')
            after = expanded
        print(f'{sample}: registered inventory {len(before)} → {len(before) + 1} → {len(after)}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--build', type=Path, default=ROOT / 'runs/course-dynamic/optional-build')
    parser.add_argument('--java', default='D:/IntelliJ-IDEA/jbr/bin/java.exe')
    parser.add_argument('--workers', type=int, default=3, choices=range(1, 4))
    args = parser.parse_args()
    output, build = args.output.resolve(), args.build.resolve()
    output.mkdir(parents=True)
    metadata = load(build / 'build.json')
    if digest(backend_jar(build)) != metadata['backend_sha256']:
        raise ValueError('Built backend differs from the Maven receipt')
    source = [Path(__file__), EXPERIMENT / 'run_course_dynamic.py', EXPERIMENT / 'score_recursive_evo.py',
              *(EXPERIMENT / 'course_dynamic').glob('*.py'),
              *(path for path in (EXPERIMENT / 'spring/dynamic').rglob('*') if path.is_file())]
    save(output / 'manifest.json', {'started_utc': stamp(), 'build': metadata,
         'code_commit': subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip(),
         'source_sha256': {path.relative_to(ROOT).as_posix(): digest(path) for path in sorted(source)},
         'dataset': load(build / 'dataset/dataset-manifest.json'), 'model': 'gpt-6-sol',
         'reasoning_effort': 'high', 'stream': False, 'samples': list(SAMPLES),
         'metric': 'Single SQLite execution equivalence, preserving reference ORDER BY.'})
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(trial, sample, output, build, args.java, n) for n, sample in enumerate(SAMPLES)]
        for future in futures:
            future.result()


if __name__ == '__main__':
    main()
