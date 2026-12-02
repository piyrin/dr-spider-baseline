from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from auto_sql import AutoRun, Question, fixed_graph
from experiment import as_json


def graph(*nodes):
    links = [(node['id'], 'draft') for node in nodes]
    return {'nodes': [*nodes, {'id': 'draft', 'kind': 'generate'},
                      {'id': 'result', 'kind': 'execute'}],
            'links': [{'source': left, 'target': right}
                      for left, right in [*links, ('draft', 'result')]]}


class AutoSqlTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        database = Path(directory.name) / 'test.sqlite'
        with closing(sqlite3.connect(database)) as conn:
            conn.executescript("""
                CREATE TABLE ship (name TEXT, captured TEXT);
                INSERT INTO ship VALUES ('Alpha', 'T'), ('Beta', 'F');
            """)
        self.case = Question('Which ships were captured?', str(database))

    def run_with(self, *answers, arm='auto'):
        replies = iter(answers)
        requests = []

        def complete(node, payload):
            requests.append((node, payload))
            answer = next(replies)
            return {'choices': [{'message': {'content': answer}, 'finish_reason': 'stop'}],
                    'usage': {'total_tokens': 10}, 'system_fingerprint': 'fixture'}

        run = AutoRun(self.case, 'fixture', complete, arm=arm)
        for node in run.ordered:
            run.step()
        return run.finish(), requests

    def test_model_selected_probe_is_executed_and_its_result_reaches_generation(self):
        probe = {'id': 'flag', 'kind': 'sample_values', 'table': 'ship', 'column': 'captured'}
        result, requests = self.run_with(as_json(graph(probe)),
                                         "SELECT name FROM ship WHERE captured = 'T'")
        self.assertEqual(result['graph'], graph(probe))
        self.assertEqual(result['final']['rows'], [('Alpha',)])
        self.assertIn('"value":"T"', requests[-1][1]['messages'][-1]['content'])
        self.assertEqual(result['cost']['model_calls'], 2)

    def test_model_can_omit_probes_and_empty_rows_are_valid(self):
        result, requests = self.run_with(as_json(graph()), "SELECT name FROM ship WHERE name = 'None'")
        self.assertEqual(result['final']['status'], 'executed')
        self.assertEqual(result['final']['rows'], [])
        self.assertEqual(len(requests), 2)

    def test_literal_lookup_returns_observed_normalized_value(self):
        self.case = Question('Which ship is named alpha?', self.case.database)
        probe = {'id': 'name', 'kind': 'lookup_value', 'table': 'ship', 'column': 'name', 'term': 'alpha'}
        result, requests = self.run_with(as_json(graph(probe)), "SELECT name FROM ship WHERE name = 'Alpha'")
        evidence = result['steps'][0]['output']
        self.assertEqual(evidence['match_type'], 'normalized')
        self.assertEqual(evidence['values'], [{'value': 'Alpha', 'type': 'text'}])
        self.assertEqual(result['final']['rows'], [('Alpha',)])
        self.assertIn('"value":"Alpha"', requests[-1][1]['messages'][-1]['content'])

    def test_literal_lookup_miss_reports_same_column_candidates_without_selecting_one(self):
        self.case = Question('Which ship is named Gamma?', self.case.database)
        probe = {'id': 'name', 'kind': 'lookup_value', 'table': 'ship', 'column': 'name', 'term': 'Gamma'}
        result, _ = self.run_with(as_json(graph(probe)), "SELECT name FROM ship WHERE name = 'Gamma'")
        evidence = result['steps'][0]['output']
        self.assertEqual(evidence['status'], 'miss')
        self.assertEqual(evidence['candidates'], ['Alpha', 'Beta'])
        self.assertEqual(evidence['values'], [])
        self.assertEqual(result['final']['rows'], [])

    def test_literal_lookup_handles_quoted_verbatim_phrase(self):
        self.case = Question("Which ship is named 'alpha'?", self.case.database)
        probe = {'id': 'name', 'kind': 'lookup_value', 'table': 'ship', 'column': 'name', 'term': "'alpha'"}
        result, _ = self.run_with(as_json(graph(probe)), "SELECT name FROM ship WHERE name = 'Alpha'")
        evidence = result['steps'][0]['output']
        self.assertEqual(result['graph'], graph(probe))
        self.assertEqual(evidence['term'], "'alpha'")
        self.assertEqual(evidence['match_type'], 'normalized')
        self.assertEqual(evidence['values'], [{'value': 'Alpha', 'type': 'text'}])

    def test_invalid_model_graph_is_rejected_without_executing_it(self):
        probe = {'id': 'p', 'kind': 'sample_values', 'table': 'ship', 'column': 'missing'}
        result, requests = self.run_with(as_json(graph(probe)))
        self.assertEqual(result['final']['status'], 'planning_error')
        self.assertEqual(result['steps'], [])
        self.assertEqual(len(requests), 1)

    def test_disconnected_probe_is_rejected(self):
        probe = {'id': 'p', 'kind': 'sample_values', 'table': 'ship', 'column': 'captured'}
        plan = graph(probe)
        plan['links'].pop(0)
        result, _ = self.run_with(as_json(plan))
        self.assertEqual(result['final']['status'], 'planning_error')

    def test_review_can_repair_execution_error_once(self):
        plan = graph()
        plan['nodes'].extend([{'id': 'audit', 'kind': 'review'}, {'id': 'final', 'kind': 'execute'}])
        plan['links'].extend([{'source': 'result', 'target': 'audit'},
                              {'source': 'audit', 'target': 'final'}])
        result, requests = self.run_with(
            as_json(plan), 'SELECT missing FROM ship',
            as_json({'action': 'revise', 'sql': 'SELECT name FROM ship'}))
        self.assertEqual(result['final']['status'], 'executed')
        self.assertEqual(len(result['final']['rows']), 2)
        self.assertIn('no such column', as_json(requests[-1][1]))
        self.assertEqual(result['cost']['model_calls'], 3)

    def test_terminal_review_executes_revised_sql_without_an_extra_graph_node(self):
        plan = graph()
        plan['nodes'].append({'id': 'audit', 'kind': 'review'})
        plan['links'].append({'source': 'result', 'target': 'audit'})
        result, _ = self.run_with(as_json(plan), 'SELECT missing FROM ship',
                                  as_json({'action': 'revise', 'sql': 'SELECT name FROM ship'}))
        self.assertEqual(result['graph'], plan)
        self.assertEqual([step['id'] for step in result['steps']], ['draft', 'result', 'audit'])
        self.assertEqual(result['final']['rows'], [('Alpha',), ('Beta',)])

    def test_review_keep_preserves_empty_result_without_second_execution(self):
        self.case = Question('Were any ships named Alpha captured?', self.case.database)
        plan = fixed_graph({'table': 'ship', 'column': 'name', 'term': 'Alpha'})
        result, _ = self.run_with(as_json({'table': 'ship', 'column': 'name', 'term': 'Alpha'}),
                                  "SELECT name FROM ship WHERE name = 'nobody'",
                                  as_json({'action': 'keep'}), arm='fixed')
        self.assertEqual(result['graph'], plan)
        self.assertEqual(result['final']['rows'], [])
        self.assertEqual(result['steps'][-1]['output'].get('reused'), True)


if __name__ == '__main__':
    unittest.main()
