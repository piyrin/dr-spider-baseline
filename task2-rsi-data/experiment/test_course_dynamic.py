import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from copy import deepcopy

from course_dynamic.nodes import run_skill
from course_dynamic.plan import validate_and_bind
from course_dynamic import plan as planner
from course_dynamic.sqlite_access import execute_sql
from course_dynamic.structure import parse_structure, planning_prompt
from run_course_dynamic import ARCHIVE, inputs, load


def port(name, literal=None):
    return {'name': name, 'type': 'String', 'notnull': literal is None,
            **({'defaultValue': literal} if literal is not None else {})}


def plan():
    steps = [
        ('seed', 'CD_EVIDENCE', [], 'evidence'),
        ('a', 'CD_SAMPLE', [port('evidence'), port('table', 'ships'), port('column', 'status')], 'evidence'),
        ('b', 'CD_LOOKUP', [port('evidence'), port('table', 'ships'), port('column', 'name'), port('term', 'Orion')], 'evidence'),
        ('g', 'CD_GENERATE_EVIDENCE', [port('evidence')], 'sql'),
        ('e', 'CD_EXECUTE', [port('sql')], 'result'),
        ('r', 'CD_REVIEW', [port('result')], 'decision'),
        ('f', 'CD_FINALIZE', [port('decision')], 'result'),
    ]
    ids = [row[0] for row in steps]
    return {'id': '@course/DR_SPIDER_PLAN', 'name': 'DR_SPIDER_PLAN', 'type': 'flow', 'params': [],
            'results': [port('result')], 'strategies': [], 'models': [],
            'nodes': [{'id': key, 'type': 'event', 'reference': ref, 'params': params, 'results': [port(output)]}
                      for key, ref, params, output in steps],
            'routes': [{'source': a, 'target': b, 'condition': 'true'}
                       for a, b in zip(['start', *ids], [*ids, 'end'])]}


