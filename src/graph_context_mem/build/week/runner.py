"""Independent weekly filesystem exploration, without legacy construction imports."""
from __future__ import annotations

from graph_context_mem.common.runtime import required, resolve_agent_path, runner_environment
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import traceback
from zoneinfo import ZoneInfo

from graph_context_mem.build.week.prompt import WEEKLY_REPLAY_SYSTEM_PROMPT, build_weekly_prompt
from graph_context_mem.storage.replay_summary import render_replay_summary
from graph_context_mem.storage.summaries import validate_project_summaries

MEMORY_TYPES = ('fact', 'procedure', 'preference', 'experience')
EVENT_TYPES = {'doc_day', 'im_day', 'meeting', 'event'}


def _node_index(nodes):
    """Persist identity and existing summaries, never duplicate source payloads."""
    fields = ('node_id', 'summary', 'top_summary', 'topsummary', 'summary_status')
    return [{key: node[key] for key in fields if key in node} for node in nodes]


@dataclass(frozen=True)
class WeeklyReplayConfig:
    workers: int = 8
    timezone: str = 'Asia/Shanghai'
    timeout_seconds: int = 1800
    max_corrections: int = 5
    max_regenerations: int = 3
    construction_language: str = 'zh'

    def __post_init__(self):
        from graph_context_mem.build.language import validate_language
        validate_language(self.construction_language)
        for field in ('max_corrections', 'max_regenerations'):
            if type(getattr(self, field)) is not int or getattr(self, field) < 0:
                raise ValueError(f'{field} must be a nonnegative integer')
        if type(self.workers) is not int or self.workers < 1:
            raise ValueError('workers must be a positive integer')
        if type(self.timeout_seconds) is not int or self.timeout_seconds < 1:
            raise ValueError('timeout_seconds must be a positive integer')
        if self.timezone != 'Asia/Shanghai':
            raise ValueError('weekly replay requires Asia/Shanghai natural days')


def _json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n'


def _write_private(path, text):
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
              'w', encoding='utf-8') as handle:
        handle.write(text)


def _reject_constant(value):
    raise ValueError('Nonfinite JSON number')


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError('Duplicate JSON object key')
        obj[key] = value
    return obj


def _read_json(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError('Expected a regular JSON file')
    with path.open(encoding='utf-8') as handle:
        return json.load(handle, parse_constant=_reject_constant, object_pairs_hook=_unique_object)


def _day(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('Invalid source date')
    if len(value) == 10:
        return date.fromisoformat(value)
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    local = ZoneInfo('Asia/Shanghai')
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=local)
    return stamp.astimezone(local).date()


def _node_day(node):
    value = node.get('graph_date')
    # Existing structural user/person records can explicitly have an empty date.
    structural_blank = value == '' and node.get('node_type') in {'user', 'person'}
    day = _day(value) if value is not None and not structural_blank else None
    for field in ('event_time_ms', 'timestamp_ms'):
        timestamp = node.get(field)
        if timestamp is None:
            continue
        if type(timestamp) not in (int, float) or not math.isfinite(timestamp):
            raise ValueError('Invalid source timestamp')
        try:
            timestamp_day = datetime.fromtimestamp(timestamp / 1000, ZoneInfo('Asia/Shanghai')).date()
        except (ValueError, OverflowError, OSError):
            raise ValueError('Invalid source timestamp') from None
        # graph_date is the grouping clock when supplied; other clocks are validated.
        if day is None:
            day = timestamp_day
    if day is None and node.get('node_type') in EVENT_TYPES:
        raise ValueError(f'Event node {node["node_id"]!r} has no source date or timestamp clock')
    return day


def _body_text(node):
    if isinstance(node.get('text'), str) and node['text']:
        return node['text']
    collected, seen = [], set()

    def visit(value, path):
        if isinstance(value, dict):
            for key, child in value.items():
                child_path = f'{path}.{key}'
                if key in {'text', 'markdown', 'transcript', 'body'} and isinstance(child, str) and child:
                    if child not in seen:
                        seen.add(child)
                        collected.append(f'[{child_path}]\n{child}')
                elif isinstance(child, (dict, list)):
                    visit(child, child_path)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, f'{path}[{index}]')

    visit(node, '$')
    return '\n\n'.join(collected)


