"""Line protocol for one isolated engine request. Never imports the evaluator."""

from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import file_digest
import json
from pathlib import Path
import re
import sys
import time

EXPERIMENT = Path(__file__).resolve().parents[1]
ROOT = EXPERIMENT.parents[1]
sys.path[:0] = [str(EXPERIMENT), str(ROOT / 'scripts')]
from course_dynamic.atomic_nodes import run_atom
from course_dynamic.graph_plan import ATOM_SKILLS, validate_graph
from course_dynamic.nodes import content_of, run_skill
from course_dynamic.plan import SKILLS, strict_json, validate_and_bind, validate_recursive
from course_dynamic.sqlite_access import columns_for, execute_sql, read_connection
from course_dynamic.structure import parse_structure, planning_prompt
from run_api_sample import api_json, read_settings, resolve_model
from contextlib import closing

PLAN_ID = '@course/DR_SPIDER_PLAN'
PLANNER = '''Generate one course FlowEngine JSON object for the question. Copy the required flow id and name exactly.
Use type flow, params [], results [{"name":"result","type":"String","notnull":true}].
Use a single unconditional serial chain from start to end with no branches. The supplied example shows the format.
Each node is type event, has a distinct id, and uses a listed reference. Copy port name, type and notnull exactly and
keep the documented input order. Do not include the catalog's source annotation in a port. Omit scope fields.
Predecessor inputs must bind directly to the preceding node's output with exactly the same name, type and nullability.
Literal ports table, column and term use notnull false and a String defaultValue. Only use current schema table/column
names and terms copied verbatim from the question. Do not put SQL or expected database values into the plan.
Direct path: CD_GENERATE then CD_EXECUTE. Evidence path: CD_EVIDENCE, one or more evidence skills, then
CD_GENERATE_EVIDENCE and CD_EXECUTE. Repeated probes append independent observations on their selected columns.
Use CD_SEMANTICS for uncertain output shape, aggregation, duplicates, joins or sort direction. If useful, append
CD_REVIEW then CD_FINALIZE after execution. Interpret the human workflow as guidance about dependencies and evidence.
Every route has source, target and condition "true". An optional strategies or models array must be empty.'''
EVO_PLANNER = '''Generate one recursive course FlowEngine JSON object. Copy context id/name exactly.
Use type flow, params [], and a single result port matching context terminal (String, notnull true).
Connect start, all nodes and end as one unconditional serial chain using condition "true".
Each node has id, type "flow", reference equal to a listed Skill id, params and results.
Use the registered example for JSON shape only. Copy every selected Skill's ports in order, without scope.
Match each predecessor's output to the next input by name, type and nullability. Table, column and term
ports use notnull false with a String defaultValue. Use real schema identifiers and copy term verbatim
from the question. Never include raw SQL or expected database values in the plan.
For terminal sql: begin with SKILL_EVIDENCE, append at least one of SKILL_SAMPLE, SKILL_LOOKUP,
SKILL_SEMANTICS, then end with SKILL_GENERATE_EVIDENCE. Do not execute the SQL in this stage.
For terminal result: start by calling seed_id with no params and a sql result, then call SKILL_EXECUTE.
If useful for the question or human structure, append both SKILL_REVIEW and SKILL_FINALIZE.
Human structure may guide the choice of evidence or optional review. Output only the JSON object.'''


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), default=repr)


def digest(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def stamp():
    return datetime.now(timezone.utc).isoformat()


def save(path, record):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(record, ensure_ascii=False, indent=2, default=repr) + '\n', encoding='utf-8')
    for attempt in range(6):
        try:
            temp.replace(path)
            break
        except PermissionError as error:
            # A Windows file scanner can hold the destination briefly during replacement.
            if getattr(error, 'winerror', None) not in (5, 32) or attempt == 5:
                raise
            time.sleep(0.02 * (2 ** attempt))


