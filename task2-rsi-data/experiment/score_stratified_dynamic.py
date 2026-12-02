"""Verify and aggregate the two frozen stratified runs."""

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict
import json
from pathlib import Path
from random import Random

from course_dynamic.worker import ROOT, digest, save
from course_dynamic.structure import parse_structure
from run_course_dynamic import backend_jar, load
from score_course_dynamic import summarize


ARMS = ('without', 'with')


def counts(rows):
    return {arm: {'attempted': len(rows), 'registered': sum(r['arms'][arm]['registered'] for r in rows),
                  'finished': sum(r['arms'][arm]['finished'] for r in rows),
                  'sqlite_results': sum(r['arms'][arm]['status'] in {'match', 'mismatch'} for r in rows),
                  'adoption': sum(r['arms'][arm]['adopted'] for r in rows),
                  'ex': sum(r['arms'][arm]['correct'] for r in rows),
                  'statuses': Counter(r['arms'][arm]['status'] for r in rows)} for arm in ARMS}


def comparison(values):
    return {'improved': sum(not a and b for a, b in values), 'regressed': sum(a and not b for a, b in values),
            'both_correct': sum(a and b for a, b in values), 'both_incorrect': sum(not a and not b for a, b in values)}


def metrics(rows):
    pairs = defaultdict(list)
    for row in rows:
        pairs[row['round'], row['pair_id']].append(row)
    assert all({r['side'] for r in sides} == {'pre', 'post'} and len(sides) == 2 for sides in pairs.values())
    paired_result = [tuple(all(r['arms'][arm]['correct'] for r in sides) for arm in ARMS) for sides in pairs.values()]
    return {'sides': counts(rows), 'by_side': {side: counts([r for r in rows if r['side'] == side])
                                             for side in ('pre', 'post')},
            'registered_in_both_arms': sum(all(r['arms'][arm]['registered'] for arm in ARMS) for r in rows),
            'different_skill_sequences': sum(r['changed_skill_sequence'] for r in rows),
            'different_plan_signatures': sum(r['changed_workflow'] is True for r in rows),
            'confirmed_prompt_controls': sum(r['same_question_control'] is True for r in rows),
            'side_ex_comparison': comparison([tuple(r['arms'][arm]['correct'] for arm in ARMS) for r in rows]),
            'pair_ex': {arm: {'passed': sum(row[i] for row in paired_result), 'n': len(paired_result)}
                        for i, arm in enumerate(ARMS)}, 'pair_ex_comparison': comparison(paired_result)}


def bootstrap(rows):
    pairs = defaultdict(list)
    for row in rows:
        pairs[row['pair_id']].append(row)
    effects = {name: [] for name in ('side_ex', 'post_ex', 'pair_ex', 'adoption')}
    for sides in pairs.values():
        effects['side_ex'].append(sum(int(r['arms']['with']['correct']) - int(r['arms']['without']['correct']) for r in sides) / len(sides))
        post = [r for r in sides if r['side'] == 'post']
        effects['post_ex'].append(sum(int(r['arms']['with']['correct']) - int(r['arms']['without']['correct']) for r in post) / len(post))
        effects['adoption'].append(sum(int(r['arms']['with']['adopted']) - int(r['arms']['without']['adopted']) for r in sides) / len(sides))
        rounds = set(r['round'] for r in sides)
        effects['pair_ex'].append(sum(int(all(r['arms']['with']['correct'] for r in sides if r['round'] == n))
                                      - int(all(r['arms']['without']['correct'] for r in sides if r['round'] == n))
                                      for n in rounds) / len(rounds))
    rng = Random(20261202)
    result = {}
    for name, values in effects.items():
        draws = sorted(sum(rng.choices(values, k=len(values))) / len(values) for _ in range(10000))
        result[name] = {'delta_pp': round(100 * sum(values) / len(values), 2),
                        'exploratory_95_percentile_pp': [round(100 * draws[i], 2) for i in (249, 9749)]}
    return result


def round_rows(score, suite, round_number):
    assert score['dataset_loaded'] == len(suite['selection'])
    selection = {r['id']: r for r in suite['selection']}
    assert len(score['rows']) == len(selection) and {r['sample_id'] for r in score['rows']} == set(selection)
    for row in score['rows']:
        spec = selection[row['sample_id']]
        assert (row['case'], row['side']) == (spec['case'], spec['side'])
        row.update({k: spec[k] for k in ('pair_id', 'original_id', 'category', 'cohort', 'expected_skill_options')})
        row['round'] = round_number
        for arm, result in row['arms'].items():
            result.pop('adopted_expected_skills', None)
            result['adopted'] = any(set(option) <= set(result['skill_refs']) for option in spec['expected_skill_options'])
        row['changed_skill_sequence'] = (all(r['registered'] for r in row['arms'].values()) and
                                         row['arms']['without']['skill_refs'] != row['arms']['with']['skill_refs'])
    return score['rows']


def check_manifest(path, frozen, suite, round_number):
    manifest = load(path / 'manifest.json')
    assert manifest['suite_sha256'] == digest(frozen) and manifest['selection'] == suite['selection']
    assert manifest['round'] == round_number
    return manifest


