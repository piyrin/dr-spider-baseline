"""Real engine integration test with a local, deterministic model endpoint."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from threading import Thread

from run_course_dynamic import ARCHIVE, ENTRY, FLOW_RUN_ENTRY, ROOT, inputs, load, request, serve
from test_course_dynamic import plan, port

SAMPLE = 'DB_DBcontent_equivalence-00143-post'


class ModelFixture(BaseHTTPRequestHandler):
    def reply(self, value):
        payload = json.dumps(value).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self.reply({'data': [{'id': 'gpt-6-sol'}]})

    def do_POST(self):
        request_body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        system, user = (message['content'] for message in request_body['messages'])
        if system.startswith('Generate one recursive'):
            context = json.loads(user.split('\nRegistered example', 1)[0])
            if context['terminal'] == 'sql':
                steps = [('seed', '@course/SKILL_EVIDENCE', [], 'evidence'),
                         ('probe', '@course/SKILL_SAMPLE', [port('evidence'), port('table', 'ship'),
                                                           port('column', 'is_captured')], 'evidence'),
                         ('check', '@course/SKILL_SEMANTICS', [port('evidence')], 'evidence'),
                         ('draft', '@course/SKILL_GENERATE_EVIDENCE', [port('evidence')], 'sql')]
            else:
                steps = [('reuse', context['seed_id'], [], 'sql'),
                         ('query', '@course/SKILL_EXECUTE', [port('sql')], 'result')]
            ids = [row[0] for row in steps]
            answer = json.dumps({'id': context['id'], 'name': context['name'], 'type': 'flow', 'params': [],
                                 'results': [port(context['terminal'])],
                                 'nodes': [{'id': key, 'type': 'flow', 'reference': ref,
                                            'params': params, 'results': [port(out)]}
                                           for key, ref, params, out in steps],
                                 'routes': [{'source': a, 'target': b, 'condition': 'true'}
                                            for a, b in zip(['start', *ids], [*ids, 'end'])]})
        elif system.startswith('Generate one course FlowEngine'):
            flow = plan()
            cols = ('name', 'is_captured') if 'reverse fixture probe order' in user else ('is_captured', 'name')
            for step, column in zip(flow['nodes'][1:3], cols):
                step['reference'] = 'CD_SAMPLE'
                step['params'] = [port('evidence'), port('table', 'ship'), port('column', column)]
            contracts = ('semantics', 'fail_semantics') if 'fail after registration' in user else ('semantics',)
            flow['nodes'][3:3] = [{'id': key, 'type': 'event', 'reference': 'CD_SEMANTICS',
                                   'params': [port('evidence')], 'results': [port('evidence')]} for key in contracts]
            ids = [node['id'] for node in flow['nodes']]
            flow['routes'] = [{'source': a, 'target': b, 'condition': 'true'}
                              for a, b in zip(['start', *ids], [*ids, 'end'])]
            if 'invalid fixture plan' in user:
                flow['routes'].append({'source': 'a', 'target': 'f', 'condition': 'true'})
            answer = json.dumps(flow)
        elif system.startswith('Infer the query contract'):
            fail_nested = self.server.fail_semantics
            self.server.fail_semantics = False
            answer = 'invalid-fixture-json' if fail_nested or 'query_contract' in user else json.dumps({'output': ['count'], 'sorting': None})
        elif system.startswith('Check the draft'):
            answer = json.dumps({'action': 'keep', 'reason': 'fixture verifies the retained result'})
        else:
            answer = 'SELECT COUNT(*) FROM ship'
        self.reply({'model': 'gpt-6-sol', 'choices': [{'finish_reason': 'stop', 'message': {'content': answer}}]})


def body(note=None):
    payload = {'action': 'run', 'sample_id': SAMPLE}
    if note:
        payload['structure'] = {'id': 'fixture', 'elements': [{'id': 'sample', 'kind': 'lookup'}],
                                'links': [], 'planning_note': note}
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('build_pos', nargs='?', type=Path)
    parser.add_argument('--build', type=Path)
    parser.add_argument('--jar', type=Path)
    parser.add_argument('--entry')
    args = parser.parse_args()
    build = (args.build or args.build_pos or ROOT / 'runs/course-dynamic/build').resolve()
    entry = args.entry or (FLOW_RUN_ENTRY if args.jar else ENTRY)
    output = ROOT / 'runs/course-dynamic' / datetime.now().strftime('fixture-%Y%m%d-%H%M%S-%f')
    output.mkdir(parents=True)
    assert not list((build / 'dataset').glob('*gold*'))
    with ThreadingHTTPServer(('127.0.0.1', 0), ModelFixture) as model:
        model.fail_semantics = False
        thread = Thread(target=model.serve_forever, daemon=True)
        thread.start()
        env = {'THINGO_BASE_URL': f'http://127.0.0.1:{model.server_port}/v1', 'THINGO_API_KEY': 'fixture-only'}
        try:
            with serve(build, output, 'D:/IntelliJ-IDEA/jbr/bin/java.exe', env, jar=args.jar) as url:
                catalog = request(url, {'action': 'catalog'}, entry=entry)['result']
                assert len(catalog['catalog']['skills']) == 9 and catalog['example']['nodes']
                failed = request(url, body('invalid fixture plan'), entry=entry)['result']
                assert failed['status'] == 'failed' and 'validation' in failed['error'], failed
                bad_trial = load(output / 'records' / f"{failed['run_id']}.json")
                assert len(bad_trial['validation']) == 2 and 'registration' not in bad_trial
                execution = request(url, body('fail after registration'), entry=entry)
                assert execution['http'] == 200 and execution['result']['status'] == 'failed', execution
                interrupted = load(output / 'records' / f"{execution['result']['run_id']}.json")
                assert interrupted['registration']['passed'] and interrupted['stage'] == 'execution'
                assert execution['result']['registration'] == interrupted['registration']
                assert execution['result']['skill_sequence'] == [step['skill'] for step in interrupted['trace']]
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(lambda note: request(url, body(note), entry=entry),
                                            (None, 'reverse fixture probe order')))
                controls = [('is_captured', 'name'), ('name', 'is_captured')]
                for reply, columns in zip(results, controls):
                    value = reply['result']
                    assert value['status'] == 'finished', reply
                    assert 'score' not in value and len(value['result']['rows']) == 1
                    trace = load(output / 'records' / f"{value['run_id']}.json")['trace']
                    assert tuple(trace[i]['inputs']['column'] for i in (1, 2)) == columns
                    evidence = trace[4]['inputs']['evidence']
                    assert tuple(item['column'] for item in evidence[:2]) == columns
                    assert evidence[2]['contract']['sorting'] is None
                    assert trace[-2]['skill'] == 'CD_REVIEW' and trace[-1]['skill'] == 'CD_FINALIZE'
                assert results[0]['result']['run_id'] != results[1]['result']['run_id']
                flat = inputs(1)[0][3]
                native = load(ARCHIVE / 'case1.json')
                native['planning_note'] = flat['planning_note']
                native['elements'][0]['pendant']['data']['detail'].update(
                    probe={'sql': 'CANARY_PROBE_SQL', 'expected': 'CANARY_DB_VALUE'},
                    hint='CANARY_HINT', gold_sql='CANARY_GOLD_SQL')
                replies = [request(url, {**body(), 'structure': view}, entry=entry) for view in (flat, native)]
                trials = []
                for reply in replies:
                    value = reply['result']
                    assert value['status'] == 'finished', value
                    trial = load(output / 'records' / f"{value['run_id']}.json")
                    assert value['registration'] == trial['registration']
                    assert value['skill_sequence'] == [step['skill'] for step in trial['trace']]
                    assert 'CANARY_' not in json.dumps(value)
                    assert 'CANARY_' not in json.dumps(trial)
                    assert all('gold_sql' not in json.dumps(call['request']) for call in trial['calls'])
                    assert set(value['result']) == {'status', 'sql', 'columns', 'rows'}
                    trials.append(trial)
                assert trials[0]['structure'] == trials[1]['structure']
                assert [call['request'] for call in trials[0]['calls']] == [call['request'] for call in trials[1]['calls']]
                def inventory():
                    value = request(url, {}, entry='@course/FLOW_RETRIEVE')['result']
                    return {item['id']: item for item in value['skills']}

                before = inventory()
                assert len(before) == 9 and {x['kind'] for x in before.values()} == {'atomic'}
                seed = request(url, {'action': 'evo_seed', 'sample_id': SAMPLE, 'structure': flat}, entry=entry)['result']
                assert seed['status'] == 'finished', seed
                seed_id = seed['registration']['id']
                after = inventory()
                assert set(after) - set(before) == {seed_id} and after[seed_id]['kind'] == 'composite'
                assert all(skill['description'] for skill in after.values())
                extend = {'action': 'evo_extend', 'sample_id': SAMPLE, 'seed_id': seed_id}
                model.fail_semantics = True
                nested_failure = request(url, extend, entry=entry)['result']
                assert nested_failure['status'] == 'failed' and nested_failure['registration']['passed'], nested_failure
                assert 'restore outer routes' not in nested_failure['error']
                with ThreadPoolExecutor(max_workers=2) as pool:
                    nested = list(pool.map(lambda note: request(url, {**extend, 'structure': note}, entry=entry)['result'],
                                           (None, flat)))
                for value in nested:
                    assert value['status'] == 'finished' and value['result']['rows'], value
                    trial = load(output / 'records' / f"{value['run_id']}.json")
                    assert trial['registered_flow']['nodes'][0]['reference'] == seed_id
                    assert trial['registered_flow']['nodes'][0]['type'] == 'flow'
                    assert trial['trace'][1]['inputs']['column'] == 'is_captured'
                    assert trial['trace'][-1]['skill'] == 'CD_EXECUTE'
                assert nested[0]['run_id'] != nested[1]['run_id']
        finally:
            model.shutdown()
            thread.join()
    print(f'PASS: catalog, invalid-then-retry, post-registration failure, concurrent literal isolation, '
          f'accumulated evidence, review, native ViewState, retrieval +1, nested execution, '
          f'concurrent scope isolation and failure recovery. {output}')


if __name__ == '__main__':
    main()
