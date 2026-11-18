"""Standalone immutable four-week Agent Replay. No weekly/daily implementation imports."""
from __future__ import annotations

import argparse
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import traceback
from zoneinfo import ZoneInfo

from graph_context_mem.build.month.prompt import build_monthly_prompt
from graph_context_mem.storage.replay_summary import render_replay_summary
from graph_context_mem.storage.node_references import compact_replay, materialize_replay, node_catalog as index_nodes, node_digest

MEMORY_TYPES = ('fact', 'procedure', 'preference', 'experience')
TIMEZONE = 'Asia/Shanghai'


@dataclass(frozen=True)
class MonthlyReplayConfig:
    step_days: int = 14
    workers: int = 2
    timeout_seconds: int = 1800
    max_corrections: int = 5
    max_regenerations: int = 3
    construction_language: str = 'zh'

    def __post_init__(self):
        from graph_context_mem.build.language import validate_language
        validate_language(self.construction_language)
        for field in ('step_days', 'workers', 'timeout_seconds'):
            value = getattr(self, field)
            if type(value) is not int or value < 1:
                raise ValueError(f'{field} must be a positive integer')
        if self.step_days % 7:
            raise ValueError('step_days must be a multiple of 7')
        for field in ('max_corrections', 'max_regenerations'):
            if type(getattr(self, field)) is not int or getattr(self, field) < 0:
                raise ValueError(f'{field} must be a nonnegative integer')


def _date(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValueError(f'Invalid natural date: {value!r}')
    return date.fromisoformat(value)


def _days(start, count):
    return [str(start + timedelta(days=i)) for i in range(count)]


def plan_monthly_windows(start_date, end_date, *, step_days=14, close_tail=False):
    """Full 28-day windows; uncovered ranges include internal gaps for steps >28."""
    MonthlyReplayConfig(step_days=step_days)
    if type(close_tail) is not bool:
        raise ValueError('close_tail must be bool')
    start, end = _date(start_date), _date(end_date)
    if start > end:
        raise ValueError('start_date must not exceed end_date')
    windows, covered = [], set()
    first = start
    while first + timedelta(days=27) <= end:
        last = first + timedelta(days=27)
        weeks = [f'{first + timedelta(days=i)}_{first + timedelta(days=i+6)}' for i in (0, 7, 14, 21)]
        windows.append(dict(id=f'{first}_{last}', start_date=str(first), end_date=str(last), week_ids=weeks))
        covered.update(_days(first, 28))
        first += timedelta(days=step_days)
    tail_window_id = None
    if close_tail and windows and _date(windows[-1]['end_date']) < end:
        if (end - start).days % 7 != 6:
            raise ValueError('Tail closure requires a whole-week calendar range')
        first = end - timedelta(days=27)
        weeks = [f'{first + timedelta(days=i)}_{first + timedelta(days=i+6)}' for i in (0, 7, 14, 21)]
        tail_window_id = f'{first}_{end}'
        windows.append(dict(id=tail_window_id, start_date=str(first), end_date=str(end), week_ids=weeks))
        covered.update(_days(first, 28))
    uncovered, cursor = [], start
    while cursor <= end:
        if str(cursor) in covered:
            cursor += timedelta(days=1)
            continue
        first = cursor
        while cursor <= end and str(cursor) not in covered:
            cursor += timedelta(days=1)
        uncovered.append(dict(start_date=str(first), end_date=str(cursor - timedelta(days=1))))
    result = dict(windows=windows, uncovered_date_ranges=uncovered)
    if tail_window_id is not None:
        result['tail_window_id'] = tail_window_id
    return result


def _json(value):
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n'


def _unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f'Duplicate JSON key {key!r}')
        obj[key] = value
    return obj


def _nonfinite(value):
    raise ValueError(f'Nonfinite JSON number {value}')


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        _nonfinite(value)
    return number


def _read_json(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(f'Expected regular JSON file: {path.name}')
    return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique,
                      parse_constant=_nonfinite, parse_float=_finite_float)


