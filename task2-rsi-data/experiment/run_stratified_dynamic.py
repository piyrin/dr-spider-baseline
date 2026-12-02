"""Freeze and run a stratified course-engine replication using the existing HTTP runner."""

import argparse
import csv
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess

from course_dynamic.worker import EXPERIMENT, ROOT, digest, save, stamp
from run_course_dynamic import backend_jar, evaluate, inputs, load, request, serve
from score_course_dynamic import summarize


REVIEW = ROOT / 'results/drspider-17x50/prepass-postfail-review.csv'
EXTRA = (
    ('NLQ_column_carrier-00127', 1, None),
    ('NLQ_column_value-00068', 2, None),
    ('NLQ_value_synonym-00198', 3, None),
    ('DB_DBcontent_equivalence-00039', 4, None),
    ('SQL_comparison-00098', 5, None),
    ('DB_DBcontent_equivalence-00347', 6,
     'Check how each requested output is represented in the current schema. Preserve all requested attributes when columns are split or renamed.'),
    ('SQL_NonDB_number-00103', 7,
     'Check the ranked entity grain, sort direction, numeric limit, and how ties affect which entities are included.'),
    ('DB_schema_synonym-00410', 9, None),
    ('NLQ_value_synonym-00427', 10,
     'Decide whether the wording requests one combined count or independent groups. Verify the grouping and the result grain before generating SQL.'),
    ('NLQ_value_synonym-00142', 5,
     'For each aggregate condition, identify its source relation and count grain. Check whether combining relations changes which source rows are counted.'),
)


def freeze(output, build):
    with REVIEW.open(encoding='utf-8-sig', newline='') as stream:
        candidates = {row['pair_id']: row for row in csv.DictReader(stream) if row['status'] == '纳入修复研究'}
    assert len(candidates) == 87
    plans = []
    for case, (pair, anchor, note) in enumerate(
            [(None, n, None) for n in range(1, 11)] + list(EXTRA), start=1):
        for _, side, anchor_sample, original_hint, original_refs in inputs(anchor):
            pair_id = pair or anchor_sample.removesuffix(f'-{side}')
            candidate = candidates[pair_id]
            hint = dict(original_hint)
            if note is not None:
                hint['planning_note'] = note
            options = [original_refs] if original_refs else [['CD_SAMPLE'], ['CD_LOOKUP']]
            if pair in {'NLQ_value_synonym-00427', 'NLQ_value_synonym-00142'}:
                options = [['CD_SEMANTICS']]
            plans.append({'case': case, 'side': side, 'id': f'{pair_id}-{side}', 'pair_id': pair_id,
                          'original_id': candidate['original_id'], 'category': candidate['category'],
                          'perturbation': candidate['perturbation'], 'anchor': anchor,
                          'cohort': 'course' if pair is None else 'expansion', 'structure': hint,
                          'expected_skill_options': options})
    assert len(plans) == len({row['id'] for row in plans}) == 40
    assert len({row['original_id'] for row in plans}) == 20
    assert {row['category'] for row in plans} == {row['category'] for row in candidates.values()}
    public = load(build / 'dataset/public-samples.json')
    assert all(row['id'] in public for row in plans)
    save(output, {'frozen_utc': stamp(), 'review_sha256': digest(REVIEW), 'rounds': [1, 2], 'selection': plans})


def run(frozen, output, build, java, workers, round_number):
    suite = load(frozen)
    assert round_number in suite['rounds']
    metadata = load(build / 'build.json')
    if digest(backend_jar(build)) != metadata['backend_sha256']:
        raise ValueError('Backend digest differs from build receipt')
    output.mkdir(parents=True, exist_ok=False)
    source = [Path(__file__), EXPERIMENT / 'run_course_dynamic.py', EXPERIMENT / 'score_course_dynamic.py',
              ROOT / 'scripts/run_full_evaluation.py', *(EXPERIMENT / 'course_dynamic').glob('*.py'),
              *(path for path in (EXPERIMENT / 'spring/dynamic').rglob('*') if path.is_file())]
    manifest = {'started_utc': stamp(), 'round': round_number, 'suite_sha256': digest(frozen), 'build': metadata,
                'code_commit': subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip(),
                'source_sha256': {str(path.relative_to(ROOT)): digest(path) for path in source},
                'dataset': load(build / 'dataset/dataset-manifest.json'),
                'public_index_sha256': digest(build / 'dataset/public-samples.json'),
                'model': 'gpt-6-sol', 'reasoning_effort': 'high', 'stream': False,
                'metric': 'SQLite execution equivalence. Preserve order for reference ORDER BY.',
                'selection': suite['selection']}
    save(output / 'manifest.json', manifest)
    with serve(build, output, java) as url:
        catalog = request(url, {'action': 'catalog'})
        if not catalog.get('result', {}).get('example'):
            raise RuntimeError('Course skill catalog or registered example unavailable')
        save(output / 'catalog.json', catalog)

        def evaluate_row(row):
            # Shift all case numbers by one in round two to reverse arm order.
            trial = evaluate(url, output, (row['case'] + round_number - 1, row['side'], row['id'], row['structure'], []))
            trial['case'] = row['case']
            save(output / f"{row['id']}.json", trial)
            return trial

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(evaluate_row, suite['selection']))
    save(output / 'requests.json', results)
    summarize(output)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('suite', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--round', type=int, choices=(1, 2))
    parser.add_argument('--build', type=Path, default=ROOT / 'runs/course-dynamic/build')
    parser.add_argument('--java', default='D:/IntelliJ-IDEA/jbr/bin/java.exe')
    parser.add_argument('--workers', type=int, default=6)
    args = parser.parse_args()
    if args.output is None and args.round is None:
        if args.suite.exists():
            parser.error('Choose a new suite file to freeze')
        freeze(args.suite, args.build)
    elif args.output is not None and args.round is not None:
        run(args.suite, args.output.resolve(), args.build.resolve(), args.java, args.workers, args.round)
    else:
        parser.error('Supply --output and --round together')
