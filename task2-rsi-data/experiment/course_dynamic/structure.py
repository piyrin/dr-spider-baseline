"""Project flat hints and native ViewState payloads onto the planner contract."""

from dataclasses import asdict, dataclass
import json
import re

MARKER = '\nHuman workflow structure\n'
IDENTIFIER = re.compile(r'[A-Za-z0-9_.:-]{1,100}')


@dataclass(frozen=True)
class StructureHint:
    source_id: str
    nodes: tuple
    dependencies: tuple
    planning_note: str


def parse_structure(value):
    if value is None:
        return None
    if not isinstance(value, dict) or value.get('version', 1) != 1:
        raise ValueError('Unsupported structure adapter version')
    source, note = value.get('id'), value.get('planning_note', '')
    elements, links = value.get('elements'), value.get('links')
    if not isinstance(source, str) or not IDENTIFIER.fullmatch(source) or not isinstance(note, str) or len(note) > 1200:
        raise ValueError('Invalid structure ID or planning note')
    if not isinstance(elements, list) or not 1 <= len(elements) <= 24 or not isinstance(links, list) or len(links) > 48:
        raise ValueError('Invalid structure node/edge count')
    nodes = []
    for item in elements:
        if not isinstance(item, dict):
            raise ValueError('Invalid structure node')
        key, kind = item.get('id'), item.get('kind')
        if 'kind' not in item:
            detail = item
            for field in ('pendant', 'data', 'detail'):
                detail = detail.get(field)
                if not isinstance(detail, dict):
                    raise ValueError('Invalid structure node ID or kind')
            # Project only kind. Canvas probe, hint and all UI metadata stop here.
            kind = detail.get('kind')
        if any(not isinstance(field, str) or not IDENTIFIER.fullmatch(field) for field in (key, kind)):
            raise ValueError('Invalid structure node ID or kind')
        nodes.append({'id': key, 'kind': kind})
    ids = {node['id'] for node in nodes}
    if len(ids) != len(nodes):
        raise ValueError('Duplicate structure node ID')
    dependencies = []
    for edge in links:
        if not isinstance(edge, dict):
            raise ValueError('Invalid structure dependency')
        start, end = edge.get('fromElementId'), edge.get('toElementId')
        if any(not isinstance(node, str) or node not in ids for node in (start, end)):
            raise ValueError('Unknown structure dependency endpoint')
        dependencies.append({'source': start, 'target': end})
    return StructureHint(source, tuple(nodes), tuple(dependencies), note)


def planning_prompt(context, example, skills, structure):
    encode = lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True)
    prompt = f'{context}\nRegistered example\n{encode(example)}\nSkill catalog\n{encode(skills)}'
    return prompt if structure is None else prompt + MARKER + encode(asdict(structure))
