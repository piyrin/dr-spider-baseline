import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from eval_retriever_offline import evaluate_ranks, merge_recovery, rank_side, summarize_flips, write_json


def row(sample, selected, without, retrieved, failures=(None, None)):
    return {'sample_id': sample, 'selected_id': selected, 'arms': {
        'without': {'correct': without, 'failure': failures[0]},
        'retrieved': {'correct': retrieved, 'failure': failures[1]},
    }}


def pair(key, category):
    return {'pair_id': key, 'known_category': category,
            'samples': {side: f'{key}-{side}' for side in ('pre', 'post')}}


class OfflineRetrieverTest(unittest.TestCase):
    def test_json_replacement_uses_a_sibling_file(self):
        with TemporaryDirectory() as directory:
            destination = Path(directory) / 'audit.json'
            destination.write_text('{"old": true}', encoding='utf-8')
            replace = Path.replace
            published = []

            def observe_replace(source, target):
                if target == destination:
                    self.assertEqual(source.parent, destination.parent)
                    published.append(source)
                return replace(source, target)

            with patch.object(Path, 'replace', observe_replace):
                write_json(destination, {'category': '已知类别'})

            self.assertEqual(len(published), 1)
            self.assertEqual(json.loads(destination.read_text(encoding='utf-8')), {'category': '已知类别'})
            self.assertEqual(list(destination.parent.iterdir()), [destination])

    def test_pair_preserves_ordered_alignments_and_failures_in_both_arms(self):
        rows = {
            'a-pre': row('a-pre', 'compatible', False, True, ('transient', None)),
            'a-post': row('a-post', 'other', True, True),
            'b-pre': row('b-pre', 'other', True, True),
            'b-post': row('b-post', None, True, False, (None, 'failed')),
        }
        output = summarize_flips([pair('a', 'label'), pair('b', 'label')], rows,
                                 {'compatible': ['label'], 'other': ['other label']})
        both = output['both']
        self.assertEqual(both['counts'], {'wrong_to_right': 1, 'right_to_wrong': 1,
                                         'unchanged': 0, 'reference_errors': 0})
        self.assertEqual(both['by_alignment_and_failure']['wrong_to_right'],
                         {'ALIGNED / MISMATCH': {'transient': 1}})
        self.assertEqual(both['by_alignment_and_failure']['right_to_wrong'],
                         {'MISMATCH / NONE': {'failed': 1}})
        detail, = both['details']['wrong_to_right']
        self.assertEqual(detail['pair_id'], 'a')
        self.assertEqual(detail['known_category'], 'label')
        self.assertEqual(detail['sides']['pre']['selected_id'], 'compatible')
        self.assertEqual(detail['sides']['pre']['arms']['without'],
                         {'correct': False, 'failure': 'transient'})
        self.assertEqual(output['side']['by_alignment_and_failure']['wrong_to_right'],
                         {'ALIGNED': {'transient': 1}})

    def test_unknown_category_and_reference_error(self):
        rows = {
            'a-pre': row('a-pre', 'any', False, True),
            'a-post': row('a-post', None, None, True),
        }
        output = summarize_flips([pair('a', None)], rows, {'any': []})
        self.assertEqual(output['both']['counts']['reference_errors'], 1)
        self.assertEqual(output['side']['counts']['reference_errors'], 1)
        self.assertEqual(output['side']['by_alignment_and_failure']['wrong_to_right'],
                         {'SELECTED': {'none': 1}})

    def test_pair_failure_bucket_preserves_both_types(self):
        rows = {
            'a-pre': row('a-pre', None, False, True, ('transient', None)),
            'a-post': row('a-post', None, False, True, ('failed', None)),
        }
        output = summarize_flips([pair('a', None)], rows, {})
        self.assertEqual(output['both']['by_alignment_and_failure']['wrong_to_right'],
                         {'NONE / NONE': {'transient+failed': 1}})

    def test_recovery_replaces_both_arms_for_each_retried_side(self):
        primary = {'a': row('a', 'old', False, True), 'b': row('b', None, True, False)}
        recovery = {'a': row('a', 'new', True, False)}
        self.assertEqual(merge_recovery(primary, recovery), {'a': recovery['a'], 'b': primary['b']})
        self.assertEqual(primary['a']['selected_id'], 'old')
        with self.assertRaisesRegex(ValueError, 'outside'):
            merge_recovery(primary, {'unknown': row('unknown', None, False, False)})

    def test_scan_uses_inclusive_score_and_margin_and_keeps_none_in_matrix(self):
        ranks = [
            {'known_category': 'alpha', 'best_id': 'x', 'score': 4, 'margin': 0},
            {'known_category': 'alpha', 'best_id': 'y', 'score': 5, 'margin': 1},
            {'known_category': 'beta', 'best_id': 'x', 'score': 3, 'margin': 2},
        ]
        categories = {'x': ['alpha', 'beta'], 'y': []}
        permissive = evaluate_ranks(ranks, categories, 4, 0)
        self.assertEqual(permissive['hit_rate'], 2 / 3)
        self.assertEqual(permissive['alignment_precision'], 1 / 2)
        self.assertEqual(permissive['alignment_recall'], 1 / 3)
        self.assertEqual(permissive['none_rate'], 1 / 3)
        self.assertEqual(permissive['confusion_matrix'], {'alpha': {'x': 1, 'y': 1}, 'beta': {'NONE': 1}})
        strict = evaluate_ranks(ranks, categories, 6, 1)
        self.assertIsNone(strict['alignment_precision'])
        self.assertEqual(strict['none_rate'], 1)

    def test_public_rank_runs_the_current_retriever(self):
        ranked = rank_side('Which team recorded the highest score?',
                           'CREATE TABLE teams (name TEXT, score INTEGER)', 'label')
        self.assertEqual(ranked['best_id'], 'case7')
        self.assertEqual(ranked['known_category'], 'label')


if __name__ == '__main__':
    unittest.main()
