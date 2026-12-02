"""Verify the actual recursive flow trace and score the extended SQL offline."""

import argparse
from collections import Counter
from pathlib import Path

from course_dynamic.worker import save
from run_course_dynamic import load
from score_course_dynamic import check_pair, iter_samples, result_for


def score(output):
    manifest = load(output / 'manifest.json')
    wanted = set(manifest['samples'])
    samples = {sample['id']: sample for sample in iter_samples() if sample['id'] in wanted}
    rows, models, fingerprints = [], Counter(), Counter()
    for sample in manifest['samples']:
        directory = output / sample
        sequence = load(directory / 'sequence.json')
        inventories = {key: {item['id'] for item in reply['result']['skills']}
                       for key, reply in sequence['snapshots'].items()}
        seed = sequence['seed']['result']
        seed_id = seed['registration']['id']
        if inventories['after_seed'] - inventories['before_seed'] != {seed_id} or len(inventories['after_seed']) != 10:
            raise ValueError('The seeded flow is absent from the next inventory')
        seed_path = directory / 'records' / f"{seed['run_id']}.json"
        seed_record = load(seed_path)
        if not seed['registration']['passed'] or seed_record['final']['sql'] != seed['result']['sql']:
            raise ValueError('Seed execution receipt is inconsistent')
        trials = {'seed': seed_record}
        arms = {}
        prior = inventories['after_seed']
        for arm, reply in sequence['arms'].items():
            summary, record = result_for(directory, reply, samples[sample])
            result = reply['result']
            first = record['registered_flow']['nodes'][0]
            if first['type'] != 'flow' or first['reference'] != seed_id:
                raise ValueError('Extended flow did not reference its seed')
            if not summary['registered'] or not summary['finished']:
                raise ValueError('Extended flow did not reach its terminal result')
            current = inventories[f'after_{arm}']
            if current - prior != {result['registration']['id']} or prior - current:
                raise ValueError('Registered extension is missing from FLOW_RETRIEVE')
            prior = current
            trials[arm] = record
            arms[arm] = {**summary, 'run_id': result['run_id'], 'registered_id': result['registration']['id'],
                         'sql': result['result'].get('sql'), 'sqlite_rows': result['result'].get('rows')}
        # Only the required newly allocated flow ID differs outside the structure suffix.
        for arm in ('without', 'with'):
            trial = trials[arm]
            trial['calls'][0]['request']['messages'][1]['content'] = trial['calls'][0]['request']['messages'][1]['content'].replace(
                trial['registered_flow']['id'], '@course/ELIDED_RUN_ID')
        if not check_pair(trials['without'], trials['with']):
            raise ValueError('Extension arms did not share a planning control')
        for record in trials.values():
            for call in record['calls']:
                if 'response' in call:
                    models[call['response']['model']] += 1
                    fingerprints[call['response'].get('system_fingerprint') or 'unavailable'] += 1
        rows.append({'sample_id': sample, 'inventory_sizes': {key: len(value) for key, value in inventories.items()},
                     'seed': {'id': seed_id, 'status': seed['status'], 'registration': seed['registration'],
                              'sql': seed['result']['sql'], 'skill_refs': seed['skill_sequence'],
                              'record': seed_path.relative_to(directory).as_posix()},
                     'arms': arms, 'same_planning_control': True})
    return {'rows': rows, 'model_responses': dict(models), 'fingerprints': dict(fingerprints),
            'ex': {arm: {'passed': sum(row['arms'][arm]['correct'] for row in rows), 'n': len(rows)}
                   for arm in ('without', 'with')}}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--write', action='store_true')
    args = parser.parse_args()
    results = score(args.output)
    if args.write:
        save(args.output / 'offline-ex.json', results)
    print(results['ex'])