def _write(path, value, *, text=False):
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8') as handle:
        handle.write(value if text else _json(value))


def _publish(path, value):
    descriptor, temporary = tempfile.mkstemp(prefix='.monthly-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
            handle.write(_json(value))
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _text(value, field, *, blank=False):
    if not isinstance(value, str) or (not blank and not value.strip()):
        raise ValueError(f'{field} must be a {"string" if blank else "nonempty string"}')


def _references(value, allowed, field, *, nonempty=False):
    if not isinstance(value, list) or (nonempty and not value):
        raise ValueError(f'{field} must be {"a nonempty" if nonempty else "an"} array')
    seen = set()
    for ref in value:
        if not isinstance(ref, str) or ref not in allowed or ref in seen:
            raise ValueError(f'{field}: unknown or duplicate reference {ref!r}')
        seen.add(ref)


def _node_day(node):
    raw, day = node.get('graph_date'), None
    if raw is not None:
        _text(raw, 'node.graph_date')
        if len(raw) == 10:
            day = _date(raw)
        else:
            stamp = datetime.fromisoformat(raw.replace('Z', '+00:00'))
            zone = ZoneInfo(TIMEZONE)
            day = stamp.replace(tzinfo=zone).date() if stamp.tzinfo is None else stamp.astimezone(zone).date()
    for field in ('event_time_ms', 'timestamp_ms'):
        value = node.get(field)
        if value is not None:
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(f'node.{field} invalid clock')
            try:
                converted = datetime.fromtimestamp(value / 1000, ZoneInfo(TIMEZONE)).date()
            except (ValueError, OverflowError, OSError):
                raise ValueError(f'node.{field} invalid clock') from None
            if day is None:
                day = converted
    if day is None:
        raise ValueError(f'node {node.get("node_id")!r} has no date clock')
    return str(day)


def _nodes(value, field):
    if not isinstance(value, list):
        raise ValueError(f'{field} must be an array')
    ids = set()
    for node in value:
        if not isinstance(node, dict):
            raise ValueError(f'{field} must contain node objects')
        _text(node.get('node_id'), f'{field}.node_id')
        if node['node_id'] in ids:
            raise ValueError(f'{field}: duplicate node {node["node_id"]!r}')
        ids.add(node['node_id'])
        _node_day(node)
    return ids


def _memory(value, ids, field, *, catalog=None, source_metadata=False):
    if not isinstance(value, dict) or set(value) != set(MEMORY_TYPES):
        raise ValueError(f'{field} must contain four memory arrays')
    for kind, items in value.items():
        if not isinstance(items, list):
            raise ValueError(f'{field}.{kind} must be an array')
        for index, item in enumerate(items):
            path = f'{field}.{kind}[{index}]'
            required = {'statement', 'evidence_node_ids'}
            if catalog is not None:
                required |= {'source_memory_refs', 'change'}
            if (not isinstance(item, dict) or not required <= item.keys()
                    or not source_metadata and item.keys() - required - {'scope', 'attributes'}):
                raise ValueError(f'{path} has missing or unexpected fields')
            _text(item['statement'], path + '.statement')
            _references(item['evidence_node_ids'], ids, path + '.evidence_node_ids', nonempty=True)
            if catalog is not None:
                change = item['change']
                if change not in ('retain', 'revise', 'merge', 'new'):
                    raise ValueError(f'{path}.change invalid: {change!r}')
                _references(item['source_memory_refs'], catalog, path + '.source_memory_refs', nonempty=change != 'new')
                if change == 'new' and item['source_memory_refs']:
                    raise ValueError(f'{path}.source_memory_refs must be empty for new')


def _projects(value, ids, field):
    if not isinstance(value, dict):
        raise ValueError(f'{field} must be an object')
    for name, members in value.items():
        _text(name, f'{field}.name')
        _references(members, ids, f'{field}[{name!r}]', nonempty=True)


from graph_context_mem.storage.summaries import project_summary_fields, validate_project_summaries


def _index(objects, *, weekly, anchor, node_catalog=None):
    mapping = isinstance(objects, Mapping)
    pairs = objects.items() if mapping else ((None, obj) for obj in objects)
    indexed, all_nodes = {}, set()
    for key, source in pairs:
        if not isinstance(source, dict):
            raise ValueError('Source replay must be an object')
        # Copy all source JSON, rejecting nonfinite values before creating any output.
        try:
            obj = json.loads(_json(source))
        except (TypeError, ValueError):
            raise ValueError('Source must be finite JSON') from None
        obj = materialize_replay(obj, node_catalog)
        ident = obj.get('id')
        _text(ident, 'source.id')
        if ident in indexed or (mapping and key != ident):
            raise ValueError(f'Duplicate or mismatched source id {ident!r}')
        ids = _nodes(obj.get('nodes'), f'{ident}.nodes')
        from graph_context_mem.common.content_status import reject_contentless_evidence
        reject_contentless_evidence({k:v for k,v in obj.items() if k != 'nodes'}, obj['nodes'])
        if ids & all_nodes:
            raise ValueError(f'Duplicate source node IDs: {sorted(ids & all_nodes)!r}')
        all_nodes.update(ids)
        from graph_context_mem.common.content_status import contentless_ids
        render_replay_summary(obj.get('summary'), allow_legacy=True, allow_empty=not (ids - contentless_ids(obj['nodes'])),
                              field=f'{ident}.summary')
        # Daily producers retain finite JSON metadata such as context. Preserve
        # it in source snapshots; generated monthly records remain strict.
        _memory(obj.get('memory'), ids, f'{ident}.memory', source_metadata=not weekly)
        if weekly:
            first, last = _date(obj.get('start_date')), _date(obj.get('end_date'))
            if not 0 <= (last - first).days <= 6 or (first - anchor).days % 7 or ident != f'{first}_{last}':
                raise ValueError(f'Misaligned weekly source {ident!r}')
            if obj.get('timezone') != TIMEZONE:
                raise ValueError(f'{ident}.timezone must be {TIMEZONE}')
            _projects(obj.get('projects'), ids, f'{ident}.projects')
            validate_project_summaries(obj)
            dates = set(_days(first, (last - first).days + 1))
        else:
            dates = {str(_date(ident))}
        for node in obj['nodes']:
            if _node_day(node) not in dates:
                raise ValueError(f'{ident}.nodes: node {node["node_id"]!r} outside date grouping')
        indexed[ident] = obj
    return indexed


def _raw(node):
    return {key: value for key, value in node.items() if key not in {'summary', 'topsummary', 'top_summary'}}


def _sources(weekly_replays, daily_replays, anchor, node_catalog=None):
    weeks = _index(weekly_replays, weekly=True, anchor=anchor, node_catalog=node_catalog)
    days = _index(daily_replays, weekly=False, anchor=anchor, node_catalog=node_catalog)
    for week in weeks.values():
        count = (_date(week['end_date']) - _date(week['start_date'])).days + 1
        for day in _days(_date(week['start_date']), count):
            if day not in days:
                continue
            canonical = {n['node_id']: _raw(n) for n in week['nodes'] if _node_day(n) == day}
            observed = {n['node_id']: _raw(n) for n in days[day]['nodes']}
            if canonical != observed:
                raise ValueError(f'Weekly/day node membership or raw body mismatch: {week["id"]!r}, {day!r}')
    return weeks, days


def _ref(prefix, parts):
    digest = hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest()
    return prefix + ':' + digest


def _catalogs(weeks):
    memories, projects = [], []
    for week in weeks:
        for kind in MEMORY_TYPES:
            for index, item in enumerate(week['memory'][kind]):
                memories.append(dict(ref=_ref('memory', [week['id'], kind, index]), week_id=week['id'],
                    type=kind, index=index, source_position=f'memory.{kind}[{index}]', memory=item))
        for name, nodes in week['projects'].items():
            projects.append(dict(ref=_ref('project', [week['id'], name]), week_id=week['id'],
                source_name=name, source_position=['projects', name], node_ids=nodes))
            if 'project_summaries' in week:
                projects[-1]['summary'] = week['project_summaries'][name]
    return memories, projects


def _body(node):
    if isinstance(node.get('text'), str) and node['text']:
        return node['text']
    collected, seen = [], set()
    def visit(value, path):
        if isinstance(value, dict):
            for key, child in value.items():
                location = f'{path}.{key}'
                if key in {'text', 'markdown', 'transcript', 'body'} and isinstance(child, str) and child:
                    if child not in seen:
                        seen.add(child)
                        collected.append(f'[{location}]\n{child}')
                elif isinstance(child, (dict, list)):
                    visit(child, location)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, f'{path}[{index}]')
    visit(_raw(node), '$')
    return '\n\n'.join(collected)


