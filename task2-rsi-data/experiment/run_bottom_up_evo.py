"""Run Route A AFlow/ADAS/UCT bottom-up evolution on FlowEngine with resume and statistical evaluation."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import random
import subprocess
import sys
from threading import Lock, Thread

from course_dynamic.evolver import (
    MINIMAL_SEED_FLOW,
    REFERENCES,
    propose_next_generation,
    select_disjoint_splits,
    select_parent_uct,
)
from course_dynamic.graph_plan import ATOM_SKILLS, analyze_structure
from course_dynamic.nodes import content_of
from course_dynamic.worker import EXPERIMENT, ROOT, digest, save, stamp
from run_api_sample import api_json, read_settings, resolve_model
from run_course_dynamic import ENTRY, backend_jar, load, request, serve


def _offline_score(output_dir, reply, sample_ref):
    from score_course_dynamic import result_for

    row, trial = result_for(output_dir, reply, sample_ref)
    body = reply.get('result', {})
    row['step_count'] = body.get('step_count', len(trial.get('trace', [])))
    row['skill_sequence'] = body.get('skill_sequence', row.get('skill_refs', []))
    return row, trial


def _check_provider_fatal(reply):
    text = json.dumps(reply, ensure_ascii=False)
    for marker in ('HTTP 401', 'HTTP 402', 'HTTP 403', 'HTTP 429', 'insufficient_quota', 'quota'):
        if marker.lower() in text.lower():
            raise RuntimeError(f'Provider quota/auth failure detected: {text[:400]}')


def _public_failure_trace(output_dir, reply):
    body = reply.get('result', {})
    run_id = body.get('run_id')
    path = output_dir / 'records' / f'{run_id}.json'
    trial = load(path) if run_id and path.is_file() else {}
    final = body.get('result', {})
    data = trial.get('data', {})
    return {
        'sample_id': body.get('sample_id') or data.get('sample_id'),
        'question': data.get('question'),
        'schema': data.get('schema'),
        'executed_skills': body.get('skill_sequence', []),
        'sql': final.get('sql'),
        'execution_status': final.get('status') or body.get('status'),
        'row_count': final.get('row_count'),
        'columns': final.get('columns'),
        'rows_preview': (final.get('rows') or [])[:5],
        'error': final.get('reason') or body.get('error') or reply.get('error'),
    }


def _evaluate_split(url, output_dir, flow_id, split_rows, ref_by_id, workers, *, checkpoint_path=None):
    cached = {}
    if checkpoint_path and checkpoint_path.is_file():
        saved = load(checkpoint_path)
        if saved.get('flow_id') == flow_id:
            cached = {item['sample_id']: item for item in saved.get('items', [])}
    lock = Lock()

    def one(item):
        sid = item['sample_id']
        if sid in cached:
            return cached[sid]
        reply = request(url, {'action': 'auto_exec', 'sample_id': sid, 'flow_id': flow_id}, entry=ENTRY)
        _check_provider_fatal(reply)
        row, _ = _offline_score(output_dir, reply, ref_by_id[sid])
        entry = {
            'sample_id': sid,
            'original_id': item['original_id'],
            'source_suite': item['source_suite'],
            'reply': reply,
            'score': row,
        }
        if checkpoint_path:
            with lock:
                cached[sid] = entry
                ordered = [cached[r['sample_id']] for r in split_rows if r['sample_id'] in cached]
                save(checkpoint_path, {'flow_id': flow_id, 'items': ordered})
        return entry

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(one, split_rows))
    passed = sum(1 for r in results if r['score']['correct'])
    return {
        'flow_id': flow_id,
        'passed': passed,
        'total': len(results),
        'ex': round(passed / len(results), 4) if results else 0.0,
        'items': results,
    }


def _evaluate_paired_test(url, output_dir, base_id, evolved_id, test_rows, ref_by_id, workers, *, checkpoint_path=None):
    cached = {}
    if checkpoint_path and checkpoint_path.is_file():
        saved = load(checkpoint_path)
        if saved.get('baseline_flow') == base_id and saved.get('evolved_flow') == evolved_id:
            cached = {item['sample_id']: item for item in saved.get('items', [])}
    lock = Lock()

    def one(pair_item):
        idx, item = pair_item
        sid = item['sample_id']
        if sid in cached:
            return cached[sid]
        arms_order = ('baseline', 'evolved') if idx % 2 == 0 else ('evolved', 'baseline')
        flow_map = {'baseline': base_id, 'evolved': evolved_id}
        arms = {}
        for arm in arms_order:
            reply = request(url, {'action': 'auto_exec', 'sample_id': sid, 'flow_id': flow_map[arm]}, entry=ENTRY)
            _check_provider_fatal(reply)
            row, _ = _offline_score(output_dir, reply, ref_by_id[sid])
            arms[arm] = {'reply': reply, 'score': row}
        entry = {
            'sample_id': sid,
            'original_id': item['original_id'],
            'source_suite': item['source_suite'],
            'perturbation': item['perturbation'],
            'arms': arms,
        }
        if checkpoint_path:
            with lock:
                cached[sid] = entry
                ordered = [cached[r['sample_id']] for r in test_rows if r['sample_id'] in cached]
                save(checkpoint_path, {'baseline_flow': base_id, 'evolved_flow': evolved_id, 'items': ordered})
        return entry

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(one, enumerate(test_rows)))
    return summarize_paired_test(base_id, evolved_id, results)


def exact_mcnemar_p(w2r, r2w):
    """Exact two-sided binomial sign test (McNemar exact p-value) on discordant pairs."""
    n = w2r + r2w
    if n == 0:
        return 1.0
    k = min(w2r, r2w)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)
    return round(min(1.0, 2.0 * tail), 6)


def paired_bootstrap_ci_pp(base_vec, evo_vec, *, n_boot=10000, seed=20261206):
    """Paired bootstrap 95% CI for (evolved EX - baseline EX) in percentage points."""
    n = len(base_vec)
    if n == 0:
        return [0.0, 0.0]
    rng = random.Random(seed)
    deltas = []
    for _ in range(n_boot):
        idxs = [rng.randrange(n) for _ in range(n)]
        diff = sum((1 if evo_vec[i] else 0) - (1 if base_vec[i] else 0) for i in idxs) / n
        deltas.append(diff * 100.0)
    deltas.sort()
    lo = deltas[int(0.025 * (n_boot - 1))]
    hi = deltas[int(0.975 * (n_boot - 1))]
    return [round(lo, 2), round(hi, 2)]


def summarize_paired_test(base_id, evolved_id, results):
    base_vec = [bool(r['arms']['baseline']['score']['correct']) for r in results]
    evo_vec = [bool(r['arms']['evolved']['score']['correct']) for r in results]
    base_pass = sum(base_vec)
    evo_pass = sum(evo_vec)
    w2r = sum(1 for b, e in zip(base_vec, evo_vec) if not b and e)
    r2w = sum(1 for b, e in zip(base_vec, evo_vec) if b and not e)

    suites = {}
    for suite in ('repair-87', 'stratified-85'):
        sub = [r for r in results if r['source_suite'] == suite]
        if sub:
            sb = sum(1 for r in sub if r['arms']['baseline']['score']['correct'])
            se = sum(1 for r in sub if r['arms']['evolved']['score']['correct'])
            sw = sum(1 for r in sub if not r['arms']['baseline']['score']['correct'] and r['arms']['evolved']['score']['correct'])
            sr = sum(1 for r in sub if r['arms']['baseline']['score']['correct'] and not r['arms']['evolved']['score']['correct'])
            suites[suite] = {
                'total': len(sub),
                'baseline_passed': sb,
                'evolved_passed': se,
                'baseline_ex': round(sb / len(sub), 4),
                'evolved_ex': round(se / len(sub), 4),
                'wrong_to_right': sw,
                'right_to_wrong': sr,
            }

    evo_seqs = [r['arms']['evolved']['score'].get('skill_sequence', []) for r in results]
    base_steps = [r['arms']['baseline']['score'].get('step_count', 0) for r in results]
    evo_steps = [r['arms']['evolved']['score'].get('step_count', 0) for r in results]
    activations = {
        'atom_schema_link': sum(1 for s in evo_seqs if '@course/ATOM_SCHEMA_LINK' in s),
        'atom_lookup': sum(1 for s in evo_seqs if '@course/ATOM_LOOKUP' in s),
        'atom_sample': sum(1 for s in evo_seqs if '@course/ATOM_SAMPLE' in s),
        'atom_ground_check': sum(1 for s in evo_seqs if '@course/ATOM_GROUND_CHECK' in s),
        'atom_semantic_align': sum(1 for s in evo_seqs if '@course/ATOM_SEMANTIC_ALIGN' in s),
        'atom_output_check': sum(1 for s in evo_seqs if '@course/ATOM_OUTPUT_CHECK' in s),
        'atom_diagnose': sum(1 for s in evo_seqs if '@course/ATOM_DIAGNOSE' in s),
        'atom_repair': sum(1 for s in evo_seqs if '@course/ATOM_REPAIR' in s),
        'multi_probe_loops': sum(1 for s in evo_seqs if s.count('@course/ATOM_SAMPLE') >= 2),
        'multi_iteration_repairs': sum(1 for s in evo_seqs if s.count('@course/ATOM_REPAIR') >= 1),
        'mean_baseline_steps': round(sum(base_steps) / len(base_steps), 2) if base_steps else 0.0,
        'mean_evolved_steps': round(sum(evo_steps) / len(evo_steps), 2) if evo_steps else 0.0,
    }

    return {
        'baseline_flow': base_id,
        'evolved_flow': evolved_id,
        'total': len(results),
        'baseline_passed': base_pass,
        'evolved_passed': evo_pass,
        'baseline_ex': round(base_pass / len(results), 4) if results else 0.0,
        'evolved_ex': round(evo_pass / len(results), 4) if results else 0.0,
        'delta_passed': evo_pass - base_pass,
        'delta_pp': round(((evo_pass - base_pass) / len(results)) * 100.0, 2) if results else 0.0,
        'wrong_to_right': w2r,
        'right_to_wrong': r2w,
        'paired_bootstrap_95_ci_pp': paired_bootstrap_ci_pp(base_vec, evo_vec),
        'exact_mcnemar_p': exact_mcnemar_p(w2r, r2w),
        'suite_breakdown': suites,
        'runtime_activations': activations,
        'items': results,
    }


class _FixtureLLM(BaseHTTPRequestHandler):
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
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        system, user = (m['content'] for m in body['messages'])
        if system.startswith('You are a workflow architect'):
            req = json.loads(user.split('\nValidation error', 1)[0])
            gen = req['generation']
            sub_id = req['target_subflow_id']
            flow_id = req['target_flow_id']
            by_id = {s['id']: s for s in req['registry']}
            if gen == 1:
                sub_flow = {
                    'id': sub_id, 'name': f'GROUND_G{gen}', 'type': 'flow',
                    'params': [{'name': 'state', 'type': 'String', 'notnull': True}],
                    'results': [{'name': 'state', 'type': 'String', 'notnull': True}],
                    'nodes': [
                        {'id': 'schema_link', 'type': 'flow', 'reference': '@course/ATOM_SCHEMA_LINK',
                         'params': by_id['@course/ATOM_SCHEMA_LINK']['params'],
                         'results': by_id['@course/ATOM_SCHEMA_LINK']['results']},
                        {'id': 'lookup', 'type': 'flow', 'reference': '@course/ATOM_LOOKUP',
                         'params': by_id['@course/ATOM_LOOKUP']['params'],
                         'results': by_id['@course/ATOM_LOOKUP']['results']},
                        {'id': 'sample', 'type': 'flow', 'reference': '@course/ATOM_SAMPLE',
                         'params': by_id['@course/ATOM_SAMPLE']['params'],
                         'results': by_id['@course/ATOM_SAMPLE']['results']},
                    ],
                    'routes': [
                        {'source': 'start', 'target': 'schema_link', 'condition': 'true'},
                        {'source': 'schema_link', 'target': 'lookup', 'condition': 'true'},
                        {'source': 'lookup', 'target': 'sample', 'condition': 'probe_hit==0'},
                        {'source': 'lookup', 'target': 'end', 'condition': 'probe_hit==1'},
                        {'source': 'sample', 'target': 'end', 'condition': 'true'},
                    ],
                }
                flow = {
                    'id': flow_id, 'name': f'FLOW_G{gen}', 'type': 'flow',
                    'params': [], 'results': [{'name': 'result', 'type': 'String', 'notnull': True}],
                    'nodes': [
                        {'id': 'init', 'type': 'flow', 'reference': '@course/ATOM_INIT',
                         'params': by_id['@course/ATOM_INIT']['params'], 'results': by_id['@course/ATOM_INIT']['results']},
                        {'id': 'intent', 'type': 'flow', 'reference': '@course/ATOM_INTENT',
                         'params': by_id['@course/ATOM_INTENT']['params'], 'results': by_id['@course/ATOM_INTENT']['results']},
                        {'id': 'ground', 'type': 'flow', 'reference': sub_id,
                         'params': sub_flow['params'], 'results': sub_flow['results']},
                        {'id': 'generate', 'type': 'flow', 'reference': '@course/ATOM_GENERATE',
                         'params': by_id['@course/ATOM_GENERATE']['params'], 'results': by_id['@course/ATOM_GENERATE']['results']},
                        {'id': 'execute', 'type': 'flow', 'reference': '@course/ATOM_EXECUTE',
                         'params': by_id['@course/ATOM_EXECUTE']['params'], 'results': by_id['@course/ATOM_EXECUTE']['results']},
                        {'id': 'check', 'type': 'flow', 'reference': '@course/ATOM_OUTPUT_CHECK',
                         'params': by_id['@course/ATOM_OUTPUT_CHECK']['params'], 'results': by_id['@course/ATOM_OUTPUT_CHECK']['results']},
                        {'id': 'repair', 'type': 'flow', 'reference': '@course/ATOM_REPAIR',
                         'params': by_id['@course/ATOM_REPAIR']['params'], 'results': by_id['@course/ATOM_REPAIR']['results']},
                        {'id': 'emit', 'type': 'flow', 'reference': '@course/ATOM_EMIT',
                         'params': by_id['@course/ATOM_EMIT']['params'], 'results': by_id['@course/ATOM_EMIT']['results']},
                    ],
                    'routes': [
                        {'source': 'start', 'target': 'init', 'condition': 'true'},
                        {'source': 'init', 'target': 'intent', 'condition': 'true'},
                        {'source': 'intent', 'target': 'ground', 'condition': 'true'},
                        {'source': 'ground', 'target': 'generate', 'condition': 'true'},
                        {'source': 'generate', 'target': 'execute', 'condition': 'true'},
                        {'source': 'execute', 'target': 'check', 'condition': 'true'},
                        {'source': 'check', 'target': 'repair', 'condition': 'output_ok==0'},
                        {'source': 'check', 'target': 'emit', 'condition': 'output_ok==1'},
                        {'source': 'repair', 'target': 'execute', 'condition': 'true'},
                        {'source': 'emit', 'target': 'end', 'condition': 'true'},
                    ],
                }
                answer = json.dumps({'rationale': 'Fixture G1: schema-link + lookup/sample + output_check loop',
                                     'sub_flow': sub_flow, 'flow': flow})
            else:
                answer = json.dumps({'rationale': 'Fixture G2: retain parent topology', 'sub_flow': None,
                                     'flow': {**req['parent_flow'], 'id': flow_id, 'name': f'FLOW_G{gen}'}})
        elif system.startswith('Extract the query contract'):
            answer = json.dumps({'output_columns': ['*'], 'filter_terms': [], 'aggregation': None,
                                 'distinct': False, 'ordering': None})
        elif system.startswith('Link the natural language question'):
            answer = json.dumps({'tables': [], 'join_paths': [], 'output_column_candidates': [],
                                 'filter_column_candidates': []})
        elif system.startswith('Select one read-only database value lookup'):
            answer = json.dumps({'skip': True})
        elif system.startswith('Select one SQLite table and column'):
            answer = json.dumps({'skip': True})
        elif system.startswith('Audit whether all filter'):
            payload = json.loads(user)
            need = payload.get('probe_round', 1) == 1
            answer = json.dumps({'need_probe': need, 'next_probe_hint': None, 'reason': 'fixture ground check'})
        elif system.startswith('Perform relational semantic alignment'):
            answer = json.dumps({'output_projection': 'requested', 'grain_and_distinct': 'exact',
                                 'comparison_semantics': 'fixture', 'ordering_semantics': 'fixture'})
        elif system.startswith('Perform a strict post-execution output contract audit'):
            payload = json.loads(user)
            ok = payload['iteration'] > 1
            answer = json.dumps({'output_ok': ok, 'issue_type': 'fixture', 'reason': 'fixture check',
                                 'suggested_fix': 'SELECT 1'})
        elif system.startswith('Audit the current SQL'):
            payload = json.loads(user)
            needs = payload['iteration'] == 1 and not payload.get('evidence')
            answer = json.dumps({'needs_repair': needs, 'issue_type': 'fixture', 'reason': 'fixture check',
                                 'suggested_fix': 'SELECT 1'})
        else:
            answer = 'SELECT 1'
        self._reply({'model': 'gpt-6-sol', 'choices': [{'finish_reason': 'stop', 'message': {'content': answer}}]})


@contextmanager
def _llm_endpoint(mode):
    if mode == 'live':
        settings = read_settings()
        base = settings['THINGO_BASE_URL'].rstrip('/')
        key = settings['THINGO_API_KEY']
        model = resolve_model('gpt-6-sol', api_json(base + '/models', key))
        yield {'env': {}, 'base': base, 'key': key, 'model': model}
    else:
        with ThreadingHTTPServer(('127.0.0.1', 0), _FixtureLLM) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}'
                yield {'env': {'THINGO_BASE_URL': base, 'THINGO_API_KEY': 'fixture-key'},
                       'base': base, 'key': 'fixture-key', 'model': 'gpt-6-sol'}
            finally:
                server.shutdown()


def _diff_samples(parent_eval, cand_eval):
    p_map = {item['sample_id']: bool(item['score']['correct']) for item in parent_eval['items']}
    c_map = {item['sample_id']: bool(item['score']['correct']) for item in cand_eval['items']}
    gained = [sid for sid, ok in c_map.items() if ok and not p_map.get(sid, False)]
    lost = [sid for sid, ok in c_map.items() if not ok and p_map.get(sid, False)]
    return gained, lost


def run_evolution(*, mode, build, output, jar, java, generations, proposals_per_gen, dev_size, test_size, split_seed=0, unbiased=False, max_node_growth=None, workers, resume=False):
    from score_course_dynamic import iter_samples

    output.mkdir(parents=True, exist_ok=True)
    jar = jar or backend_jar(build)
    public_index = build / 'dataset/public-samples.json'
    repair_87 = ROOT / 'results/task3/retrieval-eval/repair-87.json'
    stratified_85 = ROOT / 'results/task3/retrieval-eval/stratified-85.json'
    splits_path = output / 'splits.json'
    if resume and splits_path.is_file():
        splits = load(splits_path)
        if len(splits['dev']) != dev_size or len(splits['test']) != test_size:
            raise ValueError('Existing splits.json size does not match CLI --dev-size/--test-size')
    else:
        splits = select_disjoint_splits(
            public_index, repair_87, stratified_85,
            dev_size=dev_size, test_size=test_size, split_seed=split_seed,
        )
        save(splits_path, splits)

    ref_by_id = {row['id']: row for row in iter_samples()}
    source_files = [
        Path(__file__),
        EXPERIMENT / 'score_course_dynamic.py',
        EXPERIMENT / 'run_course_dynamic.py',
        *sorted((EXPERIMENT / 'course_dynamic').glob('*.py')),
    ]
    save(output / 'manifest.json', {
        'started_utc': stamp(),
        'mode': mode,
        'resume': resume,
        'model': 'gpt-6-sol',
        'reasoning_effort': 'high',
        'stream': False,
        'references': REFERENCES,
        'code_commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
        'source_sha256': {p.resolve().relative_to(ROOT).as_posix(): digest(p) for p in source_files},
        'backend_sha256': digest(jar),
        'dataset': load(build / 'dataset/dataset-manifest.json'),
        'public_index_sha256': digest(public_index),
        'generations': generations,
        'proposals_per_gen': proposals_per_gen,
        'dev_size': dev_size,
        'test_size': test_size,
        'split_seed': split_seed,
        'unbiased': unbiased,
        'max_node_growth': max_node_growth,
        'metric': 'Single SQLite execution equivalence; preserve reference ORDER BY.',
    })

    history_path = output / 'evolution-history.json'
    arch_calls_path = output / 'architect-calls.json'
    if resume and history_path.is_file():
        history = load(history_path)
        architect_calls = load(arch_calls_path) if arch_calls_path.is_file() else []
    else:
        history = {'generations': [], 'archive': [], 'accepted_subflows': {}, 'best_flow': MINIMAL_SEED_FLOW}
        architect_calls = []

    with _llm_endpoint(mode) as llm:
        def ask_architect(stage, system, user):
            body = {'model': llm['model'], 'stream': False, 'reasoning_effort': 'high',
                    'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}]}
            resp = api_json(llm['base'] + '/chat/completions', llm['key'], body)
            architect_calls.append({'stage': stage, 'response': resp})
            save(arch_calls_path, architect_calls)
            return content_of(resp)

        evo_dir = output / 'evolution-backend'
        evo_dir.mkdir(exist_ok=True)
        checkpoints = output / 'checkpoints'
        checkpoints.mkdir(exist_ok=True)

        with serve(build, evo_dir, java, llm['env'], jar=jar) as url:
            cat = request(url, {'action': 'auto_catalog'}, entry=ENTRY)
            init_skills = cat['result']['registry']
            assert len(init_skills) == len(ATOM_SKILLS), f'Expected {len(ATOM_SKILLS)} atomic skills, got {len(init_skills)}'

            reg_g0 = request(url, {'action': 'auto_register', 'kind': 'flow', 'flow': MINIMAL_SEED_FLOW, 'allow_existing': True}, entry=ENTRY)
            assert reg_g0['result']['status'] in ('registered', 'already_registered'), reg_g0

            accepted_subflows = history.get('accepted_subflows', {})
            for sub_spec in accepted_subflows.values():
                res = request(url, {'action': 'auto_register', 'kind': 'subflow', 'flow': sub_spec, 'allow_existing': True}, entry=ENTRY)
                assert res['result']['status'] in ('registered', 'already_registered'), res

            if not history['generations']:
                g0_eval = _evaluate_split(
                    url, evo_dir, MINIMAL_SEED_FLOW['id'], splits['dev'], ref_by_id, workers,
                    checkpoint_path=checkpoints / 'dev_G0.json',
                )
                g0_metrics = analyze_structure(MINIMAL_SEED_FLOW, accepted_subflows)
                g0_node = {
                    'node_id': 'G0',
                    'parent_id': None,
                    'generation': 0,
                    'flow_id': MINIMAL_SEED_FLOW['id'],
                    'flow': MINIMAL_SEED_FLOW,
                    'sub_flow': None,
                    'structure_metrics': g0_metrics,
                    'dev_eval': g0_eval,
                    'visits': 1,
                    'children_log': [],
                }
                history['archive'] = [g0_node]
                history['generations'].append({
                    'generation': 0,
                    'attempt': 0,
                    'node_id': 'G0',
                    'parent_id': None,
                    'flow_id': MINIMAL_SEED_FLOW['id'],
                    'accepted': True,
                    'catalog_count': len(init_skills),
                    'structure_metrics': g0_metrics,
                    'dev_eval': g0_eval,
                })
                history['best_flow'] = MINIMAL_SEED_FLOW
                save(history_path, history)
                print(f"[G0] {MINIMAL_SEED_FLOW['id']} dev EX = {g0_eval['passed']}/{g0_eval['total']}", flush=True)

            archive = history['archive']
            best_node = max(archive, key=lambda n: (n['dev_eval']['passed'], -n['generation']))
            done_slots = {(g['generation'], g.get('attempt', 0)) for g in history['generations']}

            for gen in range(1, generations + 1):
                if best_node['dev_eval']['passed'] == best_node['dev_eval']['total']:
                    print(f"[G{gen}] 100% dev EX reached; stopping evolution.", flush=True)
                    break
                for attempt in range(1, proposals_per_gen + 1):
                    if (gen, attempt) in done_slots:
                        continue
                    parent_node = select_parent_uct(archive)
                    raw_cat = request(url, {'action': 'auto_catalog'}, entry=ENTRY)['result']['registry']
                    live_cat = [
                        item for item in raw_cat
                        if item['kind'] == 'atomic' or item['id'] in accepted_subflows
                    ]
                    failures = [
                        _public_failure_trace(evo_dir, item['reply'])
                        for item in parent_node['dev_eval']['items']
                        if not item['score']['correct']
                    ][:4]
                    if not failures:
                        break
                    proposal = propose_next_generation(
                        ask_architect, parent_node, archive, live_cat, accepted_subflows, failures, gen, attempt,
                        unbiased=unbiased, max_node_growth=max_node_growth,
                    )
                    sub_flow = proposal['sub_flow']
                    cand_flow = proposal['flow']
                    if sub_flow is not None:
                        sub_reg = request(url, {'action': 'auto_register', 'kind': 'subflow', 'flow': sub_flow}, entry=ENTRY)
                        assert sub_reg['result']['status'] == 'registered', sub_reg
                        catalog_after = len(sub_reg['result']['registry'])
                    else:
                        catalog_after = len(live_cat)
                    flow_reg = request(url, {'action': 'auto_register', 'kind': 'flow', 'flow': cand_flow}, entry=ENTRY)
                    assert flow_reg['result']['status'] == 'registered', flow_reg

                    cand_eval = _evaluate_split(
                        url, evo_dir, cand_flow['id'], splits['dev'], ref_by_id, workers,
                        checkpoint_path=checkpoints / f'dev_G{gen}_P{attempt}.json',
                    )
                    gained, lost = _diff_samples(parent_node['dev_eval'], cand_eval)
                    improved_over_parent = cand_eval['passed'] > parent_node['dev_eval']['passed']
                    improved_over_best = cand_eval['passed'] > best_node['dev_eval']['passed']
                    accepted = improved_over_best or (improved_over_parent and len(gained) > len(lost))

                    parent_node['visits'] = int(parent_node.get('visits', 1)) + 1
                    parent_node.setdefault('children_log', []).append({
                        'child_flow_id': cand_flow['id'],
                        'subflow_id': sub_flow['id'] if sub_flow else None,
                        'rationale': proposal['rationale'],
                        'dev_passed': cand_eval['passed'],
                        'dev_total': cand_eval['total'],
                        'gained_samples': gained,
                        'lost_samples': lost,
                        'accepted': accepted,
                    })

                    node_id = f'G{gen}_P{attempt}'
                    if accepted:
                        if sub_flow is not None:
                            accepted_subflows[sub_flow['id']] = sub_flow
                        cand_node = {
                            'node_id': node_id,
                            'parent_id': parent_node['node_id'],
                            'generation': gen,
                            'flow_id': cand_flow['id'],
                            'flow': cand_flow,
                            'sub_flow': sub_flow,
                            'structure_metrics': proposal['structure_metrics'],
                            'dev_eval': cand_eval,
                            'visits': 1,
                            'children_log': [],
                        }
                        archive.append(cand_node)
                        if cand_eval['passed'] > best_node['dev_eval']['passed']:
                            best_node = cand_node
                            history['best_flow'] = cand_flow
                        history['accepted_subflows'] = accepted_subflows

                    history['generations'].append({
                        'generation': gen,
                        'attempt': attempt,
                        'node_id': node_id,
                        'parent_id': parent_node['node_id'],
                        'flow_id': cand_flow['id'],
                        'subflow_id': sub_flow['id'] if sub_flow else None,
                        'rationale': proposal['rationale'],
                        'catalog_count': catalog_after,
                        'structure_metrics': proposal['structure_metrics'],
                        'gained_vs_parent': gained,
                        'lost_vs_parent': lost,
                        'accepted': accepted,
                        'dev_eval': cand_eval,
                        'flow': cand_flow,
                        'sub_flow': sub_flow,
                    })
                    save(history_path, history)
                    print(
                        f"[{node_id} <- {parent_node['node_id']}] {cand_flow['id']} dev EX = {cand_eval['passed']}/{cand_eval['total']} "
                        f"(+{len(gained)}/-{len(lost)}, {'ACCEPTED' if accepted else 'rejected'})",
                        flush=True,
                    )

        best_flow = history['best_flow']
        best_eval = max(archive, key=lambda n: (n['dev_eval']['passed'], -n['generation']))['dev_eval']

        test_dir = output / 'test-backend'
        test_dir.mkdir(exist_ok=True)
        with serve(build, test_dir, java, llm['env'], jar=jar) as url:
            assert request(url, {'action': 'auto_register', 'kind': 'flow', 'flow': MINIMAL_SEED_FLOW, 'allow_existing': True}, entry=ENTRY)['result']['status'] in ('registered', 'already_registered')
            if best_flow['id'] != MINIMAL_SEED_FLOW['id']:
                for sub_spec in accepted_subflows.values():
                    res = request(url, {'action': 'auto_register', 'kind': 'subflow', 'flow': sub_spec, 'allow_existing': True}, entry=ENTRY)
                    assert res['result']['status'] in ('registered', 'already_registered'), res
                res = request(url, {'action': 'auto_register', 'kind': 'flow', 'flow': best_flow, 'allow_existing': True}, entry=ENTRY)
                assert res['result']['status'] in ('registered', 'already_registered'), res
            test_eval = _evaluate_paired_test(
                url, test_dir, MINIMAL_SEED_FLOW['id'], best_flow['id'], splits['test'], ref_by_id, workers,
                checkpoint_path=checkpoints / 'test_paired.json',
            )

    summary = {
        'finished_utc': stamp(),
        'mode': mode,
        'references': [ref['key'] for ref in REFERENCES],
        'best_flow_id': best_flow['id'],
        'best_structure_metrics': analyze_structure(best_flow, accepted_subflows),
        'accepted_subflows': list(accepted_subflows.keys()),
        'archive_size': len(archive),
        'dev_g0_passed': history['generations'][0]['dev_eval']['passed'],
        'dev_best_passed': best_eval['passed'],
        'dev_total': best_eval['total'],
        'test_baseline_passed': test_eval['baseline_passed'],
        'test_evolved_passed': test_eval['evolved_passed'],
        'test_total': test_eval['total'],
        'test_delta_pp': test_eval['delta_pp'],
        'test_wrong_to_right': test_eval['wrong_to_right'],
        'test_right_to_wrong': test_eval['right_to_wrong'],
        'paired_bootstrap_95_ci_pp': test_eval['paired_bootstrap_95_ci_pp'],
        'exact_mcnemar_p': test_eval['exact_mcnemar_p'],
        'suite_breakdown': test_eval['suite_breakdown'],
        'runtime_activations': test_eval['runtime_activations'],
    }
    save(output / 'test-results.json', test_eval)
    save(output / 'offline-ex.json', summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('fixture', 'live'), default='fixture')
    parser.add_argument('--build', type=Path, default=ROOT / 'runs/course-dynamic/build-route-a')
    parser.add_argument('--jar', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--generations', type=int, default=4)
    parser.add_argument('--proposals-per-gen', type=int, default=2)
    parser.add_argument('--dev-size', type=int, default=16)
    parser.add_argument('--test-size', type=int, default=48)
    parser.add_argument('--split-seed', type=int, default=0)
    parser.add_argument('--unbiased', action='store_true')
    parser.add_argument('--max-node-growth', type=int)
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--java', default='D:/IntelliJ-IDEA/jbr/bin/java.exe')
    args = parser.parse_args()
    output = (args.output or ROOT / 'runs/course-dynamic' / datetime.now().strftime('route-a-evo-%Y%m%d-%H%M%S')).resolve()
    run_evolution(
        mode=args.mode,
        build=args.build.resolve(),
        output=output,
        jar=args.jar.resolve() if args.jar else None,
        java=args.java,
        generations=args.generations,
        proposals_per_gen=args.proposals_per_gen,
        dev_size=args.dev_size,
        test_size=args.test_size,
        split_seed=args.split_seed,
        unbiased=args.unbiased,
        max_node_growth=args.max_node_growth,
        workers=args.workers,
        resume=args.resume,
    )


if __name__ == '__main__':
    main()
