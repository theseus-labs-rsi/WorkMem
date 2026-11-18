"""Read-only, content-bound catalog of published calendar Replay artifacts.

Canonical evidence is validated by graph_workspace. No writer locks, directories,
checkpoints, providers, or generated artifacts are created by this reader.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import hashlib
import json
from pathlib import Path
import re

from graph_context_mem.build.workspace import checked_path, load_workspace, read_object
from graph_context_mem.build.node.models import digest
from graph_context_mem.storage.node_references import materialize_replay, node_digest
from graph_context_mem.build.day.schema import project_daily_nodes, validate_daily_result
from graph_context_mem.storage.summaries import validate_project_summaries
from graph_context_mem.storage.project_ids import reserve_project_id, short_project_id, validate_project_ids


@dataclass
class ReplaySnapshot:
    root: Path
    dataset: str
    snapshot_id: str
    nodes: dict
    node_dates: dict
    records: dict
    edges: list
    children: dict
    parents: dict
    levels: dict
    diagnostics: list


_SUCCESS = {'completed', 'reused', 'complete', 'empty', 'passed'}
_LEVELS = ('final', 'month', 'week', 'day', 'node')
_RAW_KEYS = {'nodes', 'raw', 'raw_node', 'raw_nodes', 'raw_content', 'raw_payload'}


def _clean(value):
    """Legacy histories may embed nodes even inside otherwise derived fields."""
    if isinstance(value, dict):
        if 'node_id' in value:
            return {k: _clean(v) for k, v in value.items()
                    if k in {'node_id', 'node_type', 'summary', 'top_summary', 'topsummary', 'graph_date'}}
        return {k: _clean(v) for k, v in value.items() if k not in _RAW_KEYS}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def _text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return '\n\n'.join(f'{k}: {_text(v)}' for k, v in value.items())
    if isinstance(value, list):
        return '\n'.join(_text(v) for v in value)
    return '' if value is None else str(value)


def _native_ref(prefix, parts):
    value = json.dumps(parts, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return prefix + ':' + hashlib.sha256(value).hexdigest()


def _date(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError('invalid Replay date')
    return value


def _idle(root, manifest=None):
    if (root / '.pipeline/workspace.lock').exists():
        raise ValueError('workspace has an active writer; retry after publication')
    if manifest is not None and any(manifest.get(k, {}).get('status') in {'running', 'summarizing'}
                                   for k in ('daily_replay', 'weekly_replay', 'monthly_replay', 'project_evolution')):
        raise ValueError('Replay stage has an active writer; retry after publication')
    if manifest is not None and manifest.get('status') == 'summarizing':
        raise ValueError('workspace node summaries have an active writer')


def load_replay_snapshot(workspace, dataset=None, *, final_store=None):
    """Read a consistent immutable view; only manifest-certified rows qualify.

    Missing/stale stages are diagnostics. A certified artifact that fails its
    identity, membership, summary projection or content digest is rejected.
    """
    project_id_owners={}
    root = checked_path(workspace)
    _idle(root)
    initial_manifest = read_object(root / 'manifest.json')
    _idle(root, initial_manifest)
    captured = {}

    def capture(path):
        path = checked_path(path)
        if root not in path.parents:
            raise ValueError('Replay path escapes workspace')
        data = path.read_bytes()
        if path in captured and captured[path] != data:
            raise ValueError('inconsistent workspace read')
        captured[path] = data
        return data

    # Bind everything independently read by load_workspace, including enriched
    # summaries and source attachments. Never touch the original external files.
    paths = [root / 'manifest.json', root / '.pipeline/identity.json', root / 'undated-nodes.jsonl']
    for kind in ('nodes', 'edges'):
        paths.append(root / initial_manifest['source'][kind]['snapshot'])
    paths += [root / x['snapshot'] for x in initial_manifest['source'].get('attachments', [])]
    paths += [root / d['path'] / name for d in initial_manifest['days'] for name in ('nodes.jsonl', 'edges.jsonl')]
    for path in paths:
        capture(path)
    manifest, daily_nodes, daily_edges = load_workspace(root)
    if manifest != initial_manifest:
        raise ValueError('inconsistent workspace manifest read')
    nodes = {n['node_id']: n for members in daily_nodes.values() for n in members}
    node_dates = {n['node_id']: d['date'] for d in manifest['days'] for n in daily_nodes[d['path']]}
    external = None
    if final_store is not None:
        from graph_context_mem.retrieval.vector.sources import load_external_final
        external = load_external_final(final_store, nodes)
    diagnostics, records, children, parents, edges = [], {}, {}, {}, []
    native_refs, node_refs, window_refs, values = {}, {}, {}, {}
    expected_counts = {}

    def link(parent, child):
        if parent == child:
            return
        if child not in children.setdefault(parent, []):
            children[parent].append(child)
        if parent not in parents.setdefault(child, []):
            parents[child].append(parent)

    def add(level, kind, ident, title, summary, start, end, members=(), evidence=None,
            payload=None, origin_id=None, **extra):
        members = list(dict.fromkeys(members))
        evidence = members if evidence is None else list(dict.fromkeys(evidence))
        if not set(members + evidence) <= nodes.keys():
            raise ValueError('Replay references unknown evidence node')
        start, end = _date(start), _date(end)
        if start > end:
            raise ValueError('invalid Replay interval')
        available = max([end] + [node_dates[n] for n in members + evidence])
        key = (level, kind, ident)
        ref = ':'.join((level, kind, digest(key)))
        if ref in records:
            raise ValueError('duplicate Replay record identity')
        records[ref] = dict(ref=ref, id=ident, level=level, kind=kind, title=title,
            summary=_text(summary), start_date=start, end_date=end, available_from=available,
            node_ids=members, evidence_node_ids=evidence, source_refs=[],
            origin_id=origin_id or ident, payload=_clean(payload or {}), **extra)
        children[ref], parents[ref] = [], []
        return ref

    for ident, node in nodes.items():
        day = node_dates[ident]
        summary = node.get('top_summary', node.get('topsummary', ''))
        if not summary:
            summary = node.get('summary', [])
        node_refs[ident] = add('node', 'node', ident, str(node.get('title') or ident), summary,
            day, day, [ident], payload={k: node[k] for k in
                ('node_type', 'summary', 'top_summary', 'topsummary', 'source_id', 'root_id', 'graph_date') if k in node},
            node_type=node.get('node_type'))

    def certified(level, ident, row, *, current=False):
        stage_name = {'day': 'daily_replay', 'week': 'weekly_replay', 'month': 'monthly_replay'}[level]
        stage_stale = manifest.get(stage_name, {}).get('status') in {'stale', 'blocked', 'conflict'}
        if (stage_stale or row.get('status') not in _SUCCESS
                or current and row.get('published_current') is not True):
            diagnostics.append(dict(level=level, id=ident, code='not_current', status=row.get('status', 'not_built')))
            return False
        return True

    def read_public(path):
        # Use the strict workspace parser; captured bytes and post-check protect
        # against a concurrent replacement between the two reads.
        capture(path)
        value = read_object(path)
        capture(path)
        return value

    def validate_members(value, expected, level):
        if 'nodes' in value:
            actual = value['nodes']
            members = [nodes[n] for n in expected]
            if actual == members:
                return
            if level == 'day' and actual == project_daily_nodes(members):
                return
            if level == 'week':
                fields = ('node_id', 'summary', 'top_summary', 'topsummary', 'summary_status')
                index = [{k: n[k] for k in fields if k in n} for n in members]
                # Older compact publications predate the optional status field.
                # When present, its value must still match the canonical node.
                legacy_index = [{k: v for k, v in n.items() if k != 'summary_status'} for n in index]
                if actual == index or actual == legacy_index:
                    return
            raise ValueError('Replay membership or node summary index mismatch')
        materialized = materialize_replay(value, nodes)
        if [n['node_id'] for n in materialized['nodes']] != expected:
            raise ValueError('Replay node membership mismatch')

    def index_window(level, ident, start, end, value, members):
        allowed = set(members)
        ref = add(level, 'window', ident, ident, value.get('summary', ''), start, end, members,
                  payload=value, status=value.get('status', 'published'))
        window_refs[(level, ident)] = ref
        values[(level, ident)] = value
        summary = value.get('summary', '')
        units = summary.items() if isinstance(summary, dict) else [('summary', summary)] if summary else []
        for index, (title, detail) in enumerate(units):
            citations = list(dict.fromkeys(re.findall(r'\[([^\[\]\n]+)\]', _text(detail))))
            known = [node_id for node_id in citations if node_id in nodes]
            if not set(known) <= allowed:
                raise ValueError('Replay summary citation is outside window membership')
            unknown = [node_id for node_id in citations if node_id not in nodes]
            basis = 'explicit_node_citations' if known else 'window_membership'
            child = add(level, 'summary', f'{ident}:summary:{index}', title, detail,
                        start, end, known or members, evidence=known,
                        payload={'key': title, 'value': detail, 'evidence_basis': basis},
                        origin_id=ident, evidence_basis=basis)
            if unknown:
                diagnostics.append(dict(level=level, id=records[child]['id'],
                    code='unresolved_summary_citations', count=len(unknown)))
            link(ref, child)
        for kind, items in value.get('memory', {}).items():
            if not isinstance(items, list):
                raise ValueError('Replay memory class must be an array')
            for index, item in enumerate(items):
                evidence = item.get('evidence_node_ids', [])
                if not set(evidence) <= allowed:
                    raise ValueError('Replay memory evidence is outside window membership')
                child_id = item.get('id') or f'{level}:{ident}:memory:{kind}:{index}'
                child = add(level, 'memory', child_id, item.get('statement', child_id), item.get('statement', ''),
                    start, end, evidence, payload=item, origin_id=ident, memory_kind=kind,
                    status=item.get('status', 'published'), scope=_clean(item.get('scope')))
                records[child]['_native_sources'] = item.get('source_memory_refs', [])
                prefix = 'monthly-memory' if level == 'month' else 'memory'
                native_refs[_native_ref(prefix, [ident, kind, index])] = child
                native_refs[child_id] = child
                link(ref, child)
        projects = value.get('projects', {})
        validate_project_ids(value)
        if 'project_summaries' in value:
            validate_project_summaries(value)
        iterator = projects.items() if isinstance(projects, dict) else ((p['name'], p) for p in projects)
        local_projects = {}
        for name, item in iterator:
            item = {'node_ids': item} if isinstance(item, list) else dict(item)
            summary = value.get('project_summaries', {}).get(name, item.get('summary', ''))
            if not isinstance(summary, str) or summary.strip() == name.strip():
                summary = ''
            if summary:
                item['summary'] = summary
            members = item.get('node_ids', [])
            if not set(members + item.get('evidence_node_ids', [])) <= allowed:
                raise ValueError('Replay project evidence is outside window membership')
            ident_project = item.get('id') or value.get('project_ids',{}).get(name) or short_project_id([ident,name])
            reserve_project_id(project_id_owners,ident_project,(level,ident,name))
            child = add(level, 'project', ident_project, name, summary, start, end,
                members, evidence=item.get('evidence_node_ids', members), payload=item, origin_id=ident,
                aliases=list(dict.fromkeys([name] + item.get('aliases', []))),
                status=item.get('status', 'published'), project_ids=[ident_project])
            records[child]['summary_status'] = 'available' if summary.strip() else 'missing'
            records[child]['_native_sources'] = list(item.get('source_project_refs', []))
            prefix = 'monthly-project' if level == 'month' else 'project'
            native_refs[_native_ref(prefix, [ident, name])] = child
            native_refs[ident_project] = child
            local_projects[name] = child
            local_projects[ident_project] = child
            if level == 'month':
                records[child]['_native_sources'] += [k for k, target in value.get('project_mapping', {}).items() if target == name]
            link(ref, child)
            for n in members:
                link(child, node_refs[n])
        for index, edge in enumerate(value.get('project_relations', [])):
            source = local_projects.get(edge.get('from_project_id', edge.get('from_project')))
            target = local_projects.get(edge.get('to_project_id', edge.get('to_project')))
            if source is None or target is None:
                raise ValueError('unknown derived project relation endpoint')
            evidence = edge.get('evidence_node_ids', [])
            if not set(evidence) <= allowed:
                raise ValueError('unknown project relation evidence')
            edges.append(dict(id=f'{level}:{ident}:relation:{index}', source_ref=source, target_ref=target,
                source_id=records[source]['id'], target_id=records[target]['id'],
                relation_type=edge.get('relation', edge.get('relation_type', 'related')),
                origin='derived_project', evidence_node_ids=list(evidence)))
        return ref

    day_stage = manifest.get('daily_replay', {})
    expected_counts['day'] = len(manifest['days'])
    for day in manifest['days']:
        ident = day['date']
        row = day_stage.get('days', {}).get(ident, {})
        if not certified('day', ident, row):
            continue
        value = read_public(root / day['path'] / 'replay.json')
        members = daily_nodes[day['path']]
        validate_daily_result(value, ident, members)
        validate_members(value, [n['node_id'] for n in members], 'day')
        ref = index_window('day', ident, ident, ident, value, [n['node_id'] for n in members])
        for n in members:
            link(ref, node_refs[n['node_id']])

    expected_counts['week'] = len(manifest['weeks'])
    for week in manifest['weeks']:
        ident = week['path']
        row = manifest.get('weekly_replay', {}).get('weeks', {}).get(ident, {})
        if not certified('week', ident, row, current=True):
            continue
        value = read_public(root / ident / 'replay.json')
        days = [d for d in manifest['days'] if d['path'].startswith(ident + '/')]
        members = [n['node_id'] for d in days for n in daily_nodes[d['path']]]
        if (value.get('id') != ident or value.get('start_date') != week['start_date']
                or value.get('end_date') != week['end_date'] or value.get('timezone') != 'Asia/Shanghai'):
            raise ValueError('Weekly Replay calendar identity mismatch')
        validate_members(value, members, 'week')
        ref = index_window('week', ident, week['start_date'], week['end_date'], value, members)
        for day in days:
            if ('day', day['date']) in window_refs:
                link(ref, window_refs[('day', day['date'])])

    month_stage = manifest.get('monthly_replay', {})
    month_rows = month_stage.get('windows', [])
    if external:
        month_rows = [{**{k:v[k] for k in ('id','start_date','end_date','week_ids')},
            'status':'complete','published_current':True} for v in external['monthly'].values()]
    expected_counts['month'] = month_stage.get('planned_total', len(month_rows))
    for row in month_rows:
        ident = row['id']
        if not external and not certified('month', ident, row, current=True):
            continue
        start, end = _date(row['start_date']), _date(row['end_date'])
        value = external['monthly'][ident] if external else read_public(root / f'replay-{ident}.json')
        week_ids = row['week_ids']
        if (value.get('id') != ident or value.get('start_date') != start or value.get('end_date') != end
                or value.get('week_ids') != week_ids or value.get('timezone') != 'Asia/Shanghai'):
            raise ValueError('Monthly Replay calendar identity mismatch')
        members = [n['node_id'] for d in manifest['days'] if d['path'].split('/')[0] in week_ids
                   for n in daily_nodes[d['path']]]
        validate_members(value, members, 'month')
        ref = index_window('month', ident, start, end, value, members)
        for week in week_ids:
            if ('week', week) in window_refs:
                link(ref, window_refs[('week', week)])

    final_stage = manifest.get('project_evolution', {})
    if external:
        final_stage = dict(status='complete',published_current=True,
            processed_window_ids=external['final']['processed_window_ids'],current_revision=external['final']['revision'])
    expected_counts['final'] = 1
    if final_stage.get('published_current') is True and final_stage.get('status') in {'complete', 'waiting'}:
        value = external['final'] if external else read_public(root / 'replay-final.json')
        processed = final_stage.get('processed_window_ids', [])
        if (not processed or value.get('processed_window_ids') != processed
                or value.get('revision') != final_stage.get('current_revision')
                or value.get('status') != final_stage.get('status')):
            raise ValueError('Final Replay publication identity mismatch')
        sources = []
        for ident in processed:
            if ('month', ident) not in window_refs:
                raise ValueError('Final Replay references an unpublished monthly source')
            sources.append(records[window_refs[('month', ident)]])
        members = list(dict.fromkeys(n for r in sources for n in r['node_ids']))
        # Final controller stores node catalog order, so authenticate identity
        # and content without imposing the calendar ordering on that map.
        materialized = materialize_replay(value, nodes)
        if set(n['node_id'] for n in materialized['nodes']) != set(members):
            raise ValueError('Final Replay node membership mismatch')
        if 'nodes' in value and any(node_digest(n) != node_digest(nodes[n['node_id']]) for n in value['nodes']):
            raise ValueError('Final Replay legacy node digest mismatch')
        ref = index_window('final', 'final', min(r['start_date'] for r in sources),
            max(r['end_date'] for r in sources), value, members)
        for r in sources:
            link(ref, r['ref'])
    elif final_stage:
        diagnostics.append(dict(level='final', code='not_current', status=final_stage.get('status')))

    for record in records.values():
        native = record.pop('_native_sources', [])
        refs = [native_refs[r] for r in native if r in native_refs]
        unresolved = [r for r in native if r not in native_refs]
        if unresolved:
            record['payload']['unresolved_source_refs'] = unresolved
            diagnostics.append(dict(level=record['level'], id=record['id'], code='unresolved_source_refs', count=len(unresolved)))
        refs += [node_refs[n] for n in record['evidence_node_ids'] if node_refs[n] != record['ref']]
        record['source_refs'] = list(dict.fromkeys(refs))

    raw_edges = {e['edge_id']: e for items in daily_edges.values() for e in items}
    for ident, edge in raw_edges.items():
        source, target = edge['from_node_id'], edge['to_node_id']
        if source not in node_refs or target not in node_refs:
            continue
        edges.append(dict(id=ident, source_ref=node_refs[source], target_ref=node_refs[target],
            source_id=source, target_id=target, relation_type=edge.get('relation_type', edge.get('relation', edge.get('edge_type', 'related'))),
            origin='raw_graph', evidence_node_ids=[source, target]))

    levels = {'node': 'available' if nodes else 'empty'}
    stages = {'day': day_stage, 'week': manifest.get('weekly_replay', {}), 'month': month_stage, 'final': final_stage}
    for level, stage in stages.items():
        count = sum(r['level'] == level and r['kind'] == 'window' for r in records.values())
        if count:
            levels[level] = 'available' if count == expected_counts[level] else 'partial'
        else:
            levels[level] = 'stale' if stage.get('status') == 'stale' else 'not_built'

    _idle(root, read_object(root / 'manifest.json'))
    for path, data in captured.items():
        if checked_path(path).read_bytes() != data:
            raise ValueError('inconsistent workspace read; source changed during catalog loading')
    hashes = {str(p.relative_to(root)): hashlib.sha256(v).hexdigest() for p, v in sorted(captured.items())}
    if external:
        for path, checksum in external['captured'].items():
            if hashlib.sha256(checked_path(path).read_bytes()).hexdigest()!=checksum:
                raise ValueError('External source changed during snapshot read')
        hashes['external_final'] = external['captured']
    snapshot_id = digest(hashes)
    bound = {ref: f'replay:{snapshot_id}:{ref}' for ref in records}
    for ref, record in records.items():
        record['ref'] = bound[ref]
        record['source_refs'] = [bound[r] for r in record['source_refs']]
    for edge in edges:
        edge['source_ref'], edge['target_ref'] = bound[edge['source_ref']], bound[edge['target_ref']]
    return ReplaySnapshot(root, str(dataset or root.name), snapshot_id, nodes, node_dates,
        {bound[k]: v for k, v in records.items()}, edges,
        {bound[k]: [bound[r] for r in v] for k, v in children.items()},
        {bound[k]: [bound[r] for r in v] for k, v in parents.items()}, levels, diagnostics)


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.replay_workspace_catalog')
del _preserve_public_identity
