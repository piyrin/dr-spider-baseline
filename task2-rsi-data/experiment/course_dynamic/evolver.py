"""AFlow/ADAS-inspired archive-guided UCT workflow architect and disjoint split builder for Route A."""

import json
import math
from pathlib import Path
import random

from course_dynamic.graph_plan import analyze_structure, validate_graph
from course_dynamic.nodes import unwrap
from course_dynamic.plan import strict_json

REFERENCES = [
    {
        'key': 'AFlow',
        'citation': 'Zhang et al., "AFlow: Automating Agentic Workflow Generation", ICLR 2025 (Oral), arXiv:2410.10762',
        'role': 'MCTS/UCT parent selection over executable workflow graphs with validation feedback and tree experience reflection.',
    },
    {
        'key': 'ADAS',
        'citation': 'Hu, Lu & Clune, "Automated Design of Agentic Systems", ICLR 2025, arXiv:2408.08435',
        'role': 'Archive-based Meta-Agent Search passing historical workflow designs and scores to avoid repeating failed mutations.',
    },
    {
        'key': 'Voyager',
        'citation': 'Wang et al., "Voyager: An Open-Ended Embodied Agent with Large Language Models", TMLR 2024, arXiv:2305.16291',
        'role': 'Growing compositional skill library registered in FlowEngine (addFlow + AUTO_RETRIEVE) for hierarchical reuse.',
    },
    {
        'key': 'CHESS',
        'citation': 'Talaei et al., "CHESS: Contextual Harnessing for Efficient SQL Synthesis", arXiv:2405.16755 (2024)',
        'role': 'Atomic Text-to-SQL decomposition into Information Retriever (lookup/sample), Schema Selector (ATOM_SCHEMA_LINK), Generator, and Unit Tester (ATOM_OUTPUT_CHECK).',
    },
    {
        'key': 'DIN-SQL',
        'citation': 'Pourreza & Rafiei, "DIN-SQL: Decomposed In-Context Learning of Text-to-SQL with Self-Correction", NeurIPS 2023',
        'role': 'Schema linking, decomposed SQL synthesis, and post-generation self-correction.',
    },
    {
        'key': 'Dr.Spider',
        'citation': 'Chang et al., "Dr.Spider: A Diagnostic Evaluation Benchmark towards Text-to-SQL Robustness", ICLR 2023',
        'role': '17-class diagnostic perturbation benchmark for Text-to-SQL robustness evaluation.',
    },
]

MINIMAL_SEED_FLOW = {
    'id': '@course/AUTO_FLOW_G0',
    'name': 'AUTO_FLOW_G0',
    'type': 'flow',
    'params': [],
    'results': [{'name': 'result', 'type': 'String', 'notnull': True}],
    'nodes': [
        {
            'id': 'init',
            'type': 'flow',
            'reference': '@course/ATOM_INIT',
            'params': [],
            'results': [{'name': 'state', 'type': 'String', 'notnull': True}],
        },
        {
            'id': 'generate',
            'type': 'flow',
            'reference': '@course/ATOM_GENERATE',
            'params': [{'name': 'state', 'type': 'String', 'notnull': True}],
            'results': [{'name': 'state', 'type': 'String', 'notnull': True}],
        },
        {
            'id': 'execute',
            'type': 'flow',
            'reference': '@course/ATOM_EXECUTE',
            'params': [{'name': 'state', 'type': 'String', 'notnull': True}],
            'results': [
                {'name': 'state', 'type': 'String', 'notnull': True},
                {'name': 'exec_ok', 'type': 'Integer', 'notnull': True},
                {'name': 'row_count', 'type': 'Integer', 'notnull': True},
            ],
        },
        {
            'id': 'emit',
            'type': 'flow',
            'reference': '@course/ATOM_EMIT',
            'params': [{'name': 'state', 'type': 'String', 'notnull': True}],
            'results': [{'name': 'result', 'type': 'String', 'notnull': True}],
        },
    ],
    'routes': [
        {'source': 'start', 'target': 'init', 'condition': 'true'},
        {'source': 'init', 'target': 'generate', 'condition': 'true'},
        {'source': 'generate', 'target': 'execute', 'condition': 'true'},
        {'source': 'execute', 'target': 'emit', 'condition': 'true'},
        {'source': 'emit', 'target': 'end', 'condition': 'true'},
    ],
}

