"""Validate the model's course graph and bind it to isolated engine scopes."""

from collections import Counter
from dataclasses import dataclass
import json
from pathlib import Path
import re

CATALOG_PATH = Path(__file__).resolve().parent.parent / 'spring/dynamic/resources/course-dynamic/skills.json'
CATALOG = json.loads(CATALOG_PATH.read_text(encoding='utf-8'))
SKILLS = {skill['reference']: skill for skill in CATALOG['skills']}
IDENTIFIER = re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,39}')
LABELS = {'title', 'description'}
GENERATE = {'CD_GENERATE', 'CD_GENERATE_EVIDENCE'}


@dataclass(frozen=True)
class BoundPlan:
    flow: dict
    steps: list
    literals: list


def strict_json(raw):
    def unique(pairs):
        result = {}
        for name, value in pairs:
            if name in result:
                raise ValueError(f'Duplicate JSON field: {name}')
            result[name] = value
        return result

    def illegal(value):
        raise ValueError(f'Invalid JSON number: {value}')

    return json.loads(raw, object_pairs_hook=unique, parse_constant=illegal)


def checked_target(target, question, columns):
    table, column = target['table'], target['column']
    matches = [(t, c) for t, names in columns.items() for c in names
               if t.casefold() == table.casefold() and c.casefold() == column.casefold()]
    if len(matches) != 1:
        raise ValueError('Probe table and column must exist and resolve uniquely in the current schema')
    table, column = matches[0]
    if 'term' in target:
        term = target['term']
        if not 1 <= len(term) <= 160 or not term.strip() or not re.search(
                r'(?<!\w)' + re.escape(term) + r'(?!\w)', question):
            raise ValueError('Probe term must be a verbatim phrase from the current question')
    return {**target, 'table': table, 'column': column}


def order_serial(nodes, routes):
    by_id = {}
    for node in nodes:
        key = node['id']
        if not isinstance(key, str) or not IDENTIFIER.fullmatch(key) or key in {'start', 'end'} or key in by_id:
            raise ValueError('Invalid, reserved or repeated node ID')
        by_id[key] = node
    following = {}
    incoming = set()
    if len(routes) != len(nodes) + 1:
        raise ValueError('A single serial chain needs exactly nodes + 1 routes')
    for edge in routes:
        if set(edge) != {'source', 'target', 'condition'} or edge['condition'] != 'true':
            raise ValueError('Only unconditional serial routes are allowed')
        source, target = edge['source'], edge['target']
        if source not in by_id and source != 'start' or target not in by_id and target != 'end':
            raise ValueError('Unknown route endpoint')
        if source in following or target in incoming:
            raise ValueError('Branch, merge or duplicate route')
        following[source] = target
        incoming.add(target)
    ordered, visited = [], {'start'}
    current = 'start'
    while current != 'end':
        current = following.get(current)
        if current is None or current in visited:
            raise ValueError('Broken route or cycle')
        visited.add(current)
        if current != 'end':
            ordered.append(by_id[current])
    if len(ordered) != len(nodes):
        raise ValueError('Disconnected nodes')
    return ordered


def plain_port(port):
    return {name: port[name] for name in ('name', 'type', 'notnull')}


def labels(value):
    if any(not isinstance(value[key], str) or len(value[key]) > 300 for key in LABELS & value.keys()):
        raise ValueError('Invalid title or description')
    return {key: value[key] for key in LABELS & value.keys()}


