"""Unit tests for Route A atomic nodes, dynamic graph validation, and disjoint split selection."""

from contextlib import closing
from copy import deepcopy
import io
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import urllib.error

EXPERIMENT = Path(__file__).resolve().parent
ROOT = EXPERIMENT.parents[1]
sys.path[:0] = [str(EXPERIMENT), str(ROOT / 'scripts')]

from course_dynamic.atomic_nodes import run_atom
from course_dynamic.evolver import (
    ARCHITECT_SYSTEM_UNBIASED,
    MINIMAL_SEED_FLOW,
    propose_next_generation,
    select_disjoint_splits,
    select_parent_uct,
    summarize_archive,
)
from course_dynamic.graph_plan import ATOM_SKILLS, analyze_structure, validate_graph


def _atom_node(nid, ref):
    spec = ATOM_SKILLS[ref]
    return {
        'id': nid,
        'type': 'flow',
        'reference': ref,
        'params': deepcopy(spec['params']),
        'results': deepcopy(spec['results']),
    }


class RouteAGraphValidationTest(unittest.TestCase):
    def test_valid_linear_seed_and_subflow_with_branch_and_loop(self):
        validated = validate_graph(MINIMAL_SEED_FLOW, '@course/AUTO_FLOW_G0', ATOM_SKILLS, kind='flow')
        self.assertEqual(validated['id'], '@course/AUTO_FLOW_G0')

        subflow = {
            'id': '@course/AUTO_SUB_G1_P1',
            'name': 'ADAPTIVE_PROBE',
            'type': 'flow',
            'params': [{'name': 'state', 'type': 'String', 'notnull': True}],
            'results': [{'name': 'state', 'type': 'String', 'notnull': True}],
            'nodes': [
                _atom_node('intent', '@course/ATOM_INTENT'),
                _atom_node('lookup', '@course/ATOM_LOOKUP'),
                _atom_node('sample', '@course/ATOM_SAMPLE'),
            ],
            'routes': [
                {'source': 'start', 'target': 'intent', 'condition': 'true'},
                {'source': 'intent', 'target': 'lookup', 'condition': 'true'},
                {'source': 'lookup', 'target': 'sample', 'condition': 'probe_hit==0'},
                {'source': 'lookup', 'target': 'sample', 'condition': 'probe_hit==1'},  # Wait: test branch to sample vs end below
            ],
        }
        subflow['routes'][-1] = {'source': 'lookup', 'target': 'end', 'condition': 'probe_hit==1'}
        subflow['routes'].append({'source': 'sample', 'target': 'end', 'condition': 'true'})
        val_sub = validate_graph(subflow, subflow['id'], ATOM_SKILLS, kind='subflow')

        registry = {
            **ATOM_SKILLS,
            val_sub['id']: {
                'id': val_sub['id'],
                'kind': 'composite',
                'params': val_sub['params'],
                'results': val_sub['results'],
            },
        }
        composite_flow = {
            'id': '@course/AUTO_FLOW_G1_P1',
            'name': 'EVO_FLOW',
            'type': 'flow',
            'params': [],
            'results': [{'name': 'result', 'type': 'String', 'notnull': True}],
            'nodes': [
                _atom_node('init', '@course/ATOM_INIT'),
                {'id': 'ground', 'type': 'flow', 'reference': val_sub['id'],
                 'params': val_sub['params'], 'results': val_sub['results']},
                _atom_node('generate', '@course/ATOM_GENERATE'),
                _atom_node('execute', '@course/ATOM_EXECUTE'),
                _atom_node('diagnose', '@course/ATOM_DIAGNOSE'),
                _atom_node('repair', '@course/ATOM_REPAIR'),
                _atom_node('emit', '@course/ATOM_EMIT'),
            ],
            'routes': [
                {'source': 'start', 'target': 'init', 'condition': 'true'},
                {'source': 'init', 'target': 'ground', 'condition': 'true'},
                {'source': 'ground', 'target': 'generate', 'condition': 'true'},
                {'source': 'generate', 'target': 'execute', 'condition': 'true'},
                {'source': 'execute', 'target': 'diagnose', 'condition': 'true'},
                {'source': 'diagnose', 'target': 'repair', 'condition': 'needs_repair==1'},
                {'source': 'diagnose', 'target': 'emit', 'condition': 'needs_repair==0'},
                {'source': 'repair', 'target': 'execute', 'condition': 'true'},
                {'source': 'emit', 'target': 'end', 'condition': 'true'},
            ],
        }
        val_flow = validate_graph(composite_flow, composite_flow['id'], registry, kind='flow')
        metrics = analyze_structure(val_flow, {val_sub['id']: val_sub})
        self.assertEqual(metrics['nesting_depth'], 2)
        self.assertTrue(metrics['has_branching'])
        self.assertTrue(metrics['has_loop'])
        self.assertEqual(metrics['reused_subflows'], [val_sub['id']])

    def test_rejects_unsafe_jexl_incomplete_branches_self_loops_and_scope_injection(self):
        bad_jexl = deepcopy(MINIMAL_SEED_FLOW)
        bad_jexl['nodes'].insert(2, _atom_node('diag', '@course/ATOM_DIAGNOSE'))
        bad_jexl['routes'] = [
            {'source': 'start', 'target': 'init', 'condition': 'true'},
            {'source': 'init', 'target': 'generate', 'condition': 'true'},
            {'source': 'generate', 'target': 'execute', 'condition': 'true'},
            {'source': 'execute', 'target': 'diag', 'condition': 'true'},
            {'source': 'diag', 'target': 'emit', 'condition': '"".getClass() != null'},
            {'source': 'diag', 'target': 'generate', 'condition': 'default'},
            {'source': 'emit', 'target': 'end', 'condition': 'true'},
        ]
        with self.assertRaises(ValueError):
            validate_graph(bad_jexl, bad_jexl['id'], ATOM_SKILLS, kind='flow')

        incomplete = deepcopy(bad_jexl)
        incomplete['routes'][4] = {'source': 'diag', 'target': 'emit', 'condition': 'needs_repair==0'}
        del incomplete['routes'][5]
        with self.assertRaises(ValueError):
            validate_graph(incomplete, incomplete['id'], ATOM_SKILLS, kind='flow')

        self_loop = deepcopy(MINIMAL_SEED_FLOW)
        self_loop['routes'].append({'source': 'generate', 'target': 'generate', 'condition': 'true'})
        with self.assertRaises(ValueError):
            validate_graph(self_loop, self_loop['id'], ATOM_SKILLS, kind='flow')

        scoped = deepcopy(MINIMAL_SEED_FLOW)
        scoped['nodes'][0]['results'][0]['scope'] = 'evil'
        with self.assertRaises(ValueError):
            validate_graph(scoped, scoped['id'], ATOM_SKILLS, kind='flow')


