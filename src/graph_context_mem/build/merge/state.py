"""Controller-owned source catalogs, stable identities and lossless transitions."""
import copy
from collections.abc import Mapping
from datetime import timedelta

from graph_context_mem.build.month.runner import (MEMORY_TYPES, TIMEZONE, _date, _days, _json, _node_day,
    _nodes, _projects, _ref, _references, _text)
from graph_context_mem.storage.revisions import digest
from graph_context_mem.storage.node_references import materialize_replay
from graph_context_mem.storage.summaries import validate_project_summaries


def source_index(results, step, node_catalog=None, *, tail_window_id=None):
    pairs = results.items() if isinstance(results, Mapping) else ((None, w) for w in results)
    indexed, nodes = {}, {}
    for key, source in pairs:
        import json
        obj = materialize_replay(json.loads(_json(source)), node_catalog)
        required = {'id', 'start_date', 'end_date', 'timezone', 'week_ids', 'nodes', 'summary',
                    'memory', 'projects', 'project_mapping', 'project_relations'}
        if not isinstance(obj, dict) or not required <= obj.keys() or obj.keys() - required - {'project_summaries'}:
            raise ValueError('Monthly source has unknown or missing schema fields')
        first, last = _date(obj['start_date']), _date(obj['end_date'])
        ident = f'{first}_{last}'
        if obj['id'] != ident or ident in indexed or (key is not None and key != ident):
            raise ValueError(f'Monthly source ID mismatch or duplicate: {obj["id"]!r}')
        weeks = [f'{first + timedelta(days=i)}_{first + timedelta(days=i+6)}' for i in (0, 7, 14, 21)]
        if (last-first).days != 27 or obj['week_ids'] != weeks or obj['timezone'] != TIMEZONE:
            raise ValueError(f'Monthly interval/week_ids/timezone mismatch: {ident}')
        ids = _nodes(obj['nodes'], f'{ident}.nodes')
        from graph_context_mem.common.content_status import reject_contentless_evidence
        reject_contentless_evidence({k:v for k,v in obj.items() if k != 'nodes'}, obj['nodes'])
        for node in obj['nodes']:
            if _node_day(node) not in _days(first, 28):
                raise ValueError(f'{ident}: node outside window {node["node_id"]!r}')
            if node['node_id'] in nodes and nodes[node['node_id']] != node:
                raise ValueError(f'Conflicting overlapping node {node["node_id"]!r}')
            nodes[node['node_id']] = node
        _text(obj['summary'], f'{ident}.summary', blank=not ids)
        _projects(obj['projects'], ids, f'{ident}.projects')
        validate_project_summaries(obj)
        if not isinstance(obj['project_mapping'], dict) or any(v not in obj['projects'] for v in obj['project_mapping'].values()):
            raise ValueError(f'{ident}.project_mapping invalid')
        mem = obj['memory']
        if not isinstance(mem, dict) or set(mem) != set(MEMORY_TYPES):
            raise ValueError(f'{ident}.memory invalid classes')
        for kind, items in mem.items():
            if not isinstance(items, list): raise ValueError(f'{ident}.memory.{kind} must be array')
            for item in items:
                if not isinstance(item, dict) or set(item) - {'statement', 'evidence_node_ids', 'source_memory_refs', 'change', 'scope', 'attributes'}:
                    raise ValueError(f'{ident}.memory.{kind} unknown schema')
                _text(item.get('statement'), f'{ident}.memory.{kind}.statement')
                _references(item.get('evidence_node_ids'), ids, f'{ident}.memory.{kind}.evidence_node_ids', nonempty=True)
                if item.get('change') not in ('new', 'retain', 'revise', 'merge'):
                    raise ValueError(f'{ident}.memory.{kind}.change invalid')
                refs = item.get('source_memory_refs')
                if not isinstance(refs, list) or any(not isinstance(v, str) for v in refs) or len(refs) != len(set(refs)):
                    raise ValueError(f'{ident}.memory.{kind}.source_memory_refs invalid')
                if (item['change'] == 'new') != (not refs):
                    raise ValueError(f'{ident}.memory.{kind}.change/source refs mismatch')
        relations = obj['project_relations']
        if not isinstance(relations, list): raise ValueError(f'{ident}.project_relations invalid')
        seen = set()
        for edge in relations:
            if not isinstance(edge, dict) or set(edge) != {'from_project', 'to_project', 'relation', 'evidence_node_ids'}:
                raise ValueError(f'{ident}.project_relations schema invalid')
            if edge['from_project'] not in obj['projects'] or edge['to_project'] not in obj['projects'] or edge['from_project'] == edge['to_project']:
                raise ValueError(f'{ident}.project_relations endpoint invalid')
            _text(edge['relation'], 'source relation')
            _references(edge['evidence_node_ids'], ids, 'source relation evidence', nonempty=True)
            signature = (edge['from_project'], edge['to_project'], edge['relation'],
                tuple(sorted(edge['evidence_node_ids'])))
            if signature in seen: raise ValueError('Duplicate source relation')
            seen.add(signature)
        indexed[ident] = obj
    ordered = sorted(indexed.values(), key=lambda w: w['start_date'])
    if tail_window_id is not None and (not ordered or len(ordered) < 2
            or ordered[-1]['id'] != tail_window_id):
        raise ValueError('Declared tail window must be the exact final monthly window')
    for previous, current in zip(ordered, ordered[1:]):
        delta = (_date(current['start_date']) - _date(previous['start_date'])).days
        is_tail = tail_window_id is not None and current['id'] == tail_window_id
        if is_tail:
            if not (0 < delta < step and delta % 7 == 0):
                raise ValueError('Declared tail window must shorten only the final schedule step')
        elif delta != step:
            raise ValueError('Monthly schedule is not regular at configured step')
    return ordered


