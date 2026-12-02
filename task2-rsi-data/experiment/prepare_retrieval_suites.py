"""Freeze review candidates and five seeded Dr.Spider pairs per perturbation."""

import argparse
from collections import defaultdict
import csv
from pathlib import Path
from random import Random

from course_dynamic.worker import ROOT, digest, save, stamp
from run_course_dynamic import ARCHIVE, load

REVIEW = ROOT / 'results/drspider-17x50/prepass-postfail-review.csv'
SEED = 20261202


def freeze(output, public_index, seed=SEED):
    output.mkdir(parents=True, exist_ok=False)
    data = load(public_index)
    with REVIEW.open(encoding='utf-8-sig', newline='') as stream:
        candidates = {row['pair_id']: row for row in csv.DictReader(stream) if row['status'] == '纳入修复研究'}
    assert len(candidates) == 87 and len({row['category'] for row in candidates.values()}) == 12
    review_originals = {str(row['original_id']) for row in candidates.values()}
    course_pairs = {load(ARCHIVE / f'case{n}.json')['samples']['pre']['id'].removesuffix('-pre')
                    for n in range(1, 11)}
    course_originals = {str(data[pair + '-pre']['original_id']) for pair in course_pairs}

    def pair_entry(pair):
        sides = {side: f'{pair}-{side}' for side in ('pre', 'post')}
        original = str(data[sides['pre']]['original_id'])
        assert original == str(data[sides['post']]['original_id'])
        return {'pair_id': pair, 'original_id': original, 'perturbation': pair.rsplit('-', 1)[0],
                'samples': sides, 'known_category': candidates.get(pair, {}).get('category'),
                'overlap': {'review_pair': pair in candidates, 'course_pair': pair in course_pairs,
                            'review_original': original in review_originals,
                            'course_original': original in course_originals}}

    groups = defaultdict(list)
    for sample in sorted(data):
        if sample.endswith('-pre'):
            pair = sample.removesuffix('-pre')
            groups[pair.rsplit('-', 1)[0]].append(pair)
    assert len(groups) == 17
    rng = Random(seed)
    selected = [pair_entry(pair) for group in sorted(groups) for pair in rng.sample(groups[group], 5)]
    review = [pair_entry(pair) for pair in sorted(candidates)]
    assert all(str(candidates[pair['pair_id']]['original_id']) == pair['original_id'] for pair in review)

    source = {'frozen_utc': stamp(), 'public_index_sha256': digest(public_index),
              'review_sha256': digest(REVIEW),
              'execution_policy': 'Deduplicate exact sample IDs across suites; aggregate each frozen suite separately. '
                                  'Original-ID overlap flags refer to these development cohorts only.'}
    save(output / 'repair-87.json', {**source, 'suite': 'repair-87', 'selection': review,
                                    'sampling': 'All review rows marked 纳入修复研究'})
    save(output / 'stratified-85.json', {**source, 'suite': 'stratified-85', 'selection': selected,
                                       'sampling': {'method': 'seeded sampling without replacement inside each perturbation',
                                                    'seed': seed, 'pairs_per_perturbation': 5}})
    print(f'Frozen {len(review)} review pairs and {len(selected)} sampled pairs across {len(groups)} perturbations')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--public-index', type=Path,
                        default=ROOT / 'runs/course-dynamic/optional-build/dataset/public-samples.json')
    parser.add_argument('--seed', type=int, default=SEED)
    args = parser.parse_args()
    freeze(args.output, args.public_index, args.seed)
