"""Validate dynamic FlowEngine graphs with JEXL branches, bounded loops, and nested sub-flows."""

from collections import deque
import json
from pathlib import Path
import re

from course_dynamic.plan import IDENTIFIER, LABELS, strict_json

ATOMIC_CATALOG_PATH = Path(__file__).resolve().parent.parent / 'spring/dynamic/resources/course-dynamic/atomic-skills.json'
ATOMIC_CATALOG = json.loads(ATOMIC_CATALOG_PATH.read_text(encoding='utf-8'))
ATOM_SKILLS = {skill['id']: skill for skill in ATOMIC_CATALOG['skills']}

SUBFLOW_ID_RE = re.compile(r'@course/AUTO_SUB_[A-Za-z0-9_-]{1,48}')
FLOW_ID_RE = re.compile(r'@course/AUTO_FLOW_[A-Za-z0-9_-]{1,48}')
COND_RE = re.compile(r'^(default|([a-z_]+)\s*(==|!=|>=|<=|>|<)\s*(-?\d+))$')

BINARY_PORTS = {'probe_hit', 'need_probe', 'exec_ok', 'needs_repair', 'output_ok'}
DOMAIN_SAMPLES = {
    'probe_hit': (0, 1),
    'need_probe': (0, 1),
    'exec_ok': (0, 1),
    'needs_repair': (0, 1),
    'output_ok': (0, 1),
    'row_count': (0, 1, 2, 10),
}


def _plain_ports(ports):
    if not isinstance(ports, list):
        raise ValueError('Ports must be a JSON array')
    cleaned = []
    for port in ports:
        if not isinstance(port, dict) or set(port.keys()) != {'name', 'type', 'notnull'}:
            raise ValueError('Each port must contain exactly name, type, and notnull (no scope or defaultValue)')
        if not isinstance(port['name'], str) or port['type'] not in ('String', 'Integer') or type(port['notnull']) is not bool:
            raise ValueError('Invalid port field types')
        cleaned.append({'name': port['name'], 'type': port['type'], 'notnull': port['notnull']})
    return cleaned


def _port_set(ports):
    return {(p['name'], p['type'], p['notnull']) for p in ports}


def _eval_cond(expr, var_name, value):
    match = COND_RE.fullmatch(expr.strip())
    if not match or match[1] == 'default':
        return False
    _, ident, op, rhs_str = match.groups()
    if ident != var_name:
        return False
    rhs = int(rhs_str)
    if op == '==':
        return value == rhs
    if op == '!=':
        return value != rhs
    if op == '>=':
        return value >= rhs
    if op == '<=':
        return value <= rhs
    if op == '>':
        return value > rhs
    return value < rhs


def _validate_node_routes(node_id, outgoing, int_results):
    if not outgoing:
        raise ValueError(f'Node {node_id} has no outgoing routes')
    if len(outgoing) == 1:
        if outgoing[0]['condition'] != 'true':
            raise ValueError(f'Single outgoing route from {node_id} must use condition "true"')
        return
    has_default = False
    referenced_vars = set()
    exprs = []
    for edge in outgoing:
        cond = edge['condition'].strip()
        match = COND_RE.fullmatch(cond)
        if not match:
            raise ValueError(f'Unsupported route condition on {node_id}: {edge["condition"]}')
        if match[1] == 'default':
            if has_default:
                raise ValueError(f'Multiple default routes on {node_id}')
            has_default = True
        else:
            var_name = match[2]
            if var_name not in int_results:
                raise ValueError(f'Condition variable {var_name!r} is not an Integer result of node {node_id}')
            referenced_vars.add(var_name)
            exprs.append(cond)
    if len(referenced_vars) != 1:
        raise ValueError(f'Conditional routes on {node_id} must branch on exactly one Integer port')
    var_name = next(iter(referenced_vars))
    if not has_default:
        samples = DOMAIN_SAMPLES.get(var_name, (0, 1))
        for val in samples:
            if not any(_eval_cond(expr, var_name, val) for expr in exprs):
                raise ValueError(f'Conditional routes on {node_id} do not cover {var_name}={val} and lack a default branch')