ARCHITECT_SYSTEM = '''You are a workflow architect evolving an executable FlowEngine SQLite query graph bottom-up (AFlow/ADAS style).
You are given:
- parent_flow: the selected parent FlowEngine graph JSON from the UCT search archive.
- archive_summary: all previously explored workflow nodes and their dev scores (ADAS archive).
- parent_experience: prior mutations attempted from this parent_flow, including their rationale and gained/lost sample IDs (AFlow tree reflection). Do NOT repeat failed mutations!
- registry: currently registered atomic Skills (@course/ATOM_*) and accepted composite sub-flows (@course/AUTO_SUB_*).
- failure_traces: up to 4 anonymized runtime failure traces on parent_flow (question, schema, executed_skills, sql, execution_status, row_count, columns, rows_preview, error).

Available atomic capabilities include:
- @course/ATOM_INTENT (extract output columns, filter terms, aggregation, distinctness, ordering)
- @course/ATOM_SCHEMA_LINK (link question to exact schema tables, join keys, output & filter column candidates)
- @course/ATOM_LOOKUP (probe_hit: 1=match, 0=miss/skipped) and @course/ATOM_SAMPLE (column value sampling)
- @course/ATOM_GENERATE and @course/ATOM_EXECUTE (exec_ok, row_count)
- @course/ATOM_OUTPUT_CHECK (output_ok: 1=ok or iteration limit reached, 0=contract mismatch) and @course/ATOM_DIAGNOSE (needs_repair: 1/0)
- @course/ATOM_REPAIR (revise SQL using diagnosis/output-check feedback and evidence)

Rules for your output JSON:
1. Return ONLY a JSON object with keys: "rationale" (string), "sub_flow" (null or a FlowEngine sub-flow JSON), and "flow" (a FlowEngine top-level flow JSON).
2. If you add a multi-step or conditional/looping mechanism (e.g. adaptive lookup->sample fallback, or schema linking + grounding, or bounded output-check repair cycle), encapsulate it as a reusable composite "sub_flow" (id = target_subflow_id, params = [{"name":"state","type":"String","notnull":true}], results = [{"name":"state","type":"String","notnull":true}], cannot use @course/ATOM_INIT or @course/ATOM_EMIT), and invoke it as a node (type: "flow", reference: target_subflow_id) inside "flow". You may also reuse existing @course/AUTO_SUB_* entries already in registry!
3. "flow" must have id = target_flow_id, name = a short name, type = "flow", params = [], results = [{"name":"result","type":"String","notnull":true}], 2 to 12 nodes, start -> @course/ATOM_INIT, and terminal node -> @course/ATOM_EMIT -> end.
4. Every node must use type "flow", reference an ID in registry (or target_subflow_id if defined in sub_flow), and copy exact params/results from its contract with ONLY {name, type, notnull} (no scope, no defaultValue).
5. Every route must have {source, target, condition}. Unconditional edges use condition "true".
6. Conditional branches or bounded loops from a node with Integer outputs (probe_hit, exec_ok, row_count, needs_repair, output_ok) MUST branch on one Integer port using expressions like "probe_hit==0", "probe_hit==1", "output_ok==0", "output_ok==1", "needs_repair==1", "needs_repair==0", "exec_ok==0", "exec_ok==1", or "default", covering all possible integer values.
7. For bounded repair loops, route through @course/ATOM_OUTPUT_CHECK (output_ok==0 -> @course/ATOM_REPAIR -> @course/ATOM_EXECUTE -> @course/ATOM_OUTPUT_CHECK, output_ok==1 -> next node) or @course/ATOM_DIAGNOSE (needs_repair==1 -> @course/ATOM_REPAIR -> @course/ATOM_EXECUTE -> @course/ATOM_DIAGNOSE, needs_repair==0 -> next node), both of which enforce max_iterations.
8. Do NOT hardcode database-specific table names, column names, or SQL in the workflow structure.'''

