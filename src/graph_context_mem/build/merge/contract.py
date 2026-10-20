"""Immutable compact inputs, typed aliases and exact-byte delta patches.

Aliases are local transport identifiers. Only declared reference fields are
resolved; the native compiler still owns binding, identity and transitions.
"""
import copy
import hashlib
from pathlib import Path
import re

from graph_context_mem.build.month.runner import MEMORY_TYPES, _write
from graph_context_mem.storage.revisions import private_dir
from graph_context_mem.build.merge.relations import monthly_relation_sources
from graph_context_mem.common.paths import SOURCE_ROOT


NAMESPACES = dict(project_id='p', project_source='ps', memory_id='m', memory_source='ms', node='n')


def _tables(prior, catalog):
    selected = {w['id'] for w in catalog.get('windows', [])}
    projects = [row for row in catalog['projects'] if row['window_id'] in selected]
    memories = [row for row in catalog['memory'] if row['window_id'] in selected]
    values = dict(
        project_id=[p['id'] for p in prior['projects']] + [r['candidate_id'] for r in projects],
        project_source=[r['ref'] for r in projects],
        memory_id=[m['id'] for rows in prior['memory'].values() for m in rows] +
                  [r['candidate_id'] for r in memories],
        memory_source=[r['ref'] for r in memories], node=list(catalog['nodes']))
    full_ids = {value for records in values.values() for value in records}
    tables = {}
    for kind, prefix in NAMESPACES.items():
        table, index = {}, 1
        for value in sorted(set(values[kind])):
            while f'{prefix}:{index:04d}' in full_ids: index += 1
            table[f'{prefix}:{index:04d}'] = value
            index += 1
        tables[kind] = table
    return tables


def check_aliases(aliases):
    """Reject ambiguous maps rather than guessing at a namespace or inverse."""
    if not isinstance(aliases, dict) or set(aliases) != set(NAMESPACES):
        raise ValueError('Alias map requires all five typed namespaces')
    seen = set()
    full_ids = set()
    for kind, prefix in NAMESPACES.items():
        table = aliases[kind]
        if not isinstance(table, dict): raise ValueError('Alias namespace must be object')
        values = []
        for alias, value in table.items():
            if not isinstance(alias, str) or not re.fullmatch(prefix + r':[0-9]{4,}', alias):
                raise ValueError('Alias namespace/key mismatch')
            if not isinstance(value, str) or not value.strip() or alias in seen:
                raise ValueError('Alias collision or invalid value')
            seen.add(alias); values.append(value)
            full_ids.add(value)
        if len(values) != len(set(values)): raise ValueError('Ambiguous inverse alias table')
    if seen & full_ids: raise ValueError('Alias collision with a real identifier')


def resolve_reference(value, namespace, aliases):
    """Accept an exact declared alias or exact full ID for injected agents."""
    if not isinstance(value, str): raise ValueError('Reference must be string')
    if value in aliases[namespace]: return aliases[namespace][value]
    if any(value in table for key, table in aliases.items() if key != namespace):
        raise ValueError('Reference belongs to a different namespace')
    if value in aliases[namespace].values(): return value
    raise ValueError('Unknown reference; copy an exact declared alias')


def reference_fields(delta):
    """Yield declared slots only, tolerating malformed containers for diagnostics."""
    if not isinstance(delta, dict): return
    specs = {
        'project_updates': {'target_id': 'project_id', 'source_refs': 'project_source', 'evidence_node_ids': 'node'},
        'project_merges': {'source_ids': 'project_id', 'target_id': 'project_id', 'evidence_node_ids': 'node'},
        'relation_updates': {'from_project_id': 'project_id', 'to_project_id': 'project_id', 'evidence_node_ids': 'node'},
    }
    for collection, fields in specs.items():
        rows = delta.get(collection)
        if not isinstance(rows, list): continue
        for i, row in enumerate(rows):
            if isinstance(row, dict):
                for key, kind in fields.items():
                    if key in row: yield row, key, kind, f'/{collection}/{i}/{key}'
    memories = delta.get('memory_updates')
    if not isinstance(memories, dict): return
    for kind in MEMORY_TYPES:
        rows = memories.get(kind)
        if not isinstance(rows, list): continue
        for i, row in enumerate(rows):
            if not isinstance(row, dict): continue
            for key, namespace in dict(target_id='memory_id', source_refs='memory_source',
                                       evidence_node_ids='node', supersedes='memory_id').items():
                if key in row: yield row, key, namespace, f'/memory_updates/{kind}/{i}/{key}'


def resolve_delta(delta, aliases):
    check_aliases(aliases)
    resolved = copy.deepcopy(delta)
    arrays = {'source_refs', 'source_ids', 'evidence_node_ids', 'supersedes'}
    for row, key, namespace, _ in reference_fields(resolved):
        if key in arrays:
            if not isinstance(row[key], list): raise ValueError(f'{key} must be array')
            row[key] = [resolve_reference(value, namespace, aliases) for value in row[key]]
        else: row[key] = resolve_reference(row[key], namespace, aliases)
    return resolved