def _snapshot(workspace, start, end, members, edges):
    manifest = {'id': f'{start}_{end}', 'start_date': str(start), 'end_date': str(end),
                'timezone': 'Asia/Shanghai', 'dates': {}, 'nodes': [], 'relations_file': 'relations.jsonl'}
    for offset in range((end - start).days + 1):
        day = str(start + timedelta(days=offset))
        (workspace / day).mkdir(mode=0o700)
        manifest['dates'][day] = {'index_file': f'{day}/index.json', 'node_ids': []}
    indexes = {day: [] for day in manifest['dates']}
    for node, node_day in members:
        day = str(node_day)
        digest = hashlib.sha256(node['node_id'].encode()).hexdigest()
        relative = f'{day}/{digest}.json'
        _write_private(workspace / relative, _json_text(node))
        entry = {'node_id': node['node_id'], 'date': day, 'file': relative}
        body = _body_text(node)
        if body:
            entry['content_file'] = f'{day}/{digest}.content.txt'
            _write_private(workspace / entry['content_file'], body)
        indexes[day].append({**entry, **{key: node[key] for key in
            ('node_type', 'summary', 'topsummary', 'top_summary', 'summary_status') if key in node}})
        manifest['dates'][day]['node_ids'].append(node['node_id'])
        manifest['nodes'].append(entry)
    for day, index in indexes.items():
        _write_private(workspace / day / 'index.json', _json_text(index))
    ids = {node['node_id'] for node, _ in members}
    filtered = [edge for edge in edges if edge.get('from_node_id') in ids and edge.get('to_node_id') in ids]
    _write_private(workspace / 'relations.jsonl', ''.join(
        json.dumps(edge, ensure_ascii=False, allow_nan=False) + '\n' for edge in filtered))
    _write_private(workspace / 'manifest.json', _json_text(manifest))
    return {str(path.relative_to(workspace)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in workspace.rglob('*') if path.is_file()}


def _verify_snapshot(workspace, hashes):
    for relative, digest in hashes.items():
        path = workspace / relative
        if any(part.is_symlink() for part in (path, *path.parents)) or not path.is_file():
            raise ValueError('Source snapshot missing or replaced')
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError('Source snapshot modified')


def _validate_result(payload, ids, *, require_project_summaries=False, nodes=()):
    from graph_context_mem.common.content_status import reject_contentless_evidence
    reject_contentless_evidence(payload, nodes)
    required = {'summary', 'memory', 'projects'}
    if (not isinstance(payload, dict) or not required <= set(payload)
            or set(payload) - required - {'project_summaries','project_ids'}):
        raise ValueError('Expected summary, memory, projects and optional project_summaries')
    render_replay_summary(payload['summary'])
    memory = payload['memory']
    if not isinstance(memory, dict) or set(memory) != set(MEMORY_TYPES):
        raise ValueError('memory must contain all four types')

    def references(value, field):
        if not isinstance(value, list) or not value:
            raise ValueError(f'{field}: expected a nonempty node-ID array')
        seen = set()
        for index, key in enumerate(value):
            if not isinstance(key, str) or key not in ids:
                raise ValueError(f'{field}[{index}]: unknown or invalid node ID {key!r}')
            if key in seen:
                raise ValueError(f'{field}[{index}]: duplicate node ID {key!r}')
            seen.add(key)

    for kind, items in memory.items():
        if not isinstance(items, list):
            raise ValueError('memory type must be an array')
        for index, item in enumerate(items):
            if not isinstance(item, dict) or not {'statement', 'evidence_node_ids'} <= set(item):
                raise ValueError('memory item requires statement and evidence')
            if set(item) - {'statement', 'evidence_node_ids', 'scope', 'attributes'}:
                raise ValueError('Unexpected memory item fields')
            if not isinstance(item['statement'], str) or not item['statement'].strip():
                raise ValueError('memory statement must be nonempty')
            references(item['evidence_node_ids'], f'memory.{kind}[{index}].evidence_node_ids')
    projects = payload['projects']
    if not isinstance(projects, dict):
        raise ValueError('projects must be a mapping')
    for name, members in projects.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError('project name must be nonempty')
        references(members, f'projects[{name!r}]')
    validate_project_summaries(payload, required=require_project_summaries)
    _json_text(payload)


def _failure_receipt(workspace, error, agent):
    agent_env = getattr(agent, 'env', {})
    keys = {os.environ.get('WORKMEM_API_KEY', '')}
    if isinstance(agent_env, dict):
        keys.add(agent_env.get('WORKMEM_API_KEY', ''))

    def redact(text):
        for key in sorted((key for key in keys if isinstance(key, str) and key), key=len, reverse=True):
            text = text.replace(key, '[REDACTED]')
        return text

    receipt = {'exception_type': type(error).__name__, 'message': redact(str(error)),
               'traceback': redact(''.join(traceback.format_exception(type(error), error, error.__traceback__)))}
    descriptor, filename = tempfile.mkstemp(prefix='.weekly-error-', suffix='.json', dir=workspace)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
        handle.write(_json_text(receipt))
    return filename


def _validate_coverage(coverage, dates):
    if not isinstance(coverage, dict) or set(coverage) != {'per_day'} or not isinstance(coverage['per_day'], dict):
        raise ValueError('coverage must contain a per_day object')
    per_day = coverage['per_day']
    if set(per_day) != set(dates):
        raise ValueError(f'coverage dates differ: missing={sorted(set(dates) - set(per_day))!r}; '
                         f'unknown={sorted(set(per_day) - set(dates))!r}')
    for day, expected in dates.items():
        entry = per_day[day]
        if (not isinstance(entry, dict) or set(entry) != {'inspected_node_ids', 'notes'} or
                not isinstance(entry['notes'], str)):
            raise ValueError(f'coverage.per_day[{day!r}] requires inspected_node_ids and string notes')
        ids = entry['inspected_node_ids']
        if not isinstance(ids, list) or any(not isinstance(node_id, str) for node_id in ids):
            raise ValueError(f'coverage.per_day[{day!r}].inspected_node_ids must be a string array')
        if len(set(ids)) != len(ids) or set(ids) != set(expected['node_ids']):
            raise ValueError(f'coverage.per_day[{day!r}] nodes differ: '
                             f'expected={expected["node_ids"]!r}; inspected={ids!r}')


def _publish(path, payload):
    # A hard link publishes the complete fsynced file atomically and refuses replacement.
    descriptor, temporary = tempfile.mkstemp(prefix='.weekly-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
            handle.write(_json_text(payload))
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class ClaudeCodeWeeklyAgent:
    requires_project_summaries = True

    def __init__(self, agent_path=None,
                 node_executable='node', timeout_seconds=1800, env=None, *, config=None, construction_language='zh'):
        from graph_context_mem.build.language import validate_language
        from graph_context_mem.build.week.prompt import weekly_system_prompt
        self.construction_language = validate_language(construction_language)
        self.system_prompt = weekly_system_prompt(construction_language)
        from graph_context_mem.providers.generation import GenerationConfig, generation_model
        self.node_executable = str(node_executable)
        self.timeout_seconds = timeout_seconds
        self.env = dict(os.environ if env is None else {**os.environ, **env})
        self.agent_path = str(resolve_agent_path(agent_path, self.env))
        self.config = config or GenerationConfig(
            required('WORKMEM_ANTHROPIC_BASE_URL', self.env).rstrip('/'), generation_model('weekly_replay', env=self.env),
            self.env.get('WORKMEM_API_KEY', ''),
            max_input_chars=int(self.env.get('WORKMEM_GENERATION_MAX_INPUT_CHARS', '262144')))
        if config is not None:
            self.env['WORKMEM_API_KEY'] = config.api_key
        # The approved compatible endpoint cannot resolve native Anthropic aliases.
        for alias in ('OPUS', 'SONNET', 'HAIKU'):
            self.env[f'ANTHROPIC_DEFAULT_{alias}_MODEL'] = self.config.model

    def run(self, workspace, prompt, *, remaining_timeout=None):
        return self._execute(workspace, prompt, 'initial', remaining_timeout)

    def correct(self, workspace, error, correction_index, max_corrections,
                remaining_timeout, *, session=None):
        import re
        if isinstance(session, dict):
            session = session.get('claudeSessionId')
        if not isinstance(session, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', session):
            raise ValueError('A valid original ClaudeCode session handle is required')
        if (type(correction_index) is not int or type(max_corrections) is not int
                or not 1 <= correction_index <= max_corrections):
            raise ValueError('Invalid correction index or budget')
        prompt = (f'这是本周 Replay 第 {correction_index}/{max_corrections} 次同会话更正。'
            '继续遵守原 system prompt。完整验证错误：' + str(error) + '\n'
            '重读 manifest.json 的 file/content_file 指向的 YYYY-MM-DD 日期目录原始文件，'
            '以及调用方保留的失败产物及错误报告；'
            '依据原始证据，通过代码读取已有 JSON，局部更新 weekly-result.json 和 coverage.json 中相关条目，'
            '由代码序列化至临时文件，实际校验通过后原子替换；不得由模型重写整份文件，'
            '也不得在脚本中硬编码全部旧内容来重建整份对象。'
            '已有文件解析失败时保留原文件与错误，仅对明确报错位置做最小语法修正后重试严格解析。'
            '不得截取部分 JSON、猜测修复语法、映射或编造 ID、删除行或丢弃有证据内容。'
            '逐字使用 manifest 中原始 node_id，自检严格 JSON 和全部 schema；'
            '保留全部原始证据和历史失败产物。本次仅更正，后续完整验证由调用方执行。')
        return self._execute(workspace, prompt, f'correction-{correction_index}',
                             remaining_timeout, session=session)

    def _execute(self, workspace, prompt, attempt, remaining_timeout, *, session=None):
        from graph_context_mem.providers.generation import check_input_chars
        from graph_context_mem.agent.native_trace import save_native_trace_index
        check_input_chars(self.system_prompt, prompt, self.config.max_input_chars)
        timeout = self.timeout_seconds if remaining_timeout is None else min(
            self.timeout_seconds, remaining_timeout)
        if not math.isfinite(timeout) or timeout <= 0:
            raise TimeoutError('Weekly generation deadline exhausted')
        workspace = Path(workspace).absolute()
        key = self.env.get('WORKMEM_API_KEY', '')
        if not key:
            raise RuntimeError('WORKMEM_API_KEY is required')
        private = workspace / '.agent'
        private.mkdir(mode=0o700, exist_ok=True)
        if private.is_symlink():
            raise ValueError('Agent directory must not be a symlink')
        private.chmod(0o700)
        suffix = '' if attempt == 'initial' else '-' + attempt
        config_path, report_path = private / f'task{suffix}.json', private / f'report{suffix}.json'
        config = {'description': 'Weekly workspace exploration', 'tasks': [{
            'id': workspace.name, 'name': 'Weekly Agent Replay', 'prompt': prompt,
            'cwd': str(workspace), 'timeout': timeout,
            'strictMcpConfig': True, 'settingSources': [], 'mcpServers': {},
            'systemPrompt': {'type': 'preset', 'preset': 'claude_code',
                             'append': self.system_prompt},
            'customProvider': {'apiKeyEnv': 'WORKMEM_API_KEY',
                'baseUrl': self.config.base_url,
                'modelName': self.config.model}}]}
        if session is not None:
            config['tasks'][0]['resume'] = session
        _write_private(config_path, _json_text(config))
        _write_private(report_path, '')
        save_native_trace_index(workspace, suffix=suffix, process_state='starting')
        process_state = 'interrupted'
        try:
            _write_private(private / f'stdout{suffix}.log', '')
            _write_private(private / f'stderr{suffix}.log', '')
            with (private / f'stdout{suffix}.log').open('a', encoding='utf-8') as stdout, \
                    (private / f'stderr{suffix}.log').open('a', encoding='utf-8') as stderr:
                process = subprocess.run([self.node_executable, self.agent_path, str(config_path),
                    '-o', str(report_path)], cwd=str(workspace), env=runner_environment(self.env),
                    stdout=stdout, stderr=stderr, text=True,
                    timeout=timeout if remaining_timeout is not None else timeout + 60, check=False)
                process_state = 'exited'
        except subprocess.TimeoutExpired:
            process_state = 'timeout'
            raise
        finally:
            # Retain full traces except credential literals, including reports on failure/timeout.
            for path in [*private.rglob('*'), workspace / 'weekly-result.json', workspace / 'coverage.json']:
                if path.is_file() and not path.is_symlink():
                    data = path.read_bytes()
                    for variant in (key, json.dumps(key, ensure_ascii=True)[1:-1],
                                    json.dumps(key, ensure_ascii=False)[1:-1]):
                        data = data.replace(variant.encode(), b'[REDACTED]')
                    path.write_bytes(data)
                    path.chmod(0o600)
            # Native SDK JSONL exists before the end-only report, even after SIGKILL.
            try:
                save_native_trace_index(workspace, suffix=suffix, process_state=process_state)
            except Exception as error:
                # Observability failures must not replace a model outcome/timeout.
                import warnings
                try:
                    warnings.warn('Native trace inventory finalization failed (' +
                        type(error).__name__ + '); SDK logs remain in task .claude/projects',
                        RuntimeWarning)
                except Exception:
                    pass  # Also preserve the primary outcome under warnings-as-errors.
        if process.returncode != 0:
            raise RuntimeError('ClaudeCode process failed; see private logs')
        report = _read_json(report_path)
        tasks = report.get('tasks') if isinstance(report, dict) else None
        if (not isinstance(tasks, list) or len(tasks) != 1 or not isinstance(tasks[0], dict)
                or tasks[0].get('status') != 'passed'):
            raise RuntimeError('ClaudeCode report.tasks must contain exactly one passed task; see private report')
        return dict(tasks[0])


def run_weekly_replay(nodes, *, start_date, end_date, output_dir, edges=(), agent=None,
                      config=WeeklyReplayConfig()):
    from graph_context_mem.build.language import check_agent_language, bind_output_language
    check_agent_language(agent, config.construction_language)
    start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if start > end:
        raise ValueError('start_date must not exceed end_date')
    # Clone JSON before workers start; an injected Agent never owns source membership.
    rows = json.loads(_json_text(list(nodes)))
    relations = json.loads(_json_text(list(edges)))
    if any(not isinstance(edge, dict) for edge in relations):
        raise ValueError('Each edge must be an object')
    ids, dated, undated, outside = set(), [], [], 0
    for node in rows:
        if not isinstance(node, dict) or not isinstance(node.get('node_id'), str) or not node['node_id'].strip():
            raise ValueError('Each node requires a nonempty string node_id')
        if node['node_id'] in ids:
            raise ValueError('Duplicate node_id')
        ids.add(node['node_id'])
        day = _node_day(node)
        if day is None:
            undated.append(node['node_id'])
        elif start <= day <= end:
            dated.append((node, day))
        else:
            outside += 1
    output = Path(output_dir).resolve()
    periods = []
    cursor = start
    while cursor <= end:
        last = min(end, cursor + timedelta(days=6))
        week_id = f'{cursor}_{last}'
        workspace = output / 'workspaces' / week_id
        destination = output / 'results' / f'{week_id}.json'
        if workspace.exists() or workspace.is_symlink() or destination.exists() or destination.is_symlink():
            raise FileExistsError('Weekly target already exists; use a fresh output directory')
        periods.append((cursor, last, workspace, destination))
        cursor = last + timedelta(days=1)
    bind_output_language(output, config.construction_language)
    for directory in (output, output / 'workspaces', output / 'results'):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Reserve every workspace before starting any Agent; mkdir also protects concurrent collisions.
    for _, _, workspace, _ in periods:
        workspace.mkdir(mode=0o700)
    from graph_context_mem.build.language import check_agent_language
    agent = agent if agent is not None else ClaudeCodeWeeklyAgent(timeout_seconds=config.timeout_seconds,
        construction_language=config.construction_language)
    check_agent_language(agent, config.construction_language)

    def explore(period):
        first, last, workspace, destination = period
        started = time.monotonic()
        members = [(node, day) for node, day in dated if first <= day <= last]
        metadata = {'id': f'{first}_{last}', 'start_date': str(first), 'end_date': str(last),
                    'workspace_path': str(workspace), 'result_path': str(destination),
                    'coverage_path': str(workspace / 'coverage.json'),
                    'node_count': len(members), 'generation_count': 0,
                    'correction_count': 0, 'validation_errors': []}
        try:
            hashes = _snapshot(workspace, first, last, members, relations)
            if members:
                from graph_context_mem.build.week.recovery import explore_with_recovery
                workspace, hashes, payload, coverage = explore_with_recovery(
                    workspace, first, last, members, relations, agent, config, metadata,
                    initial_hashes=hashes)
                metadata.update(workspace_path=str(workspace), coverage_path=str(workspace / 'coverage.json'))
            else:
                payload = {'summary': {}, 'memory': {kind: [] for kind in MEMORY_TYPES},
                           'projects': {}, 'project_summaries': {}}
                _write_private(workspace / 'weekly-result.json', _json_text(payload))
                _verify_snapshot(workspace, hashes)
            dates = _read_json(workspace / 'manifest.json')['dates']
            if not members:
                _write_private(workspace / 'coverage.json', _json_text({'per_day': {day: {
                    'inspected_node_ids': [], 'notes': 'Empty date; no source nodes'
                } for day in dates}}))
            coverage = _read_json(workspace / 'coverage.json')
            _validate_coverage(coverage, dates)
            obj = {'id': metadata['id'], 'start_date': str(first), 'end_date': str(last),
                   'timezone': config.timezone, 'nodes': _node_index([node for node, _ in members]),
                   'coverage': coverage, **payload}
            from graph_context_mem.storage.project_ids import project_ids_for
            obj['project_ids']=project_ids_for(obj['id'],obj['projects'])
            _publish(destination, obj)
            metadata['status'] = 'passed' if members else 'empty'
        except Exception as error:
            metadata.update(status='failed', error_type=type(error).__name__,
                            error_log_path=_failure_receipt(workspace, error, agent))
        metadata['duration_seconds'] = round(time.monotonic() - started, 6)
        return metadata

    with ThreadPoolExecutor(max_workers=config.workers) as pool:
        weeks = list(pool.map(explore, periods))
    failed = sum(week['status'] == 'failed' for week in weeks)
    return {'weeks': weeks, 'successful': len(weeks) - failed, 'failed': failed,
            'excluded_undated_count': len(undated), 'excluded_undated_node_ids': undated,
            'out_of_range_count': outside}


def _read_jsonl(path):
    with Path(path).open(encoding='utf-8') as handle:
        return [json.loads(line, parse_constant=_reject_constant, object_pairs_hook=_unique_object)
                for line in handle if line.strip()]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--nodes-file', type=Path)
    source.add_argument('--root', type=Path)
    parser.add_argument('--edges-file', type=Path)
    parser.add_argument('--run-id')
    parser.add_argument('--start-date', required=True)
    parser.add_argument('--end-date', required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--construction-language', choices=('zh', 'en'), default='zh')
    parser.add_argument('--agent-path', default=None)
    parser.add_argument('--timeout-seconds', type=int, default=1800)
    parser.add_argument('--max-corrections', '--weekly-max-corrections', type=int, default=5)
    parser.add_argument('--max-regenerations', '--weekly-max-regenerations', type=int, default=3)
    args = parser.parse_args(argv)
    if args.nodes_file and args.run_id:
        parser.error('--run-id requires --root')
    if args.root and args.edges_file:
        parser.error('--edges-file requires --nodes-file')
    try:
        if args.root:
            from graph_context_mem.common.loader import GraphPaths
            paths = GraphPaths.resolve(args.root, args.run_id)
            nodes_path, edges_path = paths.g1_dir / 'nodes.jsonl', paths.g1_dir / 'edges.jsonl'
        else:
            nodes_path, edges_path = args.nodes_file, args.edges_file
        config = WeeklyReplayConfig(workers=args.workers, timeout_seconds=args.timeout_seconds,
            max_corrections=args.max_corrections, max_regenerations=args.max_regenerations,
            construction_language=args.construction_language)
        batch = run_weekly_replay(_read_jsonl(nodes_path), start_date=args.start_date,
            end_date=args.end_date, output_dir=args.output_dir,
            edges=_read_jsonl(edges_path) if edges_path else (), config=config,
            agent=ClaudeCodeWeeklyAgent(args.agent_path, timeout_seconds=args.timeout_seconds,
                construction_language=args.construction_language))
    except (ValueError, OSError) as error:
        print(f'Weekly replay preflight failed ({type(error).__name__})', file=sys.stderr)
        return 2
    print(json.dumps(batch, ensure_ascii=False))
    return 1 if batch['failed'] else 0




# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.weekly_replay')
del _preserve_public_identity

if __name__ == '__main__':
    raise SystemExit(main())