ARCHITECT_SYSTEM_UNBIASED = '''You are a workflow architect evolving an executable FlowEngine SQLite query graph bottom-up from atomic skills.
You are given:
- parent_flow: the selected parent FlowEngine graph JSON from the UCT search archive.
- archive_summary: previously explored workflow nodes, their structural metrics, and dev scores.
- parent_experience: prior mutations attempted from this parent_flow and their gained/lost sample IDs. Avoid repeating failed mutations.
- registry: currently registered atomic Skills (@course/ATOM_*) with their descriptions and typed ports, plus any accepted composite sub-flows (@course/AUTO_SUB_*).
- failure_traces: up to 4 anonymized runtime failure traces on parent_flow (question, schema, executed_skills, sql, execution_status, row_count, columns, rows_preview, error).
- max_node_growth (when provided): maximum number of additional expanded atomic nodes allowed relative to parent_flow.

Rules for your output JSON:
1. Return ONLY a JSON object with keys: "rationale" (string), "sub_flow" (null or a FlowEngine sub-flow JSON), and "flow" (a FlowEngine top-level flow JSON).
2. You may encapsulate any multi-step subgraph as a reusable composite "sub_flow" (id = target_subflow_id, params = [{"name":"state","type":"String","notnull":true}], results = [{"name":"state","type":"String","notnull":true}], cannot use @course/ATOM_INIT or @course/ATOM_EMIT), and invoke it as a node (type: "flow", reference: target_subflow_id) inside "flow", or reuse existing @course/AUTO_SUB_* entries from registry.
3. "flow" must have id = target_flow_id, name = a short name, type = "flow", params = [], results = [{"name":"result","type":"String","notnull":true}], 2 to 12 nodes, start -> @course/ATOM_INIT, and terminal node -> @course/ATOM_EMIT -> end.
4. Every node must use type "flow", reference an ID in registry (or target_subflow_id if defined in sub_flow), and copy exact params/results from its contract with ONLY {name, type, notnull} (no scope, no defaultValue).
5. Every route must have {source, target, condition}. Unconditional edges use condition "true".
6. Conditional branches or bounded loops from a node with Integer output ports MUST branch on one Integer port using simple integer comparisons (e.g., "<port>==0", "<port>==1") or "default", covering all possible values. Any cycle MUST route through a node whose output port guarantees finite termination.
7. Respect max_node_growth when present: expand incrementally from parent_flow rather than rewriting the whole pipeline in one step. Total expanded atomic nodes in "flow" (counting atoms inside any referenced sub-flows) must not exceed parent_expanded_atoms + max_node_growth.
8. Do NOT hardcode database-specific table names, column names, or SQL in the workflow structure.'''


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def select_parent_uct(archive, exploration=0.35):
    """Select an archive node to expand via UCT (AFlow-style exploration/exploitation balance)."""
    if not archive:
        raise ValueError('Archive must contain at least one seed node')
    candidates = [node for node in archive if node['dev_eval']['passed'] < node['dev_eval']['total']]
    if not candidates:
        candidates = list(archive)
    total_visits = sum(max(1, int(node.get('visits', 1))) for node in archive)

    def uct_key(node):
        ex = node['dev_eval']['passed'] / max(1, node['dev_eval']['total'])
        visits = max(1, int(node.get('visits', 1)))
        score = ex + exploration * math.sqrt(math.log(total_visits + 1) / visits)
        return (-score, -ex, node['node_id'])

    return min(candidates, key=uct_key)