def output_schema():
    """Structural JSON Schema; semantic/reference checks are in the preflight."""
    text = {'type': 'string', 'minLength': 1}
    refs = {'type': 'array', 'items': text, 'uniqueItems': True}
    evidence = dict(refs, minItems=1)
    def row(required, properties):
        return dict(type='object', required=required, additionalProperties=False, properties=properties)
    def rows(item): return dict(type='array', items=item)
    project = row(['target_id', 'source_refs', 'reason', 'evidence_node_ids'], dict(
        target_id=text, source_refs=refs, reason=text, evidence_node_ids=evidence, name=text,
        summary=text, status={'enum': ['active', 'completed', 'paused', 'uncertain']}, attributes={'type': 'object'}))
    merge = row(['source_ids', 'target_id', 'reason', 'evidence_node_ids'], dict(
        source_ids=evidence, target_id=text, reason=text, evidence_node_ids=evidence))
    mem = row(['target_id', 'source_refs'], dict(target_id=text, source_refs=refs, statement=text,
        status={'enum': ['active', 'uncertain', 'superseded']}, scope={}, attributes={'type': 'object'},
        evidence_node_ids=refs, supersedes=evidence, reason=text))
    relation = row(['action', 'from_project_id', 'to_project_id', 'relation', 'evidence_node_ids', 'reason'],
        dict(action={'enum': ['add', 'remove']}, from_project_id=text, to_project_id=text,
             relation=text, evidence_node_ids=evidence, reason=text))
    fields = dict(summary={'type': 'string'}, project_updates=rows(project), project_merges=rows(merge),
        memory_updates=row(list(MEMORY_TYPES), {k: rows(mem) for k in MEMORY_TYPES}), relation_updates=rows(relation))
    return {'$schema': 'https://json-schema.org/draft/2020-12/schema', **row(list(fields), fields)}


def prepare_contract(workspace, prior, windows, catalog, project_summaries=None):
    """Write once before the snapshot; never mutate source windows or prior state."""
    workspace = Path(workspace)
    directory = private_dir(workspace / 'contract')
    aliases = _tables(prior, catalog); check_aliases(aliases)
    inverse = {kind: {value: alias for alias, value in table.items()} for kind, table in aliases.items()}
    selected = {w['id']: w for w in windows}
    projects = []
    for record in catalog['projects']:
        if record['window_id'] not in selected: continue
        window = selected[record['window_id']]
        cached = (project_summaries or {}).get(window['id'], {})
        summary = cached.get(record['source_name']) if isinstance(cached, dict) else None
        if not isinstance(summary, str) or not summary.strip():
            source = window.get('project_summaries', {})
            summary = source.get(record['source_name']) if isinstance(source, dict) else None
        if not isinstance(summary, str) or not summary.strip(): summary = None
        projects.append(dict(alias=inverse['project_source'][record['ref']], window_id=window['id'],
            name=record['source_name'], source_summary=summary, summary_missing=summary is None,
            candidate_alias=inverse['project_id'][record['candidate_id']],
            node_aliases=[inverse['node'][n] for n in record['node_ids']], evidence_lookup='contract/nodes.json'))
    historical_projects = []
    for p in prior['projects']:
        canonical = p.get('merged_into', p['id'])
        historical_projects.append(dict(alias=inverse['project_id'][p['id']],
            canonical_alias=inverse['project_id'][canonical], name=p['name'], summary=p['summary'], status=p['status']))
    incoming_memory = [dict(alias=inverse['memory_source'][m['ref']],
        candidate_alias=inverse['memory_id'][m['candidate_id']], type=m['type'], window_id=m['window_id'],
        statement=m['source_record']['statement']) for m in catalog['memory'] if m['window_id'] in selected]
    historical_memory = []
    for kind, rows in prior['memory'].items():
        for m in rows:
            alias = inverse['memory_id'][m['id']]
            filename = f'contract/historical-memory/{alias.replace(":", "-")}.json'
            private_dir(workspace / 'contract/historical-memory')
            _write(workspace / filename, {**copy.deepcopy(m), 'alias': alias})
            historical_memory.append(dict(alias=alias, type=kind, status=m['status'],
                statement_preview=m['statement'][:160], detail_file=filename))
    nodes = [dict(alias=inverse['node'][ident], path='evidence/' + hashlib.sha256(ident.encode()).hexdigest() + '.json',
                  **({'summary_status':catalog['nodes'][ident]['summary_status']} if 'summary_status' in catalog['nodes'][ident] else {}))
             for ident in sorted(catalog['nodes'])]
    incoming_relations = [dict(window_id=row['window_id'],
        from_source_alias=inverse['project_source'][row['from_source_ref']],
        to_source_alias=inverse['project_source'][row['to_source_ref']], relation=row['source_relation']['relation'],
        node_aliases=[inverse['node'][n] for n in row['source_relation']['evidence_node_ids']])
        for row in monthly_relation_sources(windows, catalog)]
    historical_relations = [dict(from_canonical_alias=inverse['project_id'][edge['from_project_id']],
        to_canonical_alias=inverse['project_id'][edge['to_project_id']], relation=edge['relation'],
        node_aliases=[inverse['node'][n] for n in edge['evidence_node_ids']]) for edge in prior['project_relations']]
    examples = dict(
        note='Placeholders only. Copy aliases from indexes with a script; never emit these literal tokens.',
        new_project=dict(target_id='<candidate_alias>', source_refs=['<source_alias>'], name='<name>',
            summary='<goal, deliverable, scope and supported progress>', reason='<identity decision>', evidence_node_ids=['<node_alias>']),
        reuse_project=dict(target_id='<canonical_alias>', source_refs=['<source_alias>'],
            reason='<supported identity match>', evidence_node_ids=['<node_alias>']),
        mapping_only_memory=dict(target_id='<memory_candidate_alias>', source_refs=['<memory_source_alias>']),
        patch=dict(base_sha256='<sha256 of exact prior delta bytes>', operations=[
            dict(op='add', path='/project_updates/0/reason', value='<reason>')]))
    for filename, value in [('aliases.json', aliases), ('incoming-projects.json', projects),
        ('historical-projects.json', historical_projects), ('incoming-memory.json', incoming_memory),
        ('historical-memory.json', historical_memory), ('nodes.json', nodes), ('output-schema.json', output_schema()),
        ('incoming-relations.json', incoming_relations), ('historical-relations.json', historical_relations),
        ('examples.json', examples)]: _write(directory / filename, value)
    # The source path is explicit so a prepared workspace remains runnable outside its checkout cwd.
    script = ('"""Read-only local diagnostics; never commits or changes CURRENT."""\n'
        'from pathlib import Path\nimport sys\n'
        f'sys.path.insert(0, {str(SOURCE_ROOT)!r})\n'
        'from graph_context_mem.build.merge.validation import main\n'
        'raise SystemExit(main(["--workspace", str(Path(__file__).resolve().parents[1]), *sys.argv[1:]]))\n')
    _write(directory / 'preflight.py', script, text=True)
    return aliases