def validate_graph(raw, expected_id, registry, *, kind):
    """Validate and normalize a Route A flow or composite sub-flow for FlowEngine.addFlow."""
    graph = strict_json(raw) if isinstance(raw, str) else raw
    if not isinstance(graph, dict):
        raise ValueError('Flow specification must be a JSON object')
    allowed = {'id', 'name', 'type', 'params', 'results', 'nodes', 'routes', 'strategies', 'models'} | LABELS
    if graph.keys() - allowed:
        raise ValueError(f'Unexpected top-level fields: {sorted(graph.keys() - allowed)}')
    if any(graph.get(k, []) != [] for k in ('strategies', 'models')):
        raise ValueError('strategies and models must be empty')
    if graph.get('type') != 'flow' or graph.get('id') != expected_id:
        raise ValueError('Flow type must be "flow" and id must match expected_id')
    if not isinstance(graph.get('name'), str) or not graph['name'].strip():
        raise ValueError('Flow name must be a non-empty string')

    if kind == 'subflow':
        if not SUBFLOW_ID_RE.fullmatch(expected_id):
            raise ValueError(f'Invalid subflow ID: {expected_id}')
        expected_params = [{'name': 'state', 'type': 'String', 'notnull': True}]
        expected_results = [{'name': 'state', 'type': 'String', 'notnull': True}]
    elif kind == 'flow':
        if not FLOW_ID_RE.fullmatch(expected_id):
            raise ValueError(f'Invalid flow ID: {expected_id}')
        expected_params = []
        expected_results = [{'name': 'result', 'type': 'String', 'notnull': True}]
    else:
        raise ValueError(f'Unknown validation kind: {kind}')

    if _plain_ports(graph.get('params')) != expected_params or _plain_ports(graph.get('results')) != expected_results:
        raise ValueError(f'Flow params/results do not match {kind} interface')

    nodes = graph.get('nodes')
    routes = graph.get('routes')
    if not isinstance(nodes, list) or not 2 <= len(nodes) <= 15 or not isinstance(routes, list):
        raise ValueError('Expected 2 to 15 nodes and a routes array')

    by_id = {}
    normalized_nodes = []
    for node in nodes:
        if not isinstance(node, dict) or (node.keys() - ({'id', 'type', 'reference', 'params', 'results'} | LABELS)):
            raise ValueError('Invalid node fields')
        nid = node.get('id')
        if not isinstance(nid, str) or not IDENTIFIER.fullmatch(nid) or nid in {'start', 'end'} or nid in by_id:
            raise ValueError(f'Invalid or duplicate node id: {nid!r}')
        if node.get('type') != 'flow':
            raise ValueError('All Route A nodes must have type "flow"')
        ref = node.get('reference')
        if ref not in registry:
            raise ValueError(f'Unknown or unregistered skill reference: {ref!r}')
        if kind == 'subflow' and ref in {'@course/ATOM_INIT', '@course/ATOM_EMIT'}:
            raise ValueError(f'{ref} cannot appear inside a state->state sub-flow')
        skill = registry[ref]
        n_params = _plain_ports(node.get('params'))
        n_results = _plain_ports(node.get('results'))
        if n_params != _plain_ports(skill['params']) or n_results != _plain_ports(skill['results']):
            raise ValueError(f'Node {nid} ports do not match registered skill {ref}')
        for key in LABELS & node.keys():
            if not isinstance(node[key], str) or len(node[key]) > 300:
                raise ValueError(f'Invalid node {key}')
        norm = {
            'id': nid,
            'type': 'flow',
            'reference': ref,
            'params': n_params,
            'results': n_results,
            **{key: node[key] for key in LABELS & node.keys()},
        }
        by_id[nid] = norm
        normalized_nodes.append(norm)

    normalized_routes = []
    seen_edges = set()
    outgoing = {'start': []}
    incoming = {nid: [] for nid in by_id}
    incoming['end'] = []
    for nid in by_id:
        outgoing[nid] = []

    for edge in routes:
        if not isinstance(edge, dict) or set(edge.keys()) != {'source', 'target', 'condition'}:
            raise ValueError('Each route must have exactly source, target, and condition')
        src, dst, cond = edge['source'], edge['target'], edge['condition']
        if not isinstance(src, str) or not isinstance(dst, str) or not isinstance(cond, str) or not cond.strip():
            raise ValueError('Invalid route endpoints or condition')
        if src == 'end' or dst == 'start' or src == dst:
            raise ValueError(f'Illegal route endpoint or self-loop: {src} -> {dst}')
        if src not in outgoing or dst not in incoming:
            raise ValueError(f'Unknown route endpoint: {src} -> {dst}')
        key = (src, dst, cond.strip())
        if key in seen_edges:
            raise ValueError(f'Duplicate route: {key}')
        seen_edges.add(key)
        clean_edge = {'source': src, 'target': dst, 'condition': cond.strip()}
        normalized_routes.append(clean_edge)
        outgoing[src].append(clean_edge)
        incoming[dst].append(clean_edge)

    if len(outgoing['start']) != 1 or outgoing['start'][0]['condition'] != 'true':
        raise ValueError('start must have exactly one unconditional route')

    for src in by_id:
        int_results = {p['name'] for p in by_id[src]['results'] if p['type'] == 'Integer'}
        _validate_node_routes(src, outgoing[src], int_results)

    # Dataflow check along every edge.
    for edge in normalized_routes:
        src, dst = edge['source'], edge['target']
        if src == 'start':
            target_params = by_id[dst]['params']
            if kind == 'flow' and target_params != []:
                raise ValueError('Entry node after start in top-level flow must take no params (@course/ATOM_INIT)')
            if kind == 'subflow' and target_params != expected_params:
                raise ValueError('Entry node after start in subflow must accept state')
        elif dst == 'end':
            src_results = _port_set(by_id[src]['results'])
            if not _port_set(expected_results) <= src_results:
                raise ValueError(f'Terminal node {src} does not produce required flow results')
        else:
            src_results = _port_set(by_id[src]['results'])
            dst_params = by_id[dst]['params']
            if not dst_params or not _port_set(dst_params) <= src_results:
                raise ValueError(f'Incompatible dataflow on edge {src} -> {dst}')

    # Forward reachability from start and reverse reachability from end.
    reachable = {'start'}
    queue = deque(['start'])
    while queue:
        cur = queue.popleft()
        if cur == 'end':
            continue
        for edge in outgoing[cur]:
            if edge['target'] not in reachable:
                reachable.add(edge['target'])
                queue.append(edge['target'])
    if reachable != ({'start', 'end'} | set(by_id)):
        raise ValueError('Graph has unreachable nodes or cannot reach end')

    can_finish = {'end'}
    rqueue = deque(['end'])
    while rqueue:
        cur = rqueue.popleft()
        if cur == 'start':
            continue
        for edge in incoming[cur]:
            if edge['source'] not in can_finish:
                can_finish.add(edge['source'])
                rqueue.append(edge['source'])
    if can_finish != ({'start', 'end'} | set(by_id)):
        raise ValueError('Graph has dead-end nodes that cannot reach end')

    for key in LABELS & graph.keys():
        if not isinstance(graph[key], str) or len(graph[key]) > 300:
            raise ValueError(f'Invalid flow {key}')

    return {
        'id': expected_id,
        'name': graph['name'],
        'type': 'flow',
        'params': expected_params,
        'results': expected_results,
        'nodes': normalized_nodes,
        'routes': normalized_routes,
        **{key: graph[key] for key in LABELS & graph.keys()},
    }