def summarize_archive(archive, parent_node):
    """Build ADAS-style archive overview and AFlow-style parent mutation reflection log."""
    summary = []
    for node in archive:
        m = node['structure_metrics']
        summary.append({
            'node_id': node['node_id'],
            'parent_id': node.get('parent_id'),
            'flow_id': node['flow_id'],
            'dev_passed': node['dev_eval']['passed'],
            'dev_total': node['dev_eval']['total'],
            'visits': node.get('visits', 1),
            'nesting_depth': m['nesting_depth'],
            'has_branching': m['has_branching'],
            'has_loop': m['has_loop'],
            'top_level_refs': m['top_level_refs'],
            'reused_subflows': m['reused_subflows'],
            'conditions': m['conditions'],
        })
    return summary, list(parent_node.get('children_log', []))


def propose_next_generation(
    ask,
    parent_node,
    archive,
    registry_list,
    accepted_subflows,
    failure_traces,
    generation,
    attempt,
    *,
    unbiased=False,
    max_node_growth=None,
):
    """Ask the LLM Architect for an incremental structural upgrade conditioned on UCT parent + archive reflection."""
    target_subflow_id = f'@course/AUTO_SUB_G{generation}_P{attempt}'
    target_flow_id = f'@course/AUTO_FLOW_G{generation}_P{attempt}'
    base_registry = {item['id']: item for item in registry_list}
    archive_summary, parent_experience = summarize_archive(archive, parent_node)
    parent_expanded = len(parent_node['structure_metrics']['expanded_atom_refs'])
    payload = {
        'generation': generation,
        'attempt': attempt,
        'target_subflow_id': target_subflow_id,
        'target_flow_id': target_flow_id,
        'parent_node_id': parent_node['node_id'],
        'parent_expanded_atoms': parent_expanded,
        'parent_flow': parent_node['flow'],
        'archive_summary': archive_summary,
        'parent_experience': parent_experience,
        'registry': registry_list,
        'failure_traces': failure_traces[:4],
    }
    if max_node_growth is not None:
        payload['max_node_growth'] = max_node_growth
    system_prompt = ARCHITECT_SYSTEM_UNBIASED if unbiased else ARCHITECT_SYSTEM
    issue = ''
    for repair_try in range(4):
        prompt = _encode(payload) if not issue else _encode(payload) + '\nValidation error from previous proposal (fix and return full JSON):\n' + issue
        raw = ask(f'architect_g{generation}_p{attempt}_try{repair_try + 1}', system_prompt, prompt)
        try:
            proposal = strict_json(unwrap(raw, 'json'))
            if not isinstance(proposal, dict) or not {'rationale', 'sub_flow', 'flow'} <= proposal.keys():
                raise ValueError('Architect output must contain rationale, sub_flow, and flow')
            sub_spec = proposal['sub_flow']
            candidate_registry = dict(base_registry)
            validated_sub = None
            if sub_spec is not None:
                validated_sub = validate_graph(sub_spec, target_subflow_id, base_registry, kind='subflow')
                candidate_registry[target_subflow_id] = {
                    'id': target_subflow_id,
                    'kind': 'composite',
                    'description': validated_sub.get('description', 'Composite evolved sub-flow.'),
                    'params': validated_sub['params'],
                    'results': validated_sub['results'],
                }
            validated_flow = validate_graph(proposal['flow'], target_flow_id, candidate_registry, kind='flow')
            sub_defs = dict(accepted_subflows)
            if validated_sub is not None:
                sub_defs[target_subflow_id] = validated_sub
            metrics = analyze_structure(validated_flow, sub_defs)
            if max_node_growth is not None:
                cand_expanded = len(metrics['expanded_atom_refs'])
                if cand_expanded > parent_expanded + max_node_growth:
                    raise ValueError(
                        f'Expanded atomic node count {cand_expanded} exceeds incremental budget '
                        f'{parent_expanded + max_node_growth} (parent={parent_expanded}, max_node_growth={max_node_growth})'
                    )
            return {
                'rationale': str(proposal['rationale']),
                'sub_flow': validated_sub,
                'flow': validated_flow,
                'structure_metrics': metrics,
                'raw': raw,
            }
        except (ValueError, KeyError, TypeError) as error:
            issue = str(error)
    raise ValueError(f'Architect failed graph validation after retries: {issue}')


