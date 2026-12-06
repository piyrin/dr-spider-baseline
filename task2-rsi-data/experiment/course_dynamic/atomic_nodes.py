"""Database-agnostic atomic SQLite workflow skills for Route A graph execution."""

import json
import re

from course_dynamic.nodes import clean_sql, lookup_values, observed_values, unwrap
from course_dynamic.plan import checked_target
from course_dynamic.sqlite_access import columns_for, execute_sql

INTENT_SYSTEM = (
    'Extract the query contract from the natural language question and SQLite schema. '
    'Return one JSON object with keys: output_columns (list of strings), filter_terms (list of verbatim phrases '
    'from the question that may require database value verification), aggregation (string or null), '
    'distinct (boolean), ordering (string or null). Output JSON only, no SQL.'
)

SCHEMA_LINK_SYSTEM = (
    'Link the natural language question and query intent to exact SQLite schema identifiers. '
    'Return one JSON object with keys: tables (list of schema table names), join_paths (list of strings showing '
    'table.column = table.column), output_column_candidates (list of table.column strings matching requested outputs), '
    'filter_column_candidates (list of table.column strings matching filter predicates or orderings). '
    'Use only identifiers present in the schema. Output JSON only, no SQL.'
)

LOOKUP_SYSTEM = (
    'Select one read-only database value lookup to verify how a verbatim question term is stored in SQLite, '
    'or return {"skip": true} if no term needs value verification or all relevant terms were already checked. '
    'To look up a term, return {"table": "...", "column": "...", "term": "..."} where table and column exist in '
    'the schema and term is copied verbatim from the question. Output JSON only.'
)

SAMPLE_SYSTEM = (
    'Select one SQLite table and column to sample frequent stored values and storage types for schema/value grounding, '
    'or return {"skip": true} if no additional column sampling is needed. Prefer columns not yet sampled in evidence. '
    'Return {"table": "...", "column": "..."} using exact schema identifiers. Output JSON only.'
)

GENERATE_SYSTEM = (
    'Generate exactly one read-only SQLite SELECT or WITH query answering the question. Return SQL only. '
    'Respect the requested output columns, result grain, distinctness, join scope, and sort order. '
    'Treat evidence as read-only observations; use matching stored values when their meaning fits. '
    'An empty result can be valid when no matching records exist.'
)

DIAGNOSE_SYSTEM = (
    'Audit the current SQL query and its SQLite execution preview against the question, schema, intent, and evidence. '
    'Return one JSON object with keys: needs_repair (boolean), issue_type (string), reason (string), '
    'suggested_fix (string). Flag needs_repair=true only for concrete syntax/execution errors, wrong output columns, '
    'mismatched stored filter literals, wrong join/count grain, missing/extra distinctness, or wrong sort direction. '
    'Do not flag valid empty results when the query and filters already match stored values. Output JSON only.'
)

OUTPUT_CHECK_SYSTEM = (
    'Perform a strict post-execution output contract audit (Unit Tester) on the executed SQL query and result preview '
    'against the question, schema, intent, schema_links, and evidence. Check: (1) execution succeeded; '
    '(2) returned column count, column semantics, and order match the question (no extra columns, no missing split '
    'columns, no unintended concatenation); (3) distinctness (DISTINCT vs duplicate rows) and aggregation/join grain '
    'match; (4) sort direction (ASC vs DESC) matches the meaning of the column; (5) empty results are consistent with '
    'observed evidence. Return one JSON object with keys: output_ok (boolean), issue_type (string), reason (string), '
    'suggested_fix (string). Output JSON only.'
)

REPAIR_SYSTEM = (
    'Revise the SQLite SELECT or WITH query to fix the diagnosed issue while preserving correct clauses. '
    'Ground every identifier in the schema and every literal in the question or observed evidence. '
    'Return exactly one SQL query only.'
)


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), default=repr)


def _parse_json(text):
    return json.loads(unwrap(text, 'json'))


