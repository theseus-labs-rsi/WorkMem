"""Aggregate independent delta diagnostics. Native validation remains authoritative."""
import argparse
from pathlib import Path

from graph_context_mem.build.month.runner import MEMORY_TYPES, _json, _read_json
from graph_context_mem.build.merge.contract import apply_patch, check_aliases, resolve_reference


LOOKUPS = dict(project_id='contract/incoming-projects.json; contract/historical-projects.json',
    project_source='contract/incoming-projects.json', memory_id='contract/incoming-memory.json; contract/historical-memory.json',
    memory_source='contract/incoming-memory.json', node='contract/nodes.json')


def diagnostic(path, code, message, expected='contract/output-schema.json', lookup='contract/output-schema.json'):
    return dict(path=path, code=code, message=message, expected=expected, lookup=lookup)


def failure_report(path, code, message):
    return dict(valid=False, errors=[diagnostic(path, code, message)],
        checks=dict(independent='failed', dependent='skipped: invalid input', native='skipped'),
        notice='Preflight is not publication or semantic approval.')


def validate_delta(prior, delta, catalog, windows, *, aliases=None):
    """Scan every independent row/field; return JSON serializable diagnostics.

    No compilation, mutation, model call or publication occurs here. The runtime
    resolves the same declared references then calls the native compiler and
    validate_and_deduplicate after a clean report.
    """
    errors = []
    from graph_context_mem.common.content_status import contentless_ids
    blocked_nodes = contentless_ids(catalog['nodes'])
    def error(path, code, message, expected='contract/output-schema.json', lookup='contract/output-schema.json'):
        errors.append(diagnostic(path, code, message, expected, lookup))
    if not isinstance(delta, dict): return failure_report('', 'type', 'Delta must be an object')
    if aliases is not None:
        try: check_aliases(aliases)
        except ValueError as exc: return failure_report('/contract/aliases.json', 'alias_map', str(exc))
    selected = {w['id'] for w in windows}
    incoming_p = {r['ref']: r for r in catalog['projects'] if r['window_id'] in selected}
    incoming_m = {r['ref']: r for r in catalog['memory'] if r['window_id'] in selected}
    existing_p = {r['id'] for r in prior['projects'] if r['status'] != 'merged'}
    candidates_p = {r['candidate_id']: r['ref'] for r in incoming_p.values()}
    allowed_p = existing_p | candidates_p.keys()

    def fields(row, path, required, optional=()):
        if not isinstance(row, dict):
            error(path, 'type', 'Entry must be an object', 'object'); return False
        for key in sorted(set(required) - row.keys()): error(path+'/'+key, 'required', f'Missing required {key}', key)
        for key in sorted(row.keys() - set(required) - set(optional)):
            error(path+'/'+key, 'unknown_field', f'Unknown field {key}', 'declared fields only')
        return True

    def text(row, key, path, blank=False):
        if key not in row: return
        value = row[key]
        if not isinstance(value, str) or not blank and not value.strip():
            error(path+'/'+key, 'type', f'{key} must be a nonblank string' if not blank else f'{key} must be string', 'string')

    def rows(value, path):
        if not isinstance(value, list): error(path, 'type', 'Collection must be an array', 'array'); return []
        return list(enumerate(value))

    def ref(value, namespace, allowed, path):
        expected = namespace
        if aliases is not None and namespace != 'node':
            expected = dict(namespace=namespace,
                allowed_aliases=[alias for alias, full in aliases[namespace].items() if full in allowed])
        if not isinstance(value, str) or not value.strip():
            error(path, 'type', 'Reference must be nonblank string', expected, LOOKUPS[namespace]); return None
        if aliases is not None:
            try: full = resolve_reference(value, namespace, aliases)
            except ValueError as exc:
                code = 'reference_namespace' if 'namespace' in str(exc) else 'unknown_reference'
                error(path, code, str(exc), expected, LOOKUPS[namespace]); return None
        else: full = value
        if full not in allowed:
            error(path, 'unknown_reference', 'Reference is not permitted in this field/kind/batch', expected, LOOKUPS[namespace]); return None
        if namespace == 'node' and full in blocked_nodes:
            error(path, 'contentless_evidence', 'contentless node cannot support business evidence', expected, LOOKUPS[namespace]); return None
        return full

    def references(row, key, namespace, allowed, path, nonempty=False):
        if key not in row: return []
        values = row[key]; target_path = path+'/'+key
        if not isinstance(values, list):
            error(target_path, 'type', 'References must be an array', 'array', LOOKUPS[namespace]); return []
        if nonempty and not values: error(target_path, 'required', 'At least one reference required', namespace, LOOKUPS[namespace])
        valid, seen = [], set()
        for i, value in enumerate(values):
            full = ref(value, namespace, allowed, target_path+'/'+str(i))
            if full is not None:
                if full in seen: error(target_path+'/'+str(i), 'duplicate_reference', 'Duplicate reference', 'unique refs', LOOKUPS[namespace])
                else: valid.append(full)
                seen.add(full)
        return valid

    def optional_fields(row, path, project=False):
        for key in ('reason', 'name', 'summary') if project else ('statement', 'reason'):
            text(row, key, path)
        if 'attributes' in row and not isinstance(row['attributes'], dict):
            error(path+'/attributes', 'type', 'attributes must be object', 'object')
        statuses = ('active', 'completed', 'paused', 'uncertain') if project else ('active', 'uncertain', 'superseded')
        if 'status' in row and row['status'] not in statuses:
            error(path+'/status', 'enum', 'Invalid status', list(statuses))

    def coverage(assigned, expected, path, lookup):
        missing = sorted(set(expected) - assigned)
        if missing:
            hint = dict(missing_source_refs=missing)
            if aliases is not None:
                namespace = 'project_source' if path == '/project_updates' else 'memory_source'
                inverse = {full: alias for alias, full in aliases[namespace].items()}
                hint['missing_source_aliases'] = [inverse[full] for full in missing]
            error(path, 'coverage', 'Incoming sources must each be assigned exactly once',
                hint, lookup)

    def origin_hint(target, source, target_namespace, source_namespace):
        if aliases is None: return 'candidate source'
        targets = {full: alias for alias, full in aliases[target_namespace].items()}
        sources = {full: alias for alias, full in aliases[source_namespace].items()}
        return dict(candidate_alias=targets[target], required_source_alias=sources[source])

    def claim(refs, seen, path, lookup):
        for source in refs:
            if source in seen: error(path, 'duplicate_ownership', 'Source assigned by multiple entries', 'unique ownership', lookup)
            seen.add(source)

    fields(delta, '', {'summary', 'project_updates', 'project_merges', 'memory_updates', 'relation_updates'})
    text(delta, 'summary', '', blank=not catalog['nodes'])
    assigned_p, created_p, merged_sources = set(), set(), set()
    # Independent row checks do not simulate transitions. Native compiler checks
    # temporal order, merge/supersession chains, losslessness and dedup metadata.
    for i, row in rows(delta.get('project_merges', []), '/project_merges'):
        path = f'/project_merges/{i}'
        if not fields(row, path, {'source_ids', 'target_id', 'reason', 'evidence_node_ids'}): continue
        text(row, 'reason', path)
        refs = references(row, 'source_ids', 'project_id', existing_p, path, True)
        claim(refs, merged_sources, path+'/source_ids', LOOKUPS['project_id'])
        if 'target_id' in row: ref(row['target_id'], 'project_id', allowed_p, path+'/target_id')
        references(row, 'evidence_node_ids', 'node', catalog['nodes'], path, True)
    for i, row in rows(delta.get('project_updates', []), '/project_updates'):
        path = f'/project_updates/{i}'
        if not fields(row, path, {'target_id', 'source_refs', 'reason', 'evidence_node_ids'},
                      {'name', 'summary', 'status', 'attributes'}): continue
        optional_fields(row, path, True)
        target = ref(row['target_id'], 'project_id', allowed_p, path+'/target_id') if 'target_id' in row else None
        refs = references(row, 'source_refs', 'project_source', incoming_p, path)
        claim(refs, assigned_p, path+'/source_refs', LOOKUPS['project_source'])
        references(row, 'evidence_node_ids', 'node', catalog['nodes'], path, True)
        if target not in existing_p and target not in created_p:
            for key in ('name', 'summary'):
                if key not in row: error(path+'/'+key, 'required', 'New project requires '+key, key)
            if target in candidates_p:
                if candidates_p[target] not in refs:
                    error(path+'/source_refs', 'candidate_origin', 'New project requires its origin source',
                        origin_hint(target, candidates_p[target], 'project_id', 'project_source'), LOOKUPS['project_source'])
                created_p.add(target)
        if target in merged_sources: error(path+'/target_id', 'merged_target', 'Cannot update a merged-away project', 'canonical target', LOOKUPS['project_id'])
    coverage(assigned_p, incoming_p, '/project_updates', LOOKUPS['project_source'])
    memories = delta.get('memory_updates', {})
    if fields(memories, '/memory_updates', set(MEMORY_TYPES)):
        for kind in MEMORY_TYPES:
            assigned, created, superseded = set(), set(), set()
            existing = {r['id'] for r in prior['memory'][kind]}
            incoming = {ref: r for ref, r in incoming_m.items() if r['type'] == kind}
            candidates = {r['candidate_id']: r['ref'] for r in incoming.values()}
            for i, row in rows(memories.get(kind, []), '/memory_updates/'+kind):
                path = f'/memory_updates/{kind}/{i}'
                if not fields(row, path, {'target_id', 'source_refs'}, {'statement', 'status', 'scope', 'attributes',
                        'evidence_node_ids', 'supersedes', 'reason'}): continue
                optional_fields(row, path)
                target = ref(row['target_id'], 'memory_id', existing | candidates.keys(), path+'/target_id') if 'target_id' in row else None
                refs = references(row, 'source_refs', 'memory_source', incoming, path)
                claim(refs, assigned, path+'/source_refs', LOOKUPS['memory_source'])
                references(row, 'evidence_node_ids', 'node', catalog['nodes'], path, 'supersedes' in row)
                if target not in existing and target not in created:
                    if target in candidates:
                        if candidates[target] not in refs:
                            error(path+'/source_refs', 'candidate_origin', 'New memory requires its origin source',
                                origin_hint(target, candidates[target], 'memory_id', 'memory_source'), LOOKUPS['memory_source'])
                        created.add(target)
                    if len(refs) != 1 and 'statement' not in row:
                        error(path+'/statement', 'required', 'New memory with multiple/no sources requires statement', 'statement')
                if 'supersedes' in row:
                    if 'reason' not in row: error(path+'/reason', 'required', 'Supersession requires reason', 'reason')
                    if 'evidence_node_ids' not in row: error(path+'/evidence_node_ids', 'required', 'Supersession requires evidence', 'node', LOOKUPS['node'])
                    supersedes = references(row, 'supersedes', 'memory_id', existing, path, True)
                    claim(supersedes, superseded, path+'/supersedes', LOOKUPS['memory_id'])
            coverage(assigned, incoming, '/memory_updates/'+kind, LOOKUPS['memory_source'])
    else:
        coverage(set(), incoming_m, '/memory_updates', LOOKUPS['memory_source'])
    for i, row in rows(delta.get('relation_updates', []), '/relation_updates'):
        path = f'/relation_updates/{i}'
        if not fields(row, path, {'action', 'from_project_id', 'to_project_id', 'relation', 'evidence_node_ids', 'reason'}): continue
        for key in ('reason', 'relation'): text(row, key, path)
        if 'action' in row and row['action'] not in ('add', 'remove'):
            error(path+'/action', 'enum', 'Invalid relation action', ['add', 'remove'])
        endpoints = []
        for key in ('from_project_id', 'to_project_id'):
            endpoints.append(ref(row[key], 'project_id', (existing_p | created_p) - merged_sources, path+'/'+key) if key in row else None)
        if endpoints[0] is not None and endpoints[0] == endpoints[1]:
            error(path, 'self_relation', 'Self relation is forbidden', 'distinct canonical endpoints', LOOKUPS['project_id'])
        references(row, 'evidence_node_ids', 'node', catalog['nodes'], path, True)
    return dict(valid=not errors, errors=errors, checks=dict(independent='failed' if errors else 'passed',
        dependent='skipped: requires strict native compilation/transition', native='skipped'),
        notice='Preflight is not publication or semantic approval.')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--patch', action='store_true', help='Inspect pending fixed-name patch without modifying the delta')
    args = parser.parse_args(argv)
    workspace = Path(args.workspace).absolute()
    try:
        prior = _read_json(workspace / 'previous/state.json')
        catalog = _read_json(workspace / 'catalogs.json')
        aliases = _read_json(workspace / 'contract/aliases.json')
        delta_path = workspace / 'project-evolution-delta.json'
        if delta_path.is_symlink(): raise ValueError('Delta symlink is forbidden')
        if args.patch:
            value = apply_patch(delta_path.read_bytes(), _read_json(workspace / 'project-evolution-patch.json'))
        else: value = _read_json(delta_path)
        report = validate_delta(prior, value, catalog, catalog['windows'], aliases=aliases)
    except Exception as exc:
        report = failure_report('', 'input_error', str(exc))
    print(_json(report), end='')
    return 0 if report['valid'] else 1




# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.project_evolution_validation')
del _preserve_public_identity

if __name__ == '__main__': raise SystemExit(main())