def build_catalogs(prior, windows):
    from graph_context_mem.storage.project_ids import reserve_project_id, short_project_id
    catalogs = copy.deepcopy(prior['catalogs'])
    nodes = copy.deepcopy(prior['nodes'])
    owners={}
    for row in catalogs['projects']:
        reserve_project_id(owners,row['candidate_id'],row['ref'])
    for project in prior['projects']:
        if project['id'] not in owners:owners[project['id']]=('historical',project['id'])
    for window in windows:
        for node in window['nodes']:
            ident = node['node_id']
            if ident in nodes and nodes[ident] != node:
                raise ValueError(f'Historical node changed: {ident!r}')
            nodes[ident] = node
        for name, members in window['projects'].items():
            ref = _ref('monthly-project', [window['id'], name])
            if any(row['ref']==ref for row in catalogs['projects']):continue
            entry = dict(ref=ref, window_id=window['id'], source_name=name, node_ids=members,
                candidate_id=reserve_project_id(owners,short_project_id([ref]),ref), source_record={name: members})
            if 'project_summaries' in window:
                entry['summary'] = window['project_summaries'][name]
            if not any(row['ref'] == ref for row in catalogs['projects']): catalogs['projects'].append(entry)
        for kind in MEMORY_TYPES:
            for index, item in enumerate(window['memory'][kind]):
                ref = _ref('monthly-memory', [window['id'], kind, index])
                entry = dict(ref=ref, window_id=window['id'], type=kind, index=index,
                    candidate_id=_ref('global-memory', [ref]), source_record=item)
                if not any(row['ref'] == ref for row in catalogs['memory']): catalogs['memory'].append(entry)
    return dict(catalogs, nodes=nodes, windows=[{k: w[k] for k in ('id', 'start_date', 'end_date')} for w in windows])


def _fields(item, required, optional, field):
    if not isinstance(item, dict) or not required <= item.keys() or item.keys() - required - optional:
        raise ValueError(f'{field}: unknown or missing fields')


def _history(item, old, owned):
    clean = copy.deepcopy(item)
    history = copy.deepcopy(old.get('history', [])) if old else []
    if old and {k: v for k, v in old.items() if k not in owned} != item:
        history.append({k: copy.deepcopy(v) for k, v in old.items() if k not in owned})
    clean['history'] = history
    return clean