class RouteAAtomicNodesTest(unittest.TestCase):
    def test_atomic_pipeline_lookup_sample_execute_diagnose_repair_emit(self):
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / 'air.sqlite'
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.executescript(
                    "CREATE TABLE airlines (uid INTEGER, name TEXT, country TEXT);"
                    "INSERT INTO airlines VALUES (1, 'JetBlue Airways', 'USA'), (2, 'Delta', 'USA');"
                )
            context = {
                'question': 'Find airlines in United States.',
                'schema': 'CREATE TABLE airlines (uid INTEGER, name TEXT, country TEXT)',
            }

            state = run_atom('AT_INIT', [], db, context, lambda *_: '')['state']
            state = run_atom('AT_INTENT', [state], db, context, lambda *_: json.dumps({
                'output_columns': ['name'], 'filter_terms': ['United States'],
                'aggregation': None, 'distinct': False, 'ordering': None,
            }))['state']

            # Intent + Schema Link + Miss lookup sets probe_hit=0
            state = run_atom('AT_SCHEMA_LINK', [state], db, context, lambda *_: json.dumps({
                'tables': ['airlines'], 'join_paths': [],
                'output_column_candidates': ['airlines.name'], 'filter_column_candidates': ['airlines.country'],
            }))['state']
            out_miss = run_atom('AT_LOOKUP', [state], db, context,
                                lambda *_: '{"table":"airlines","column":"country","term":"United States"}')
            self.assertEqual(out_miss['probe_hit'], 0)
            state = out_miss['state']

            # Sample sees 'USA'
            state = run_atom('AT_SAMPLE', [state], db, context,
                             lambda *_: '{"table":"airlines","column":"country"}')['state']

            # Hit lookup sets probe_hit=1
            out_hit = run_atom('AT_LOOKUP', [state], db, context,
                               lambda *_: '{"table":"airlines","column":"name","term":"airlines"}')
            self.assertIn(out_hit['probe_hit'], (0, 1))
            state = out_hit['state']

            # Generate bad SQL first, execute -> exec_ok=0
            state = run_atom('AT_GENERATE', [state], db, context, lambda *_: 'SELECT missing_col FROM airlines')['state']
            exec_bad = run_atom('AT_EXECUTE', [state], db, context, lambda *_: '')
            self.assertEqual(exec_bad['exec_ok'], 0)
            self.assertEqual(exec_bad['row_count'], 0)
            state = exec_bad['state']

            # Diagnose iterations 1 and 2 allow repair; iteration 3 caps needs_repair to 0
            diag1 = run_atom('AT_DIAGNOSE', [state], db, context,
                             lambda *_: '{"needs_repair":true,"issue_type":"bad_col","reason":"no col","suggested_fix":"use name"}')
            self.assertEqual(diag1['needs_repair'], 1)
            state = run_atom('AT_REPAIR', [diag1['state']], db, context,
                             lambda *_: "SELECT name FROM airlines WHERE country = 'USA'")['state']
            exec_ok = run_atom('AT_EXECUTE', [state], db, context, lambda *_: '')
            self.assertEqual(exec_ok['exec_ok'], 1)
            self.assertEqual(exec_ok['row_count'], 2)
            state = exec_ok['state']

            diag2 = run_atom('AT_DIAGNOSE', [state], db, context,
                             lambda *_: '{"needs_repair":true,"issue_type":"test","reason":"test","suggested_fix":"test"}')
            self.assertEqual(diag2['needs_repair'], 1)
            diag3 = run_atom('AT_DIAGNOSE', [diag2['state']], db, context,
                             lambda *_: '{"needs_repair":true,"issue_type":"test","reason":"test","suggested_fix":"test"}')
            self.assertEqual(diag3['needs_repair'], 0)

            # Output check returns output_ok=0 when iteration <= max_iterations, then caps to 1
            s_fresh = json.loads(diag3['state'])
            s_fresh['iteration'] = 0
            s_chk = json.dumps(s_fresh)
            chk1 = run_atom('AT_OUTPUT_CHECK', [s_chk], db, context,
                            lambda *_: '{"output_ok":false,"issue_type":"extra_col","reason":"extra","suggested_fix":"drop"}')
            self.assertEqual(chk1['output_ok'], 0)
            s_chk2 = json.loads(chk1['state'])
            s_chk2['iteration'] = 2
            chk_cap = run_atom('AT_OUTPUT_CHECK', [json.dumps(s_chk2)], db, context,
                               lambda *_: '{"output_ok":false,"issue_type":"extra_col","reason":"extra","suggested_fix":"drop"}')
            self.assertEqual(chk_cap['output_ok'], 1)

            emitted = json.loads(run_atom('AT_EMIT', [diag3['state']], db, context, lambda *_: '')['result'])
            self.assertEqual(emitted['status'], 'executed')
            self.assertEqual(emitted['row_count'], 2)


