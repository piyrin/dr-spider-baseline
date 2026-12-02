import inspect
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from course_dynamic import retriever
from course_dynamic.structure import parse_structure
from run_retrieved_dynamic import ARMS, arm_path, failure_type, run_sample


class StructureRetrieverTest(unittest.TestCase):
    def test_positive_rank_and_exact_structure_projection(self):
        outcome = retriever.retrieve('Which team recorded the highest score?',
                                     'CREATE TABLE teams (name TEXT, score INTEGER)')
        self.assertEqual(outcome['selected_id'], 'case7')
        self.assertEqual(parse_structure(outcome['structure']).source_id, 'case7')
        self.assertEqual(len(outcome['candidates']), 3)
        self.assertGreater(outcome['candidates'][0]['score'], outcome['candidates'][1]['score'])
        self.assertTrue(outcome['candidates'][0]['reasons'])
        self.assertTrue(outcome['expected_skill_options'])

    def test_none_marks_unambiguous_question_and_reports_candidates(self):
        outcome = retriever.retrieve('How many teams are there?', 'CREATE TABLE teams (name TEXT)')
        self.assertIsNone(outcome['selected_id'])
        self.assertIsNone(outcome['structure'])
        self.assertIsNone(outcome['planning_hint'])
        self.assertEqual(len(outcome['candidates']), 3)
        self.assertTrue(outcome['decision_reason'])

    def test_public_input_boundary_and_case_library(self):
        self.assertEqual(tuple(inspect.signature(retriever.retrieve).parameters), ('question', 'schema'))
        entries = retriever.load_library()
        self.assertTrue({f'case{i}' for i in range(1, 11)} <= {item['structure']['id'] for item in entries})
        self.assertEqual(len({category for item in entries for category in item['compatible_categories']}), 12)
        for item in entries:
            structure = item['structure']
            self.assertEqual(set(structure), {'version', 'id', 'elements', 'links', 'planning_note'})
            self.assertTrue(all(set(node) == {'id', 'kind'} for node in structure['elements']))
            self.assertIsNotNone(parse_structure(structure))

    def test_checkpoint_keeps_completed_arm_during_resume(self):
        sample = 'NLQ_value_synonym-00162-post'
        question = 'How many teams are there?'
        schema = 'CREATE TABLE teams (name TEXT)'
        ok = {'http': 200, 'result': {'status': 'finished'}}
        with TemporaryDirectory() as directory:
            output = Path(directory)
            shard = output / 'first-shard'
            with patch('run_retrieved_dynamic.public_sample', return_value=({'question': question, 'schema': schema}, None)):
                with patch('run_retrieved_dynamic.request', side_effect=[ok, RuntimeError('interrupted')]):
                    with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                        run_sample(sample, output, shard, 'fixture', Path('unused'))
            done = [arm for arm in ARMS if arm_path(output, sample, arm).exists()]
            self.assertEqual(len(done), 1)
            original = arm_path(output, sample, done[0]).read_bytes()
            with patch('run_retrieved_dynamic.request', return_value=ok) as call:
                run_sample(sample, output, output / 'next-shard', 'fixture', Path('unused'))
                call.assert_called_once_with('fixture', {'action': 'run', 'sample_id': sample, 'structure': None})
            self.assertEqual(arm_path(output, sample, done[0]).read_bytes(), original)
            self.assertTrue(all(arm_path(output, sample, arm).is_file() for arm in ARMS))

    def test_recovery_keeps_network_failures_distinct_from_sql_errors(self):
        self.assertEqual(failure_type({'response': {'error': 'execution: TLS connection reset'}}), 'transient')
        self.assertEqual(failure_type({'response': {'error': 'model: Remote end closed connection without response'}}), 'transient')
        self.assertIsNone(failure_type({'response': {'result': {'status': 'finished', 'result': {'status': 'execution_error'}}}}))


if __name__ == '__main__':
    unittest.main()
