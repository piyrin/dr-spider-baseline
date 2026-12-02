"""Score paired retrieval runs offline and publish compact, inspectable evidence."""

import argparse
from collections import Counter, defaultdict
from pathlib import Path
from random import Random
import shutil
import sqlite3

from course_dynamic.retriever import load_library
from course_dynamic.worker import digest, save
from run_course_dynamic import load
from run_retrieved_dynamic import ARMS, arm_path, failure_type, frozen_samples
from score_course_dynamic import check_pair, iter_samples, result_for


def score_run(output, samples):
    rows, cases = {}, {}
    for sample_id, sample in samples.items():
        trial_dir = arm_path(output, sample_id, 'without').parent
        decision = load(trial_dir / 'retrieval.json')
        summaries, records, envelopes = {}, {}, {}
        for arm in ARMS:
            envelope = load(arm_path(output, sample_id, arm))
            if envelope['sample_id'] != sample_id or envelope['arm'] != arm:
                raise ValueError(f'Invalid checkpoint identity for {sample_id}/{arm}')
            response = envelope['response']
            failure = failure_type(envelope)
            if failure == 'quota':
                raise ValueError(f'Quota-blocked arm {sample_id}/{arm}; restore access and resume before full scoring')
            directory = output / 'shards' / envelope['shard']
            try:
                result, record = result_for(directory, response, sample)
            except sqlite3.Error as error:
                body = response['result']
                record = load(directory / 'records' / f"{body['run_id']}.json")
                result = {'correct': None, 'status': 'reference_error', 'registered': True, 'finished': True,
                          'record': f"records/{body['run_id']}.json", 'skill_refs': body['skill_sequence'],
                          'reference_error': str(error)}
            raw_path = Path(result['record'].replace('\\', '/')) if result['record'] else None
            attempts = [call['response'] for call in record.get('calls', []) if 'response' in call]
            summaries[arm] = {**result, 'record': (directory / raw_path).relative_to(output).as_posix() if raw_path else None,
                              'shard': envelope['shard'], 'failure': failure,
                              'sqlite_returned': response.get('result', {}).get('result', {}).get('status') == 'executed',
                              'model_responses': dict(Counter(r.get('model') for r in attempts)),
                              'fingerprints': dict(Counter(r.get('system_fingerprint') or 'unavailable' for r in attempts))}
            records[arm], envelopes[arm] = record, envelope
        can_compare = all(record.get('calls') for record in records.values())
        matched = None
        if can_compare:
            if decision['selected_id']:
                matched = check_pair(records['without'], records['retrieved'])
            else:
                matched = records['without']['calls'][0]['request'] == records['retrieved']['calls'][0]['request']
            if not matched or records['retrieved']['structure'] != decision['planning_hint']:
                raise ValueError(f'Planner arms differed outside the logged structure for {sample_id}')
        rows[sample_id] = {'sample_id': sample_id, 'arms': summaries,
                           'selected_id': decision['selected_id'],
                           'adopted': bool(decision['selected_id']) and any(
                               set(option) <= set(summaries['retrieved']['skill_refs'])
                               for option in decision['expected_skill_options']),
                           'same_planning_control': matched}
        cases[sample_id] = {'retrieval': decision, 'envelopes': envelopes, 'records': records}
    return rows, cases


def pairs_for(suite, rows):
    return [{**pair, 'sides': {side: rows[sample] for side, sample in pair['samples'].items()}}
            for pair in suite['selection']]


def correctness(row, arm):
    return row['arms'][arm]['correct']


def paired_rows(pairs):
    for pair in pairs:
        yield tuple(None if any(correctness(row, arm) is None for row in pair['sides'].values())
                    else all(correctness(row, arm) for row in pair['sides'].values()) for arm in ARMS)


def counts(values):
    return {'passed': sum(value is True for value in values), 'n': len(values),
            'reference_errors': sum(value is None for value in values)}


def flips(values):
    return {'wrong_to_right': sum(a is False and b is True for a, b in values),
            'right_to_wrong': sum(a is True and b is False for a, b in values),
            'unchanged': sum(a is b and a is not None for a, b in values),
            'reference_errors': sum(a is None or b is None for a, b in values)}


