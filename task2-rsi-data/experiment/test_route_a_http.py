"""Real Spring Boot FlowEngine integration test for Route A branches, loops, and nested sub-flows."""

import argparse
from copy import deepcopy
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread

from course_dynamic.graph_plan import ATOM_SKILLS
from run_course_dynamic import ENTRY, FLOW_RUN_ENTRY, ROOT, request, serve

# Both samples exist in public-samples.json:
# - case3 (flight_2): 'USA' is verbatim in question? No, 'United States' is in post! Wait: 'AIRLINES' / 'JetBlue' etc.
MISS_SAMPLE = 'NLQ_value_synonym-00162-post'   # flight_2: 'United States' -> lookup country='United States' misses!
HIT_SAMPLE = 'NLQ_value_synonym-00162-pre'     # flight_2: 'USA' -> lookup country='USA' matches!


def _atom(nid, ref):
    spec = ATOM_SKILLS[ref]
    return {'id': nid, 'type': 'flow', 'reference': ref,
            'params': deepcopy(spec['params']), 'results': deepcopy(spec['results'])}


class RouteAFixture(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _reply(self, payload):
        raw = json.dumps(payload).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._reply({'data': [{'id': 'gpt-6-sol'}]})

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        system, user = (m['content'] for m in req['messages'])
        payload = json.loads(user)
        if system.startswith('Extract the query contract'):
            answer = json.dumps({'output_columns': ['Airline'], 'filter_terms': ['country'],
                                 'aggregation': None, 'distinct': False, 'ordering': None})
        elif system.startswith('Link the natural language question'):
            answer = json.dumps({'tables': ['AIRLINES'], 'join_paths': [],
                                 'output_column_candidates': ['AIRLINES.Airline'],
                                 'filter_column_candidates': ['AIRLINES.Country']})
        elif system.startswith('Select one read-only database value lookup'):
            q = payload['query']['question']
            term = 'United States' if 'United States' in q else 'USA'
            answer = json.dumps({'table': 'AIRLINES', 'column': 'Country', 'term': term})
        elif system.startswith('Select one SQLite table and column'):
            answer = json.dumps({'table': 'AIRLINES', 'column': 'Country'})
        elif system.startswith('Audit whether all filter'):
            rnd = payload.get('probe_round', 1)
            answer = json.dumps({
                'need_probe': rnd == 1,
                'next_probe_hint': 'AIRLINES.Airline' if rnd == 1 else None,
                'reason': 'fixture ground check',
            })
        elif system.startswith('Perform relational semantic alignment'):
            answer = json.dumps({
                'output_projection': 'Airline only',
                'grain_and_distinct': 'exact',
                'comparison_semantics': 'exact',
                'ordering_semantics': 'none',
            })
        elif system.startswith('Generate exactly one read-only SQLite'):
            # Deliberately emit a broken SQL if in repair-test mode (no evidence yet, or initial draft)
            if self.server.broken_first_sql:
                answer = 'SELECT Airline FROM nonexistent_table_xyz'
            else:
                answer = "SELECT Airline FROM AIRLINES WHERE Country = 'USA'"
        elif system.startswith('Perform a strict post-execution output contract audit'):
            exec_prev = payload.get('execution_preview') or {}
            ok = exec_prev.get('status') == 'executed'
            answer = json.dumps({'output_ok': ok, 'issue_type': 'ok' if ok else 'exec_error',
                                 'reason': 'fixture check', 'suggested_fix': 'use AIRLINES'})
        elif system.startswith('Audit the current SQL'):
            exec_prev = payload.get('execution_preview') or {}
            needs = exec_prev.get('status') != 'executed'
            if self.server.force_infinite_loop:
                needs = True
            answer = json.dumps({'needs_repair': needs, 'issue_type': 'exec_error' if needs else 'ok',
                                 'reason': 'fixture check', 'suggested_fix': 'use AIRLINES'})
        elif system.startswith('Revise the SQLite'):
            answer = 'SELECT Airline FROM nonexistent_table_xyz' if self.server.repair_broken else "SELECT Airline FROM AIRLINES WHERE Country = 'USA'"
        else:
            answer = 'SELECT 1'
        self._reply({'model': 'gpt-6-sol', 'choices': [{'finish_reason': 'stop', 'message': {'content': answer}}]})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build', type=Path, default=ROOT / 'runs/course-dynamic/build-route-a')
    parser.add_argument('--jar', type=Path)
    parser.add_argument('--entry')
    parser.add_argument('--java', default='D:/IntelliJ-IDEA/jbr/bin/java.exe')
    args = parser.parse_args()
    build = args.build.resolve()
    jar = args.jar.resolve() if args.jar else None
    entry = args.entry or (FLOW_RUN_ENTRY if jar else ENTRY)
    output = ROOT / 'runs/course-dynamic' / datetime.now().strftime('route-a-http-%Y%m%d-%H%M%S-%f')
    output.mkdir(parents=True)

    with ThreadingHTTPServer(('127.0.0.1', 0), RouteAFixture) as model:
        model.broken_first_sql = False
        model.force_infinite_loop = False
        model.repair_broken = False
        thread = Thread(target=model.serve_forever, daemon=True)
        thread.start()
        try:
            env = {'THINGO_BASE_URL': f'http://127.0.0.1:{model.server_port}', 'THINGO_API_KEY': 'fixture-key'}
            with serve(build, output, args.java, env, jar=jar) as url:
                # 1. Initial catalog matches full ATOM_SKILLS count
                cat0 = request(url, {'action': 'auto_catalog'}, entry=entry)
                skills0 = cat0['result']['registry']
                assert len(skills0) == len(ATOM_SKILLS), cat0

                # 2. Structure injection is strictly rejected
                bad_struct = request(url, {'action': 'auto_catalog', 'structure': {'id': 'x'}}, entry=entry)
                assert bad_struct['result']['status'] == 'failed', bad_struct

                # 3. Register composite sub-flow with JEXL conditional branch (probe_hit==0 -> SAMPLE; probe_hit==1 -> end)
                sub_ground = {
                    'id': '@course/AUTO_SUB_GROUNDING',
                    'name': 'GROUNDING',
                    'type': 'flow',
                    'params': [{'name': 'state', 'type': 'String', 'notnull': True}],
                    'results': [{'name': 'state', 'type': 'String', 'notnull': True}],
                    'nodes': [
                        _atom('intent', '@course/ATOM_INTENT'),
                        _atom('lookup', '@course/ATOM_LOOKUP'),
                        _atom('sample', '@course/ATOM_SAMPLE'),
                    ],
                    'routes': [
                        {'source': 'start', 'target': 'intent', 'condition': 'true'},
                        {'source': 'intent', 'target': 'lookup', 'condition': 'true'},
                        {'source': 'lookup', 'target': 'sample', 'condition': 'probe_hit==0'},
                        {'source': 'lookup', 'target': 'end', 'condition': 'probe_hit==1'},
                        {'source': 'sample', 'target': 'end', 'condition': 'true'},
                    ],
                }
                reg_sub = request(url, {'action': 'auto_register', 'kind': 'subflow', 'flow': sub_ground}, entry=entry)
                assert reg_sub['result']['status'] == 'registered', reg_sub
                assert len(reg_sub['result']['registry']) == len(ATOM_SKILLS) + 1, reg_sub

                # 3b. Idempotent re-registration with allow_existing=True
                reg_sub_dup = request(url, {'action': 'auto_register', 'kind': 'subflow', 'flow': sub_ground,
                                            'allow_existing': True}, entry=entry)
                assert reg_sub_dup['result']['status'] == 'already_registered', reg_sub_dup

                # 4. Register top-level composite flow calling @course/AUTO_SUB_GROUNDING, ATOM_SCHEMA_LINK, and ATOM_OUTPUT_CHECK repair loop
                flow_g1 = {
                    'id': '@course/AUTO_FLOW_G1_HTTP',
                    'name': 'FLOW_G1_HTTP',
                    'type': 'flow',
                    'params': [],
                    'results': [{'name': 'result', 'type': 'String', 'notnull': True}],
                    'nodes': [
                        _atom('init', '@course/ATOM_INIT'),
                        _atom('link', '@course/ATOM_SCHEMA_LINK'),
                        {'id': 'ground', 'type': 'flow', 'reference': '@course/AUTO_SUB_GROUNDING',
                         'params': sub_ground['params'], 'results': sub_ground['results']},
                        _atom('generate', '@course/ATOM_GENERATE'),
                        _atom('execute', '@course/ATOM_EXECUTE'),
                        _atom('check', '@course/ATOM_OUTPUT_CHECK'),
                        _atom('repair', '@course/ATOM_REPAIR'),
                        _atom('emit', '@course/ATOM_EMIT'),
                    ],
                    'routes': [
                        {'source': 'start', 'target': 'init', 'condition': 'true'},
                        {'source': 'init', 'target': 'link', 'condition': 'true'},
                        {'source': 'link', 'target': 'ground', 'condition': 'true'},
                        {'source': 'ground', 'target': 'generate', 'condition': 'true'},
                        {'source': 'generate', 'target': 'execute', 'condition': 'true'},
                        {'source': 'execute', 'target': 'check', 'condition': 'true'},
                        {'source': 'check', 'target': 'repair', 'condition': 'output_ok==0'},
                        {'source': 'check', 'target': 'emit', 'condition': 'output_ok==1'},
                        {'source': 'repair', 'target': 'execute', 'condition': 'true'},
                        {'source': 'emit', 'target': 'end', 'condition': 'true'},
                    ],
                }
                reg_flow = request(url, {'action': 'auto_register', 'kind': 'flow', 'flow': flow_g1}, entry=entry)
                assert reg_flow['result']['status'] == 'registered', reg_flow

                # 5. Execute on MISS_SAMPLE with broken first SQL -> takes SAMPLE branch AND loops through REPAIR once!
                model.broken_first_sql = True
                res_miss = request(url, {'action': 'auto_exec', 'sample_id': MISS_SAMPLE, 'flow_id': flow_g1['id']}, entry=entry)
                body_miss = res_miss['result']
                assert body_miss['status'] == 'finished', res_miss
                assert body_miss['result']['row_count'] == 12, body_miss
                assert body_miss['skill_sequence'] == [
                    '@course/ATOM_INIT',
                    '@course/ATOM_SCHEMA_LINK',
                    '@course/ATOM_INTENT',
                    '@course/ATOM_LOOKUP',
                    '@course/ATOM_SAMPLE',     # probe_hit == 0 took sample fallback!
                    '@course/ATOM_GENERATE',
                    '@course/ATOM_EXECUTE',    # fails on nonexistent_table_xyz
                    '@course/ATOM_OUTPUT_CHECK',   # output_ok == 0
                    '@course/ATOM_REPAIR',
                    '@course/ATOM_EXECUTE',    # succeeds with 12 rows
                    '@course/ATOM_OUTPUT_CHECK',   # output_ok == 1
                    '@course/ATOM_EMIT',
                ], body_miss['skill_sequence']

                # 6. Execute immediately on HIT_SAMPLE -> lookup hits -> skips ATOM_SAMPLE! No stale scope leak!
                model.broken_first_sql = False
                res_hit = request(url, {'action': 'auto_exec', 'sample_id': HIT_SAMPLE, 'flow_id': flow_g1['id']}, entry=entry)
                body_hit = res_hit['result']
                assert body_hit['status'] == 'finished', res_hit
                assert body_hit['result']['row_count'] == 12, body_hit
                assert body_hit['skill_sequence'] == [
                    '@course/ATOM_INIT',
                    '@course/ATOM_SCHEMA_LINK',
                    '@course/ATOM_INTENT',
                    '@course/ATOM_LOOKUP',     # probe_hit == 1 skips ATOM_SAMPLE!
                    '@course/ATOM_GENERATE',
                    '@course/ATOM_EXECUTE',
                    '@course/ATOM_OUTPUT_CHECK',   # output_ok == 1 skips ATOM_REPAIR!
                    '@course/ATOM_EMIT',
                ], body_hit['skill_sequence']

                # 7. Circuit breaker test: a deliberately unguarded loop exceeds MAX_GRAPH_STEPS cleanly
                model.repair_broken = True
                unguarded_loop = {
                    'id': '@course/AUTO_FLOW_CIRCUIT',
                    'name': 'CIRCUIT',
                    'type': 'flow',
                    'params': [],
                    'results': [{'name': 'result', 'type': 'String', 'notnull': True}],
                    'nodes': [
                        _atom('init', '@course/ATOM_INIT'),
                        _atom('execute', '@course/ATOM_EXECUTE'),
                        _atom('repair', '@course/ATOM_REPAIR'),
                        _atom('emit', '@course/ATOM_EMIT'),
                    ],
                    'routes': [
                        {'source': 'start', 'target': 'init', 'condition': 'true'},
                        {'source': 'init', 'target': 'execute', 'condition': 'true'},
                        {'source': 'execute', 'target': 'repair', 'condition': 'exec_ok==0'},
                        {'source': 'execute', 'target': 'emit', 'condition': 'exec_ok==1'},
                        {'source': 'repair', 'target': 'execute', 'condition': 'true'},
                        {'source': 'emit', 'target': 'end', 'condition': 'true'},
                    ],
                }
                res_circuit = request(url, {'action': 'auto_exec', 'sample_id': HIT_SAMPLE, 'flow': unguarded_loop}, entry=entry)
                assert res_circuit['result']['status'] == 'failed', res_circuit
                assert 'max step budget' in res_circuit['result']['error'].lower(), res_circuit

                # 8. Pre-generation iterative grounding loop (ATOM_SAMPLE <-> ATOM_GROUND_CHECK) + ATOM_SEMANTIC_ALIGN
                probe_loop_flow = {
                    'id': '@course/AUTO_FLOW_PROBE_LOOP_HTTP',
                    'name': 'PROBE_LOOP_HTTP',
                    'type': 'flow',
                    'params': [],
                    'results': [{'name': 'result', 'type': 'String', 'notnull': True}],
                    'nodes': [
                        _atom('init', '@course/ATOM_INIT'),
                        _atom('sample', '@course/ATOM_SAMPLE'),
                        _atom('gcheck', '@course/ATOM_GROUND_CHECK'),
                        _atom('salign', '@course/ATOM_SEMANTIC_ALIGN'),
                        _atom('generate', '@course/ATOM_GENERATE'),
                        _atom('execute', '@course/ATOM_EXECUTE'),
                        _atom('emit', '@course/ATOM_EMIT'),
                    ],
                    'routes': [
                        {'source': 'start', 'target': 'init', 'condition': 'true'},
                        {'source': 'init', 'target': 'sample', 'condition': 'true'},
                        {'source': 'sample', 'target': 'gcheck', 'condition': 'true'},
                        {'source': 'gcheck', 'target': 'sample', 'condition': 'need_probe==1'},
                        {'source': 'gcheck', 'target': 'salign', 'condition': 'need_probe==0'},
                        {'source': 'salign', 'target': 'generate', 'condition': 'true'},
                        {'source': 'generate', 'target': 'execute', 'condition': 'true'},
                        {'source': 'execute', 'target': 'emit', 'condition': 'true'},
                        {'source': 'emit', 'target': 'end', 'condition': 'true'},
                    ],
                }
                reg_probe = request(url, {'action': 'auto_register', 'kind': 'flow', 'flow': probe_loop_flow}, entry=entry)
                assert reg_probe['result']['status'] == 'registered', reg_probe
                res_probe = request(url, {'action': 'auto_exec', 'sample_id': HIT_SAMPLE, 'flow_id': probe_loop_flow['id']}, entry=entry)
                body_probe = res_probe['result']
                assert body_probe['status'] == 'finished', res_probe
                assert body_probe['skill_sequence'] == [
                    '@course/ATOM_INIT',
                    '@course/ATOM_SAMPLE',
                    '@course/ATOM_GROUND_CHECK',
                    '@course/ATOM_SAMPLE',
                    '@course/ATOM_GROUND_CHECK',
                    '@course/ATOM_SEMANTIC_ALIGN',
                    '@course/ATOM_GENERATE',
                    '@course/ATOM_EXECUTE',
                    '@course/ATOM_EMIT',
                ], body_probe['skill_sequence']

            print('ALL 8 ROUTE A SPRING BOOT HTTP CHECKS PASSED', flush=True)
        finally:
            model.shutdown()


if __name__ == '__main__':
    main()
