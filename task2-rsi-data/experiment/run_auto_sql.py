"""Compare direct, fixed and model-planned flows on frozen Dr.Spider pairs."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from auto_sql import ARMS, AutoRun, Question
from experiment import HERE, ROOT, Scenario, database_input, samples_by_id, score
from run import complete_at, model_client
from run_api_sample import git_output, load
from run_full_evaluation import digest

PILOT = ('NLQ_column_carrier-00499', 'NLQ_column_value-00205', 'NLQ_value_synonym-00162',
         'DB_DBcontent_equivalence-00143', 'SQL_DB_text-00048')


def save_record(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=repr) + '\n', encoding='utf-8')
    temporary.replace(path)


def assess(record, case):
    return score(case, record['final']) if case else None


def summarize(records, pairs, arms):
    rows = {(item['pair'], item['side'], item['arm']): item for item in records}

    def correct(pair, side, arm):
        result = rows.get((pair, side, arm), {}).get('score')
        return result['correct'] if result else None

    def pair_status(pair, arm):
        pre, post = (correct(pair, side, arm) for side in ('pre', 'post'))
        if pre is None or post is None:
            return None
        return ('C' if pre else 'W') + ('C' if post else 'W')

    summary = {}
    for arm in arms:
        pre = [correct(pair, 'pre', arm) for pair in pairs]
        post = [correct(pair, 'post', arm) for pair in pairs]
        states = [pair_status(pair, arm) for pair in pairs]
        costs = [item['cost'] for item in records if item['arm'] == arm and 'cost' in item]
        token_totals = [item['total_tokens'] for item in costs if item['total_tokens'] is not None]
        summary[arm] = {
            'pre': {'passed': pre.count(True), 'scored': len(pre) - pre.count(None)},
            'post': {'passed': post.count(True), 'scored': len(post) - post.count(None)},
            'both': {'passed': states.count('CC'), 'scored': len(states) - states.count(None)},
            'valid_graphs': sum(bool(item.get('steps')) for item in records if item['arm'] == arm),
            'model_calls': sum(item['model_calls'] for item in costs),
            'total_recorded_tokens': sum(token_totals) if token_totals else None,
            'sides_with_token_usage': len(token_totals),
        }
    comparisons = {}
    for base in ('direct', 'fixed'):
        if base not in arms or 'auto' not in arms:
            continue
        complete = [(pair_status(pair, base), pair_status(pair, 'auto')) for pair in pairs]
        complete = [(before, after) for before, after in complete if before and after]
        comparisons[f'auto_vs_{base}'] = {
            'scored_pairs': len(complete),
            'post_repairs_with_pre_preserved': complete.count(('CW', 'CC')),
            'pairs_entering_both_correct': sum(a != 'CC' and b == 'CC' for a, b in complete),
            'pairs_leaving_both_correct': sum(a == 'CC' and b != 'CC' for a, b in complete),
            'clean_regressions': sum(a[0] == 'C' and b[0] == 'W' for a, b in complete),
            'perturbed_regressions': sum(a[1] == 'C' and b[1] == 'W' for a, b in complete),
        }
    return {'planned_pairs': len(pairs), 'arms': summary, 'comparisons': comparisons}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument('--pilot', action='store_true')
    target.add_argument('--pair', action='append', help='Dr.Spider pair ID without -pre/-post')
    target.add_argument('--sample', help='Single Dr.Spider sample ID including -pre/-post')
    target.add_argument('--question', help='Custom question for a local SQLite database')
    parser.add_argument('--database', type=Path, help='Required for --question')
    parser.add_argument('--arm', action='append', choices=ARMS, help='Repeat for multiple arms')
    parser.add_argument('--thinking', choices=('none', 'low', 'medium', 'high'), default='high')
    parser.add_argument('--workers', type=int, choices=range(1, 7), default=3)
    parser.add_argument('--output', type=Path, required=True, help='New or resumable local output directory')
    args = parser.parse_args()
    if bool(args.database) != bool(args.question) or args.database and not args.database.is_file():
        parser.error('--question requires an existing SQLite file supplied with --database')
    pairs = list(dict.fromkeys(PILOT if args.pilot else args.pair or []))
    arms = list(dict.fromkeys(args.arm or (ARMS if pairs else ('auto',))))
    sample_ids = [f'{pair}-{side}' for pair in pairs for side in ('pre', 'post')]
    if args.sample:
        sample_ids = [args.sample]
    cases = {sample: Scenario.from_id(sample) for sample in sample_ids}
    questions = {sample: Question(case.question, case.database) for sample, case in cases.items()}
    if args.question:
        questions['custom'] = Question(args.question, str(args.database.resolve()))
    model, endpoint, key = model_client()
    config = {
        'model': model, 'thinking': args.thinking, 'stream': False,
        'code_commit': git_output('rev-parse', 'HEAD'),
        'source_sha256': {path.name: digest(path) for path in (
            Path(__file__), HERE / 'auto_sql.py', HERE / 'experiment.py', HERE / 'format_canvas.py',
            HERE / 'synonym_canvas.py',
            HERE / 'run.py', ROOT / 'scripts/run_full_evaluation.py', ROOT / 'scripts/run_api_sample.py',
            ROOT / 'src/baseline.py', ROOT / '.cache/evaluator/exec_eval.py')},
        'sqlite_version': sqlite3.sqlite_version,
        'dataset': load(ROOT / 'manifests/data_source.json') if cases else None,
        'metric': 'single-database EX; ordered comparison when reference contains ORDER BY',
        'arms': arms,
        'inputs': {sample: {'question': question.text, 'database': question.database,
                            'database_sha256': database_input(question.database)['sha256'],
                            'original_id': samples_by_id()[sample]['original_id'] if cases else None}
                   for sample, question in questions.items()},
    }
    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    (output / 'records').mkdir(exist_ok=True)
    config_path = output / 'config.json'
    if config_path.exists() and load(config_path) != config:
        parser.error('Run configuration differs from the file in --output. Choose another directory.')
    if not config_path.exists():
        save_record(config_path, config)

    def evaluate(job):
        sample, arm = job
        path = output / 'records' / f'{sample}--{arm}.json'
        if path.exists():
            existing = load(path)
            if existing['status'] == 'finished':
                return existing
        pair, _, side = sample.rpartition('-')
        record = {'sample': sample, 'pair': pair, 'side': side, 'arm': arm,
                  'time_utc': datetime.now(timezone.utc).isoformat()}
        run = None
        try:
            run = AutoRun(questions[sample], model, lambda _, payload: complete_at(endpoint, key, payload),
                          arm=arm, thinking=args.thinking)
            for _ in run.ordered:
                run.step()
            record.update(run.finish())
            record.update(status='finished', score=assess(record, cases.get(sample)))
        except (OSError, RuntimeError, sqlite3.Error) as error:
            record.update(status='infrastructure_error', error=str(error)[:500], score=None)
            if run is not None:
                record.update(calls=run.calls, steps=list(run.steps.values()), graph=run.graph)
        save_record(path, record)
        return record

    jobs = [(sample, arm) for sample in questions for arm in arms]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        records = list(pool.map(evaluate, jobs))
    summary = summarize(records, pairs, arms) if pairs else {
        'results': [{key: record[key] for key in ('sample', 'arm', 'status', 'score', 'cost', 'final', 'error')
                     if key in record} for record in records]
    }
    summary['infrastructure_errors'] = sum(r['status'] == 'infrastructure_error' for r in records)
    save_record(output / 'summary.json', summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=repr))
    return bool(summary['infrastructure_errors'])


if __name__ == '__main__':
    raise SystemExit(main())