def _workspace(workspace, identity, weeks, days, edges):
    from graph_context_mem.common.content_status import contentless_ids
    workspace.mkdir(mode=0o700)
    memories, projects = _catalogs(weeks)
    manifest = dict(identity, timezone=TIMEZONE, weeks=[], dates={}, nodes=[],
        overview_file='weekly-overview.json', memory_catalog_file='memory-catalog.json',
        project_catalog_file='project-catalog.json', relations_file='relations.jsonl')
    for week in weeks:
        folder = workspace / week['id']
        folder.mkdir(mode=0o700)
        summary_view = render_replay_summary(week['summary'], allow_legacy=True,
                                             allow_empty=not ({n['node_id'] for n in week['nodes']} - contentless_ids(week['nodes'])))
        for filename, value in [('replay.json', compact_replay(week)), ('summary.md', summary_view),
                                ('memory.json', week['memory']), ('projects.json', week['projects'])]:
            _write(folder / filename, value, text=filename.endswith('.md'))
        manifest['weeks'].append(dict(id=week['id'], file=f'{week["id"]}/replay.json',
            summary_file=f'{week["id"]}/summary.md', memory_file=f'{week["id"]}/memory.json',
            projects_file=f'{week["id"]}/projects.json'))
        if 'project_summaries' in week:
            _write(folder / 'project-summaries.json', week['project_summaries'])
            manifest['weeks'][-1]['project_summaries_file'] = f'{week["id"]}/project-summaries.json'
        for day in _days(_date(week['start_date']), 7):
            day_folder = folder / day
            day_folder.mkdir(mode=0o700)
            members = [node for node in week['nodes'] if _node_day(node) == day]
            # _sources authenticates daily raw bodies/membership against the week.
            # Bind staged references to the canonical weekly evidence stored here;
            # keep the daily derived summary, memory and metadata unchanged.
            _write(day_folder / 'replay.json', compact_replay(dict(days[day], nodes=members)))
            day_view = render_replay_summary(days[day]['summary'], allow_legacy=True,
                                             allow_empty=not ({n['node_id'] for n in days[day]['nodes']} - contentless_ids(days[day]['nodes'])))
            _write(day_folder / 'summary.md', day_view, text=True)
            manifest['dates'][day] = dict(week_id=week['id'], file=f'{week["id"]}/{day}/replay.json',
                summary_file=f'{week["id"]}/{day}/summary.md', node_ids=[n['node_id'] for n in members])
            for node in members:
                filename = hashlib.sha256(node['node_id'].encode('utf-8')).hexdigest()
                relative = f'{week["id"]}/{day}/{filename}'
                _write(workspace / (relative + '.json'), node)
                entry = dict(node_id=node['node_id'], week_id=week['id'], date=day,
                    file=relative + '.json', sha256=node_digest(node))
                body = _body(node)
                if body:
                    _write(workspace / (relative + '.md'), body, text=True)
                    entry['content_file'] = relative + '.md'
                manifest['nodes'].append(entry)
    overview = [dict({key: week[key] for key in ('id', 'start_date', 'end_date', 'summary', 'memory', 'projects')},
                     **project_summary_fields(week)) for week in weeks]
    ids = {node['node_id'] for node in manifest['nodes']}
    relations = [edge for edge in edges if edge['from_node_id'] in ids and edge['to_node_id'] in ids]
    for filename, value in [('manifest.json', manifest), ('weekly-overview.json', overview),
                            ('memory-catalog.json', memories), ('project-catalog.json', projects)]:
        _write(workspace / filename, value)
    _write(workspace / 'relations.jsonl', ''.join(json.dumps(edge, ensure_ascii=False, allow_nan=False) + '\n' for edge in relations), text=True)
    return manifest, overview, memories, projects


