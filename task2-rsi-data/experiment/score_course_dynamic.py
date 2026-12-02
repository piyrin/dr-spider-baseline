"""Score saved HTTP experiment results offline, with no model or engine calls."""

import argparse
import json
from pathlib import Path
import sys

from course_dynamic.structure import MARKER
from course_dynamic.worker import ROOT, digest, public_result, save
from run_course_dynamic import load

sys.path.insert(0, str(ROOT / 'scripts'))
from run_full_evaluation import gold_rows, iter_samples, result_eq


def result_for(output, reply, sample):
    body = reply.get('result', {})
    run_id = body.get('run_id')
    path = output / 'records' / f'{run_id}.json'
    trial = load(path) if run_id and path.is_file() else {}
    final = body.get('result', {})
    row = {'correct': False, 'status': final.get('status', trial.get('stage', 'request_error')),
           'registered': trial.get('registration', {}).get('passed', False),
           'finished': body.get('status') == 'finished', 'record': str(path.relative_to(output)) if trial else None,
           'skill_refs': [step['skill'] for step in trial.get('trace', [])]}
    if row['finished']:
        if body['sample_id'] != sample['id'] or final not in (trial['final'], public_result(trial['final'])):
            raise ValueError(f"Course and stored results disagree for {sample['id']}")
        if trial['data']['database_sha256'] != digest(ROOT / sample['database']):
            raise ValueError(f"SQLite digest disagrees for {sample['id']}")
    if row['finished'] and final.get('status') == 'executed':
        reference = sample['gold_sql']
        gold = gold_rows(sample['database'], reference)
        predicted = [tuple(record) for record in final['rows']]
        correct = bool(result_eq(gold, predicted, 'order by' in reference.lower()))
        row.update(correct=correct, status='match' if correct else 'mismatch',
                   reference_rows=len(gold), prediction_rows=len(predicted), columns=final['columns'])
    return row, trial


def check_pair(control, guided):
    calls = [trial.get('calls', []) for trial in (control, guided)]
    if not all(calls):
        return None
    first, second = [entries[0]['request'] for entries in calls]
    first_messages, second_messages = first['messages'], second['messages']
    return (first_messages[0] == second_messages[0] and MARKER in second_messages[1]['content']
            and first_messages[1]['content'] == second_messages[1]['content'].split(MARKER, 1)[0]
            and {k: v for k, v in first.items() if k != 'messages'} == {k: v for k, v in second.items() if k != 'messages'})


def signatures(trial):
    flow = trial.get('registered_flow')
    if not flow:
        return None
    raw = json.loads(trial['flow_raw'])
    ports = {node['id']: node['params'] for node in raw['nodes']}
    return [(node['reference'], ports[node['id']]) for node in flow['nodes']]


def summarize(output, *, write=True):
    requests = load(output / 'requests.json')
    manifest = load(output / 'manifest.json')
    expected = {entry['id'] for entry in manifest['selection']}
    samples = {sample['id']: sample for sample in iter_samples() if sample['id'] in expected}
    if len(requests) != len(expected) or {row['sample_id'] for row in requests} != expected:
        raise ValueError('Recorded requests do not match the frozen suite')
    rows = []
    for request in requests:
        row = {key: request[key] for key in ('case', 'side', 'sample_id')}
        row['dataset_loaded'] = request['dataset'].get('result', {}).get('sample_id') == row['sample_id']
        arms, records = {}, {}
        for arm in ('without', 'with'):
            arms[arm], records[arm] = result_for(output, request['arms'][arm], samples[row['sample_id']])
            wanted = request['expected_guidance_refs']
            arms[arm]['adopted_expected_skills'] = set(wanted) <= set(arms[arm]['skill_refs']) if wanted else None
        matched = check_pair(records['without'], records['with'])
        if matched is False:
            raise ValueError(f"Planner inputs differ outside structure for {row['sample_id']}")
        before, after = signatures(records['without']), signatures(records['with'])
        row.update(arms=arms, same_question_control=matched,
                   changed_workflow=before != after if before is not None and after is not None else None)
        rows.append(row)
    totals = {}
    cases = {row['case'] for row in rows}
    for arm in ('without', 'with'):
        sides = {side: [r['arms'][arm] for r in rows if r['side'] == side] for side in ('pre', 'post')}
        totals[arm] = {side: {'passed': sum(x['correct'] for x in items), 'n': len(items)} for side, items in sides.items()}
        totals[arm]['both'] = {'passed': sum(all(r['arms'][arm]['correct'] for r in rows if r['case'] == case)
                                            for case in cases), 'n': len(cases)}
        totals[arm]['registered'] = sum(r['arms'][arm]['registered'] for r in rows)
        totals[arm]['finished'] = sum(r['arms'][arm]['finished'] for r in rows)
        totals[arm]['sqlite_executed'] = sum(r['arms'][arm]['status'] in {'match', 'mismatch'} for r in rows)
    result = {'dataset_loaded': sum(row['dataset_loaded'] for row in rows),
              'comparable_planner_pairs': sum(row['same_question_control'] is True for row in rows),
              'changed_workflow_sides': sum(row['changed_workflow'] is True for row in rows),
              'totals': totals, 'rows': rows}
    if write:
        save(output / 'offline-ex.json', result)
    print({key: value for key, value in result.items() if key != 'rows'})
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    summarize(parser.parse_args().output)