def bind_node(node, previous, runtime_id, question, columns):
    if node.keys() - ({'id', 'reference', 'type', 'params', 'results'} | LABELS) or node['type'] != 'event':
        raise ValueError('Only allowlisted event nodes may appear in a generated plan')
    reference = node['reference']
    if reference not in SKILLS:
        raise ValueError(f'Unknown skill: {reference}')
    skill = SKILLS[reference]
    if node['results'] != skill['results'] or len(node['params']) != len(skill['params']):
        raise ValueError(f'Outputs or inputs differ from the contract for {reference}')
    if any(type(port['notnull']) is not bool for port in [*node['params'], *node['results']]):
        raise ValueError('Port nullability must be a JSON boolean')
    scope = f'{runtime_id}/{node["id"]}'
    bindings, literals = [], {}
    for actual, spec in zip(node['params'], skill['params']):
        expected = plain_port(spec)
        if spec['source'] == 'literal':
            value = actual.get('defaultValue')
            if not isinstance(value, str) or actual != {**expected, 'defaultValue': value}:
                raise ValueError(f'Invalid literal binding for {spec["name"]}')
            literals[spec['name']] = value
            bindings.append({**expected, 'notnull': True, 'scope': scope})
        else:
            if actual != expected or previous is None or plain_port(previous) != expected:
                raise ValueError(f'Input {spec["name"]} does not match a result of its direct predecessor')
            bindings.append({**expected, 'scope': previous['scope']})
    target = checked_target(literals, question, columns) if literals else {}
    bound_output = {**skill['results'][0], 'scope': scope}
    return ({**node, **labels(node), 'params': bindings, 'results': [bound_output]},
            [{'scope': scope, 'name': name, 'value': value} for name, value in target.items()])


def validate_and_bind(raw, expected_id, runtime_id, question, columns):
    try:
        graph = strict_json(raw)
        allowed = {'id', 'name', 'type', 'params', 'results', 'nodes', 'routes', 'strategies', 'models'} | LABELS
        result = {'name': 'result', 'type': 'String', 'notnull': True}
        if graph.keys() - allowed or (graph['id'], graph['name'], graph['type']) != (expected_id, 'DR_SPIDER_PLAN', 'flow'):
            raise ValueError('Incorrect flow ID, name, type or unexpected field')
        if (graph['params'] != [] or graph['results'] != [result] or type(graph['results'][0]['notnull']) is not bool
                or any(graph.get(k, []) != [] for k in ('models', 'strategies'))):
            raise ValueError('Invalid flow interface or nonempty models/strategies')
        if not isinstance(graph['nodes'], list) or not 2 <= len(graph['nodes']) <= 10 or not isinstance(graph['routes'], list):
            raise ValueError('Expected a bounded serial flow with 2 to 10 nodes')
        ordered = order_serial(graph['nodes'], graph['routes'])
        counts = Counter(node['reference'] for node in ordered)
        if sum(counts[ref] for ref in GENERATE) != 1 or counts['CD_EXECUTE'] != 1:
            raise ValueError('Require one SQL generator and one initial execution')
        if counts['CD_REVIEW'] != counts['CD_FINALIZE'] or counts['CD_REVIEW'] > 1:
            raise ValueError('Review requires one finalization and may run once')
        nodes, steps, literals = [], [], []
        for node in ordered:
            bound, constants = bind_node(node, nodes[-1]['results'][0] if nodes else None, runtime_id, question, columns)
            nodes.append(bound)
            literals.extend(constants)
            steps.append({'id': node['id'], 'reference': node['reference'], 'output': bound['results'][0],
                          'params': bound['params']})
        if plain_port(nodes[-1]['results'][0]) != result:
            raise ValueError('Terminal node must produce result')
        return BoundPlan({**graph, **labels(graph), 'id': runtime_id, 'nodes': nodes,
                          'results': nodes[-1]['results']}, steps, literals)
    except (AttributeError, IndexError, KeyError, TypeError) as error:
        raise ValueError(f'Malformed flow JSON: {error}') from error

