"""Refresh Task 3's verification receipt using local tests and a local model fixture."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import file_digest
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
from zipfile import ZipFile

from course_dynamic.worker import ROOT, digest
from eval_retriever_offline import ARCHIVE, score_rows, write_json
from run_course_dynamic import backend_jar, load
from run_retrieved_dynamic import ARMS, frozen_samples

EXP = 'task2-rsi-data/experiment'
OUTPUT = ROOT / 'results/task3/verification-optional.json'
DEFAULT_HTTP_BUILD = ROOT / 'runs/course-dynamic/optional-catalog-check'
PROTECTED_BASELINE = 'c230e8b9e02d5fadb8c5abd925e99fcf710fbffc'
PROTECTED = ('results/task2/submission/acceptance', 'results/task3/browser-e2e',
             'results/task3/coverage-fixed', 'results/task3/stratified', 'results/task3/ten-cases')
KEY_FILES = (
    'requirements.txt', 'manifests/data_source.json', 'scripts/verify_course_acceptance.py',
    f'{EXP}/course_dynamic/retriever.py', f'{EXP}/course_dynamic/structure_library.json',
    f'{EXP}/score_retrieved_dynamic.py', f'{EXP}/eval_retriever_offline.py',
    f'{EXP}/test_eval_retriever_offline.py', f'{EXP}/verify_task3_optional.py',
    f'{EXP}/test_verify_task3_optional.py', f'{EXP}/test_course_dynamic_http.py',
    'task2-rsi-data/spring-boot/application-task2.yaml',
)
UNIT_COMMANDS = {
    'tests': ['-m', 'unittest', 'discover', '-s', 'tests'],
    'experiment': ['-m', 'unittest', 'discover', '-s', EXP],
    **{name: [f'{EXP}/{name}'] for name in (
        'test_auto_sql.py', 'test_course_dynamic.py', 'test_structure_retriever.py',
        'test_eval_retriever_offline.py', 'test_verify_task3_optional.py',
    )},
}
ACCEPTANCE_COMMAND = ['scripts/verify_course_acceptance.py']
HTTP_REQUESTS = 13


def run(command, directory=ROOT):
    env = os.environ.copy()
    env.pop('PYTHONOPTIMIZE', None)
    result = subprocess.run(command, cwd=directory, capture_output=True, encoding='utf-8',
                            errors='replace', env=env)
    if result.returncode:
        raise RuntimeError(f"{' '.join(command)} exited with {result.returncode}\n{result.stdout}{result.stderr}")
    return result.stdout, result.stderr


def run_python(command):
    return run([sys.executable, '-B', '-X', 'utf8', *command])


def git_status_entries(porcelain):
    entries = iter(porcelain.rstrip('\0').split('\0')) if porcelain else iter(())
    result = []
    for entry in entries:
        status, path = entry[:2], entry[3:]
        change = {'status': status, 'path': path}
        if 'R' in status or 'C' in status:
            change['original_path'] = next(entries)
        result.append(change)
    return result


def git_metadata(directory):
    head, _ = run(['git', 'rev-parse', 'HEAD'], directory)
    status, _ = run(['git', '--no-optional-locks', 'status', '--porcelain=v1', '-z', '--untracked-files=all'], directory)
    files = git_status_entries(status)
    return {'head': head.strip(), 'dirty': bool(files), 'dirty_files': files}


def verify_protected():
    # Check the historical baseline as well as the index and working tree individually.
    run(['git', 'diff', '--exit-code', PROTECTED_BASELINE, 'HEAD', '--', *PROTECTED])
    paths = (*PROTECTED, ARCHIVE.relative_to(ROOT).as_posix())
    run(['git', 'diff', '--exit-code', '--cached', 'HEAD', '--', *paths])
    run(['git', 'diff', '--exit-code', '--', *paths])
    untracked, _ = run(['git', 'ls-files', '--others', '-z', '--', *paths])
    if untracked:
        raise ValueError(f'Untracked files in protected archives: {untracked.split(chr(0))[:-1]}')
    return list(PROTECTED)


def verify_catalog(archive):
    catalog = load(archive / 'index.json')['archive_files']
    actual = {path.relative_to(archive).as_posix() for path in archive.rglob('*') if path.is_file()}
    expected = {'index.json', *catalog}
    if actual != expected or 'index.json' in catalog:
        raise ValueError(f'Retrieval archive inventory differs: {sorted(actual ^ expected)}')
    for name, item in catalog.items():
        path = archive / name
        if path.stat().st_size != item['bytes'] or digest(path) != item['sha256']:
            raise ValueError(f'Retrieval archive size or SHA-256 mismatch: {name}')
    return catalog


def verify_retrieval_archive(archive):
    catalog = verify_catalog(archive)
    summary = load(archive / 'summary.json')
    suites, samples = frozen_samples(archive)
    suite_hashes = {name: catalog[f'{name}.json']['sha256'] for name in suites}
    primary = score_rows(archive / 'primary/offline-ex.json')
    recovery = score_rows(archive / 'recovery/offline-ex.json')
    if primary.keys() != samples.keys() or len(primary) != summary['unique_sample_sides']:
        raise ValueError('Primary sample IDs do not match the frozen suites and summary')
    if recovery.keys() - primary.keys() or sorted(recovery) != sorted(summary['recovery_sensitivity']['replaced_sample_ids']):
        raise ValueError('Recovery sample IDs do not match the primary results and recovery summary')
    for batch, rows in (('primary', primary), ('recovery', recovery)):
        manifest = load(archive / batch / 'manifest.json')
        if sorted(rows) != sorted(manifest['sample_ids']) or suite_hashes != manifest['suite_sha256']:
            raise ValueError(f'Frozen suites or sample IDs do not match the {batch} manifest')
        if any(suite['public_index_sha256'] != manifest['public_index_sha256'] for suite in suites.values()):
            raise ValueError(f'The public index does not match the {batch} manifest')
    primary_arms = [arm for row in primary.values() for arm in row['arms'].values()]
    recovery_arms = [arm for row in recovery.values() for arm in row['arms'].values()]
    transient = sorted((sample, name) for sample, row in primary.items()
                       for name, arm in row['arms'].items() if arm['failure'] == 'transient')
    expected_transient = sorted((item['sample_id'], item['arm']) for item in summary['transient_arms'])
    if len(primary_arms) != summary['executed_arms'] or transient != expected_transient:
        raise ValueError('Primary arm count or transient arm identities disagree with the summary')
    history = load(archive / 'primary/quota-history.json')['attempts']
    history_keys = {(row['sample_id'], row['arm']) for row in history}
    if len(history_keys) != len(history) or any(sample not in primary or arm not in ARMS for sample, arm in history_keys):
        raise ValueError('Quota history contains duplicate or unknown arm identities')
    examples = summary['examples']
    listed_examples = [name for paths in examples.values() for name in paths]
    if sorted(listed_examples) != sorted(name for name in catalog if name.startswith('examples/')):
        raise ValueError('Example inventory differs from the retrieval summary')
    index = archive / 'index.json'
    return {
        'archive_index_sha256': digest(index), 'archive_files': len(catalog) + 1,
        'archive_bytes': sum(item['bytes'] for item in catalog.values()) + index.stat().st_size,
        'primary_arms': len(primary_arms), 'retained_quota_receipts': len(history),
        'primary_transient_arms': len(transient), 'recovery_arms': len(recovery_arms),
        'recovery_finished': sum(arm['finished'] for arm in recovery_arms),
        'recovery_sqlite_rows_available': sum(arm['sqlite_returned'] for arm in recovery_arms),
        'primary_failure_types': dict(Counter(arm['failure'] or 'none' for arm in primary_arms)),
        'recovery_failure_types': dict(Counter(arm['failure'] or 'none' for arm in recovery_arms)),
        'examples': {name: len(paths) for name, paths in examples.items()},
    }


def unit_result(stderr, command):
    match = re.search(r'^Ran ([1-9]\d*) tests? in .+\n\nOK\s*\Z', stderr, re.MULTILINE)
    if not match:
        raise ValueError(f'Expected a nonempty unittest run with every test passing:\n{stderr}')
    return {'passed': int(match[1]), 'failed': 0, 'command': command}


def acceptance_result(stdout):
    match = re.search(r'^Archived SQL verified: pre (10/10), post (10/10), both (10/10)\.$',
                      stdout, re.MULTILINE)
    if not match:
        raise ValueError(f'Expected the ten archived cases to pass on both sides:\n{stdout}')
    return {**dict(zip(('pre', 'post', 'both'), match.groups())), 'stdout': stdout.splitlines()}


def http_completion(stdout):
    match = re.search(r'^PASS: (.+?)\. (.+)\s*\Z', stdout, re.MULTILINE)
    if not match:
        raise ValueError(f'Spring HTTP fixture did not report successful completion:\n{stdout}')
    return match.groups()


def http_result(stdout, backend_log):
    checks, records = http_completion(stdout)
    count = len(re.findall(r'ChainKeyProcessor\s+: CHAIN_OPEN_TIME =>', backend_log))
    if count != HTTP_REQUESTS:
        raise ValueError(f'Spring logged {count}/{HTTP_REQUESTS} expected HTTP request chains')
    return {'passed': True, 'http_requests': count, 'checks': checks, 'records_directory': records,
            'model_endpoint': 'loopback deterministic fixture'}


def verified_build(build):
    metadata = load(build / 'build.json')
    jar = backend_jar(build)
    with ZipFile(jar) as artifact, artifact.open('BOOT-INF/lib/flow-core-0.4.14.jar') as engine:
        engine_hash = file_digest(engine, 'sha256').hexdigest()
    if digest(jar) != metadata['backend_sha256'] or engine_hash != metadata['engine_sha256']:
        raise ValueError(f'Backend or embedded engine SHA-256 does not match {build / "build.json"}')
    return {**metadata, 'public_index_sha256': digest(build / 'dataset/public-samples.json')}


def verify(build):
    metadata = verified_build(build)
    print('Running local unit tests, ten-case acceptance and Spring Boot HTTP fixture.', flush=True)
    build_arg = str(build.relative_to(ROOT)) if build.is_relative_to(ROOT) else str(build)
    http_command = [f'{EXP}/test_course_dynamic_http.py', build_arg]
    with ThreadPoolExecutor() as pool:
        units = {name: pool.submit(run_python, command) for name, command in UNIT_COMMANDS.items()}
        acceptance = pool.submit(run_python, ACCEPTANCE_COMMAND)
        http = pool.submit(run_python, http_command)
        unit_results = {name: unit_result(job.result()[1], UNIT_COMMANDS[name]) for name, job in units.items()}
        course_result = acceptance_result(acceptance.result()[0])
        http_stdout = http.result()[0]

    print('Checking protected paths and retrieval archive inventory and checksums.', flush=True)
    protected = verify_protected()
    retrieval = verify_retrieval_archive(ARCHIVE)
    _, directory = http_completion(http_stdout)
    fixture = Path(directory)
    http_check = http_result(http_stdout, (fixture / 'backend.log').read_text(encoding='utf-8', errors='replace'))
    if fixture.is_relative_to(ROOT):
        http_check['records_directory'] = fixture.relative_to(ROOT).as_posix()
    frontend = ROOT.parent / 'rsi-data-platform'
    return {
        'verified_utc': datetime.now(timezone.utc).isoformat(),
        'repo': {**git_metadata(ROOT), 'status_sampled': 'before receipt publication'},
        'frontend': {**git_metadata(frontend), 'status': 'available'} if (frontend / '.git').exists()
                    else {'status': 'unavailable'},
        'runtime': {'python_version': platform.python_version(), 'python_implementation': platform.python_implementation(),
                    'platform': platform.platform(), 'machine': platform.machine()},
        'key_file_sha256': {path: digest(ROOT / path) for path in KEY_FILES},
        'build': {'directory': build_arg, **metadata}, 'unit_tests': unit_results,
        'course_acceptance': {**course_result, 'command': ACCEPTANCE_COMMAND, 'git_diff_empty': True},
        'spring_http': {**http_check, 'command': http_command},
        'protected_archive_git_diff_empty': protected, 'protected_archive_baseline': PROTECTED_BASELINE,
        'retrieval_archive': {**retrieval, 'git_diff_empty': True},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build', type=Path, default=DEFAULT_HTTP_BUILD,
                        help='Existing local Spring Boot build with catalog descriptions (default: %(default)s)')
    args = parser.parse_args()
    receipt = verify(args.build.resolve())
    write_json(OUTPUT, receipt)
    for name, result in receipt['unit_tests'].items():
        print(f"{name}: {result['passed']} passed")
    print(receipt['course_acceptance']['stdout'][-1])
    print(f"Spring Boot HTTP: {receipt['spring_http']['http_requests']}/{HTTP_REQUESTS} passed.")
    print(f"Retrieval archive: {receipt['retrieval_archive']['archive_files']} verified files including the index.")
    print(f'JSON: {OUTPUT}')


if __name__ == '__main__':
    main()