def transition(prior, payload, catalog):
    from graph_context_mem.common.content_status import reject_contentless_evidence
    reject_contentless_evidence(payload, catalog['nodes'])
    required = {'summary', 'projects', 'project_merges', 'memory', 'project_relations'}
    _fields(payload, required, set(), 'proposal')
    _text(payload['summary'], 'summary', blank=not catalog['nodes'])
    old_projects = {p['id']: p for p in prior['projects']}
    canonical_old = {k: p for k, p in old_projects.items() if p['status'] != 'merged'}
    source_projects = {r['ref']: r for r in catalog['projects']}
    project_candidates = {r['candidate_id']: r['ref'] for r in catalog['projects']}
    if not isinstance(payload['projects'], list) or not isinstance(payload['project_merges'], list):
        raise ValueError('projects/project_merges must be arrays')
    projects, assigned = {}, set()
    for item in payload['projects']:
        _fields(item, {'id', 'name', 'status', 'summary', 'node_ids', 'source_project_refs', 'evidence_node_ids'}, {'attributes'}, 'project')
        ident = item['id']; _text(ident, 'project.id')
        if ident in projects or (ident not in canonical_old and ident not in project_candidates) or (ident in old_projects and ident not in canonical_old):
            raise ValueError(f'Unknown, merged or duplicate project ID {ident!r}')
        _text(item['name'], f'{ident}.name'); _text(item['summary'], f'{ident}.summary')
        if item['status'] not in ('active', 'completed', 'paused', 'uncertain'):
            raise ValueError(f'{ident}.status invalid')
        for key, allowed in [('node_ids', catalog['nodes']), ('source_project_refs', source_projects), ('evidence_node_ids', catalog['nodes'])]:
            _references(item[key], allowed, f'{ident}.{key}', nonempty=True)
        if ident not in canonical_old and project_candidates[ident] not in item['source_project_refs']:
            raise ValueError(f'{ident}: candidate origin ref must be assigned')
        for ref in item['source_project_refs']:
            if ref in assigned: raise ValueError(f'Duplicate monthly project ownership: {ref}')
            if not set(source_projects[ref]['node_ids']) <= set(item['node_ids']):
                raise ValueError(f'{ident}: source project membership loss {ref}')
            assigned.add(ref)
        old = canonical_old.get(ident)
        if old and (not set(old['node_ids']) <= set(item['node_ids']) or not set(old['source_project_refs']) <= set(item['source_project_refs'])):
            raise ValueError(f'{ident}: prior project membership/source loss')
        view = _history(item, old, {'history', 'nodes', 'aliases'})
        aliases = list(old.get('aliases', [])) if old else []
        if old and old['name'] != item['name'] and old['name'] not in aliases: aliases.append(old['name'])
        view.update(aliases=aliases, nodes=[copy.deepcopy(catalog['nodes'][n]) for n in item['node_ids']])
        projects[ident] = view
    if assigned != set(source_projects): raise ValueError('projects must cover every monthly project ref exactly once')
    merged, output_endpoints = set(), set(projects)
    for merge in payload['project_merges']:
        _fields(merge, {'source_ids', 'target_id', 'reason', 'evidence_node_ids'}, set(), 'project merge')
        _references(merge['source_ids'], canonical_old, 'merge.source_ids', nonempty=True)
        _references(merge['evidence_node_ids'], catalog['nodes'], 'merge.evidence_node_ids', nonempty=True)
        _text(merge['reason'], 'merge.reason')
        target = merge['target_id']
        if not isinstance(target, str) or target not in output_endpoints: raise ValueError('Merge target must be current canonical proposal project')
        for source in merge['source_ids']:
            if source in merged or source in projects or source == target: raise ValueError('Merge cycle/chain/duplicate endpoint')
            old = canonical_old[source]
            if not set(old['node_ids']) <= set(projects[target]['node_ids']) or not set(old['source_project_refs']) <= set(projects[target]['source_project_refs']):
                raise ValueError(f'Merge loses nodes/source refs: {source}')
            tombstone = copy.deepcopy(old)
            tombstone['history'].append({k: copy.deepcopy(v) for k, v in old.items() if k not in {'history', 'nodes'}})
            tombstone.update(status='merged', merged_into=target, merge_reason=merge['reason'], merge_evidence_node_ids=merge['evidence_node_ids'])
            projects[source] = tombstone; merged.add(source)
    if set(canonical_old) - set(projects): raise ValueError('Prior project omitted without explicit merge')
    for ident, old in old_projects.items():
        if old['status'] == 'merged': projects[ident] = copy.deepcopy(old)
    for ident, tombstone in projects.items():
        if tombstone['status'] != 'merged':
            continue
        target, seen = tombstone['merged_into'], {ident}
        while target in projects and projects[target]['status'] == 'merged':
            if target in seen:
                raise ValueError('Merge redirect cycle')
            seen.add(target)
            target = projects[target]['merged_into']
        if target not in output_endpoints:
            raise ValueError('Merge redirect must resolve to a current canonical project')
        if target != tombstone['merged_into']:
            tombstone['history'].append({k: copy.deepcopy(v) for k, v in tombstone.items()
                if k not in {'history', 'nodes'}})
            tombstone['merged_into'] = target
    memories = payload['memory']
    if not isinstance(memories, dict) or set(memories) != set(MEMORY_TYPES): raise ValueError('memory requires four classes')
    current_memory, global_ids = {}, set()
    for kind in MEMORY_TYPES:
        old = {m['id']: m for m in prior['memory'][kind]}
        refs = {r['ref']: r for r in catalog['memory'] if r['type'] == kind}
        candidates = {r['candidate_id']: r['ref'] for r in refs.values()}
        if not isinstance(memories[kind], list): raise ValueError(f'memory.{kind} requires array')
        output, assigned_active = {}, set()
        for item in memories[kind]:
            _fields(item, {'id', 'statement', 'status', 'evidence_node_ids', 'source_memory_refs'}, {'scope', 'attributes'}, f'memory.{kind}')
            ident = item['id']; _text(ident, 'memory.id')
            if ident in global_ids or (ident not in old and ident not in candidates): raise ValueError(f'Unknown/duplicate memory ID {ident!r}')
            global_ids.add(ident)
            _text(item['statement'], f'{ident}.statement')
            if item['status'] not in ('active', 'uncertain', 'superseded'): raise ValueError(f'{ident}.status invalid')
            _references(item['evidence_node_ids'], catalog['nodes'], f'{ident}.evidence_node_ids', nonempty=True)
            _references(item['source_memory_refs'], refs, f'{ident}.source_memory_refs', nonempty=True)
            if ident not in old and candidates[ident] not in item['source_memory_refs']: raise ValueError(f'{ident}: candidate origin missing')
            if ident in old and not set(old[ident]['source_memory_refs']) <= set(item['source_memory_refs']): raise ValueError(f'{ident}: prior memory source loss')
            if item['status'] == 'active':
                if assigned_active.intersection(item['source_memory_refs']): raise ValueError('Duplicate active memory source attribution')
                assigned_active.update(item['source_memory_refs'])
            output[ident] = _history(item, old.get(ident), {'history'})
        if set(old) - set(output): raise ValueError(f'Prior memory omitted in {kind}')
        current_memory[kind] = list(output.values())
    relations, signatures = payload['project_relations'], set()
    if not isinstance(relations, list): raise ValueError('project_relations requires array')
    endpoints = {k for k, p in projects.items() if p['status'] != 'merged'}
    for edge in relations:
        _fields(edge, {'from_project_id', 'to_project_id', 'relation', 'evidence_node_ids'}, set(), 'project relation')
        source, target = edge['from_project_id'], edge['to_project_id']
        if not isinstance(source, str) or not isinstance(target, str) or source not in endpoints or target not in endpoints or source == target:
            raise ValueError('project relation unknown/merged/self endpoint')
        _text(edge['relation'], 'relation.label')
        _references(edge['evidence_node_ids'], catalog['nodes'], 'relation.evidence_node_ids', nonempty=True)
        signature = (source, target, edge['relation'])
        if signature in signatures: raise ValueError('Duplicate project relation')
        signatures.add(signature)
    state = copy.deepcopy(prior)
    state.update(summary=payload['summary'], projects=list(projects.values()), memory=current_memory,
        project_relations=copy.deepcopy(relations), nodes=copy.deepcopy(catalog['nodes']),
        catalogs={key: copy.deepcopy(catalog[key]) for key in ('projects', 'memory')})
    return state


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.project_evolution_state')
del _preserve_public_identity