def validate_recursive(raw, expected_id, runtime_id, question, columns, registry, *,
                       terminal, seed_id=None, seed_plan=None):
    """Bind an evolution plan against the verified engine catalog and expand its atomic trace."""
    try:
        graph = strict_json(raw)
        allowed = {'id', 'name', 'type', 'params', 'results', 'nodes', 'routes', 'strategies', 'models'} | LABELS
        result = {'name': terminal, 'type': 'String', 'notnull': True}
        if graph.keys() - allowed or (graph['id'], graph['name'], graph['type']) != (expected_id, 'DR_SPIDER_PLAN', 'flow'):
            raise ValueError('Incorrect flow ID, name, type or unexpected field')
        if (graph['params'] != [] or graph['results'] != [result] or graph['results'][0]['notnull'] is not True
                or any(graph.get(k, []) != [] for k in ('models', 'strategies'))):
            raise ValueError('Invalid evolution flow interface')
        if not isinstance(graph['nodes'], list) or not 2 <= len(graph['nodes']) <= 10 or not isinstance(graph['routes'], list):
            raise ValueError('Expected a bounded serial flow with 2 to 10 nodes')
        ordered = order_serial(graph['nodes'], graph['routes'])
        if seed_id and (ordered[0]['reference'] != seed_id or sum(n['reference'] == seed_id for n in ordered) != 1):
            raise ValueError('The first node must call the seeded composite exactly once')

        nodes, steps, literals = [], [], []
        for node in ordered:
            previous = nodes[-1]['results'][0] if nodes else None
            reference = node['reference']
            if node['type'] == 'event':
                bound, constants = bind_node(node, previous, runtime_id, question, columns)
                output = bound['results'][0]
                expanded = [{'id': node['id'], 'reference': reference, 'output': output, 'params': bound['params']}]
            else:
                skill = registry.get(reference)
                if node['type'] != 'flow' or skill is None or node.keys() - (
                        {'id', 'reference', 'type', 'params', 'results'} | LABELS):
                    raise ValueError('Nested flow is not in the verified engine Skill catalog')
                if skill['kind'] == 'atomic':
                    event = 'CD_' + reference.removeprefix('@course/SKILL_')
                    contract = SKILLS[event]
                    if (skill['params'], skill['results']) != (
                            [plain_port(p) for p in contract['params']], contract['results']):
                        raise ValueError('Registered atomic wrapper differs from its event contract')
                    bound, constants = bind_node({**node, 'type': 'event', 'reference': event},
                                                  previous, runtime_id, question, columns)
                    bound.update(type='flow', reference=reference)
                    expanded = [{'id': f'{node["id"]}/event', 'reference': event,
                                 'output': {**contract['results'][0], 'scope': reference},
                                 'params': [{**plain_port(p), 'scope': reference} for p in contract['params']],
                                 'expected_literals': {item['name']: item['value'] for item in constants}}]
                elif reference == seed_id and skill['kind'] == 'composite' and seed_plan:
                    if previous is not None or node['params'] != skill['params'] or node['params'] != []:
                        raise ValueError('The seeded composite accepts no flow parameters')
                    if node['results'] != skill['results'] or any(p['notnull'] is not True for p in node['results']):
                        raise ValueError('Nested output differs from the registered composite contract')
                    expected_result = [plain_port(p) for p in seed_plan['flow']['results']]
                    if skill['results'] != expected_result:
                        raise ValueError('Registered composite differs from the validated seed')
                    bound = {**node, **labels(node), 'results': [{**node['results'][0],
                             'scope': f'{runtime_id}/{node["id"]}'}]}
                    constants = seed_plan['literals']
                    expanded = [{**step, 'id': f'{node["id"]}/{step["id"]}'} for step in seed_plan['steps']]
                else:
                    raise ValueError('Composite reference is outside the current evolution lineage')
            nodes.append(bound)
            steps.extend(expanded)
            literals.extend(constants)

        counts = Counter(step['reference'] for step in steps)
        if sum(counts[ref] for ref in GENERATE) != 1 or counts['CD_EXECUTE'] != int(terminal == 'result'):
            raise ValueError('Require one SQL generator and the execution count for this evolution stage')
        if counts['CD_REVIEW'] != counts['CD_FINALIZE'] or counts['CD_REVIEW'] > int(terminal == 'result'):
            raise ValueError('Review and finalization must occur together, at most once in the extension')
        if terminal == 'sql' and not any(counts[ref] for ref in ('CD_LOOKUP', 'CD_SAMPLE', 'CD_SEMANTICS')):
            raise ValueError('The seed must use at least one evidence or semantic check')
        if plain_port(nodes[-1]['results'][0]) != result:
            raise ValueError(f'Terminal node must produce {terminal}')
        return BoundPlan({**graph, **labels(graph), 'id': runtime_id, 'nodes': nodes,
                          'results': nodes[-1]['results']}, steps, literals)
    except (AttributeError, IndexError, KeyError, TypeError) as error:
        raise ValueError(f'Malformed recursive flow JSON: {error}') from error
