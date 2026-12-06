"""Run paired course-engine requests and retain raw, gold-free results."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from threading import Event
import time
import urllib.error
import urllib.request

from course_dynamic.worker import EXPERIMENT, ROOT, digest, save, stamp

ENTRY = '@course/DR_SPIDER_DYNAMIC'
FLOW_RUN_ENTRY = '@com.horsecoder.common.whuTalent.dataTesting.core/FLOW_RUN'
ARCHIVE = ROOT / 'results/task2/submission/acceptance/frontend'
COVERAGE = (1, 3, 4, 5, 7, 8, 10)
NOTES = {
    1: ('Use a schema-grounded output contract to separate requested person fields from filter-only fields.', ['CD_SEMANTICS']),
    2: ('Use exact or normalized evidence from the column storing the named value.', ['CD_LOOKUP']),
    3: ('Look up the original term in its actual filter column and use verified same-column evidence.', ['CD_LOOKUP']),
    4: ('Verify the storage type and values of the status predicate. Choose sampling or literal lookup as appropriate to the schema.', []),
    5: ('Check the count grain and how entities without matching detail rows enter the result.', ['CD_SEMANTICS']),
    6: ('Check how name fields are represented in the current schema and preserve the requested output grain.', ['CD_SEMANTICS']),
    7: ('Check the ranking grain, repeated records, requested sort direction and the role of the limit.', ['CD_SEMANTICS']),
    8: ('Bind the ordering to the field available in the current schema and check the sort direction against its meaning.', ['CD_SEMANTICS']),
    9: ('Resolve the correct value and column, and preserve the entity scope of the requested join.', []),
    10: ('Verify the filter encoding and determine whether the question counts people or event rows.', ['CD_SEMANTICS']),
}


def load(path):
    return json.loads(path.read_text(encoding='utf-8'))


def inputs(number):
    view = load(ARCHIVE / f'case{number}.json')
    note, refs = NOTES[number]
    hint = {'version': 1, 'id': view['id'],
            'elements': [{'id': item['id'], 'kind': item['pendant']['data']['detail']['kind']} for item in view['elements']],
            'links': [{key: edge[key] for key in ('fromElementId', 'toElementId')} for edge in view['links']],
            'planning_note': note}
    return [(number, side, view['samples'][side]['id'], hint, refs) for side in ('pre', 'post')]


def request(url, body, *, entry=ENTRY):
    payload = {'flowId': entry, 'params': {'structure': json.dumps(body, ensure_ascii=False)} if body else {}}
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=315) as response:
            raw = json.load(response)
            status = response.status
        message = {'request': payload, 'http': status, 'service_status': raw.get('status')}
        if raw.get('status') != 200:
            return {**message, 'error': str(raw.get('message', raw))[:500]}
        result = json.loads(raw['data']['value']['result'])
        return {**message, 'result': result, **({'error': result['error']} if 'error' in result else {})}
    except urllib.error.HTTPError as error:
        return {'request': payload, 'http': error.code, 'error': error.read(1000).decode('utf-8', 'replace')}
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {'request': payload, 'error': str(error)[:500]}


def backend_jar(build):
    return build / 'backend/core-starter/target/core-starter-1.0.0-executable.jar'


@contextmanager
def serve(build, output, java, model_env=None, port=0, jar=None):
    runtime = ROOT / '.local/task2-rsi-data/spring-boot/runtime'
    config = ROOT / 'task2-rsi-data/spring-boot/application-task2.yaml'
    jar = Path(jar).resolve() if jar else backend_jar(build)
    public_index = build / 'dataset/public-samples.json'
    records = output / 'records'
    records.mkdir(exist_ok=True)
    temp = output / 'tmp'
    temp.mkdir(exist_ok=True)
    command = [java, '--add-opens=java.base/java.lang=ALL-UNNAMED', f'-Dloader.path={runtime / "h2-1.4.199.jar"}',
               f'-Djava.io.tmpdir={temp}', '-Dfile.encoding=UTF-8', f'-Dcourse.dynamic.root={ROOT}',
               f'-Dcourse.dynamic.python={sys.executable}', f'-Dcourse.dynamic.index={public_index}',
               f'-Dcourse.dynamic.records={records}', '-cp', str(jar), 'org.springframework.boot.loader.PropertiesLauncher',
               '--spring.profiles.active=dev', f'--spring.config.location={config.as_uri()}',
               f'--server.port={port}', '--server.address=127.0.0.1']
    log = output / 'backend.log'
    with log.open('wb') as stream:
        backend = subprocess.Popen(command, cwd=output, stdout=stream, stderr=subprocess.STDOUT,
                                   env={**os.environ, **(model_env or {})}, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        try:
            for _ in range(40):
                match = re.search(r'Tomcat started on port\(s\): (\d+)', log.read_text(encoding='utf-8', errors='replace'))
                if match:
                    yield f'http://127.0.0.1:{match[1]}/api/engine/flow'
                    return
                if backend.poll() is not None:
                    break
                time.sleep(1)
            raise RuntimeError(f'Course backend startup failed. See {log}')
        finally:
            if backend.poll() is None:
                backend.terminate()
                try:
                    backend.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    backend.kill()
                    backend.wait()


def evaluate(url, output, item, entry=ENTRY):
    number, side, sample, hint, refs = item
    dataset = request(url, {'action': 'dataset', 'sample_id': sample}, entry=entry)
    outcome = {'case': number, 'side': side, 'sample_id': sample, 'dataset': dataset,
               'expected_guidance_refs': refs, 'arms': {}}
    arms = ('without', 'with') if (number + (side == 'post')) % 2 else ('with', 'without')
    for arm in arms:
        body = {'action': 'run', 'sample_id': sample}
        if arm == 'with':
            body['structure'] = hint
        outcome['arms'][arm] = request(url, body, entry=entry)
        save(output / f'{sample}.json', outcome)
    print(f"{sample}: " + ', '.join(f"{key}={v.get('result', {}).get('status', 'request_error')}"
                                    for key, v in outcome['arms'].items()), flush=True)
    return outcome


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build', type=Path, default=ROOT / 'runs/course-dynamic/build')
    parser.add_argument('--jar', type=Path, help='Packaged backend executable jar (defaults to overlay build jar)')
    parser.add_argument('--url', help='Existing /api/engine/flow URL to send requests to without launching a backend')
    parser.add_argument('--entry', help='Flow ID to invoke (defaults to FLOW_RUN when --jar or --url is set)')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--cases', nargs='+', type=int, choices=range(1, 11), default=COVERAGE)
    parser.add_argument('--workers', type=int, choices=range(1, 7), default=4)
    parser.add_argument('--java', default='D:/IntelliJ-IDEA/jbr/bin/java.exe')
    parser.add_argument('--serve-port', type=int, help='Serve the frontend on this loopback port without running a batch')
    args = parser.parse_args()
    if args.url and (args.serve_port is not None or args.jar is not None):
        parser.error('--url cannot be combined with --serve-port or --jar')
    build = args.build.resolve()
    entry = args.entry or (FLOW_RUN_ENTRY if (args.jar or args.url) else ENTRY)
    output = (args.output or ROOT / 'runs/course-dynamic' / datetime.now().strftime('%Y%m%d-%H%M%S-%f')).resolve()
    if args.serve_port is not None and not 1 <= args.serve_port <= 65535:
        parser.error('--serve-port must be in 1..65535')
    output.mkdir(parents=True, exist_ok=False)
    suite = [item for number in dict.fromkeys(args.cases) for item in inputs(number)]
    sources = [Path(__file__), EXPERIMENT / 'prepare_course_dynamic.py', EXPERIMENT / 'score_course_dynamic.py',
               EXPERIMENT / 'build-dynamic-course.ps1', *(EXPERIMENT / 'course_dynamic').glob('*.py'),
               *(file for file in (EXPERIMENT / 'spring/dynamic').rglob('*') if file.is_file())]
    if args.jar:
        jar_path = args.jar.resolve()
        if not jar_path.is_file():
            raise FileNotFoundError(f'Missing backend jar: {jar_path}')
        metadata = {'jar': str(jar_path), 'backend_sha256': digest(jar_path)}
    elif args.url:
        metadata = {'url': args.url}
    else:
        metadata = load(build / 'build.json')
        if digest(backend_jar(build)) != metadata['backend_sha256']:
            raise ValueError('Built backend digest differs from its build receipt')
    if args.serve_port is not None:
        try:
            with serve(build, output, args.java, port=args.serve_port, jar=args.jar) as url:
                print(f'Course backend listening at {url}; records in {output / "records"}', flush=True)
                stop = Event()
                while True:
                    stop.wait(1)
        except KeyboardInterrupt:
            return 0
    save(output / 'manifest.json', {'started_utc': stamp(), 'entry': entry, 'build': metadata,
         'code_commit': subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip(),
         'source_sha256': {str(file.relative_to(ROOT)): digest(file) for file in sources},
         'dataset': load(build / 'dataset/dataset-manifest.json'),
         'public_index_sha256': digest(build / 'dataset/public-samples.json'),
         'model': 'gpt-6-sol', 'reasoning_effort': 'high', 'stream': False,
         'metric': 'Single SQLite execution equivalence. Preserve order for reference ORDER BY.',
         'selection': [{'case': n, 'side': side, 'id': sample, 'structure': hint, 'expected_guidance_refs': refs}
                       for n, side, sample, hint, refs in suite]})
    if args.url:
        catalog = request(args.url, {'action': 'catalog'}, entry=entry)
        save(output / 'catalog.json', catalog)
        if not catalog.get('result', {}).get('example'):
            raise RuntimeError(f'The course skill catalog or registered example is unavailable. See {output}')
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            results = list(pool.map(lambda item: evaluate(args.url, output, item, entry=entry), suite))
    else:
        with serve(build, output, args.java, jar=args.jar) as url:
            catalog = request(url, {'action': 'catalog'}, entry=entry)
            save(output / 'catalog.json', catalog)
            if not catalog.get('result', {}).get('example'):
                raise RuntimeError(f'The course skill catalog or registered example is unavailable. See {output}')
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                results = list(pool.map(lambda item: evaluate(url, output, item, entry=entry), suite))
    save(output / 'requests.json', results)
    print(output, flush=True)
    return any(reply.get('result', {}).get('status') != 'finished' for row in results for reply in row['arms'].values())


if __name__ == '__main__':
    raise SystemExit(main())