def apply_patch(base_bytes, patch):
    """Apply standard add/replace/remove JSON Pointer operations on a detached copy."""
    from graph_context_mem.build.month.runner import _unique, _nonfinite, _finite_float
    import json
    if not isinstance(base_bytes, bytes): raise ValueError('Patch base must be exact bytes')
    if not isinstance(patch, dict) or set(patch) != {'base_sha256', 'operations'}:
        raise ValueError('Patch requires only base_sha256 and operations')
    if patch['base_sha256'] != hashlib.sha256(base_bytes).hexdigest(): raise ValueError('Patch base_sha256 is stale')
    if not isinstance(patch['operations'], list) or not patch['operations']:
        raise ValueError('Patch operations must be a nonempty array')
    value = json.loads(base_bytes, object_pairs_hook=_unique, parse_constant=_nonfinite, parse_float=_finite_float)
    result = copy.deepcopy(value)
    for operation in patch['operations']:
        if not isinstance(operation, dict): raise ValueError('Patch operation must be object')
        op, path = operation.get('op'), operation.get('path')
        if op not in ('add', 'replace', 'remove'): raise ValueError('Unsupported patch op')
        expected = {'op', 'path'} | ({'value'} if op != 'remove' else set())
        if set(operation) != expected: raise ValueError('Ambiguous patch operation fields')
        if not isinstance(path, str) or not path.startswith('/'):
            raise ValueError('Root replacement and non-pointer paths are forbidden')
        parts = path[1:].split('/')
        if any(re.search(r'~(?![01])', part) for part in parts): raise ValueError('Invalid JSON Pointer escape')
        parts = [p.replace('~1', '/').replace('~0', '~') for p in parts]
        parent = result
        for part in parts[:-1]:
            if isinstance(parent, list):
                index = _index(part, len(parent), False)
                parent = parent[index]
            elif isinstance(parent, dict) and part in parent: parent = parent[part]
            else: raise ValueError('Patch parent path does not exist')
        key = parts[-1]
        if isinstance(parent, list):
            index = len(parent) if op == 'add' and key == '-' else _index(key, len(parent), op == 'add')
            if op == 'add': parent.insert(index, copy.deepcopy(operation['value']))
            elif op == 'replace': parent[index] = copy.deepcopy(operation['value'])
            else: parent.pop(index)
        elif isinstance(parent, dict):
            if op != 'add' and key not in parent: raise ValueError('Patch target path does not exist')
            if op == 'remove': del parent[key]
            else: parent[key] = copy.deepcopy(operation['value'])
        else: raise ValueError('Patch target parent must be object or array')
    return result


def _index(token, length, adding):
    if not re.fullmatch(r'0|[1-9][0-9]*', token): raise ValueError('Invalid patch array index')
    index = int(token)
    if index > length or index == length and not adding: raise ValueError('Patch array index out of bounds')
    return index


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.project_evolution_contract')
del _preserve_public_identity