def _public_execution(execution):
    if not isinstance(execution, dict):
        return {'status': 'execution_error', 'reason': 'No SQL execution recorded'}
    return {key: execution[key] for key in ('status', 'sql', 'columns', 'rows', 'row_count', 'reason') if key in execution}


def _execution_preview(execution):
    if not isinstance(execution, dict):
        return None
    preview = {key: execution[key] for key in ('status', 'sql', 'columns', 'row_count', 'reason') if key in execution}
    if 'rows' in execution:
        preview['rows'] = execution['rows'][:6]
    return preview


def _select_probe_target(stage, system, payload, database, question, require_term, ask):
    schema_columns = columns_for(database)
    issue = ''
    for _ in range(2):
        prompt_payload = payload if not issue else {**payload, 'validation_error': issue}
        try:
            choice = _parse_json(ask(stage, system, prompt_payload))
        except (ValueError, TypeError) as error:
            issue = f'Invalid JSON selection: {error}'
            continue
        if not isinstance(choice, dict):
            issue = 'Expected a JSON object'
            continue
        if choice.get('skip') is True:
            return None, 'skipped'
        expected = {'table', 'column', 'term'} if require_term else {'table', 'column'}
        if set(choice.keys()) != expected or not all(isinstance(choice[k], str) for k in expected):
            issue = f'Expected keys {sorted(expected)} or {{"skip": true}}'
            continue
        try:
            return checked_target(choice, question, schema_columns), 'ok'
        except ValueError as error:
            issue = str(error)
    return None, f'skipped: {issue}'