def _has_cycle(routes):
    adj = {}
    for edge in routes:
        adj.setdefault(edge['source'], []).append(edge['target'])
    state = {}

    def dfs(node):
        state[node] = 1
        for nxt in adj.get(node, ()):
            if state.get(nxt) == 1:
                return True
            if state.get(nxt) is None and dfs(nxt):
                return True
        state[node] = 2
        return False

    return dfs('start')


def analyze_structure(flow, subflow_defs=None):
    """Summarize structural properties (nesting depth, atoms, branches, loops) of a Route A flow."""
    subflow_defs = subflow_defs or {}
    expanded_atoms = []
    reused_subflows = []
    conditions = []
    has_branching = False
    has_loop = _has_cycle(flow['routes'])
    max_depth = 1

    def walk(current_flow, depth, seen):
        nonlocal has_branching, has_loop, max_depth
        max_depth = max(max_depth, depth)
        out_counts = {}
        for edge in current_flow['routes']:
            out_counts[edge['source']] = out_counts.get(edge['source'], 0) + 1
            if edge['condition'] != 'true':
                conditions.append(edge['condition'])
        if any(c > 1 for c in out_counts.values()):
            has_branching = True
        if _has_cycle(current_flow['routes']):
            has_loop = True
        for node in current_flow['nodes']:
            ref = node['reference']
            if ref.startswith('@course/ATOM_'):
                expanded_atoms.append(ref)
            elif ref in subflow_defs:
                reused_subflows.append(ref)
                if ref not in seen:
                    walk(subflow_defs[ref], depth + 1, seen | {ref})

    walk(flow, 1, {flow['id']})
    return {
        'flow_id': flow['id'],
        'top_level_node_count': len(flow['nodes']),
        'top_level_refs': [node['reference'] for node in flow['nodes']],
        'expanded_atom_refs': expanded_atoms,
        'unique_atoms': sorted(set(expanded_atoms)),
        'reused_subflows': reused_subflows,
        'nesting_depth': max_depth,
        'has_branching': has_branching,
        'has_loop': has_loop,
        'conditions': conditions,
    }