def _snapshot(workspace):
    hashes = {}
    protected = {'manifest.json', 'weekly-overview.json', 'memory-catalog.json',
                 'project-catalog.json', 'relations.jsonl', 'prompt.md'}
    for path in workspace.rglob('*'):
        relative = path.relative_to(workspace)
        first = relative.parts[0]
        if first not in protected and not re.fullmatch(r'\d{4}-\d{2}-\d{2}_\d{4}-\d{2}-\d{2}', first):
            continue
        if path.is_symlink():
            raise ValueError(f'Source snapshot contains symlink: {relative}')
        hashes[str(relative)] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else 'directory'
    return hashes


def _validate_result(payload, nodes, memories, projects, *, require_project_summaries=False):
    from graph_context_mem.common.content_status import reject_contentless_evidence
    reject_contentless_evidence(payload, nodes)
    required = {'summary', 'memory', 'projects', 'project_mapping', 'project_relations'}
    if not isinstance(payload, dict) or not required <= payload.keys() or payload.keys() - required - {'project_summaries'}:
        raise ValueError('Monthly result requires summary/memory/projects/project_mapping/project_relations and optional project_summaries')
    ids = {node['node_id'] for node in nodes}
    _text(payload['summary'], 'summary', blank=not ids)
    _memory(payload['memory'], ids, 'memory', catalog={entry['ref'] for entry in memories})
    _projects(payload['projects'], ids, 'projects')
    validate_project_summaries(payload, required=require_project_summaries)
    mapping, catalog = payload['project_mapping'], {entry['ref']: entry for entry in projects}
    if not isinstance(mapping, dict) or set(mapping) != set(catalog):
        raise ValueError(f'project_mapping must cover exact catalog refs: expected={sorted(catalog)!r}; observed={mapping!r}')
    for ref, name in mapping.items():
        if not isinstance(name, str) or name not in payload['projects']:
            raise ValueError(f'project_mapping[{ref!r}]: unknown canonical project {name!r}')
    relations, seen = payload['project_relations'], set()
    if not isinstance(relations, list):
        raise ValueError('project_relations must be an array')
    for index, edge in enumerate(relations):
        field = f'project_relations[{index}]'
        if not isinstance(edge, dict) or set(edge) != {'from_project', 'to_project', 'relation', 'evidence_node_ids'}:
            raise ValueError(f'{field} invalid fields')
        for key in ('from_project', 'to_project'):
            if not isinstance(edge[key], str) or edge[key] not in payload['projects']:
                raise ValueError(f'{field}.{key}: unknown project {edge[key]!r}')
        if edge['from_project'] == edge['to_project']:
            raise ValueError(f'{field} requires distinct project endpoints')
        _text(edge['relation'], field + '.relation')
        _references(edge['evidence_node_ids'], ids, field + '.evidence_node_ids', nonempty=True)
        signature = (edge['from_project'], edge['to_project'], edge['relation'], tuple(sorted(edge['evidence_node_ids'])))
        if signature in seen:
            raise ValueError(f'{field} duplicates a relation')
        seen.add(signature)


