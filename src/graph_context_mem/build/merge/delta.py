"""Compile explicit current-source operations into the strict native proposal.

Only the controller copies historical collections and binds catalog source fields.
This module performs no semantic matching or implicit ownership allocation.
"""
import copy

from graph_context_mem.build.month.runner import MEMORY_TYPES, _references, _text
from graph_context_mem.build.merge.state import _fields, transition
from graph_context_mem.build.merge.memory_dedup import MARKER


def _array(value, field):
    if not isinstance(value, list): raise ValueError(f'{field} must be array')
    return value


def _union(target, field, values):
    target[field] = list(dict.fromkeys([*target.get(field, []), *values]))


def _native(row, project=False):
    excluded = {'history', 'nodes', 'aliases'} if project else {'history'}
    return {k: copy.deepcopy(v) for k, v in row.items() if k not in excluded}


def compile_delta(prior, delta, catalog, windows):
    """Return a detached, native-validated proposal; reject incomplete coverage."""
    _fields(delta, {'summary', 'project_updates', 'project_merges', 'memory_updates', 'relation_updates'}, set(), 'delta')
    _text(delta['summary'], 'delta.summary', blank=not catalog['nodes'])
    selected = {w['id'] for w in windows}
    incoming_projects = {r['ref']: r for r in catalog['projects'] if r['window_id'] in selected}
    incoming_memory = {r['ref']: r for r in catalog['memory'] if r['window_id'] in selected}
    projects = {r['id']: _native(r, True) for r in prior['projects'] if r['status'] != 'merged'}
    existing_projects = set(projects)
    candidates = {r['candidate_id']: r['ref'] for r in incoming_projects.values()}
    merges = copy.deepcopy(_array(delta['project_merges'], 'project_merges'))
    redirects = {}
    for merge in merges:
        _fields(merge, {'source_ids', 'target_id', 'reason', 'evidence_node_ids'}, set(), 'project merge')
        _references(merge['source_ids'], existing_projects, 'merge.source_ids', nonempty=True)
        _references(merge['evidence_node_ids'], catalog['nodes'], 'merge.evidence_node_ids', nonempty=True)
        _text(merge['reason'], 'merge.reason'); _text(merge['target_id'], 'merge.target_id')
        for ident in merge['source_ids']:
            if ident in redirects: raise ValueError('Duplicate project merge source')
            redirects[ident] = merge['target_id']
    if set(redirects).intersection(redirects.values()): raise ValueError('Project merge chain/cycle')
    assigned = set()
    order = {w['id']: i for i, w in enumerate(windows)}
    last_order = {}
    for update in _array(delta['project_updates'], 'project_updates'):
        _fields(update, {'target_id', 'source_refs', 'reason', 'evidence_node_ids'},
                {'name', 'summary', 'status', 'attributes'}, 'project update')
        ident = update['target_id']; _text(ident, 'project.target_id')
        if ident in redirects or ident not in projects and ident not in candidates:
            raise ValueError('Unknown or merged-away project target')
        refs = update['source_refs']
        _references(refs, incoming_projects, 'project.source_refs')
        _references(update['evidence_node_ids'], catalog['nodes'], 'project.evidence', nonempty=True)
        _text(update['reason'], 'project.reason')
        if 'attributes' in update and not isinstance(update['attributes'], dict):
            raise ValueError('Project attributes must be object')
        if assigned.intersection(refs): raise ValueError('Duplicate project source ownership')
        assigned.update(refs)
        positions = [order[incoming_projects[r]['window_id']] for r in refs]
        if positions != sorted(positions) or positions and min(positions) < last_order.get(ident, -1):
            raise ValueError('Project updates must follow chronological source order')
        if positions: last_order[ident] = max(positions)
        if ident not in projects:
            if candidates[ident] not in refs: raise ValueError('Project candidate origin missing')
            if not {'name', 'summary'} <= update.keys(): raise ValueError('New project requires name and summary')
            projects[ident] = dict(id=ident, status='active', node_ids=[], source_project_refs=[], evidence_node_ids=[])
        elif not refs and ident not in existing_projects:
            raise ValueError('Empty source refs require existing project')
        row = projects[ident]
        for field in ('name', 'summary', 'status', 'attributes'):
            if field in update: row[field] = copy.deepcopy(update[field])
        for ref in refs:
            _union(row, 'node_ids', incoming_projects[ref]['node_ids'])
            _union(row, 'evidence_node_ids', incoming_projects[ref]['node_ids'])
        _union(row, 'source_project_refs', refs)
        _union(row, 'evidence_node_ids', update['evidence_node_ids'])
    if assigned != set(incoming_projects): raise ValueError('Project current-source coverage incomplete')
    for source, target in redirects.items():
        if target not in projects: raise ValueError('Unknown project merge target')
        for field in ('node_ids', 'source_project_refs', 'evidence_node_ids'):
            _union(projects[target], field, projects[source][field])
        del projects[source]

    updates = delta['memory_updates']
    if not isinstance(updates, dict) or set(updates) != set(MEMORY_TYPES):
        raise ValueError('memory_updates requires four classes')
    memory = {}
    assigned = set()
    for kind in MEMORY_TYPES:
        rows = {r['id']: _native(r) for r in prior['memory'][kind]}
        existing = set(rows)
        refs_catalog = {k: r for k, r in incoming_memory.items() if r['type'] == kind}
        candidates = {r['candidate_id']: r['ref'] for r in refs_catalog.values()}
        operations = _array(updates[kind], 'memory_updates.' + kind)
        superseded, targets = set(), set()
        for update in operations:
            _fields(update, {'target_id', 'source_refs'}, {'statement', 'status', 'scope', 'attributes',
                'evidence_node_ids', 'supersedes', 'reason'}, 'memory update')
            ident = update['target_id']; _text(ident, 'memory.target_id')
            if 'attributes' in update and not isinstance(update['attributes'], dict):
                raise ValueError('Memory attributes must be object')
            old_attributes = rows.get(ident, {}).get('attributes')
            if (MARKER in update.get('attributes', {}) and
                    (not isinstance(old_attributes, dict) or
                     update['attributes'][MARKER] != old_attributes.get(MARKER))):
                raise ValueError('Controller dedup metadata cannot be invented or changed')
            targets.add(ident)
            refs = update['source_refs']
            _references(refs, refs_catalog, 'memory.source_refs')
            if assigned.intersection(refs): raise ValueError('Duplicate memory source ownership')
            assigned.update(refs)
            if ident not in rows:
                if ident not in candidates or candidates[ident] not in refs:
                    raise ValueError('Unknown memory candidate or missing origin')
                if 'statement' not in update and len(refs) != 1: raise ValueError('New memory statement required')
                rows[ident] = dict(id=ident, status='active', statement=update.get('statement',
                    refs_catalog[refs[0]]['source_record']['statement']), evidence_node_ids=[], source_memory_refs=[])
                for field in ('scope', 'attributes'):
                    if len(refs) == 1 and field in refs_catalog[refs[0]]['source_record']:
                        rows[ident][field] = copy.deepcopy(refs_catalog[refs[0]]['source_record'][field])
            elif not refs and ident not in existing: raise ValueError('Empty refs require existing memory')
            row = rows[ident]
            for field in ('statement', 'status', 'scope', 'attributes'):
                if field in update:
                    value = copy.deepcopy(update[field])
                    if field == 'attributes' and isinstance(row.get('attributes'), dict) and MARKER in row['attributes']:
                        if not isinstance(value, dict): raise ValueError('Memory attributes must preserve controller metadata')
                        if MARKER in value and value[MARKER] != row['attributes'][MARKER]:
                            raise ValueError('Controller dedup metadata is immutable')
                        value[MARKER] = copy.deepcopy(row['attributes'][MARKER])
                    row[field] = value
            if 'evidence_node_ids' in update:
                _references(update['evidence_node_ids'], catalog['nodes'], 'memory.evidence')
                _union(row, 'evidence_node_ids', update['evidence_node_ids'])
            for ref in refs:
                _union(row, 'evidence_node_ids', refs_catalog[ref]['source_record']['evidence_node_ids'])
            _union(row, 'source_memory_refs', refs)
            if 'supersedes' in update:
                _references(update['supersedes'], existing, 'memory.supersedes', nonempty=True)
                _references(update.get('evidence_node_ids'), catalog['nodes'], 'supersession.evidence', nonempty=True)
                _text(update.get('reason'), 'supersession.reason')
                for source in update['supersedes']:
                    if source in superseded or source == ident: raise ValueError('Duplicate/self memory supersession')
                    superseded.add(source)
                    rows[source]['status'] = 'superseded'
                    for field in ('source_memory_refs', 'evidence_node_ids'):
                        _union(row, field, rows[source][field])
        if superseded.intersection(targets): raise ValueError('Memory supersession chain/contradictory target')
        memory[kind] = list(rows.values())
    if assigned != set(incoming_memory): raise ValueError('Memory current-source coverage incomplete')

    relations = {}
    def signature(edge): return (edge['from_project_id'], edge['to_project_id'], edge['relation'])
    for old in prior['project_relations']:
        edge = copy.deepcopy(old)
        for field in ('from_project_id', 'to_project_id'):
            edge[field] = redirects.get(edge[field], edge[field])
        if edge['from_project_id'] == edge['to_project_id']: continue
        key = signature(edge)
        if key in relations: _union(relations[key], 'evidence_node_ids', edge['evidence_node_ids'])
        else: relations[key] = edge
    for update in _array(delta['relation_updates'], 'relation_updates'):
        _fields(update, {'action', 'from_project_id', 'to_project_id', 'relation', 'evidence_node_ids', 'reason'}, set(), 'relation update')
        _text(update['reason'], 'relation.reason')
        _text(update['relation'], 'relation.label')
        _references(update['evidence_node_ids'], catalog['nodes'], 'relation.evidence', nonempty=True)
        for field in ('from_project_id', 'to_project_id'):
            _text(update[field], 'relation.endpoint')
            if update[field] not in projects: raise ValueError('Relation endpoint must be canonical')
        if update['from_project_id'] == update['to_project_id']: raise ValueError('Self relation')
        key = signature(update)
        if update['action'] == 'remove':
            if key not in relations: raise ValueError('Cannot remove missing relation')
            del relations[key]
        elif update['action'] == 'add':
            if key in relations: _union(relations[key], 'evidence_node_ids', update['evidence_node_ids'])
            else: relations[key] = {k: copy.deepcopy(update[k]) for k in
                ('from_project_id', 'to_project_id', 'relation', 'evidence_node_ids')}
        else: raise ValueError('Unknown relation action')
    payload = dict(summary=delta['summary'], projects=list(projects.values()), project_merges=merges,
                   memory=memory, project_relations=list(relations.values()))
    transition(prior, payload, catalog)
    return payload


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.project_evolution_delta')
del _preserve_public_identity