def public_sample(index, sample):
    if not isinstance(sample, str) or not re.fullmatch(r'[A-Za-z0-9_]+-\d{5}-(pre|post)', sample):
        raise ValueError('Invalid sample ID')
    row = json.loads(index.read_text(encoding='utf-8'))[sample]
    required = {'question', 'original_id', 'side', 'db_id', 'database'}
    if set(row) != required:
        raise ValueError('The runtime requires a public-only sample record')
    database = (ROOT / row['database']).resolve(strict=True)
    if not database.is_relative_to((ROOT / 'data').resolve()) or database.suffix != '.sqlite' or not database.is_file():
        raise ValueError('Sample database is outside the allowed data directory')
    with closing(read_connection(database)) as db:
        schema = '\n'.join(sql for (sql,) in db.execute(
            "SELECT sql FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name") if sql)
    return {**row, 'sample_id': sample, 'database_sha256': digest(database), 'schema': schema}, database


def planner_example(value):
    """Remove engine-assigned scopes from the registered example for the model."""
    if isinstance(value, dict):
        return {key: planner_example(item) for key, item in value.items() if key != 'scope'}
    if isinstance(value, list):
        return [planner_example(item) for item in value]
    return value


def public_result(final):
    return {key: final[key] for key in ('status', 'sql', 'columns', 'rows', 'row_count', 'reason')
            if key in final}


