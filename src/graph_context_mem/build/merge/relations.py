"""Inherit monthly relationships using accepted exact source-ref ownership only."""
import copy
from collections import Counter

from graph_context_mem.build.month.runner import _references, _text
from graph_context_mem.build.merge.state import _fields


def monthly_relation_sources(windows, catalog):
    """Validate and expose each source edge without inferring cross-window identity."""
    lookup = {}
    for row in catalog['projects']:
        key = (row['window_id'], row['source_name'])
        if key in lookup: raise ValueError('Ambiguous monthly project source endpoint')
        lookup[key] = row['ref']
    result = []
    for window in windows:
        ident = window['id']
        edges = window.get('project_relations')
        if not isinstance(edges, list): raise ValueError('Monthly project_relations must be array')
        projects = window.get('projects')
        if not isinstance(projects, dict): raise ValueError('Monthly projects must be object')
        nodes = window.get('nodes')
        if not isinstance(nodes, list) or any(not isinstance(n, dict) or not isinstance(n.get('node_id'), str) for n in nodes):
            raise ValueError('Monthly relation source nodes malformed')
        node_ids = {node['node_id'] for node in nodes}
        for index, edge in enumerate(edges):
            _fields(edge, {'from_project', 'to_project', 'relation', 'evidence_node_ids'}, set(), 'monthly source relation')
            _text(edge['relation'], 'monthly source relation.label')
            refs = []
            for field in ('from_project', 'to_project'):
                name = edge[field]
                _text(name, 'monthly source relation.' + field)
                if name not in projects or (ident, name) not in lookup:
                    raise ValueError(f'Monthly relation endpoint missing in source catalog: {ident}/{name}')
                refs.append(lookup[(ident, name)])
            if edge['from_project'] == edge['to_project']: raise ValueError('Monthly source relation is a self-edge')
            _references(edge['evidence_node_ids'], node_ids, 'monthly source relation.window evidence', nonempty=True)
            _references(edge['evidence_node_ids'], catalog['nodes'], 'monthly source relation.catalog evidence', nonempty=True)
            result.append(dict(window_id=ident, source_index=index, source_relation=copy.deepcopy(edge),
                from_source_ref=refs[0], to_source_ref=refs[1]))
    return result


def inherit_monthly_relations(payload, windows, catalog, relation_updates=()):
    """Return a detached native payload and one lineage record per source edge.

    The compiler already decided canonical identity; this function only follows
    its exact source_project_refs. Explicit current removes take precedence.
    The caller must still run the unchanged native transition/dedup validators.
    """
    result = copy.deepcopy(payload)
    owners = {}
    for project in result['projects']:
        ident = project['id']
        _text(ident, 'canonical project.id')
        refs = project.get('source_project_refs')
        if not isinstance(refs, list): raise ValueError('Canonical source_project_refs must be array')
        for ref in refs:
            if not isinstance(ref, str) or ref in owners: raise ValueError('Ambiguous canonical monthly source ownership')
            owners[ref] = ident
    def signature(edge):
        return edge['from_project_id'], edge['to_project_id'], edge['relation']
    operations = {}
    for update in relation_updates:
        if not isinstance(update, dict) or update.get('action') not in ('add', 'remove'):
            raise ValueError('Resolved relation update must be add/remove object')
        operations[signature(update)] = update['action']
    edges = {}
    for edge in result['project_relations']:
        key = signature(edge)
        if key in edges:
            edges[key]['evidence_node_ids'] = list(dict.fromkeys(edges[key]['evidence_node_ids'] + edge['evidence_node_ids']))
        else: edges[key] = edge
    report = []
    for row in monthly_relation_sources(windows, catalog):
        try:
            source = owners[row['from_source_ref']]
            target = owners[row['to_source_ref']]
        except KeyError as exc:
            raise ValueError('Monthly relation source has no accepted canonical project owner') from exc
        record = dict(row, from_project_id=source, to_project_id=target)
        original = row['source_relation']
        key = source, target, original['relation']
        if source == target:
            record.update(status='internalized', target_id=target)
        elif operations.get(key) == 'remove':
            record['status'] = 'explicitly_removed'
            edges.pop(key, None)
        elif key in edges:
            record['status'] = 'preserved'
            edges[key]['evidence_node_ids'] = list(dict.fromkeys(edges[key]['evidence_node_ids'] + original['evidence_node_ids']))
        else:
            record['status'] = 'mapped'
            edges[key] = dict(from_project_id=source, to_project_id=target,
                relation=original['relation'], evidence_node_ids=copy.deepcopy(original['evidence_node_ids']))
        report.append(record)
    result['project_relations'] = list(edges.values())
    return result, dict(schema_version=1, relations=report, counts=dict(Counter(row['status'] for row in report)))


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.project_evolution_relations')
del _preserve_public_identity