def _redact(text, agent):
    # Do not evaluate lazy generation_config properties while handling an error.
    state = getattr(agent, '__dict__', {})
    keys = [os.environ.get('ARK_API_KEY'), state.get('env', {}).get('ARK_API_KEY'),
            getattr(state.get('generation_config'), 'api_key', None)]
    for key in keys:
        if key:
            text = text.replace(key, '[REDACTED]')
    return text


def run_monthly_replay(weekly_replays, daily_replays, *, start_date, end_date,
                       output_dir, edges=(), agent=None, config=MonthlyReplayConfig(), prepare_only=False,
                       seed_candidates=None, node_catalog=None):
    """Consume full replay objects (or ID->object mappings); return metadata only."""
    from graph_context_mem.build.language import check_agent_language, bind_output_language
    check_agent_language(agent, config.construction_language)
    plan = plan_monthly_windows(start_date, end_date, step_days=config.step_days)
    seed_candidates = {} if seed_candidates is None else dict(seed_candidates)
    if set(seed_candidates) - {w['id'] for w in plan['windows']}:
        raise ValueError('Seed candidates must belong to selected monthly windows')
    weeks, days = _sources(weekly_replays, daily_replays, _date(start_date), node_catalog)
    try:
        edges = json.loads(_json(list(edges)))
    except (TypeError, ValueError):
        raise ValueError('edges must be finite JSON') from None
    for edge in edges:
        if not isinstance(edge, dict):
            raise ValueError('edges must contain objects')
        for key in ('from_node_id', 'to_node_id'):
            _text(edge.get(key), f'edges.{key}')
    root = Path(output_dir).absolute()
    rows = []
    for window in plan['windows']:
        ident = window['id']
        row = dict(window, workspace_path=str(root / 'workspaces' / ident),
            group_path=str(root / 'groups' / f'{ident}.json'), result_path=str(root / 'results' / f'{ident}.json'),
            error_log_path=str(root / 'failures' / f'{ident}.json'),
            missing_week_ids=[key for key in window['week_ids'] if key not in weeks],
            missing_day_ids=[key for key in _days(_date(window['start_date']), 28) if key not in days])
        rows.append(row)
    # Refuse all target collisions before any Agent invocation or directory creation.
    for path in (root, *(root / name for name in ('workspaces', 'groups', 'results', 'failures'))):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise FileExistsError('Unsafe existing output directory')
    for row in rows:
        for key in ('workspace_path', 'group_path', 'result_path', 'error_log_path'):
            path = Path(row[key])
            if path.exists() or path.is_symlink():
                raise FileExistsError(f'Monthly target already exists: {path.name}')
    bind_output_language(root, config.construction_language)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.chmod(0o700)
    for name in ('workspaces', 'groups', 'results', 'failures'):
        (root / name).mkdir(mode=0o700, exist_ok=True)
        (root / name).chmod(0o700)

    def execute(row):
        started = time.monotonic()
        row.update(node_count=0, week_count=4, day_count=28)
        if row['missing_week_ids'] or row['missing_day_ids']:
            row.update(status='blocked', duration_seconds=time.monotonic() - started)
            return row
        current_agent = agent
        try:
            selected = [weeks[key] for key in row['week_ids']]
            nodes = [node for week in selected for node in week['nodes']]
            row['node_count'] = len(nodes)
            identity = {key: row[key] for key in ('id', 'start_date', 'end_date', 'week_ids')}
            group = compact_replay(dict(identity, timezone=TIMEZONE, nodes=nodes))
            workspace = Path(row['workspace_path'])
            manifest, overview, memories, projects = _workspace(workspace, identity, selected, days, edges)
            _publish(Path(row['group_path']), group)
            if prepare_only:
                row['status'] = 'prepared'
            else:
                if nodes:
                    if current_agent is None:
                        from graph_context_mem.build.month.agent import ClaudeCodeMonthlyAgent
                        current_agent = ClaudeCodeMonthlyAgent(timeout_seconds=config.timeout_seconds,
                            construction_language=config.construction_language)
                    from graph_context_mem.build.language import check_agent_language
                    check_agent_language(current_agent, config.construction_language)
                    generation_config = getattr(current_agent, 'generation_config', getattr(current_agent, 'config', None))
                    limit = getattr(generation_config, 'max_input_chars', None)
                    input_limit = getattr(current_agent, 'prompt_input_limit', None)
                    prompt = build_monthly_prompt(manifest, overview,
                        construction_language=config.construction_language,
                        max_input_chars=input_limit(workspace) if callable(input_limit) else limit)
                    _write(workspace / 'prompt.md', prompt, text=True)
                    seeded = row['id'] in seed_candidates
                    if seeded:
                        source = Path(seed_candidates[row['id']]).absolute()
                        if source.is_symlink() or not source.is_file() or source.name != 'monthly-result.json':
                            raise ValueError('Seed candidate must be a regular monthly-result.json')
                        previous, expected = _snapshot(source.parent), _snapshot(workspace)
                        previous.pop('prompt.md', None)
                        expected.pop('prompt.md', None)
                        if previous != expected:
                            raise ValueError('Seed candidate immutable sources do not match current monthly input')
                        data = source.read_bytes()
                        descriptor = os.open(workspace / 'monthly-result.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                        with os.fdopen(descriptor, 'wb') as stream:
                            stream.write(data)
                        row.update(seed_candidate_path=str(source), seed_candidate_sha256=hashlib.sha256(data).hexdigest())
                    def materialize(target):
                        new_manifest, new_overview, _, _ = _workspace(target, identity, selected, days, edges)
                        text = build_monthly_prompt(new_manifest, new_overview,
                            construction_language=config.construction_language,
                            max_input_chars=input_limit(target) if callable(input_limit) else limit)
                        _write(target / 'prompt.md', text, text=True)
                        return text
                    from graph_context_mem.build.month.recovery import recover_monthly
                    workspace, payload = recover_monthly(workspace, prompt, nodes, memories, projects,
                        current_agent, config, row, materialize=materialize, seeded=seeded)
                else:
                    payload = dict(summary='', memory={kind: [] for kind in MEMORY_TYPES}, projects={},
                        project_mapping={}, project_relations=[], project_summaries={})
                _validate_result(payload, nodes, memories, projects)
                _publish(Path(row['result_path']), dict(group, **payload))
                row['status'] = 'passed' if nodes else 'empty'
        except Exception as error:
            receipt = dict(exception_type=type(error).__name__, message=str(error), traceback=traceback.format_exc())
            _publish(Path(row['error_log_path']), {key: _redact(value, current_agent) for key, value in receipt.items()})
            row['status'] = 'failed'
        row['duration_seconds'] = time.monotonic() - started
        return row

    with ThreadPoolExecutor(max_workers=config.workers) as pool:
        from graph_context_mem.observability.progress import bind
        futures=[pool.submit(bind(execute),row) for row in rows]
        completed = [future.result() for future in futures]
    return dict(windows=completed, uncovered_date_ranges=plan['uncovered_date_ranges'],
        successful=sum(row['status'] in ('passed', 'empty') for row in completed),
        failed=sum(row['status'] == 'failed' for row in completed),
        blocked=sum(row['status'] == 'blocked' for row in completed),
        prepared=sum(row['status'] == 'prepared' for row in completed))


def _public_results(directory, *, weekly):
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError('Replay directory must be a regular directory')
    day = r'\d{4}-\d{2}-\d{2}'
    pattern = re.compile(r'(?:results[-_]?)?' + day + ('_' + day if weekly else '') + r'\.json')
    return [_read_json(path) for path in sorted(directory.iterdir()) if pattern.fullmatch(path.name)]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('weekly-dir', 'daily-dir', 'start-date', 'end-date', 'output-dir'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--edges-file')
    parser.add_argument('--nodes-file', help='Explicit raw node JSONL catalog for reference-only day/week inputs')
    parser.add_argument('--step-days', type=int, default=14)
    parser.add_argument('--workers', type=int, default=2)
    parser.add_argument('--construction-language', choices=('zh', 'en'), default='zh')
    parser.add_argument('--agent-path', default='/example/baseline/ClaudeCode.js')
    parser.add_argument('--timeout-seconds', type=int, default=1800)
    parser.add_argument('--max-corrections', type=int, default=5)
    parser.add_argument('--max-regenerations', type=int, default=3)
    parser.add_argument('--prepare-only', action='store_true')
    args = parser.parse_args(argv)
    try:
        config = MonthlyReplayConfig(args.step_days, args.workers, args.timeout_seconds,
                                     args.max_corrections, args.max_regenerations,
                                     construction_language=args.construction_language)
        weeks = _public_results(args.weekly_dir, weekly=True)
        days = _public_results(args.daily_dir, weekly=False)
        nodes = None
        if args.nodes_file:
            path = Path(args.nodes_file)
            if path.is_symlink() or not path.is_file():
                raise ValueError('Expected a regular raw node JSONL catalog')
            nodes = index_nodes(json.loads(line, object_pairs_hook=_unique, parse_constant=_nonfinite,
                parse_float=_finite_float) for line in path.read_text(encoding='utf-8').splitlines() if line.strip())
        edges = []
        if args.edges_file:
            path = Path(args.edges_file)
            if path.is_symlink() or not path.is_file():
                raise ValueError('Expected a regular edges JSONL file')
            edges = [json.loads(line, object_pairs_hook=_unique, parse_constant=_nonfinite, parse_float=_finite_float)
                     for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
        # Lazy wrapper keeps prepare/blocked/empty workflows independent of model setup.
        class Agent:
            requires_project_summaries = True
            def prompt_input_limit(self, workspace):
                from graph_context_mem.build.month.agent import prompt_content_limit
                from graph_context_mem.build.language import output_instruction
                return prompt_content_limit(workspace, 'monthly-result.json',
                    self.generation_config.max_input_chars,
                    system_prompt=output_instruction(args.construction_language) if args.construction_language == 'en' else '')

            def run(self, workspace, prompt):
                from graph_context_mem.build.month.agent import ClaudeCodeMonthlyAgent
                return ClaudeCodeMonthlyAgent(args.agent_path, timeout_seconds=args.timeout_seconds,
                    construction_language=args.construction_language).run(workspace, prompt)

            def start(self, workspace, prompt, *, remaining_timeout=None):
                from graph_context_mem.build.month.agent import ClaudeCodeMonthlyAgent
                return ClaudeCodeMonthlyAgent(args.agent_path, timeout_seconds=args.timeout_seconds,
                    construction_language=args.construction_language).start(
                    workspace, prompt, remaining_timeout=remaining_timeout)

            def correct(self, workspace, *correction_args, **kwargs):
                from graph_context_mem.build.month.agent import ClaudeCodeMonthlyAgent
                return ClaudeCodeMonthlyAgent(args.agent_path, timeout_seconds=args.timeout_seconds,
                    construction_language=args.construction_language).correct(
                    workspace, *correction_args, **kwargs)

            @property
            def generation_config(self):
                from graph_context_mem.providers.generation import GenerationConfig
                return GenerationConfig.from_env('monthly_replay')
        result = run_monthly_replay(weeks, days, start_date=args.start_date, end_date=args.end_date,
            output_dir=args.output_dir, edges=edges, agent=Agent(), config=config,
            prepare_only=args.prepare_only, node_catalog=nodes)
        print(_json(result), end='')
        return 1 if result['failed'] or result['blocked'] else 0
    except Exception as error:
        print(f'Monthly replay input/output error ({type(error).__name__}); check source schema and paths.', file=sys.stderr)
        return 2




# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.monthly_replay')
del _preserve_public_identity

if __name__ == '__main__':
    raise SystemExit(main())
