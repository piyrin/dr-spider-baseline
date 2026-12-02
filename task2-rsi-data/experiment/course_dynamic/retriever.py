"""Rank public human-structure templates from question and schema only."""

from dataclasses import asdict
from functools import lru_cache
import json
from pathlib import Path
import re

from course_dynamic.structure import parse_structure

LIBRARY = Path(__file__).with_name('structure_library.json')
TOP_K = 3
THRESHOLD = 4
MIN_MARGIN = 1

REASONS = {
    'projection_filter': 'Requested named output followed by a condition',
    'quoted': 'Explicit quoted filter term',
    'complex_term': 'Capitalization, digit or punctuation within a filter term',
    'named_filter': 'Proper-name cue after a relation or filter phrase',
    'status_schema': 'Status wording corroborated by a status-like schema identifier',
    'zero_count': 'Count with an explicit missing-detail or zero condition',
    'split_attribute': 'Multiple requested attributes represented in separate columns',
    'ranking': 'Comparative rank, superlative or numeric cutoff in the question',
    'rank_distinct': 'Ranking with a distinctness cue',
    'duration_order': 'Order request with a compatible duration or age column',
    'ambiguous_filter': 'Named restriction with several plausible name-like columns',
    'entity_count': 'Entity count wording with an explicit uniqueness cue',
    'grouping': 'Explicit per-group aggregate',
    'multi_aggregate': 'Multiple aggregate requests with relational schema',
    'filter_scope': 'Independent restrictions or range clauses',
    'composition': 'Explicit combined, full, or concatenated output attributes',
    'ties': 'Explicit treatment of tied, equal or same-ranked rows',
}


@lru_cache(maxsize=1)
def load_library():
    library = json.loads(LIBRARY.read_text(encoding='utf-8'))
    if library['version'] != 1:
        raise ValueError('Unsupported structure library version')
    entries = library['entries']
    ids = set()
    for entry in entries:
        hint = parse_structure(entry['structure'])
        if hint.source_id in ids or not set(entry['signals']) <= REASONS.keys():
            raise ValueError('Invalid signal or duplicate library ID')
        ids.add(hint.source_id)
    return entries


def features(question, schema):
    q = question.casefold()
    identifiers = re.findall(r'[a-z][a-z0-9_]*', schema.casefold())
    words = {word for identifier in identifiers for word in identifier.split('_')}
    count = bool(re.search(r'\b(how many|number of|count|average|total|sum)\b', q))
    ranking = bool(re.search(r'\b(highest|lowest|oldest|youngest|longest|shortest|largest|smallest|'
                             r'most|least|best|worst|top\s+\d+|first\s+\d+|last\s+\d+)\b', q))
    ordering = ranking or bool(re.search(r'\b(order|sort|ascending|descending)\b', q))
    distinct = bool(re.search(r'\b(distinct|different|unique|without duplicates)\b', q))
    proper = bool(re.search(r"\b(?i:in|from|for|of|named|called|is|with)\s+(?:the\s+)?[A-Z][a-z]+", question))
    return {
        'projection_filter': bool(re.search(r'\b(who|whose|names?|titles?)\b.{0,45}\b(who|whose|with|where|that|of)\b', q))
                             and not count and not ranking,
        'quoted': bool(re.search(r"""(?:"[^"]{2,80}"|(?<!\w)'[^']{2,80}'(?!\w))""", question)),
        'complex_term': bool(re.search(r'\b[A-Z]{2,}\b|\b[A-Za-z]+[A-Z][a-z]+\b|\b[A-Za-z]+[-_]\d+\b', question)),
        'named_filter': proper,
        'status_schema': bool(re.search(r'\b(status|active|inactive|captured|completed|cancelled|open|closed)\b', q))
                         and any('status' in part or part.startswith('is_') for part in identifiers),
        'zero_count': count and bool(re.search(r'\b(no|none|zero|without|at (?:least|most)|more than)\b', q)),
        'split_attribute': bool(re.search(r'\b(first|given)\s+name.{0,18}\b(last|family|surname)\b', q))
                           and ({'first', 'last'} <= words or {'first', 'last'} <= set(q.split())),
        'ranking': ranking,
        'rank_distinct': ranking and distinct,
        'duration_order': ordering and bool(words & {'age', 'duration', 'existence', 'elapsed', 'tenure'}),
        'ambiguous_filter': proper and len([identifier for identifier in set(identifiers)
                                            if re.search(r'(?:name|title|code)$', identifier)]) >= 4,
        'entity_count': count and distinct,
        'grouping': count and bool(re.search(r'\b(each|per|grouped by|by every)\b', q)),
        'multi_aggregate': len(re.findall(r'\b(average|total|sum|number of|how many|count)\b', q)) >= 2
                           and len(re.findall(r'\bcreate\s+table\b', schema, re.IGNORECASE)) >= 2,
        'filter_scope': bool(re.search(r'\b(between .+ and|both .+ and|either .+ or|at least .+ and)\b', q)),
        'composition': bool(re.search(r'\b(full name|combined|concatenat\w*|joined together)\b', q)),
        'ties': bool(re.search(r'\b(tie[ds]?|same rank|equal score)\b', q)),
    }


def retrieve(question, schema):
    signals = features(question, schema)
    candidates, by_id = [], {}
    for entry in load_library():
        key = entry['structure']['id']
        matches = [{'feature': feature, 'weight': weight, 'reason': REASONS[feature]}
                   for feature, weight in entry['signals'].items() if signals[feature]]
        by_id[key] = entry
        candidates.append({'id': key, 'description': entry['description'],
                           'score': sum(match['weight'] for match in matches), 'reasons': matches})
    top = sorted(candidates, key=lambda item: (-item['score'], item['id']))[:TOP_K]
    best, runner_up = top[:2]
    margin = best['score'] - runner_up['score']
    selected, reason = None, 'NONE: top score below threshold'
    if best['score'] >= THRESHOLD and margin < MIN_MARGIN:
        reason = 'NONE: insufficient margin between the top two candidates'
    if best['score'] >= THRESHOLD and margin >= MIN_MARGIN:
        selected = by_id[best['id']]
        reason = 'Selected: top score and margin meet thresholds'
    structure = selected['structure'] if selected else None
    hint = parse_structure(structure)
    return {'candidates': top, 'selected_id': hint.source_id if hint else None,
            'decision_reason': reason, 'threshold': THRESHOLD, 'margin': margin,
            'structure': structure, 'planning_hint': asdict(hint) if hint else None,
            'expected_skill_options': selected['expected_skill_options'] if selected else []}