class DynamicPlanTest(unittest.TestCase):
    def test_recursive_plan_expands_atom_and_requires_registered_seed(self):
        seed = {'id': '@course/SEED', 'name': 'DR_SPIDER_PLAN', 'type': 'flow',
                'params': [], 'results': [port('sql')],
                'nodes': [{'id': 'evidence', 'type': 'flow', 'reference': '@course/SKILL_EVIDENCE',
                           'params': [], 'results': [port('evidence')]},
                          {'id': 'check', 'type': 'event', 'reference': 'CD_SEMANTICS',
                           'params': [port('evidence')], 'results': [port('evidence')]},
                          {'id': 'draft', 'type': 'event', 'reference': 'CD_GENERATE_EVIDENCE',
                           'params': [port('evidence')], 'results': [port('sql')]}],
                'routes': [{'source': a, 'target': b, 'condition': 'true'} for a, b in
                           zip(('start', 'evidence', 'check', 'draft'), ('evidence', 'check', 'draft', 'end'))]}
        atom = {'id': '@course/SKILL_EVIDENCE', 'kind': 'atomic', 'params': [],
                'results': [port('evidence')]}
        bound = planner.validate_recursive(json.dumps(seed), seed['id'], seed['id'], 'Question', {},
                                           {atom['id']: atom}, terminal='sql')
        self.assertEqual(bound.flow['nodes'][0]['type'], 'flow')
        self.assertEqual(bound.steps[0]['reference'], 'CD_EVIDENCE')
        self.assertEqual(bound.steps[0]['output']['scope'], atom['id'])
        with self.assertRaises(ValueError):
            planner.validate_recursive(json.dumps(seed), seed['id'], seed['id'], 'Question', {},
                                       {}, terminal='sql')
    def validate(self, value):
        return validate_and_bind(json.dumps(value), '@course/DR_SPIDER_PLAN', '@course/RUN_test',
                                 'Which ships include Orion?', {'ships': {'name': 'TEXT', 'status': 'TEXT'}})

    def test_serial_ports_bind_to_exact_predecessor_and_literals_have_own_scope(self):
        source = plan()
        compiled = self.validate(source)
        nodes = compiled.flow['nodes']
        self.assertEqual(nodes[2]['params'][0]['scope'], nodes[1]['results'][0]['scope'])
        self.assertNotEqual(nodes[1]['params'][2]['scope'], nodes[2]['params'][2]['scope'])
        self.assertEqual([x['value'] for x in compiled.literals if x['name'] == 'column'], ['status', 'name'])
        self.assertEqual(compiled.flow['results'][0]['scope'], nodes[-1]['results'][0]['scope'])
        self.assertNotIn('scope', source['nodes'][0]['results'][0])

    def test_invalid_paths_and_ports(self):
        mutations = [lambda p: p['routes'].append({'source': 'a', 'target': 'g', 'condition': 'true'}),
                     lambda p: p['routes'][2].update(target='a'),
                     lambda p: p['nodes'][2]['params'][0].update(name='old_evidence'),
                     lambda p: p['nodes'][2]['params'][3].update(defaultValue='unmentioned'),
                     lambda p: p['nodes'][2]['params'][2].update(defaultValue='missing'),
                     lambda p: p['nodes'][0].update(reference='UNKNOWN'),
                     lambda p: p['nodes'][1]['results'][0].update(scope='defaultScope'),
                     lambda p: p.update(models=[{'name': 'other'}])]
        for change in mutations:
            candidate = plan()
            change(candidate)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.validate(candidate)

    def test_structure_only_changes_planning_suffix(self):
        structure = parse_structure({'id': 'case1', 'elements': [{'id': 'x', 'kind': 'inspect', 'hint': 'discard'}],
                                     'links': [], 'planning_note': 'Check the result shape.'})
        plain = planning_prompt('Question', '{}', [], None)
        guided = planning_prompt('Question', '{}', [], structure)
        self.assertEqual(guided.split('\nHuman workflow structure\n')[0], plain)
        self.assertNotIn('discard', guided)

    def test_native_archived_view_matches_flattened_structure(self):
        native = load(ARCHIVE / 'case1.json')
        flat = inputs(1)[0][3]
        native['planning_note'] = flat['planning_note']
        self.assertEqual(parse_structure(native), parse_structure(flat))
        polluted = deepcopy(native)
        polluted['elements'][0]['pendant']['data']['detail'].update(
            probe={'sql': 'CANARY_PROBE_SQL', 'expected': 'CANARY_DB_VALUE'},
            hint='CANARY_HINT', gold_sql='CANARY_GOLD_SQL')
        polluted['elements'][0]['name'] = 'CANARY_UI_NAME'
        polluted['links'][0]['points'] = ['CANARY_UI_POINT']
        self.assertEqual(parse_structure(polluted), parse_structure(flat))
        prompt = planning_prompt('Question', '{}', [], parse_structure(polluted))
        self.assertNotIn('CANARY_', prompt)

    def test_native_view_keeps_node_and_edge_validation(self):
        native = load(ARCHIVE / 'case1.json')
        mutations = (
            lambda view: view['elements'][0].update(pendant=[]),
            lambda view: view['elements'][0]['pendant']['data'].update(detail=None),
            lambda view: view['elements'][0]['pendant']['data']['detail'].update(kind='bad kind'),
            lambda view: view['elements'][1].update(id=view['elements'][0]['id']),
            lambda view: view['links'][0].update(toElementId='unknown'),
        )
        for change in mutations:
            candidate = deepcopy(native)
            change(candidate)
            with self.subTest(change=change), self.assertRaises(ValueError):
                parse_structure(candidate)

    def test_read_only_sql_and_single_review_revision(self):
        with TemporaryDirectory() as directory:
            database = Path(directory) / 'toy.sqlite'
            connection = sqlite3.connect(database)
            connection.executescript('CREATE TABLE numbers (n INTEGER); INSERT INTO numbers VALUES (2), (4);')
            connection.close()
            self.assertEqual(execute_sql(database, 'DELETE FROM numbers')['status'], 'execution_error')
            self.assertEqual(execute_sql(database, "ATTACH DATABASE ':memory:' AS other")['status'], 'execution_error')
            draft = run_skill('CD_EXECUTE', {'sql': {'sql': 'SELECT n FROM numbers WHERE n > 5', 'evidence': []}},
                              database, {}, None)
            self.assertEqual(draft['rows'], [])
            kept = run_skill('CD_FINALIZE', {'decision': {'action': 'keep', 'reason': 'valid empty', 'previous': draft}},
                             database, {}, None)
            self.assertEqual(kept['rows'], [])
            revised = run_skill('CD_FINALIZE', {'decision': {'action': 'revise', 'reason': 'adjust filter',
                                                              'sql': 'SELECT n FROM numbers WHERE n = 4'}}, database, {}, None)
            self.assertEqual(revised['rows'], [(4,)])


if __name__ == '__main__':
    unittest.main()
