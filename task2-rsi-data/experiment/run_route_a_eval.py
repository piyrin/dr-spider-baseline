"""Unified evaluator for Route A full-scale dev-disjoint and multi-arm ablation experiments."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys
from threading import Lock
import time

from course_dynamic.evolver import MINIMAL_SEED_FLOW, REFERENCES
from course_dynamic.graph_plan import ATOM_SKILLS, analyze_structure, validate_graph
from course_dynamic.worker import EXPERIMENT, ROOT, digest, save, stamp
from run_bottom_up_evo import (
    _check_provider_fatal,
    _llm_endpoint,
    _offline_score,
    exact_mcnemar_p,
    paired_bootstrap_ci_pp,
)
from run_course_dynamic import ENTRY, backend_jar, load, request, serve

DEFAULT_SOURCE_RUN = ROOT / 'runs/course-dynamic/route-a-scaled-20261206'
REPAIR_87_PATH = ROOT / 'results/task3/retrieval-eval/repair-87.json'
STRATIFIED_85_PATH = ROOT / 'results/task3/retrieval-eval/stratified-85.json'
HISTORICAL_PRIMARY_PATH = ROOT / 'results/task3/retrieval-eval/primary/offline-ex.json'


def _port_copy(ports):
    return [{'name': p['name'], 'type': p['type'], 'notnull': p['notnull']} for p in ports]


def _flow_node(node_id, reference, registry):
    spec = registry[reference]
    return {
        'id': node_id,
        'type': 'flow',
        'reference': reference,
        'params': _port_copy(spec['params']),
        'results': _port_copy(spec['results']),
    }


def _runtime_activations(scores):
    seqs = [s.get('skill_sequence', []) for s in scores]
    steps = [s.get('step_count', 0) for s in scores]
    return {
        'atom_intent': sum(1 for s in seqs if '@course/ATOM_INTENT' in s),
        'atom_schema_link': sum(1 for s in seqs if '@course/ATOM_SCHEMA_LINK' in s),
        'atom_lookup': sum(1 for s in seqs if '@course/ATOM_LOOKUP' in s),
        'atom_sample': sum(1 for s in seqs if '@course/ATOM_SAMPLE' in s),
        'atom_ground_check': sum(1 for s in seqs if '@course/ATOM_GROUND_CHECK' in s),
        'atom_semantic_align': sum(1 for s in seqs if '@course/ATOM_SEMANTIC_ALIGN' in s),
        'atom_output_check': sum(1 for s in seqs if '@course/ATOM_OUTPUT_CHECK' in s),
        'atom_diagnose': sum(1 for s in seqs if '@course/ATOM_DIAGNOSE' in s),
        'atom_repair': sum(1 for s in seqs if '@course/ATOM_REPAIR' in s),
        'multi_probe_loops': sum(1 for s in seqs if s.count('@course/ATOM_SAMPLE') >= 2),
        'multi_iteration_repairs': sum(1 for s in seqs if s.count('@course/ATOM_REPAIR') >= 1),
        'mean_steps': round(sum(steps) / len(steps), 2) if steps else 0.0,
    }


def paired_stats(base_vec, cand_vec):
    """Compute paired EX comparison (cand vs base) with exact McNemar p and 95% bootstrap CI."""
    n = len(base_vec)
    base_pass = sum(1 for x in base_vec if x)
    cand_pass = sum(1 for x in cand_vec if x)
    w2r = sum(1 for b, c in zip(base_vec, cand_vec) if not b and c)
    r2w = sum(1 for b, c in zip(base_vec, cand_vec) if b and not c)
    return {
        'n': n,
        'base_passed': base_pass,
        'cand_passed': cand_pass,
        'base_ex': round(base_pass / n, 4) if n else 0.0,
        'cand_ex': round(cand_pass / n, 4) if n else 0.0,
        'delta_passed': cand_pass - base_pass,
        'delta_pp': round(((cand_pass - base_pass) / n) * 100.0, 2) if n else 0.0,
        'wrong_to_right': w2r,
        'right_to_wrong': r2w,
        'paired_bootstrap_95_ci_pp': paired_bootstrap_ci_pp(base_vec, cand_vec),
        'exact_mcnemar_p': exact_mcnemar_p(w2r, r2w),
    }


def load_ablation_specs(history_path):
    """Load accepted archive workflows and construct validated grounding-only & verify-only ablations."""
    history = load(history_path)
    accepted_subflows = deepcopy(history.get('accepted_subflows', {}))
    registry = dict(ATOM_SKILLS)
    for sub_id, sub_spec in accepted_subflows.items():
        validate_graph(sub_spec, sub_id, ATOM_SKILLS, kind='subflow')
        registry[sub_id] = {
            'id': sub_id,
            'kind': 'composite',
            'params': _port_copy(sub_spec['params']),
            'results': _port_copy(sub_spec['results']),
        }

    archive_by_id = {node['node_id']: deepcopy(node['flow']) for node in history.get('archive', [])}
    ground_sub = '@course/AUTO_SUB_G2_P1' if '@course/AUTO_SUB_G2_P1' in registry else '@course/AUTO_SUB_G1_P1'
    if ground_sub not in registry:
        raise ValueError('No grounding sub-flow found in accepted_subflows for G_GROUND_ONLY')

    ground_only = {
        'id': '@course/AUTO_FLOW_ABL_GROUND',
        'name': 'ABL_GROUND_ONLY',
        'type': 'flow',
        'params': [],
        'results': [{'name': 'result', 'type': 'String', 'notnull': True}],
        'nodes': [
            _flow_node('init', '@course/ATOM_INIT', registry),
            _flow_node('ground', ground_sub, registry),
            _flow_node('generate', '@course/ATOM_GENERATE', registry),
            _flow_node('execute', '@course/ATOM_EXECUTE', registry),
            _flow_node('emit', '@course/ATOM_EMIT', registry),
        ],
        'routes': [
            {'source': 'start', 'target': 'init', 'condition': 'true'},
            {'source': 'init', 'target': 'ground', 'condition': 'true'},
            {'source': 'ground', 'target': 'generate', 'condition': 'true'},
            {'source': 'generate', 'target': 'execute', 'condition': 'true'},
            {'source': 'execute', 'target': 'emit', 'condition': 'true'},
            {'source': 'emit', 'target': 'end', 'condition': 'true'},
        ],
    }

    if '@course/AUTO_SUB_G3_P2' in registry:
        exec_node = _flow_node('empty_check', '@course/AUTO_SUB_G3_P2', registry)
        exec_id = 'empty_check'
    else:
        exec_node = _flow_node('exec_init', '@course/ATOM_EXECUTE', registry)
        exec_id = 'exec_init'

    verify_only = {
        'id': '@course/AUTO_FLOW_ABL_VERIFY',
        'name': 'ABL_VERIFY_ONLY',
        'type': 'flow',
        'params': [],
        'results': [{'name': 'result', 'type': 'String', 'notnull': True}],
        'nodes': [
            _flow_node('init', '@course/ATOM_INIT', registry),
            _flow_node('generate', '@course/ATOM_GENERATE', registry),
            exec_node,
            _flow_node('check', '@course/ATOM_OUTPUT_CHECK', registry),
            _flow_node('repair', '@course/ATOM_REPAIR', registry),
            _flow_node('execute', '@course/ATOM_EXECUTE', registry),
            _flow_node('emit', '@course/ATOM_EMIT', registry),
        ],
        'routes': [
            {'source': 'start', 'target': 'init', 'condition': 'true'},
            {'source': 'init', 'target': 'generate', 'condition': 'true'},
            {'source': 'generate', 'target': exec_id, 'condition': 'true'},
            {'source': 'empty_check' if exec_id == 'empty_check' else 'exec_init', 'target': 'check', 'condition': 'true'},
            {'source': 'check', 'target': 'repair', 'condition': 'output_ok==0'},
            {'source': 'check', 'target': 'emit', 'condition': 'output_ok==1'},
            {'source': 'check', 'target': 'emit', 'condition': 'default'},
            {'source': 'repair', 'target': 'execute', 'condition': 'true'},
            {'source': 'execute', 'target': 'check', 'condition': 'true'},
            {'source': 'emit', 'target': 'end', 'condition': 'true'},
        ],
    }

    arms = {'G0': deepcopy(archive_by_id.get('G0', MINIMAL_SEED_FLOW))}
    arms['G_GROUND_ONLY'] = validate_graph(ground_only, ground_only['id'], registry, kind='flow')
    arms['G_VERIFY_ONLY'] = validate_graph(verify_only, verify_only['id'], registry, kind='flow')
    for key in ('G1_P1', 'G2_P1', 'G3_P2'):
        if key in archive_by_id:
            arms[key] = validate_graph(archive_by_id[key], archive_by_id[key]['id'], registry, kind='flow')
    if 'G3_P2' not in arms:
        best = deepcopy(history['best_flow'])
        arms['BEST'] = validate_graph(best, best['id'], registry, kind='flow')

    for arm_key, flow_spec in list(arms.items()):
        arms[arm_key] = validate_graph(flow_spec, flow_spec['id'], registry, kind='flow')
    metrics = {arm_key: analyze_structure(flow_spec, accepted_subflows) for arm_key, flow_spec in arms.items()}
    return {'subflows': accepted_subflows, 'arms': arms, 'structure_metrics': metrics}


def load_best_spec(history_path, *, flow_id_override=None, subflow_prefix=None):
    """Load only best_flow and accepted_subflows (without requiring ablation-specific subflows)."""
    history = load(history_path)
    raw_subs = deepcopy(history.get('accepted_subflows', {}))
    id_map = {}
    if subflow_prefix:
        id_map = {old_id: f'@course/AUTO_SUB_{subflow_prefix}_{i + 1}' for i, old_id in enumerate(raw_subs)}

    def remap_graph(graph):
        for node in graph.get('nodes', []):
            if node.get('reference') in id_map:
                node['reference'] = id_map[node['reference']]
        return graph

    accepted_subflows = {}
    registry = dict(ATOM_SKILLS)
    for old_id, sub_spec in raw_subs.items():
        new_id = id_map.get(old_id, old_id)
        sub_copy = remap_graph(deepcopy(sub_spec))
        sub_copy['id'] = new_id
        validate_graph(sub_copy, new_id, registry, kind='subflow')
        accepted_subflows[new_id] = sub_copy
        registry[new_id] = {
            'id': new_id,
            'kind': 'composite',
            'params': _port_copy(sub_copy['params']),
            'results': _port_copy(sub_copy['results']),
        }

    best = remap_graph(deepcopy(history['best_flow']))
    if flow_id_override:
        best['id'] = flow_id_override
    best_validated = validate_graph(best, best['id'], registry, kind='flow')
    g0_validated = validate_graph(deepcopy(MINIMAL_SEED_FLOW), MINIMAL_SEED_FLOW['id'], ATOM_SKILLS, kind='flow')
    return {
        'subflows': accepted_subflows,
        'g0': g0_validated,
        'best': best_validated,
        'structure_metrics': {
            'g0': analyze_structure(g0_validated, {}),
            'best': analyze_structure(best_validated, accepted_subflows),
        },
    }


def build_full_disjoint_dataset(
    source_run,
    public_samples_path,
    repair_87_path,
    stratified_85_path,
    *,
    sides='both',
    limit=None,
    perturbations=None,
    extra_dev_runs=(),
):
    """Build strictly dev-disjoint repair-87 and stratified-85 pairs with deduplicated unique sample executions."""
    public_samples = load(public_samples_path)
    dev_oids = {str(r['original_id']) for r in load(source_run / 'splits.json')['dev']}
    for other_run in extra_dev_runs:
        dev_oids |= {str(r['original_id']) for r in load(other_run / 'splits.json')['dev']}
    pert_filter = set(perturbations) if perturbations else None

    suite_files = (('repair-87', repair_87_path), ('stratified-85', stratified_85_path))
    suite_pairs = {}
    unique_pairs = {}

    for suite_name, path in suite_files:
        rows = load(path)['selection']
        collected = []
        for row in rows:
            oid = str(row['original_id'])
            pre_id = row['samples']['pre']
            post_id = row['samples']['post']
            if pert_filter is not None and row['perturbation'] not in pert_filter:
                continue
            if oid in dev_oids:
                continue
            if pre_id not in public_samples or post_id not in public_samples:
                continue
            pair_rec = {
                'pair_id': f'{suite_name}:{row["pair_id"]}',
                'row_id': row['pair_id'],
                'suite': suite_name,
                'original_id': oid,
                'perturbation': row['perturbation'],
                'pre_id': pre_id,
                'post_id': post_id,
            }
            collected.append(pair_rec)
            key = (pre_id, post_id)
            if key not in unique_pairs:
                unique_pairs[key] = {
                    'original_id': oid,
                    'perturbation': row['perturbation'],
                    'suites': [suite_name],
                    'pre_id': pre_id,
                    'post_id': post_id,
                }
            elif suite_name not in unique_pairs[key]['suites']:
                unique_pairs[key]['suites'].append(suite_name)
        suite_pairs[suite_name] = collected

    ordered_unique_pairs = list(unique_pairs.values())
    if limit is not None:
        max_pairs = max(1, limit // 2) if sides == 'both' else max(1, limit)
        ordered_unique_pairs = ordered_unique_pairs[:max_pairs]
        kept_keys = {(p['pre_id'], p['post_id']) for p in ordered_unique_pairs}
        for suite_name in suite_pairs:
            suite_pairs[suite_name] = [p for p in suite_pairs[suite_name] if (p['pre_id'], p['post_id']) in kept_keys]

    sample_rows = []
    seen_sids = set()
    side_list = ('post', 'pre') if sides == 'both' else ('post',)
    for pair in ordered_unique_pairs:
        for side in side_list:
            sid = pair[f'{side}_id']
            if sid in seen_sids:
                continue
            seen_sids.add(sid)
            sample_rows.append({
                'sample_id': sid,
                'side': side,
                'original_id': pair['original_id'],
                'perturbation': pair['perturbation'],
                'suites': pair['suites'],
            })

    return {
        'sides': sides,
        'dev_original_ids': sorted(dev_oids),
        'suite_pairs': suite_pairs,
        'unique_pairs': ordered_unique_pairs,
        'samples': sample_rows,
    }


def _exec_with_retry(url, sample_id, flow_id):
    for attempt in range(2):
        reply = request(url, {'action': 'auto_exec', 'sample_id': sample_id, 'flow_id': flow_id}, entry=ENTRY)
        _check_provider_fatal(reply)
        if 'result' in reply or attempt == 1:
            return reply
        time.sleep(1.5)
    return reply


def _evaluate_arms(url, output_dir, accepted_subflows, arm_flows, sample_rows, ref_by_id, workers, *, checkpoint_path):
    for sub_spec in accepted_subflows.values():
        res = request(url, {'action': 'auto_register', 'kind': 'subflow', 'flow': sub_spec, 'allow_existing': True}, entry=ENTRY)
        assert res['result']['status'] in ('registered', 'already_registered'), res
    for flow_spec in arm_flows.values():
        res = request(url, {'action': 'auto_register', 'kind': 'flow', 'flow': flow_spec, 'allow_existing': True}, entry=ENTRY)
        assert res['result']['status'] in ('registered', 'already_registered'), res

    arm_keys = list(arm_flows.keys())
    cached = {}
    if checkpoint_path and checkpoint_path.is_file():
        saved = load(checkpoint_path)
        if saved.get('arms') == arm_keys:
            cached = {item['sample_id']: item for item in saved.get('items', [])}
    lock = Lock()

    def one(pair_item):
        idx, item = pair_item
        sid = item['sample_id']
        if sid in cached:
            return cached[sid]
        shift = idx % len(arm_keys)
        ordered_arms = arm_keys[shift:] + arm_keys[:shift]
        arms = {}
        for arm_key in ordered_arms:
            reply = _exec_with_retry(url, sid, arm_flows[arm_key]['id'])
            row, _ = _offline_score(output_dir, reply, ref_by_id[sid])
            arms[arm_key] = {'reply': reply, 'score': row}
        entry = {
            **item,
            'arms': arms,
        }
        with lock:
            cached[sid] = entry
            ordered = [cached[r['sample_id']] for r in sample_rows if r['sample_id'] in cached]
            save(checkpoint_path, {'arms': arm_keys, 'items': ordered})
        return entry

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, enumerate(sample_rows)))


def _summarize_full_disjoint(dataset, item_results, arm_keys, structure_metrics):
    by_sid = {r['sample_id']: r for r in item_results}
    primary_hist = {}
    if HISTORICAL_PRIMARY_PATH.is_file():
        primary_hist = {r['sample_id']: r['arms'] for r in load(HISTORICAL_PRIMARY_PATH)['rows']}

    base_arm = arm_keys[0]
    evo_arm = arm_keys[-1]

    def score_of(sid, arm):
        return by_sid[sid]['arms'][arm]['score']

    def summarize_pairs(pairs, *, include_historical=False):
        n = len(pairs)
        arm_summary = {}
        for arm in arm_keys:
            post_scores = [score_of(p['post_id'], arm) for p in pairs]
            post_ok = sum(1 for s in post_scores if s['correct'])
            row = {
                'n_pairs': n,
                'post_passed': post_ok,
                'post_ex': round(post_ok / n, 4) if n else 0.0,
                'post_activations': _runtime_activations(post_scores),
            }
            if dataset['sides'] == 'both':
                pre_scores = [score_of(p['pre_id'], arm) for p in pairs]
                pre_ok = sum(1 for s in pre_scores if s['correct'])
                both_ok = sum(1 for p in pairs if score_of(p['pre_id'], arm)['correct'] and score_of(p['post_id'], arm)['correct'])
                row.update({
                    'pre_passed': pre_ok,
                    'pre_ex': round(pre_ok / n, 4) if n else 0.0,
                    'both_passed': both_ok,
                    'both_ex': round(both_ok / n, 4) if n else 0.0,
                    'perturbation_drop_pp': round(((pre_ok - post_ok) / n) * 100.0, 2) if n else 0.0,
                    'pre_activations': _runtime_activations(pre_scores),
                })
            arm_summary[arm] = row

        paired = {
            'post_evolved_vs_g0': paired_stats(
                [score_of(p['post_id'], base_arm)['correct'] for p in pairs],
                [score_of(p['post_id'], evo_arm)['correct'] for p in pairs],
            ),
        }
        if dataset['sides'] == 'both':
            paired['pre_evolved_vs_g0'] = paired_stats(
                [score_of(p['pre_id'], base_arm)['correct'] for p in pairs],
                [score_of(p['pre_id'], evo_arm)['correct'] for p in pairs],
            )
            paired['both_evolved_vs_g0'] = paired_stats(
                [score_of(p['pre_id'], base_arm)['correct'] and score_of(p['post_id'], base_arm)['correct'] for p in pairs],
                [score_of(p['pre_id'], evo_arm)['correct'] and score_of(p['post_id'], evo_arm)['correct'] for p in pairs],
            )

        for arm in arm_keys[1:]:
            if arm != evo_arm:
                paired[f'post_{arm.lower()}_vs_g0'] = paired_stats(
                    [score_of(p['post_id'], base_arm)['correct'] for p in pairs],
                    [score_of(p['post_id'], arm)['correct'] for p in pairs],
                )
                paired[f'post_{evo_arm.lower()}_vs_{arm.lower()}'] = paired_stats(
                    [score_of(p['post_id'], arm)['correct'] for p in pairs],
                    [score_of(p['post_id'], evo_arm)['correct'] for p in pairs],
                )
                if dataset['sides'] == 'both':
                    paired[f'pre_{arm.lower()}_vs_g0'] = paired_stats(
                        [score_of(p['pre_id'], base_arm)['correct'] for p in pairs],
                        [score_of(p['pre_id'], arm)['correct'] for p in pairs],
                    )
                    paired[f'both_{arm.lower()}_vs_g0'] = paired_stats(
                        [score_of(p['pre_id'], base_arm)['correct'] and score_of(p['post_id'], base_arm)['correct'] for p in pairs],
                        [score_of(p['pre_id'], arm)['correct'] and score_of(p['post_id'], arm)['correct'] for p in pairs],
                    )
                    paired[f'pre_{evo_arm.lower()}_vs_{arm.lower()}'] = paired_stats(
                        [score_of(p['pre_id'], arm)['correct'] for p in pairs],
                        [score_of(p['pre_id'], evo_arm)['correct'] for p in pairs],
                    )
                    paired[f'both_{evo_arm.lower()}_vs_{arm.lower()}'] = paired_stats(
                        [score_of(p['pre_id'], arm)['correct'] and score_of(p['post_id'], arm)['correct'] for p in pairs],
                        [score_of(p['pre_id'], evo_arm)['correct'] and score_of(p['post_id'], evo_arm)['correct'] for p in pairs],
                    )

        historical = {}
        if include_historical and pairs and all(p['post_id'] in primary_hist and p['pre_id'] in primary_hist for p in pairs):
            for hist_arm in ('without', 'retrieved'):
                h_post = [bool(primary_hist[p['post_id']][hist_arm]['correct']) for p in pairs]
                h_pre = [bool(primary_hist[p['pre_id']][hist_arm]['correct']) for p in pairs]
                h_both = [pre and post for pre, post in zip(h_pre, h_post)]
                h_entry = {
                    'n_pairs': n,
                    'pre_passed': sum(h_pre),
                    'pre_ex': round(sum(h_pre) / n, 4),
                    'post_passed': sum(h_post),
                    'post_ex': round(sum(h_post) / n, 4),
                    'both_passed': sum(h_both),
                    'both_ex': round(sum(h_both) / n, 4),
                    'post_evolved_vs_historical': paired_stats(
                        h_post, [score_of(p['post_id'], evo_arm)['correct'] for p in pairs]
                    ),
                }
                if dataset['sides'] == 'both':
                    h_entry['pre_evolved_vs_historical'] = paired_stats(
                        h_pre, [score_of(p['pre_id'], evo_arm)['correct'] for p in pairs]
                    )
                    h_entry['both_evolved_vs_historical'] = paired_stats(
                        h_both,
                        [score_of(p['pre_id'], evo_arm)['correct'] and score_of(p['post_id'], evo_arm)['correct'] for p in pairs],
                    )
                historical[f'task2_historical_{hist_arm}'] = h_entry

        return {'arms': arm_summary, 'paired': paired, **({'historical_comparison': historical} if historical else {})}

    suites = {
        suite_name: summarize_pairs(pairs, include_historical=True)
        for suite_name, pairs in dataset['suite_pairs'].items()
    }
    combined = summarize_pairs(dataset['unique_pairs'], include_historical=True)

    by_pert = {}
    for pert in sorted({p['perturbation'] for p in dataset['unique_pairs']}):
        sub_pairs = [p for p in dataset['unique_pairs'] if p['perturbation'] == pert]
        by_pert[pert] = summarize_pairs(sub_pairs, include_historical=False)

    return {
        'mode': 'full-disjoint',
        'sides': dataset['sides'],
        'evolved_arm': evo_arm,
        'baseline_arm': base_arm,
        'arms': arm_keys,
        'structure_metrics': {arm: structure_metrics[arm] for arm in arm_keys},
        'suites': suites,
        'combined_unique': combined,
        'by_perturbation': by_pert,
    }


def _summarize_ablation(sample_rows, item_results, arm_flows, structure_metrics):
    arm_keys = list(arm_flows.keys())
    arms_summary = {}
    vec_by_arm = {}
    for arm_key in arm_keys:
        scores = [r['arms'][arm_key]['score'] for r in item_results]
        vec = [bool(s['correct']) for s in scores]
        vec_by_arm[arm_key] = vec
        passed = sum(vec)
        suites = {}
        for suite in ('repair-87', 'stratified-85'):
            sub = [r['arms'][arm_key]['score'] for r in item_results if r.get('source_suite') == suite]
            if sub:
                sp = sum(1 for s in sub if s['correct'])
                suites[suite] = {'passed': sp, 'total': len(sub), 'ex': round(sp / len(sub), 4)}
        arms_summary[arm_key] = {
            'flow_id': arm_flows[arm_key]['id'],
            'passed': passed,
            'total': len(vec),
            'ex': round(passed / len(vec), 4) if vec else 0.0,
            'suites': suites,
            'runtime_activations': _runtime_activations(scores),
            'structure_metrics': structure_metrics[arm_key],
        }

    vs_g0 = {
        arm_key: paired_stats(vec_by_arm['G0'], vec_by_arm[arm_key])
        for arm_key in arm_keys if arm_key != 'G0'
    }
    evo_arm = 'G3_P2' if 'G3_P2' in vec_by_arm else arm_keys[-1]
    evo_vs_others = {
        arm_key: paired_stats(vec_by_arm[arm_key], vec_by_arm[evo_arm])
        for arm_key in arm_keys if arm_key != evo_arm
    }
    return {
        'mode': 'ablation',
        'total': len(sample_rows),
        'arms': arms_summary,
        'paired_vs_g0': vs_g0,
        f'paired_{evo_arm.lower()}_vs_arms': evo_vs_others,
    }


def run_eval(
    *,
    mode,
    llm_mode,
    source_run,
    compare_run=None,
    build,
    output,
    jar,
    java,
    sides,
    perturbations=None,
    limit,
    workers,
    resume,
):
    from score_course_dynamic import iter_samples

    output.mkdir(parents=True, exist_ok=True)
    jar = jar or backend_jar(build)
    public_index = build / 'dataset/public-samples.json'

    if mode == 'full-disjoint':
        src_specs = load_best_spec(source_run / 'evolution-history.json')
        accepted_subflows = dict(src_specs['subflows'])
        extra_dev_runs = []
        if compare_run is not None:
            cmp_specs = load_best_spec(
                compare_run / 'evolution-history.json',
                flow_id_override='@course/AUTO_FLOW_CMP_BEST',
                subflow_prefix='CMP',
            )
            accepted_subflows.update(cmp_specs['subflows'])
            arm_flows = {
                'G0': src_specs['g0'],
                'V1_11ATOM': cmp_specs['best'],
                'V2_13ATOM': src_specs['best'],
            }
            structure_metrics = {
                'G0': src_specs['structure_metrics']['g0'],
                'V1_11ATOM': cmp_specs['structure_metrics']['best'],
                'V2_13ATOM': src_specs['structure_metrics']['best'],
            }
            extra_dev_runs.append(compare_run)
        else:
            evo_arm = 'G3_P2' if src_specs['best']['id'].endswith('G3_P2') else 'BEST'
            arm_flows = {'G0': src_specs['g0'], evo_arm: src_specs['best']}
            structure_metrics = {'G0': src_specs['structure_metrics']['g0'], evo_arm: src_specs['structure_metrics']['best']}

        dataset = build_full_disjoint_dataset(
            source_run,
            public_index,
            REPAIR_87_PATH,
            STRATIFIED_85_PATH,
            sides=sides,
            limit=limit,
            perturbations=perturbations,
            extra_dev_runs=extra_dev_runs,
        )
        sample_rows = dataset['samples']
    else:
        specs = load_ablation_specs(source_run / 'evolution-history.json')
        accepted_subflows = specs['subflows']
        structure_metrics = specs['structure_metrics']
        splits = load(source_run / 'splits.json')
        sample_rows = splits['test'][:limit] if limit is not None else splits['test']
        dataset = {'test_samples': len(sample_rows), 'dev_original_ids': [r['original_id'] for r in splits['dev']]}
        arm_flows = specs['arms']

    ref_by_id = {row['id']: row for row in iter_samples()}
    source_files = [
        Path(__file__),
        EXPERIMENT / 'run_bottom_up_evo.py',
        EXPERIMENT / 'score_course_dynamic.py',
        EXPERIMENT / 'run_course_dynamic.py',
        *sorted((EXPERIMENT / 'course_dynamic').glob('*.py')),
    ]
    save(output / 'manifest.json', {
        'started_utc': stamp(),
        'mode': mode,
        'llm_mode': llm_mode,
        'source_run': str(source_run.relative_to(ROOT).as_posix()) if source_run.is_relative_to(ROOT) else str(source_run),
        'compare_run': (
            str(compare_run.relative_to(ROOT).as_posix()) if compare_run and compare_run.is_relative_to(ROOT)
            else (str(compare_run) if compare_run else None)
        ),
        'sides': sides if mode == 'full-disjoint' else 'post',
        'perturbations': sorted(perturbations) if perturbations else None,
        'limit': limit,
        'resume': resume,
        'model': 'gpt-6-sol',
        'reasoning_effort': 'high',
        'stream': False,
        'references': REFERENCES,
        'code_commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
        'source_sha256': {p.resolve().relative_to(ROOT).as_posix(): digest(p) for p in source_files},
        'backend_sha256': digest(jar),
        'dataset': load(build / 'dataset/dataset-manifest.json'),
        'sample_count': len(sample_rows),
        'arms': {k: v['id'] for k, v in arm_flows.items()},
        'metric': 'Single SQLite execution equivalence; preserve reference ORDER BY.',
    })
    save(output / 'eval-dataset.json', dataset)

    backend_dir = output / 'backend'
    backend_dir.mkdir(exist_ok=True)
    checkpoints = output / 'checkpoints'
    checkpoints.mkdir(exist_ok=True)

    with _llm_endpoint(llm_mode) as llm:
        with serve(build, backend_dir, java, llm['env'], jar=jar) as url:
            item_results = _evaluate_arms(
                url, backend_dir, accepted_subflows, arm_flows, sample_rows, ref_by_id, workers,
                checkpoint_path=checkpoints / 'eval.json',
            )

    if mode == 'full-disjoint':
        summary = _summarize_full_disjoint(dataset, item_results, list(arm_flows.keys()), structure_metrics)
    else:
        summary = _summarize_ablation(sample_rows, item_results, arm_flows, structure_metrics)

    summary['finished_utc'] = stamp()
    summary['llm_mode'] = llm_mode
    save(output / 'results.json', {'summary': summary, 'items': item_results})
    save(output / 'offline-ex.json', summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('full-disjoint', 'ablation'), required=True)
    parser.add_argument('--llm-mode', choices=('fixture', 'live'), default='fixture')
    parser.add_argument('--source-run', type=Path, default=DEFAULT_SOURCE_RUN)
    parser.add_argument('--compare-run', type=Path)
    parser.add_argument('--build', type=Path, default=ROOT / 'runs/course-dynamic/build-route-a')
    parser.add_argument('--jar', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--sides', choices=('both', 'post'), default='both')
    parser.add_argument('--perturbations')
    parser.add_argument('--limit', type=int)
    parser.add_argument('--workers', type=int, default=6)
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--java', default='D:/IntelliJ-IDEA/jbr/bin/java.exe')
    args = parser.parse_args()
    perts = [p.strip() for p in args.perturbations.split(',') if p.strip()] if args.perturbations else None
    default_name = f'route-a-{args.mode}-{datetime.now().strftime("%Y%m%d-%H%M%S")}'
    output = (args.output or ROOT / 'runs/course-dynamic' / default_name).resolve()
    run_eval(
        mode=args.mode,
        llm_mode=args.llm_mode,
        source_run=args.source_run.resolve(),
        compare_run=args.compare_run.resolve() if args.compare_run else None,
        build=args.build.resolve(),
        output=output,
        jar=args.jar.resolve() if args.jar else None,
        java=args.java,
        sides=args.sides,
        perturbations=perts,
        limit=args.limit,
        workers=args.workers,
        resume=args.resume,
    )


if __name__ == '__main__':
    main()
