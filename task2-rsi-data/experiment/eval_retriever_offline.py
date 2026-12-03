"""Audit archived EX flips and diagnose the retriever on frozen development data."""

import argparse
from collections import Counter, defaultdict
from itertools import product
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from course_dynamic import retriever
from course_dynamic.worker import ROOT, digest, public_sample
from run_course_dynamic import load
from run_retrieved_dynamic import ARMS, frozen_samples

ARCHIVE = ROOT / 'results/task3/retrieval-eval'
DEFAULT_BUILD = ROOT / 'runs/course-dynamic/optional-build'
SIDES = ('pre', 'post')
DIRECTIONS = ('wrong_to_right', 'right_to_wrong')
FAILURES = ('none', 'transient', 'failed', 'transient+failed')
SCOPE_NOTE = 'The 87-pair development-set evaluation and parameter scan are diagnostic only, not independent generalization evidence.'


def write_json(path, data):
    """Publish atomically using a sibling file that inherits the destination directory's ACL."""
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                prefix=f'.{path.name}.', suffix='.tmp', delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(data, stream, ensure_ascii=False, indent=2, default=repr)
            stream.write('\n')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def score_rows(path):
    rows = {}
    for row in load(path)['rows']:
        sample = row['sample_id']
        if sample in rows or set(row['arms']) != set(ARMS):
            raise ValueError(f'Duplicate sample or invalid arms in {path}: {sample}')
        for arm in row['arms'].values():
            correct, failure = arm['correct'], arm['failure']
            if (correct is not None and type(correct) is not bool) or failure not in (None, 'transient', 'failed'):
                raise ValueError(f'Invalid correctness or failure in {path}: {sample}')
        rows[sample] = row
    return rows


def merge_recovery(primary, recovery):
    if recovery.keys() - primary.keys():
        raise ValueError('Recovery contains sample sides outside the primary archive')
    return {**primary, **recovery}


def alignment(category, selected, categories):
    if selected is None:
        return 'NONE'
    if not category:
        return 'SELECTED'
    return 'ALIGNED' if category in categories[selected] else 'MISMATCH'


def transition(without, retrieved):
    if without is None or retrieved is None:
        return 'reference_errors'
    if without == retrieved:
        return 'unchanged'
    return 'right_to_wrong' if without else 'wrong_to_right'


def failure_bucket(sides):
    present = {arm['failure'] for side in sides for arm in side['arms'].values()}
    return '+'.join(failure for failure in ('transient', 'failed') if failure in present) or 'none'


def summarize_flips(selection, rows, categories):
    counts = {level: Counter() for level in ('both', 'side', *SIDES)}
    breakdown = {level: {direction: defaultdict(Counter) for direction in DIRECTIONS} for level in counts}
    details = {direction: [] for direction in DIRECTIONS}

    def record(level, change, label, sides):
        counts[level][change] += 1
        if change in DIRECTIONS:
            breakdown[level][change][label][failure_bucket(sides)] += 1

    for pair in selection:
        category = pair['known_category']
        sides = {}
        for side in SIDES:
            row = rows[pair['samples'][side]]
            selected = row['selected_id']
            label = alignment(category, selected, categories)
            arms = {name: {key: row['arms'][name][key] for key in ('correct', 'failure')} for name in ARMS}
            change = transition(*(arms[name]['correct'] for name in ARMS))
            sides[side] = {'sample_id': row['sample_id'], 'selected_id': selected,
                           'alignment': label, 'arms': arms}
            for level in ('side', side):
                record(level, change, label, [sides[side]])

        both = {}
        for name in ARMS:
            scores = [side['arms'][name]['correct'] for side in sides.values()]
            both[name] = None if None in scores else all(scores)
        change = transition(*(both[name] for name in ARMS))
        label = ' / '.join(side['alignment'] for side in sides.values())
        record('both', change, label, sides.values())
        if change in DIRECTIONS:
            details[change].append({'pair_id': pair['pair_id'], 'known_category': category,
                                    'alignment': label, 'failure_bucket': failure_bucket(sides.values()),
                                    'both_passed': both, 'sides': sides})

    result = {level: {'counts': {change: counts[level][change] for change in (*DIRECTIONS, 'unchanged', 'reference_errors')},
                      'by_alignment_and_failure': breakdown[level]} for level in counts}
    result['both']['details'] = details
    return result