def select_disjoint_splits(public_samples_path, repair_87_path, stratified_85_path, *, dev_size=16, test_size=48, split_seed=0):
    """Build strictly original_id-disjoint evo-dev and evo-test post splits covering all 17 perturbation classes."""
    public_samples = json.loads(Path(public_samples_path).read_text(encoding='utf-8'))
    repair_rows = json.loads(Path(repair_87_path).read_text(encoding='utf-8'))['selection']
    strat_rows = json.loads(Path(stratified_85_path).read_text(encoding='utf-8'))['selection']

    by_cat = {}
    for row in repair_rows:
        post_id = row['samples']['post']
        if post_id not in public_samples:
            continue
        cat = row.get('known_category') or 'uncategorized'
        by_cat.setdefault(cat, []).append(row)

    rng = random.Random(split_seed) if split_seed != 0 else None
    if rng is not None:
        for cat in sorted(by_cat):
            rng.shuffle(by_cat[cat])
        repair_candidates = list(repair_rows)
        rng.shuffle(repair_candidates)
    else:
        repair_candidates = repair_rows

    dev = []
    used_originals = set()
    used_samples = set()
    ordered_cats = sorted(by_cat, key=lambda c: (-len(by_cat[c]), c))
    while len(dev) < dev_size:
        progressed = False
        for cat in ordered_cats:
            if len(dev) >= dev_size:
                break
            for row in by_cat[cat]:
                oid = str(row['original_id'])
                sid = row['samples']['post']
                if oid not in used_originals and sid not in used_samples:
                    used_originals.add(oid)
                    used_samples.add(sid)
                    dev.append({
                        'sample_id': sid,
                        'original_id': oid,
                        'perturbation': row['perturbation'],
                        'source_suite': 'repair-87',
                    })
                    progressed = True
                    break
        if not progressed:
            break

    if len(dev) != dev_size:
        raise ValueError(f'Could only collect {len(dev)} dev samples (expected {dev_size})')

    test = []
    repair_target = test_size // 2
    for row in repair_candidates:
        if len(test) >= repair_target:
            break
        oid = str(row['original_id'])
        sid = row['samples']['post']
        if sid in public_samples and oid not in used_originals and sid not in used_samples:
            used_originals.add(oid)
            used_samples.add(sid)
            test.append({
                'sample_id': sid,
                'original_id': oid,
                'perturbation': row['perturbation'],
                'source_suite': 'repair-87',
            })

    strat_by_pert = {}
    for row in strat_rows:
        if row['samples']['post'] in public_samples:
            strat_by_pert.setdefault(row['perturbation'], []).append(row)
    ordered_perts = sorted(strat_by_pert)
    if rng is not None:
        for pert in ordered_perts:
            rng.shuffle(strat_by_pert[pert])
    while len(test) < test_size:
        progressed = False
        for pert in ordered_perts:
            if len(test) >= test_size:
                break
            for row in strat_by_pert[pert]:
                oid = str(row['original_id'])
                sid = row['samples']['post']
                if oid not in used_originals and sid not in used_samples:
                    used_originals.add(oid)
                    used_samples.add(sid)
                    test.append({
                        'sample_id': sid,
                        'original_id': oid,
                        'perturbation': pert,
                        'source_suite': 'stratified-85',
                    })
                    progressed = True
                    break
        if not progressed:
            break

    if len(test) != test_size:
        raise ValueError(f'Could only collect {len(test)} test samples (expected {test_size})')

    dev_oids = {row['original_id'] for row in dev}
    test_oids = {row['original_id'] for row in test}
    assert dev_oids.isdisjoint(test_oids), 'evo-dev and evo-test must be strictly original_id-disjoint'
    assert len(dev_oids) == len(dev) and len(test_oids) == len(test), 'Duplicate original_id within split'
    return {'dev': dev, 'test': test}