def read_round(path, frozen, suite, round_number, build, source_root):
    manifest = check_manifest(path, frozen, suite, round_number)
    assert manifest['build'] == load(build / 'build.json')
    assert manifest['build']['backend_sha256'] == digest(backend_jar(build))
    assert manifest['public_index_sha256'] == digest(build / 'dataset/public-samples.json')
    for name, expected in manifest['source_sha256'].items():
        path_in_snapshot = Path(name.replace('\\', '/'))
        if digest(source_root / path_in_snapshot) != expected:
            raise ValueError(f'Source digest disagrees for {path_in_snapshot}')
    score = summarize(path, write=False)
    if (path / 'offline-ex.json').is_file():
        assert score == load(path / 'offline-ex.json')
    rows = round_rows(score, suite, round_number)
    models, fingerprints = Counter(), Counter()
    selection = {r['id']: r for r in suite['selection']}
    for row in rows:
        for arm, result in row['arms'].items():
            if result['record']:
                trial = load(path / Path(result['record'].replace('\\', '/')))
                spec = selection[row['sample_id']]
                hint = parse_structure(spec['structure']) if arm == 'with' else None
                expected = json.loads(json.dumps(asdict(hint))) if hint else None
                assert trial['structure'] == expected
                for call in trial['calls']:
                    response = call.get('response', {})
                    if response:
                        models[response.get('model')] += 1
                        fingerprints[response.get('system_fingerprint') or 'unavailable'] += 1
    return rows, models, fingerprints


def aggregate(directory, build, source_root, archived):
    frozen = directory / 'suite.json'
    suite = load(frozen)
    stored = load(directory / 'stratified-summary.json') if archived else {}

    def batch(path, frozen, suite, round_number):
        if archived:
            check_manifest(path, frozen, suite, round_number)
            score = load(path / 'offline-ex.json')
            return round_rows(score, suite, round_number), {}, {}
        return read_round(path, frozen, suite, round_number, build, source_root)

    all_rows = []
    rounds = {}
    models, fingerprints = Counter(), Counter()
    for n in suite['rounds']:
        rows, seen_models, seen_fingerprints = batch(directory / f'live-{n}', frozen, suite, n)
        rounds[n] = metrics(rows)
        all_rows.extend(rows)
        models.update(seen_models)
        fingerprints.update(seen_fingerprints)
    names = sorted({r['category'] for r in all_rows})
    report = {'suite_sha256': digest(frozen),
              'model_responses': stored['model_responses'] if archived else dict(models),
              'fingerprints': stored['fingerprints'] if archived else dict(fingerprints),
              'rounds': rounds, 'pooled': metrics(all_rows), 'paired_bootstrap': bootstrap(all_rows),
              'by_cohort': {name: metrics([r for r in all_rows if r['cohort'] == name]) for name in ('course', 'expansion')},
              'by_category': {name: metrics([r for r in all_rows if r['category'] == name]) for name in names},
              'rows': all_rows}
    recovery_path = directory / 'recovery'
    receipt = 'offline-ex.json' if archived else 'requests.json'
    if (recovery_path / receipt).is_file():
        recovery_frozen = directory / 'recovery-suite.json'
        recovery_suite = load(recovery_frozen)
        assert all(row in suite['selection'] for row in recovery_suite['selection'])
        retried, retry_models, _ = batch(recovery_path, recovery_frozen, recovery_suite, 2)
        keys = {(r['round'], r['pair_id']) for r in retried}
        combined = [r for r in all_rows if (r['round'], r['pair_id']) not in keys] + retried
        assert len(combined) == len(all_rows)
        report['recovery_sensitivity'] = {'replaced_round_and_pair': sorted(keys), 'retry': metrics(retried),
                                          'recovery_model_responses': (stored['recovery_sensitivity']['recovery_model_responses']
                                                                       if archived else dict(retry_models)),
                                          'pooled': metrics(combined)}
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, nargs='?', default=ROOT / 'results/task3/stratified')
    parser.add_argument('--build', type=Path, default=ROOT / 'runs/course-dynamic/build')
    parser.add_argument('--source-root', type=Path, default=ROOT, help='Source snapshot used when scoring a full run')
    parser.add_argument('--verify-archive', action='store_true',
                        help='Recompute aggregate metrics from archived offline scores, without model, JAR or writes')
    parser.add_argument('--write-summary', action='store_true', help='Write the computed summary for a full run')
    args = parser.parse_args()
    if args.verify_archive and args.write_summary:
        parser.error('--verify-archive is read-only')
    report = aggregate(args.directory, args.build, args.source_root, args.verify_archive)
    summary = args.directory / 'stratified-summary.json'
    if args.write_summary:
        save(summary, report)
    elif summary.is_file():
        if json.loads(json.dumps(report)) != load(summary):
            raise ValueError(f'Computed summary differs from {summary}')
        print(f'Verified {summary}')
    print('Pooled:', report['pooled'])
    print('Bootstrap:', report['paired_bootstrap'])
    print('Model responses:', report['model_responses'], 'fingerprints:', report['fingerprints'])