def rank_side(question, schema, category):
    decision = retriever.retrieve(question, schema)
    best = decision['candidates'][0]
    return {'known_category': category, 'best_id': best['id'], 'score': best['score'],
            'margin': decision['margin'], 'selected_id': decision['selected_id']}


def selected_at(rank, threshold, min_margin):
    return rank['best_id'] if rank['score'] >= threshold and rank['margin'] >= min_margin else None


def evaluate_ranks(ranks, categories, threshold, min_margin):
    matrix = defaultdict(Counter)
    selected_count = aligned = 0
    for rank in ranks:
        selected = selected_at(rank, threshold, min_margin)
        category = rank['known_category']
        matrix[category][selected or 'NONE'] += 1
        selected_count += selected is not None
        aligned += alignment(category, selected, categories) == 'ALIGNED'
    n = len(ranks)
    none = n - selected_count
    return {'threshold': threshold, 'min_margin': min_margin, 'sides': n, 'selected': selected_count,
            'aligned': aligned, 'none': none, 'hit_rate': selected_count / n, 'none_rate': none / n,
            'alignment_precision': aligned / selected_count if selected_count else None,
            'alignment_recall': aligned / n, 'confusion_matrix': dict(matrix)}


def audit(archive, public_index):
    suites, samples = frozen_samples(archive)
    primary = score_rows(archive / 'primary/offline-ex.json')
    recovery = score_rows(archive / 'recovery/offline-ex.json')
    if primary.keys() != samples.keys():
        raise ValueError('Primary results do not cover the frozen sample IDs')
    categories = {entry['structure']['id']: entry['compatible_categories'] for entry in retriever.load_library()}
    known_structures = {None, *categories}
    if any(row['selected_id'] not in known_structures for row in (*primary.values(), *recovery.values())):
        raise ValueError('Archive contains a structure ID missing from the current library')
    versions = {'primary': primary, 'recovery_merged': merge_recovery(primary, recovery)}
    attribution = {
        name: {suite: summarize_flips(content['selection'], rows, categories) for suite, content in suites.items()}
        for name, rows in versions.items()
    }
    frozen = suites['repair-87']
    index_sha256 = digest(public_index)
    if index_sha256 != frozen['public_index_sha256']:
        raise ValueError(f'Public index does not match the frozen repair suite: {public_index}')
    ranks = []
    for pair in frozen['selection']:
        if not pair['known_category']:
            raise ValueError(f"Missing development label: {pair['pair_id']}")
        for sample in pair['samples'].values():
            public, _ = public_sample(public_index, sample)
            rank = rank_side(public['question'], public['schema'], pair['known_category'])
            ranks.append({'sample_id': sample, 'database_sha256': public['database_sha256'], **rank})

    threshold, margin = retriever.THRESHOLD, retriever.MIN_MARGIN
    if any(rank['selected_id'] != selected_at(rank, threshold, margin) for rank in ranks):
        raise ValueError('Rank replay disagrees with the current retrieval configuration')
    grid = []
    for threshold_candidate, margin_candidate in product((3, 4, 5, 6), (0, 1, 2)):
        cell = evaluate_ranks(ranks, categories, threshold_candidate, margin_candidate)
        del cell['confusion_matrix']
        grid.append(cell)

    source_files = [*(f'{suite}.json' for suite in suites), 'primary/offline-ex.json',
                    'recovery/offline-ex.json', 'primary/manifest.json', 'recovery/manifest.json']
    historical_runs = {}
    for name, rows in (('primary', primary), ('recovery', recovery)):
        manifest = load(archive / name / 'manifest.json')
        fingerprints = Counter()
        for row in rows.values():
            for arm in row['arms'].values():
                fingerprints.update(arm['fingerprints'])
        historical_runs[name] = {key: manifest[key] for key in
                                 ('source_commit', 'dataset', 'model', 'reasoning_effort', 'stream')}
        historical_runs[name]['model_response_fingerprints'] = dict(fingerprints)
    return {
        'scope_note': SCOPE_NOTE, 'independent_generalization_evidence': False, 'online_model_calls': 0,
        'source': {'archive_sha256': {name: digest(archive / name) for name in source_files},
                   'public_index_sha256': index_sha256, 'structure_library_sha256': digest(retriever.LIBRARY),
                   'retriever_sha256': digest(Path(retriever.__file__)), 'audit_sha256': digest(Path(__file__)),
                   'historical_runs': historical_runs},
        'attribution_policy': {
            'both': 'Both pre and post must pass in the given arm. Pair alignment is in pre / post order.',
            'side': 'Each pre or post side is a separate observation.',
            'failures': 'A side includes both arms; a pair includes all four arms. Each flip belongs to one failure bucket.',
            'recovery_merged': 'Replace both arms and retrieval decision for each recovered side; retain all other primary sides.',
            'reference_errors': 'Any null arm correctness makes the comparison unscorable.',
            'category': 'Use each frozen pair label when available; SELECTED applies only when the pair has no label.',
            'interpretation': 'Archived changes are descriptive; even NONE runs have independently sampled arms.',
        },
        'suite_label_counts': {
            name: {'pairs': len(suite['selection']),
                   'known_category_pairs': sum(bool(pair['known_category']) for pair in suite['selection'])}
            for name, suite in suites.items()
        },
        'recovery_replaced_sample_ids': sorted(recovery),
        'attribution': attribution,
        'retriever_evaluation': {
            'suite': 'repair-87', 'pairs': len(frozen['selection']),
            'current': evaluate_ranks(ranks, categories, threshold, margin), 'parameter_grid': grid,
            'sample_ranks': ranks,
            'metric_policy': 'Alignment precision is compatible hits / all hits; alignment recall is compatible hits / all sides.',
        },
    }