def summarize(pairs, categories):
    rows = [row for pair in pairs for row in pair['sides'].values()]
    known = [(pair['known_category'], row['selected_id']) for pair in pairs if pair['known_category']
             for row in pair['sides'].values()]
    selected = [row for row in rows if row['selected_id']]
    compared = list(paired_rows(pairs))
    arms = {}
    for index, arm in enumerate(ARMS):
        arms[arm] = {
            **{side: counts([correctness(pair['sides'][side], arm) for pair in pairs]) for side in ('pre', 'post')},
            'both': counts([pair[index] for pair in compared]), 'attempted': len(rows),
            'registered': sum(row['arms'][arm]['registered'] for row in rows),
            'finished': sum(row['arms'][arm]['finished'] for row in rows),
            'sqlite_returned': sum(row['arms'][arm]['sqlite_returned'] for row in rows),
        }
    return {'pairs': len(pairs), 'arms': arms, 'retrieval': {
        'selected': len(selected), 'n': len(rows),
        'frequencies': dict(Counter(row['selected_id'] or 'NONE' for row in rows)),
        'category_aligned': sum(category in categories.get(key, []) for category, key in known),
        'known_category_sides': len(known), 'known_category_selected': sum(key is not None for _, key in known),
        'adopted': sum(row['adopted'] for row in selected), 'adoption_denominator': len(selected)},
        'changes': {**{side: flips([tuple(correctness(pair['sides'][side], arm) for arm in ARMS) for pair in pairs])
                       for side in ('pre', 'post')},
                    'side': flips([tuple(correctness(row, arm) for arm in ARMS) for row in rows]),
                    'both': flips(compared)},
        'confirmable_planning_controls': sum(row['same_planning_control'] is True for row in rows)}


def bootstrap(pairs):
    """Resample original questions with all their perturbations and paired arms."""
    clusters = defaultdict(list)
    rng = Random(20261202)
    for pair in pairs:
        clusters[pair['original_id']].append(pair)
    result = {}
    for key in ('pre', 'post', 'both'):
        chunks = []
        for group in clusters.values():
            values = list(paired_rows(group)) if key == 'both' else [
                tuple(correctness(pair['sides'][key], arm) for arm in ARMS) for pair in group]
            chunks.append((sum(int(b is True) - int(a is True) for a, b in values), len(values)))
        draws = []
        for _ in range(10000):
            sampled = rng.choices(chunks, k=len(chunks))
            draws.append(100 * sum(x for x, _ in sampled) / sum(n for _, n in sampled))
        draws.sort()
        result[key] = {'delta_pp': round(100 * sum(x for x, _ in chunks) / sum(n for _, n in chunks), 4),
                       'interval_pp': [round(draws[i], 4) for i in (249, 9749)]}
    return {'original_questions': len(clusters), 'replicates': 10000, 'seed': 20261202, 'ex': result}


def stratified_summary(suite, rows, categories):
    pairs = pairs_for(suite, rows)
    result = {**summarize(pairs, categories), 'bootstrap': bootstrap(pairs)}
    groups = {'by_perturbation': defaultdict(list), 'by_problem_category': defaultdict(list),
              'by_original_overlap': defaultdict(list)}
    for pair in pairs:
        groups['by_perturbation'][pair['perturbation']].append(pair)
        if pair['known_category']:
            groups['by_problem_category'][pair['known_category']].append(pair)
        overlap = pair['overlap']['review_original'] or pair['overlap']['course_original']
        groups['by_original_overlap']['review_or_course_original' if overlap else 'neither_original'].append(pair)
    for name, strata in groups.items():
        result[name] = {key: summarize(items, categories) for key, items in sorted(strata.items())}
    result['overlap'] = {key: sum(pair['overlap'][key] for pair in pairs) for key in pairs[0]['overlap']}
    return result


def publish_batch(archive, output, rows, payload):
    archive.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(output / 'manifest.json', archive / 'manifest.json')
    for shard in sorted((output / 'shards').iterdir()):
        dest = archive / shard.name
        dest.mkdir()
        shutil.copyfile(shard / 'manifest.json', dest / 'manifest.json')
        save(dest / 'offline-ex.json', {'arms': [
            {'sample_id': sample, 'arm': arm, **row['arms'][arm]} for sample, row in rows.items()
            for arm in ARMS if row['arms'][arm]['shard'] == shard.name]})
    save(archive / 'offline-ex.json', payload)
    if (output / 'quota-attempts').is_dir():
        attempts = [load(path) for path in sorted((output / 'quota-attempts').glob('*/*.json'))]
        save(archive / 'quota-history.json', {'attempts': [
            {key: attempt[key] for key in ('sample_id', 'arm', 'shard', 'observed_utc')}
            for attempt in attempts], 'continuations': [
                load(path) for path in sorted((output / 'continuations').glob('*.json'))]})