class Session:
    def __init__(self, index, records):
        self.index, self.records = index, records
        self.record = {'started_utc': stamp(), 'calls': [], 'trace': [], 'stage': 'request'}
        self.path = None
        self.bound = None
        self.last = None
        self.graph_mode = False
        self.flow_id = None
        self.context = None
        self.database = None

    def flush(self):
        if self.path:
            save(self.path, self.record)

    def completion(self, stage, system, user):
        body = {'model': self.model, 'stream': False, 'reasoning_effort': 'high',
                'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}]}
        event = {'stage': stage, 'request': body}
        self.record['calls'].append(event)
        self.flush()
        started = time.monotonic()
        try:
            response = api_json(self.endpoint, self.key, body)
        except (RuntimeError, OSError) as error:
            event['error'] = str(error)[:500]
            raise
        finally:
            event['elapsed_s'] = round(time.monotonic() - started, 3)
        event['response'] = response
        if response.get('model') != self.model:
            raise ValueError('The provider returned an unexpected model ID')
        self.flush()
        return content_of(response)

    def _init_model(self):
        settings = read_settings()
        base = settings['THINGO_BASE_URL'].rstrip('/')
        self.key = settings['THINGO_API_KEY']
        self.model = resolve_model('gpt-6-sol', api_json(base + '/models', self.key))
        self.endpoint = base + '/chat/completions'

    def begin(self, value):
        request = value['request']
        run_id = value['run_id']
        action = request['action']
        if action == 'catalog':
            return {'catalog': value['catalog'], 'example': value['example']}
        if action in ('auto_catalog', 'auto_register', 'auto_exec'):
            if request.get('structure') is not None:
                raise ValueError('Route A forbids human structure hints')
            supplied_atoms = {item['id']: item for item in value['atomic_catalog']['skills']}
            if supplied_atoms != ATOM_SKILLS:
                raise ValueError('Registered atomic skill catalog does not match runtime contract')
            registry = {item['id']: item for item in value['registry']}
            if action == 'auto_catalog':
                return {'status': 'ok', 'registry': value['registry']}
            if action == 'auto_register':
                if set(request) - {'action', 'flow', 'kind', 'allow_existing'}:
                    raise ValueError('Unknown auto_register request fields')
                if not isinstance(request.get('allow_existing', False), bool):
                    raise ValueError('allow_existing must be a boolean')
                spec = request['flow']
                kind = request.get('kind', 'flow')
                validated = validate_graph(spec, spec['id'], registry, kind=kind)
                return {'register': validated}
            if set(request) - {'action', 'sample_id', 'flow_id', 'flow'}:
                raise ValueError('Unknown auto_exec request fields')
            public, self.database = public_sample(self.index, request['sample_id'])
            self.path = self.records / f'{run_id}.json'
            self.graph_mode = True
            self.context = {'question': public['question'], 'schema': public['schema']}
            inline_flow = request.get('flow')
            if inline_flow is not None:
                validated = validate_graph(inline_flow, inline_flow['id'], registry, kind='flow')
                flow_id = validated['id']
                exec_spec = {'flow_id': flow_id, 'flow': validated}
            else:
                flow_id = request.get('flow_id')
                if not isinstance(flow_id, str) or not flow_id:
                    raise ValueError('auto_exec requires flow_id or inline flow')
                exec_spec = {'flow_id': flow_id}
            self.flow_id = flow_id
            self.record.update(run_id=run_id, mode='route_a', flow_id=flow_id, data=public,
                               structure=None, stage='execution')
            self.flush()
            self._init_model()
            return {'exec': exec_spec}
        public, self.database = public_sample(self.index, request['sample_id'])
        if request['action'] == 'dataset':
            return public
        if action not in {'run', 'evo_seed', 'evo_extend'} or set(request) - (
                {'action', 'sample_id', 'structure'} | ({'seed_id'} if action == 'evo_extend' else set())):
            raise ValueError('Unknown run request fields')
        self.path = self.records / f'{run_id}.json'
        hint = parse_structure(request.get('structure'))
        supplied = {item['reference']: item for item in value['catalog']['skills']}
        if supplied != SKILLS or not value['example']:
            raise ValueError('Registered skill catalog or example does not match the runtime contract')
        self.context = {'question': public['question'], 'schema': public['schema']}
        self.record.update(run_id=run_id, data=public, structure=asdict(hint) if hint else None,
                           validation=[], stage='model')
        self.flush()
        terminal = 'sql' if action == 'evo_seed' else 'result'
        model_id, runtime_id, system = PLAN_ID, '@course/RUN_' + run_id, PLANNER
        skills = value['catalog']['skills']
        context_fields = {}
        seed_id = None
        if action != 'run':
            prefix = 'EVO_STAGE1_' if action == 'evo_seed' else 'EVO_STAGE2_'
            runtime_id = model_id = '@course/' + prefix + run_id
            system = EVO_PLANNER
            if action == 'evo_extend':
                seed_id = request.get('seed_id')
                if not value.get('seed') or seed_id != value['seed']['flow']['id']:
                    raise ValueError('Seed is not executable for this sample')
            # A preceding comparison arm may already be registered. Both planners see the same lineage.
            skills = [item for item in value['registry'] if item['kind'] == 'atomic' or item['id'] == seed_id]
            registry = {item['id']: item for item in skills}
            if len(registry) != (10 if seed_id else 9) or (seed_id and seed_id not in registry):
                raise ValueError('Missing registered evolution Skills')
            context_fields = {'terminal': terminal, **({'seed_id': seed_id} if seed_id else {})}
            self.record.update(evolution={'action': action, 'seed_id': seed_id, 'planner_catalog': skills})
        self._init_model()
        context = encode({'id': model_id, 'name': 'DR_SPIDER_PLAN', **context_fields, **self.context})
        prompt = planning_prompt(context, planner_example(value['example']), skills, hint)
        issue = ''
        for attempt in range(1, 3):
            self.record['stage'] = 'model'
            raw = self.completion('planner', system, prompt + issue)
            self.record.update(flow_raw=raw, stage='validation')
            try:
                args = (raw, model_id, runtime_id, public['question'], columns_for(self.database))
                if action == 'run':
                    self.bound = validate_and_bind(*args)
                else:
                    self.bound = validate_recursive(*args, registry, terminal=terminal,
                                                    seed_id=seed_id, seed_plan=value.get('seed'))
            except ValueError as error:
                self.record['validation'].append({'attempt': attempt, 'passed': False, 'raw': raw, 'error': str(error)})
                self.flush()
                issue = '\nPrevious plan was rejected. Correct this validation error and return a complete JSON object.\n' + str(error)
            else:
                self.record['validation'].append({'attempt': attempt, 'passed': True})
                self.record.update(registered_flow=self.bound.flow, stage='registration')
                self.flush()
                return {'plan': asdict(self.bound)}
        raise ValueError('Model plans failed validation twice: ' + self.record['validation'][-1]['error'])

    def step(self, value):
        trace = self.record['trace']
        step = self.bound.steps[len(trace)]
        if (step['id'], step['reference']) != (value['id'], value['reference']):
            raise ValueError('Engine did not execute the validated sequence')
        arguments = dict(zip((port['name'] for port in step['params']), value['arguments'], strict=True))
        for port in step['params']:
            name = port['name']
            expected = step.get('expected_literals', {}).get(name)
            if expected is None:
                expected = next((item['value'] for item in self.bound.literals
                                 if item['scope'] == port['scope'] and item['name'] == name), None)
            if expected is not None:
                if arguments[name] != expected:
                    raise ValueError('Engine literal differs from the validated binding')
            else:
                arguments[name] = strict_json(arguments[name])
                if arguments[name] != self.last:
                    raise ValueError('Engine value differs from the direct predecessor output')
        start = time.monotonic()
        result = run_skill(step['reference'], arguments, self.database, self.context,
                           lambda stage, system, user: self.completion(stage, system, encode(user)))
        result = json.loads(encode(result))
        self.last = result
        trace.append({'node': step['id'], 'skill': step['reference'], 'inputs': arguments, 'output': result,
                      'elapsed_s': round(time.monotonic() - start, 3)})
        self.flush()
        return result

    def atom_step(self, value):
        if not self.graph_mode:
            raise ValueError('atom_step requires an active Route A graph execution')
        reference = value['reference']
        flow_scope = value['flow_scope']
        arguments = value['arguments']
        start = time.monotonic()
        outputs = run_atom(reference, arguments, self.database, self.context,
                           lambda stage, system, user: self.completion(stage, system, encode(user)))
        self.last = strict_json(outputs['result']) if 'result' in outputs else None
        trace = self.record['trace']
        logged_outputs = {k: (v if isinstance(v, int) else '<state>') for k, v in outputs.items()}
        if 'result' in outputs:
            logged_outputs['result'] = self.last
        trace.append({'step': len(trace) + 1, 'node': flow_scope, 'skill': reference,
                      'outputs': logged_outputs, 'elapsed_s': round(time.monotonic() - start, 3)})
        self.flush()
        return outputs

    def finish(self, raw):
        final = strict_json(raw)
        if self.graph_mode:
            if not self.record['trace'] or final != self.last:
                raise ValueError('Engine returned a result that differs from AT_EMIT output')
            self.record.update(final=final, stage='finished', finished_utc=stamp())
            self.flush()
            return {'status': 'finished', 'run_id': self.record['run_id'],
                    'sample_id': self.record['data']['sample_id'], 'flow_id': self.flow_id,
                    'result': public_result(final),
                    'skill_sequence': [step['node'] for step in self.record['trace']]}
        if len(self.record['trace']) != len(self.bound.steps) or final != self.last:
            raise ValueError('Engine returned a result that differs from the validated terminal output')
        self.record.update(final=final, stage='finished', finished_utc=stamp())
        self.flush()
        return {'status': 'finished', 'run_id': self.record['run_id'], 'sample_id': self.record['data']['sample_id'],
                'result': public_result(final), **self.receipt()}

    def receipt(self):
        registration = self.record.get('registration', {})
        return {'registration': {'passed': registration.get('passed', False),
                                 **({'id': registration['id']} if 'id' in registration else {})},
                'skill_sequence': [step['skill'] for step in self.record['trace']]}

    def handle(self, action, value):
        if action == 'begin':
            return self.begin(value)
        if action == 'registered':
            if value != self.bound.flow['id']:
                raise ValueError('Unexpected registered flow ID')
            self.record.update(registration={'passed': True, 'id': value}, stage='execution')
            self.flush()
            return True
        if action == 'step':
            return self.step(value)
        if action == 'atom_step':
            return self.atom_step(value)
        if action == 'finish':
            return self.finish(value)
        if action == 'fail':
            self.record.setdefault('error', value)
            if self.record['stage'] == 'registration':
                self.record['registration'] = {'passed': False, 'error': value}
            self.flush()
            return self.receipt()
        raise ValueError('Unknown engine operation')


def main():
    index, records = (Path(arg) for arg in sys.argv[1:])
    session = Session(index, records)
    for line in sys.stdin:
        try:
            request = strict_json(line)
            action = request['action']
            result = session.handle(action, request['value'])
            if action in ('step', 'finish'):
                # Keep SQL evidence byte-stable across Java, including explicit null fields.
                result = encode(result)
            print(encode({'value': result}), flush=True)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError, AttributeError) as error:
            session.record['error'] = str(error)[:500]
            session.flush()
            print(encode({'error': session.record['error'], 'stage': session.record['stage']}), flush=True)


if __name__ == '__main__':
    main()