def print_summary(report):
    print(report['scope_note'])
    print('\nArchived EX flips (wrong_to_right / right_to_wrong)')
    for version, suites in report['attribution'].items():
        for suite, results in suites.items():
            print(f'  {version} {suite}')
            for level in ('both', 'side'):
                item = results[level]
                print(f"    {level:4} {item['counts']['wrong_to_right']:2} / {item['counts']['right_to_wrong']:2}")
                for direction, groups in item['by_alignment_and_failure'].items():
                    detail = '; '.join(f'{label}: ' + ', '.join(f'{k}={v}' for k, v in sorted(failures.items()))
                                       for label, failures in sorted(groups.items()))
                    print(f'      {direction}: {detail or "0"}')
    evaluation = report['retriever_evaluation']
    current = evaluation['current']
    print(f"\nCurrent: threshold={current['threshold']}, margin={current['min_margin']}")
    print(f"  {current['selected']}/{current['sides']} hits, {current['aligned']} aligned, "
          f"{current['none']}/{current['sides']} NONE ({current['none_rate']:.1%})")
    print('  threshold  margin   hits   aligned   coverage   precision   recall')
    for cell in evaluation['parameter_grid']:
        precision = cell['alignment_precision']
        precision_text = 'n/a' if precision is None else f'{precision:.1%}'
        print(f"  {cell['threshold']:9} {cell['min_margin']:7} {cell['selected']:6} {cell['aligned']:9} "
              f"{cell['hit_rate']:10.1%} {precision_text:>11} {cell['alignment_recall']:8.1%}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--public-index', type=Path, default=DEFAULT_BUILD / 'dataset/public-samples.json')
    parser.add_argument('--output', type=Path, help='Also write the full audit, matrix and per-pair details as JSON')
    args = parser.parse_args()
    report = audit(ARCHIVE, args.public_index)
    print_summary(report)
    if args.output:
        write_json(args.output, report)
        print(f'\nJSON: {args.output}')


if __name__ == '__main__':
    main()