def publish_examples(archive, rows, cases):
    cohorts = {'fix': [], 'none-both-correct': [], 'regression': []}
    for sample, row in rows.items():
        if not all(row['arms'][arm]['sqlite_returned'] for arm in ARMS):
            continue
        a, b = (correctness(row, arm) for arm in ARMS)
        if row['selected_id'] and a is False and b is True:
            cohorts['fix'].append(sample)
        if row['selected_id'] is None and a is True and b is True:
            cohorts['none-both-correct'].append(sample)
        if row['selected_id'] and a is True and b is False:
            cohorts['regression'].append(sample)
    published = {}
    for category, selected in cohorts.items():
        examples = []
        for sample in sorted(selected, key=lambda key: (not key.endswith('-post'), key))[:3]:
            path = archive / 'examples' / category / f'{sample}.json'
            path.parent.mkdir(parents=True, exist_ok=True)
            save(path, {'score': rows[sample], **cases[sample]})
            examples.append(path.relative_to(archive).as_posix())
        published[category] = examples
    return published


def score(suites_path, output, archive, recovery=None):
    suites, wanted = frozen_samples(suites_path)
    manifest = load(output / 'manifest.json')
    if (set(manifest['sample_ids']) != set(wanted) or
            any(manifest['suite_sha256'][key] != digest(suites_path / (key + '.json')) for key in suites)):
        raise ValueError('The run does not match the two frozen suites')
    samples = {row['id']: row for row in iter_samples() if row['id'] in wanted}
    rows, cases = score_run(output, samples)
    categories = {entry['structure']['id']: entry['compatible_categories'] for entry in load_library()}
    summaries = {key: stratified_summary(suite, rows, categories) for key, suite in suites.items()}
    report = {'unique_sample_sides': len(rows), 'executed_arms': len(rows) * len(ARMS),
              'exact_pair_overlap': len({p['pair_id'] for p in suites['repair-87']['selection']} &
                                        {p['pair_id'] for p in suites['stratified-85']['selection']}),
              'execution_policy': manifest['execution_policy'],
              'reference_error_policy': 'Unscorable references are counted explicitly and retained in the frozen denominators.',
              'suites': summaries, 'transient_arms': [{'sample_id': sample, 'arm': arm}
                  for sample, row in rows.items() for arm in ARMS if row['arms'][arm]['failure'] == 'transient']}
    if recovery:
        recovered = load(recovery / 'manifest.json')
        retry_samples = {sample: samples[sample] for sample in recovered['sample_ids']}
        retry_rows, _ = score_run(recovery, retry_samples)
        report['recovery_sensitivity'] = {'replaced_sample_ids': sorted(retry_rows), 'suites': {
            key: stratified_summary(suite, {**rows, **retry_rows}, categories) for key, suite in suites.items()}}
    else:
        retry_rows = None

    if archive:
        archive.mkdir(parents=True, exist_ok=False)
        for key in suites:
            shutil.copyfile(suites_path / (key + '.json'), archive / (key + '.json'))
        publish_batch(archive / 'primary', output, rows, {'rows': list(rows.values())})
        if retry_rows is not None:
            publish_batch(archive / 'recovery', recovery, retry_rows, {'rows': list(retry_rows.values())})
        save(archive / 'retrieval-log-summary.json', {
            sample: {key: value for key, value in case['retrieval'].items() if key != 'structure'}
            for sample, case in cases.items()})
        report['examples'] = publish_examples(archive, rows, cases)
        save(archive / 'summary.json', report)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('suites', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--archive', type=Path)
    parser.add_argument('--recovery', type=Path)
    args = parser.parse_args()
    result = score(args.suites, args.output, args.archive, args.recovery)
    for key, suite in result['suites'].items():
        print(key, suite['arms'], suite['retrieval'], suite['changes'])
    print('Transient arms:', result['transient_arms'])