def run_atom(reference, arguments, database, context, ask):
    """Execute one database-agnostic Route A atomic skill and return port outputs."""
    if reference == 'AT_INIT':
        if arguments:
            raise ValueError('AT_INIT accepts no arguments')
        state = {
            'evidence': [],
            'intent': None,
            'schema_links': None,
            'sql': '',
            'execution': None,
            'diagnosis': None,
            'iteration': 0,
            'max_iterations': 2,
        }
        return {'state': _encode(state)}

    if len(arguments) != 1:
        raise ValueError(f'{reference} expects exactly one state argument')
    state = json.loads(arguments[0])
    question = context['question']

    if reference == 'AT_INTENT':
        raw = ask('atom_intent', INTENT_SYSTEM, {'query': context, 'evidence': state['evidence']})
        intent = _parse_json(raw)
        if not isinstance(intent, dict):
            raise ValueError('AT_INTENT must return a JSON object')
        state['intent'] = intent
        return {'state': _encode(state)}

    if reference == 'AT_SCHEMA_LINK':
        raw = ask('atom_schema_link', SCHEMA_LINK_SYSTEM, {
            'query': context,
            'intent': state.get('intent'),
            'evidence': state['evidence'],
        })
        links = _parse_json(raw)
        if not isinstance(links, dict):
            raise ValueError('AT_SCHEMA_LINK must return a JSON object')
        state['schema_links'] = links
        return {'state': _encode(state)}

    if reference == 'AT_LOOKUP':
        payload = {'query': context, 'intent': state.get('intent'),
                   'schema_links': state.get('schema_links'), 'evidence': state['evidence']}
        target, status = _select_probe_target('atom_lookup', LOOKUP_SYSTEM, payload, database, question, True, ask)
        if target is None:
            state['evidence'].append({'kind': 'lookup', 'status': status})
            return {'state': _encode(state), 'probe_hit': 0}
        try:
            obs = lookup_values(database, target)
        except Exception as error:
            obs = {**target, 'status': 'lookup_error', 'reason': str(error)}
        state['evidence'].append({'kind': 'lookup', **obs})
        return {'state': _encode(state), 'probe_hit': 1 if obs.get('status') == 'match' else 0}

    if reference == 'AT_SAMPLE':
        payload = {'query': context, 'intent': state.get('intent'),
                   'schema_links': state.get('schema_links'), 'evidence': state['evidence']}
        target, status = _select_probe_target('atom_sample', SAMPLE_SYSTEM, payload, database, question, False, ask)
        if target is None:
            state['evidence'].append({'kind': 'sample', 'status': status})
            return {'state': _encode(state)}
        try:
            obs = observed_values(database, target)
        except Exception as error:
            obs = {**target, 'status': 'sample_error', 'reason': str(error)}
        state['evidence'].append({'kind': 'sample', **obs})
        return {'state': _encode(state)}

    if reference == 'AT_GENERATE':
        sql = clean_sql(ask('atom_generate', GENERATE_SYSTEM, {
            'query': context,
            'intent': state.get('intent'),
            'schema_links': state.get('schema_links'),
            'evidence': state['evidence'],
        }))
        state['sql'] = sql
        return {'state': _encode(state)}

    if reference == 'AT_EXECUTE':
        sql = state.get('sql') or ''
        if not re.match(r'^\s*(SELECT|WITH)\b', sql, flags=re.I):
            execution = {'status': 'execution_error', 'sql': sql, 'reason': 'No valid read-only SELECT or WITH query to execute'}
        else:
            execution = execute_sql(database, sql)
        exec_ok = 1 if execution.get('status') == 'executed' else 0
        row_count = len(execution.get('rows', [])) if exec_ok else 0
        if exec_ok:
            execution = {**execution, 'row_count': row_count}
        state['execution'] = execution
        return {'state': _encode(state), 'exec_ok': exec_ok, 'row_count': row_count}

    if reference == 'AT_DIAGNOSE':
        state['iteration'] = int(state.get('iteration', 0)) + 1
        max_iter = int(state.get('max_iterations', 2))
        diag = _parse_json(ask('atom_diagnose', DIAGNOSE_SYSTEM, {
            'query': context,
            'intent': state.get('intent'),
            'schema_links': state.get('schema_links'),
            'evidence': state['evidence'],
            'sql': state.get('sql', ''),
            'execution_preview': _execution_preview(state.get('execution')),
            'iteration': state['iteration'],
        }))
        if not isinstance(diag, dict) or not isinstance(diag.get('needs_repair'), bool):
            raise ValueError('AT_DIAGNOSE must return a JSON object with boolean needs_repair')
        wants_repair = bool(diag['needs_repair'])
        flag = 1 if wants_repair and state['iteration'] <= max_iter else 0
        state['diagnosis'] = {**diag, 'capped': wants_repair and flag == 0}
        return {'state': _encode(state), 'needs_repair': flag}

    if reference == 'AT_OUTPUT_CHECK':
        state['iteration'] = int(state.get('iteration', 0)) + 1
        max_iter = int(state.get('max_iterations', 2))
        check = _parse_json(ask('atom_output_check', OUTPUT_CHECK_SYSTEM, {
            'query': context,
            'intent': state.get('intent'),
            'schema_links': state.get('schema_links'),
            'evidence': state['evidence'],
            'sql': state.get('sql', ''),
            'execution_preview': _execution_preview(state.get('execution')),
            'iteration': state['iteration'],
        }))
        if not isinstance(check, dict) or not isinstance(check.get('output_ok'), bool):
            raise ValueError('AT_OUTPUT_CHECK must return a JSON object with boolean output_ok')
        wants_repair = not bool(check['output_ok'])
        flag = 0 if wants_repair and state['iteration'] <= max_iter else 1
        state['diagnosis'] = {
            **check,
            'needs_repair': flag == 0,
            'capped': wants_repair and flag == 1,
        }
        return {'state': _encode(state), 'output_ok': flag}

    if reference == 'AT_REPAIR':
        sql = clean_sql(ask('atom_repair', REPAIR_SYSTEM, {
            'query': context,
            'intent': state.get('intent'),
            'schema_links': state.get('schema_links'),
            'evidence': state['evidence'],
            'previous_sql': state.get('sql', ''),
            'execution_preview': _execution_preview(state.get('execution')),
            'diagnosis': state.get('diagnosis'),
        }))
        state['sql'] = sql
        return {'state': _encode(state)}

    if reference == 'AT_EMIT':
        return {'result': _encode(_public_execution(state.get('execution')))}

    raise ValueError(f'Unknown Route A atomic skill: {reference}')
