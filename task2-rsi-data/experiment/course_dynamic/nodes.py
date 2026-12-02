"""SQLite observations and model-driven query skills without scoring dependencies."""

from contextlib import closing
import json
import re
import sqlite3

from course_dynamic.sqlite_access import column_values, execute_sql, ident, read_connection

GENERATION = ('Generate exactly one read-only SQLite SELECT or WITH query. Return SQL only. '
              'Respect the requested output columns, result grain, distinctness and sort order. '
              'Treat evidence as observations. Use matching values only when their meaning fits; an empty result can be valid.')
SEMANTICS = ('Infer the query contract from the question and schema. Return JSON with output, count_grain, joins, '
             'distinctness, sorting and uncertainties. Distinguish output columns from filter columns and do not '
             'invent stored values or SQL. Treat earlier evidence as observations.')
REVIEW = ('Check the draft against the question, schema, evidence and execution. Return one JSON object with '
          'action keep, revise, or clarify, reason, and sql only for revise. Preserve valid empty results. '
          'Revise only a concrete execution or semantic error, and preserve unrelated clauses.')
QUOTE_END = {'"': '"', "'": "'", '“': '”', '‘': '’', '「': '」', '『': '』'}


def observed_values(database, target):
    rows = column_values(database, target['table'], target['column'], 6)
    return {**target, 'status': 'observed', 'values': [
        {'value': value, 'type': kind, 'count': count} for value, kind, count in rows
        if kind in ('text', 'integer', 'real', 'null') and (not isinstance(value, str) or len(value) <= 160)]}


def lookup_values(database, target):
    term = target['term']
    unquoted = term[1:-1] if len(term) > 2 and QUOTE_END.get(term[0]) == term[-1] and term[1:-1].strip() else term
    table, column = (ident(target[key]) for key in ('table', 'column'))
    def normalize(value):
        return ''.join(value.casefold().split()) if isinstance(value, str) else None

    with closing(read_connection(database)) as connection:
        connection.create_function('text_key', 1, normalize, deterministic=True)
        prefix = f'SELECT DISTINCT {column} COLLATE BINARY FROM {table} WHERE typeof({column}) = \'text\''
        for expression, value, mode in ((column, term, 'exact'), (column, unquoted, 'exact'),
                                         (f'text_key({column})', normalize(unquoted), 'normalized')):
            rows = connection.execute(f'{prefix} AND {expression} COLLATE BINARY = ? LIMIT 2', (value,)).fetchall()
            if rows:
                return {**target, 'status': 'match' if len(rows) == 1 else 'ambiguous',
                        'match_type': mode, 'values': [{'value': row[0], 'type': 'text'} for row in rows if len(row[0]) <= 160]}
        rows = connection.execute(f'{prefix} ORDER BY 1 LIMIT 25').fetchall()
    return {**target, 'status': 'miss', 'values': [], 'candidate_limit_exceeded': len(rows) > 24,
            'candidates': [row[0] for row in rows if len(row[0]) <= 160] if len(rows) <= 24 else []}


def content_of(response):
    choice = response['choices'][0]
    text = choice['message']['content']
    if choice.get('finish_reason') != 'stop' or not isinstance(text, str) or not text.strip():
        raise ValueError('Incomplete or empty model response')
    return text.strip()


def unwrap(text, language):
    fenced = re.fullmatch(rf'```(?:{language})?\s*(.*?)```', text.strip(), flags=re.I | re.S)
    return fenced[1].strip() if fenced else text.strip()


def clean_sql(text):
    sql = unwrap(text, 'sql|sqlite')
    if not re.match(r'^(SELECT|WITH)\b', sql, flags=re.I):
        raise ValueError('Expected a read-only SQLite SELECT or WITH query')
    return sql


def run_skill(reference, arguments, database, context, ask):
    if reference == 'CD_EVIDENCE':
        return []
    if reference in ('CD_SAMPLE', 'CD_LOOKUP', 'CD_SEMANTICS'):
        if reference == 'CD_SEMANTICS':
            text = ask('semantics', SEMANTICS, {'query': context, 'evidence': arguments['evidence']})
            observation = {'kind': 'query_contract', 'contract': json.loads(unwrap(text, 'json'))}
        else:
            target = {key: value for key, value in arguments.items() if key != 'evidence'}
            try:
                probe = observed_values if reference == 'CD_SAMPLE' else lookup_values
                observation = probe(database, target)
            except sqlite3.Error as error:
                observation = {**target, 'status': 'lookup_error', 'reason': str(error)}
        return [*arguments['evidence'], observation]
    if reference in ('CD_GENERATE', 'CD_GENERATE_EVIDENCE'):
        evidence = arguments.get('evidence', [])
        sql = clean_sql(ask('generate', GENERATION, {'query': context, 'evidence': evidence}))
        return {'sql': sql, 'evidence': evidence}
    if reference == 'CD_EXECUTE':
        draft = arguments['sql']
        return {**execute_sql(database, draft['sql']), 'evidence': draft['evidence']}
    if reference == 'CD_REVIEW':
        result = arguments['result']
        preview = {**result, 'rows': result.get('rows', [])[:5], 'row_count': len(result.get('rows', []))}
        answer = json.loads(unwrap(ask('review', REVIEW, {'query': context, 'draft_execution': preview}), 'json'))
        action = answer['action']
        if action not in ('keep', 'revise', 'clarify') or not isinstance(answer.get('reason'), str):
            raise ValueError('Invalid review decision')
        return {'action': action, 'reason': answer['reason'], 'previous': result,
                **({'sql': clean_sql(answer['sql'])} if action == 'revise' else {})}
    decision = arguments['decision']
    if reference != 'CD_FINALIZE':
        raise ValueError(f'Unknown skill {reference}')
    if decision['action'] == 'revise':
        return {**execute_sql(database, decision['sql']), 'review': decision['reason']}
    if decision['action'] == 'clarify':
        return {'status': 'clarification', 'reason': decision['reason'], 'sql': decision['previous']['sql']}
    return {**decision['previous'], 'review': decision['reason']}