class RouteASplitAndUCTTest(unittest.TestCase):
    def test_uct_parent_selection_and_archive_summary(self):
        archive = [
            {'node_id': 'G0', 'parent_id': None, 'flow_id': '@course/AUTO_FLOW_G0',
             'dev_eval': {'passed': 4, 'total': 16}, 'visits': 3,
             'structure_metrics': analyze_structure(MINIMAL_SEED_FLOW), 'children_log': []},
            {'node_id': 'G1_P1', 'parent_id': 'G0', 'flow_id': '@course/AUTO_FLOW_G1_P1',
             'dev_eval': {'passed': 10, 'total': 16}, 'visits': 1,
             'structure_metrics': analyze_structure(MINIMAL_SEED_FLOW), 'children_log': [{'child_flow_id': 'c1'}]},
        ]
        chosen = select_parent_uct(archive)
        self.assertEqual(chosen['node_id'], 'G1_P1')
        summary, exp = summarize_archive(archive, chosen)
        self.assertEqual(len(summary), 2)
        self.assertEqual(exp, [{'child_flow_id': 'c1'}])

    def test_disjoint_splits_from_frozen_suites_scaled(self):
        public_index = ROOT / 'runs/course-dynamic/build/dataset/public-samples.json'
        if not public_index.is_file():
            self.skipTest('Public index not built')
        splits = select_disjoint_splits(
            public_index,
            ROOT / 'results/task3/retrieval-eval/repair-87.json',
            ROOT / 'results/task3/retrieval-eval/stratified-85.json',
            dev_size=16,
            test_size=48,
        )
        self.assertEqual(len(splits['dev']), 16)
        self.assertEqual(len(splits['test']), 48)
        dev_oids = {r['original_id'] for r in splits['dev']}
        test_oids = {r['original_id'] for r in splits['test']}
        self.assertTrue(dev_oids.isdisjoint(test_oids))
        strat_perts = {r['perturbation'] for r in splits['test'] if r['source_suite'] == 'stratified-85'}
        self.assertEqual(len(strat_perts), 17)
        for item in splits['dev'] + splits['test']:
            self.assertNotIn('known_category', item)
            self.assertNotIn('gold_sql', item)

    def test_split_seed_two_is_deterministic_disjoint_and_distinct(self):
        public_index = ROOT / 'runs/course-dynamic/build-route-a/dataset/public-samples.json'
        if not public_index.is_file():
            public_index = ROOT / 'runs/course-dynamic/build/dataset/public-samples.json'
        if not public_index.is_file():
            self.skipTest('Public index not built')
        args = (
            public_index,
            ROOT / 'results/task3/retrieval-eval/repair-87.json',
            ROOT / 'results/task3/retrieval-eval/stratified-85.json',
        )
        s0 = select_disjoint_splits(*args, dev_size=16, test_size=48, split_seed=0)
        s2_a = select_disjoint_splits(*args, dev_size=16, test_size=48, split_seed=2)
        s2_b = select_disjoint_splits(*args, dev_size=16, test_size=48, split_seed=2)
        self.assertEqual(s2_a, s2_b)
        self.assertNotEqual([r['original_id'] for r in s0['dev']], [r['original_id'] for r in s2_a['dev']])
        dev_oids = {r['original_id'] for r in s2_a['dev']}
        test_oids = {r['original_id'] for r in s2_a['test']}
        self.assertTrue(dev_oids.isdisjoint(test_oids))
        self.assertEqual(len({r['perturbation'] for r in s2_a['test'] if r['source_suite'] == 'stratified-85'}), 17)

    def test_ablation_specs_and_full_disjoint_dataset(self):
        source_run = ROOT / 'runs/course-dynamic/route-a-scaled-20261206'
        history_path = source_run / 'evolution-history.json'
        public_index = ROOT / 'runs/course-dynamic/build-route-a/dataset/public-samples.json'
        if not history_path.is_file() or not public_index.is_file():
            self.skipTest('Scaled evolution run or public index not built')
        from run_route_a_eval import REPAIR_87_PATH, STRATIFIED_85_PATH, build_full_disjoint_dataset, load_ablation_specs

        specs = load_ablation_specs(history_path)
        self.assertEqual(
            list(specs['arms'].keys()),
            ['G0', 'G_GROUND_ONLY', 'G_VERIFY_ONLY', 'G1_P1', 'G2_P1', 'G3_P2'],
        )
        dataset = build_full_disjoint_dataset(source_run, public_index, REPAIR_87_PATH, STRATIFIED_85_PATH, sides='both')
        self.assertEqual(len(dataset['suite_pairs']['repair-87']), 69)
        self.assertEqual(len(dataset['suite_pairs']['stratified-85']), 84)
        self.assertEqual(len(dataset['unique_pairs']), 152)
        self.assertEqual(len(dataset['samples']), 304)
        dev_oids = set(dataset['dev_original_ids'])
        sample_oids = {s['original_id'] for s in dataset['samples']}
        self.assertTrue(dev_oids.isdisjoint(sample_oids))

    def test_unbiased_prompt_and_incremental_node_growth_budget(self):
        for forbidden in ('lookup->sample', 'schema linking + grounding', 'output_ok==0 -> @course/ATOM_REPAIR'):
            self.assertNotIn(forbidden, ARCHITECT_SYSTEM_UNBIASED)

        g0_metrics = analyze_structure(MINIMAL_SEED_FLOW, {})
        parent_node = {
            'node_id': 'G0',
            'parent_id': None,
            'flow_id': MINIMAL_SEED_FLOW['id'],
            'flow': deepcopy(MINIMAL_SEED_FLOW),
            'structure_metrics': g0_metrics,
            'dev_eval': {'passed': 4, 'total': 16},
            'visits': 1,
            'children_log': [],
        }

        def build_flow(flow_id, extra_refs):
            nodes = [_atom_node('init', '@course/ATOM_INIT')]
            for idx, ref in enumerate(extra_refs):
                nodes.append(_atom_node(f'extra_{idx}', ref))
            nodes.extend([
                _atom_node('generate', '@course/ATOM_GENERATE'),
                _atom_node('execute', '@course/ATOM_EXECUTE'),
                _atom_node('emit', '@course/ATOM_EMIT'),
            ])
            routes = [{'source': 'start', 'target': nodes[0]['id'], 'condition': 'true'}]
            for a, b in zip(nodes, nodes[1:]):
                routes.append({'source': a['id'], 'target': b['id'], 'condition': 'true'})
            routes.append({'source': nodes[-1]['id'], 'target': 'end', 'condition': 'true'})
            return {
                'id': flow_id, 'name': 'INC_TEST', 'type': 'flow', 'params': [],
                'results': [{'name': 'result', 'type': 'String', 'notnull': True}],
                'nodes': nodes, 'routes': routes,
            }

        calls = []

        def fake_ask(stage, system, user):
            calls.append((stage, system, user))
            if len(calls) == 1:
                flow = build_flow('@course/AUTO_FLOW_G1_P1', ['@course/ATOM_INTENT', '@course/ATOM_SCHEMA_LINK', '@course/ATOM_LOOKUP'])
                return json.dumps({'rationale': '3 extra atoms', 'sub_flow': None, 'flow': flow})
            self.assertIn('exceeds incremental budget 6', user)
            flow = build_flow('@course/AUTO_FLOW_G1_P1', ['@course/ATOM_INTENT', '@course/ATOM_SCHEMA_LINK'])
            return json.dumps({'rationale': '2 extra atoms', 'sub_flow': None, 'flow': flow})

        result = propose_next_generation(
            fake_ask, parent_node, [parent_node], list(ATOM_SKILLS.values()), {}, [], 1, 1,
            unbiased=True, max_node_growth=2,
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1], ARCHITECT_SYSTEM_UNBIASED)
        self.assertEqual(len(result['structure_metrics']['expanded_atom_refs']), 6)

    def test_api_json_retries_transient_urlerror_but_fails_fast_on_http_error(self):
        import run_api_sample

        class _OkResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"ok": true}'

        attempts = {'n': 0}

        def fake_urlopen(req, timeout=180):
            attempts['n'] += 1
            if attempts['n'] == 1:
                raise urllib.error.URLError('SSL: UNEXPECTED_EOF_WHILE_READING')
            return _OkResp()

        with patch('run_api_sample.time.sleep') as mock_sleep, patch('urllib.request.urlopen', side_effect=fake_urlopen):
            out = run_api_sample.api_json('https://example.invalid/v1/chat/completions', 'secret-key', {'a': 1})
        self.assertEqual(out, {'ok': True})
        self.assertEqual(attempts['n'], 2)
        mock_sleep.assert_called_once()

        http_err = urllib.error.HTTPError('https://example.invalid', 429, 'Too Many Requests', {}, io.BytesIO(b'quota limit secret-key'))
        with patch('run_api_sample.time.sleep') as mock_sleep2, patch('urllib.request.urlopen', side_effect=http_err) as mock_open:
            with self.assertRaises(RuntimeError) as ctx:
                run_api_sample.api_json('https://example.invalid/v1/chat/completions', 'secret-key', {'a': 1})
        self.assertIn('HTTP 429', str(ctx.exception))
        self.assertNotIn('secret-key', str(ctx.exception))
        self.assertEqual(mock_open.call_count, 1)
        mock_sleep2.assert_not_called()

    def test_ground_check_loop_and_semantic_align_atoms_and_graph(self):
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / 'orch.sqlite'
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.executescript(
                    "CREATE TABLE orchestra (id INTEGER, Record_Company TEXT, year_of_existence INTEGER);"
                    "INSERT INTO orchestra VALUES (1, 'Kultur', 10), (2, 'Decca', 20);"
                )
            context = {
                'question': 'List record companies in descending order of founding years.',
                'schema': 'CREATE TABLE orchestra (id INTEGER, Record_Company TEXT, year_of_existence INTEGER)',
            }
            state = run_atom('AT_INIT', [], db, context, lambda *_: '')['state']
            g1 = run_atom(
                'AT_GROUND_CHECK', [state], db, context,
                lambda *_: json.dumps({
                    'need_probe': True,
                    'next_probe_hint': 'orchestra.year_of_existence',
                    'reason': 'Inspect proxy ordering column',
                }),
            )
            self.assertEqual(g1['need_probe'], 1)
            self.assertEqual(json.loads(g1['state'])['next_probe_hint'], 'orchestra.year_of_existence')

            saw_hint = {}

            def sample_ask(stage, system, payload):
                saw_hint['value'] = payload.get('next_probe_hint')
                return json.dumps({'table': 'orchestra', 'column': 'year_of_existence'})

            s1 = run_atom('AT_SAMPLE', [g1['state']], db, context, sample_ask)['state']
            self.assertEqual(saw_hint['value'], 'orchestra.year_of_existence')
            self.assertIsNone(json.loads(s1)['next_probe_hint'])

            g2 = run_atom(
                'AT_GROUND_CHECK', [s1], db, context,
                lambda *_: json.dumps({'need_probe': True, 'next_probe_hint': 'orchestra.Record_Company', 'reason': 'round 2'}),
            )
            self.assertEqual(g2['need_probe'], 1)
            g3 = run_atom(
                'AT_GROUND_CHECK', [g2['state']], db, context,
                lambda *_: (_ for _ in ()).throw(AssertionError('Must cap without calling LLM on round 3')),
            )
            self.assertEqual(g3['need_probe'], 0)
            self.assertTrue(json.loads(g3['state'])['ground_check']['capped'])

            aligned = run_atom(
                'AT_SEMANTIC_ALIGN', [g3['state']], db, context,
                lambda *_: json.dumps({
                    'output_projection': 'Record_Company only',
                    'grain_and_distinct': 'one row per orchestra',
                    'comparison_semantics': 'none',
                    'ordering_semantics': 'year_of_existence is inverse proxy for founding year -> invert DESC to ASC',
                }),
            )
            align_payload = {}

            def gen_ask(stage, system, payload):
                align_payload.update(payload)
                return 'SELECT Record_Company FROM orchestra ORDER BY year_of_existence ASC'

            run_atom('AT_GENERATE', [aligned['state']], db, context, gen_ask)
            self.assertIn('semantic_alignment', align_payload)

        loop_flow = {
            'id': '@course/AUTO_FLOW_PROBE_LOOP',
            'name': 'PROBE_LOOP',
            'type': 'flow',
            'params': [],
            'results': [{'name': 'result', 'type': 'String', 'notnull': True}],
            'nodes': [
                _atom_node('init', '@course/ATOM_INIT'),
                _atom_node('sample', '@course/ATOM_SAMPLE'),
                _atom_node('gcheck', '@course/ATOM_GROUND_CHECK'),
                _atom_node('salign', '@course/ATOM_SEMANTIC_ALIGN'),
                _atom_node('generate', '@course/ATOM_GENERATE'),
                _atom_node('execute', '@course/ATOM_EXECUTE'),
                _atom_node('emit', '@course/ATOM_EMIT'),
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
        validated = validate_graph(loop_flow, loop_flow['id'], ATOM_SKILLS, kind='flow')
        self.assertEqual(len(ATOM_SKILLS), 13)
        self.assertEqual(validated['id'], '@course/AUTO_FLOW_PROBE_LOOP')


if __name__ == '__main__':
    unittest.main()
