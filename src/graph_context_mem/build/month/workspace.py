"""Source-bound calendar adapter for the existing immutable monthly engine."""
from __future__ import annotations

from graph_context_mem.common.runtime import resolve_agent_path
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import hashlib
import inspect
import os
from pathlib import Path
import tempfile
import time
import traceback
from types import SimpleNamespace

from graph_context_mem.build.workspace import (atomic_json, checked_path, digest, load_workspace,
                              private_directory, read_object, workspace_lock)
from graph_context_mem.build.month.runner import (MonthlyReplayConfig, _catalogs, _read_json, _redact,
    _validate_result, plan_monthly_windows, run_monthly_replay)
from graph_context_mem.build.month.prompt import build_monthly_prompt
from graph_context_mem.storage.node_references import compact_replay, materialize_replay, node_catalog as index_nodes
from graph_context_mem.build.day.schema import validate_daily_result
from graph_context_mem._compat import callable_source_identity


SUCCESS = {'completed', 'reused', 'empty'}


def _error(private, error, agent=None):
    directory = private_directory(private / 'errors')
    path = Path(tempfile.mkdtemp(prefix='failure-', dir=directory)) / 'receipt.json'
    atomic_json(path, {key: _redact(value, agent) for key, value in {
        'exception_type': type(error).__name__, 'message': str(error),
        'traceback': traceback.format_exc()}.items()})
    return str(path)


def _stale(manifest, reason, *, monthly=True):
    for name in (('monthly_replay', 'project_evolution') if monthly else ('project_evolution',)):
        if name not in manifest:
            continue
        stage = manifest[name]
        stage.update(status='stale', published_current=False, invalidation_reason=reason,
                     invalidated_epoch=time.time())
        if name == 'monthly_replay':
            for row in stage.get('windows', []):
                row.update(previous_status=row['status'], status='stale', published_current=False)


def invalidate_monthly_replay(workspace, reason):
    """Revoke certification before upstream work without deleting historical views."""
    if not (Path(workspace) / 'manifest.json').is_file():
        return
    with workspace_lock(workspace) as root:
        manifest = read_object(root / 'manifest.json')
        _stale(manifest, reason)
        atomic_json(root / 'manifest.json', manifest)


def _plan(manifest, config):
    weeks = manifest['weeks']
    return plan_monthly_windows(weeks[0]['start_date'], weeks[-1]['end_date'], step_days=config.step_days,
                                close_tail=manifest.get('monthly_tail_closure', False))


def _resolve_week_index(value, members):
    """Resolve only an exact legacy body or current weekly summary projection."""
    fields = ('node_id', 'summary', 'top_summary', 'topsummary', 'summary_status')
    expected = [{key: node[key] for key in fields if key in node} for node in members]
    if digest(value.get('nodes')) not in (digest(members), digest(expected)):
        raise ValueError('Weekly node summary index disagrees with authenticated workspace nodes')
    return {**value, 'nodes': members}


def _lower_inputs(root, manifest, daily_nodes, daily_edges, window):
    """Read actual views, authenticate their checkpoints, then validate schemas."""
    from graph_context_mem.build.day.runner import _digest as daily_digest, _validate
    from graph_context_mem.build.week.workspace import _check_result

    for name in ('daily_replay', 'weekly_replay'):
        if manifest.get(name, {}).get('status') not in {'complete', 'failed'}:
            raise ValueError(f'{name} must have finished successfully for selected dates')
    weeks, days, relations = [], {}, {}
    weekly_private = root / '.pipeline/weekly-replay'
    for week in (w for w in manifest['weeks'] if w['path'] in window['week_ids']):
        selected = [d for d in manifest['days'] if d['path'].startswith(week['path'] + '/')]
        references = {}
        for day in selected:
            ident = day['date']
            record = manifest['daily_replay'].get('days', {}).get(ident, {})
            members = daily_nodes[day['path']]
            if record.get('status') not in SUCCESS or record.get('status') == 'empty' and members:
                raise ValueError(f'Daily Replay not successful: {ident}')
            value = read_object(root / day['path'] / 'replay.json')
            validate_daily_result(value, ident, members)
            payload = {k: value[k] for k in ('summary', 'memory')}
            from graph_context_mem.common.content_status import contentless_ids
            _validate(payload, {n['node_id'] for n in members} - contentless_ids(members))
            references[ident] = {'id': ident, **payload}
            private = root / '.pipeline/daily-replay'
            checkpoint = read_object(private / '.daily-replay' / (ident + '.cache.json'))
            if (checkpoint.get('format') != 'daily-replay-cache-v1'
                    or checkpoint.get('output_digest') != daily_digest(value)
                    or read_object(private / (ident + '.json')) != value):
                raise ValueError(f'Daily Replay checkpoint mismatch: {ident}')
            # Original evidence comes from the independently authenticated node
            # files, not the lightweight daily view. Preserve existing monthly
            # semantic inputs/fingerprints across this daily storage upgrade.
            days[ident] = {**value, 'nodes': members}
            for edge in daily_edges[day['path']]:
                relations[edge['edge_id']] = edge
        record = manifest['weekly_replay'].get('weeks', {}).get(week['path'], {})
        if record.get('status') not in SUCCESS or record.get('published_current') is not True:
            raise ValueError(f'Weekly Replay not current/successful: {week["path"]}')
        value = read_object(root / week['path'] / 'replay.json')
        members = [n for day in selected for n in daily_nodes[day['path']]]
        resolved = _resolve_week_index(value, members)
        _check_result(resolved, week, members, selected, daily_nodes)
        binding = read_object(weekly_private / 'checkpoints' / (week['path'] + '.json'))
        result_path = checked_path(weekly_private / binding['result'])
        if weekly_private not in result_path.parents:
            raise ValueError('Unsafe weekly checkpoint result path')
        source_binding = read_object(result_path.parents[1] / 'input-binding.json')
        if (digest(value) != binding['output_digest'] or read_object(result_path) != value
                or record.get('fingerprint') != binding['fingerprint']
                or source_binding.get('fingerprint') != binding['fingerprint']
                or source_binding.get('daily_digests') != {k: digest(v) for k, v in references.items()}):
            raise ValueError(f'Weekly Replay checkpoint/source mismatch: {week["path"]}')
        # Authenticate the actual compact publication/checkpoint above, not the
        # in-memory projection. Never replace or rewrite the weekly source view.
        weeks.append(resolved)
    if len(weeks) != 4 or len(days) != 28:
        raise ValueError(f'Month requires exactly four current weeks and 28 days: {window["id"]}')
    return {'window': window, 'weeks': weeks, 'days': days,
            'edges': [relations[k] for k in sorted(relations)]}


def _semantic_inputs(inputs):
    # Controller-added identity metadata does not change the weekly evidence.
    return {**inputs,'weeks':[{k:v for k,v in w.items() if k!='project_ids'} for w in inputs['weeks']]}


def _fingerprint(inputs, config, signature, prompt=None):
    inputs=_semantic_inputs(inputs)
    from graph_context_mem.build.language import select_prompt
    language_identity = ({'language_prompt': select_prompt('month', config.construction_language, '')}
                         if config.construction_language != 'zh' else {})
    return digest({'format': 'calendar-monthly-v1', 'inputs': inputs, 'config': asdict(config),
                   'agent': signature, 'prompt': callable_source_identity(build_monthly_prompt) if prompt is None else prompt,
                   **language_identity})


from graph_context_mem.storage.summaries import project_summary_fields


def _check_month(value, inputs):
    identity = inputs['window']
    nodes = [n for week in inputs['weeks'] for n in week['nodes']]
    value = materialize_replay(value, index_nodes(nodes))
    if (set(value) - {'project_summaries'} != {'id', 'start_date', 'end_date', 'week_ids', 'timezone', 'nodes',
                     'summary', 'memory', 'projects', 'project_mapping', 'project_relations'}
            or any(value.get(k) != v for k, v in identity.items())
            or value.get('timezone') != 'Asia/Shanghai' or value.get('nodes') != nodes):
        raise ValueError('Monthly Replay must retain exact calendar identity and full enriched nodes')
    memories, projects = _catalogs(inputs['weeks'])
    payload = {k: value[k] for k in ('summary', 'memory', 'projects', 'project_mapping', 'project_relations')}
    payload.update(project_summary_fields(value))
    _validate_result(payload, nodes, memories, projects)


def _cached(root, window):
    private = root / '.pipeline/monthly-replay'
    binding = read_object(private / 'checkpoints' / (window['id'] + '.json'))
    if binding.get('format') != 'calendar-monthly-checkpoint-v1':
        raise ValueError('Unknown monthly checkpoint format')
    result = checked_path(private / binding['result'])
    if private not in result.parents:
        raise ValueError('Unsafe monthly checkpoint result path')
    value = _read_json(result)
    if digest(value) != binding['output_digest']:
        raise ValueError('Monthly checkpoint output digest mismatch')
    _check_month(value, binding['inputs'])
    if binding['fingerprint'] != _fingerprint(binding['inputs'], MonthlyReplayConfig(**binding['config']),
                                              binding['agent'], binding['prompt']):
        raise ValueError('Monthly checkpoint fingerprint mismatch')
    return binding, value, result


class _DefaultAgent:
    requires_project_summaries = True
    """Read model/runner identity without credentials; construct the runner on run."""
    def __init__(self, timeout_seconds, construction_language='zh'):
        from graph_context_mem.build.language import validate_language
        self.construction_language = validate_language(construction_language)
        from graph_context_mem.providers.generation import DEFAULT_MAX_INPUT_CHARS, generation_model
        self.timeout_seconds = timeout_seconds
        self.path = resolve_agent_path().resolve(strict=True)
        self.generation_config = SimpleNamespace(model=generation_model('monthly_replay'),
            max_input_chars=int(os.environ.get('WORKMEM_GENERATION_MAX_INPUT_CHARS', str(DEFAULT_MAX_INPUT_CHARS))))
        self.cache_signature = {'model': self.generation_config.model,
            'runner': str(self.path), 'runner_sha256': hashlib.sha256(self.path.read_bytes()).hexdigest(),
            'node_executable': 'node', 'max_input_chars': self.generation_config.max_input_chars}

    def prompt_input_limit(self, workspace):
        from graph_context_mem.build.month.agent import prompt_content_limit
        from graph_context_mem.build.language import output_instruction
        language = getattr(self, 'construction_language', 'zh')
        return prompt_content_limit(workspace, 'monthly-result.json', self.generation_config.max_input_chars,
            system_prompt=output_instruction(language) if language == 'en' else '')

    def _runner(self):
        from dataclasses import replace
        from graph_context_mem.providers.generation import GenerationConfig
        from graph_context_mem.build.month.agent import ClaudeCodeMonthlyAgent
        config = replace(GenerationConfig.from_env('monthly_replay'), model=self.generation_config.model,
                         max_input_chars=self.generation_config.max_input_chars)
        return ClaudeCodeMonthlyAgent(agent_path=self.path, timeout_seconds=self.timeout_seconds, generation_config=config,
                                      construction_language=self.construction_language)

    def run(self, workspace, prompt):
        return self._runner().run(workspace, prompt)

    def start(self, workspace, prompt, *, remaining_timeout=None):
        from graph_context_mem.build.month.recovery import _start
        return _start(self._runner(), workspace, prompt, remaining_timeout)

    def correct(self, workspace, *args, **kwargs):
        return self._runner().correct(workspace, *args, **kwargs)


def _signature(agent):
    value = getattr(agent, 'cache_signature', None)
    value = value() if callable(value) else value
    if value is None:
        from graph_context_mem.build.month.agent import ClaudeCodeMonthlyAgent
        if isinstance(agent, ClaudeCodeMonthlyAgent):
            path = Path(agent.agent_path).resolve(strict=True)
            value = {'model': agent.generation_config.model, 'runner': str(path),
                'runner_sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                'node_executable': agent.node_executable,
                'max_input_chars': agent.generation_config.max_input_chars}
    return value


def _current_months(root, manifest, daily_nodes, daily_edges):
    """Authenticate every expected month against today's lower inputs (no Agent)."""
    stage = manifest.get('monthly_replay', {})
    if stage.get('status') not in {'complete', 'waiting'}:
        raise ValueError('Monthly Replay is not current and complete')
    config = MonthlyReplayConfig(**stage['config'])
    plan = _plan(manifest, config)
    records = stage.get('windows', [])
    if [r['id'] for r in records] != [w['id'] for w in plan['windows']]:
        raise ValueError('Monthly completion metadata must cover the exact calendar plan')
    values, metadata = [], []
    for window, record in zip(plan['windows'], records):
        if record.get('status') not in SUCCESS or record.get('published_current') is not True:
            raise ValueError(f'Monthly Replay not successful/current: {window["id"]}')
        inputs = _lower_inputs(root, manifest, daily_nodes, daily_edges, window)
        binding, value, _ = _cached(root, window)
        if (_semantic_inputs(binding['inputs']) != _semantic_inputs(inputs) or binding['config'] != asdict(config)
                or binding['fingerprint'] != _fingerprint(inputs, config, binding['agent'])
                or record.get('fingerprint') != binding['fingerprint']
                or compact_replay(read_object(root / f'replay-{window["id"]}.json')) != compact_replay(value)):
            raise ValueError(f'Monthly Replay source/publication mismatch: {window["id"]}')
        resolved = materialize_replay(value, index_nodes(n for w in inputs['weeks'] for n in w['nodes']))
        values.append(resolved)
        metadata.append({**window, 'status': 'passed' if resolved['nodes'] else 'empty'})
    run_metadata = {'windows': metadata}
    if plan.get('tail_window_id'):
        run_metadata['tail_window_id'] = plan['tail_window_id']
    return values, run_metadata, config, plan['uncovered_date_ranges']


def replay_workspace_months(workspace, *, agent=None, config=None, window_limit=None,
                            seed_candidates=None):
    """Replay independent 28-day windows; never run or rewrite lower stages."""
    if window_limit is not None and (type(window_limit) is not int or window_limit < 1):
        raise ValueError('window_limit must be a positive integer or None')
    config = config or MonthlyReplayConfig()
    seed_candidates = {} if seed_candidates is None else dict(seed_candidates)
    with workspace_lock(workspace) as root:
        manifest = read_object(root / 'manifest.json')
        from graph_context_mem.build.language import check_workspace_language, check_agent_language
        check_workspace_language(manifest, config.construction_language)
        check_agent_language(agent, config.construction_language)
        private = private_directory(root / '.pipeline/monthly-replay')
        for name in ('attempts', 'checkpoints', 'runs'):
            private_directory(private / name)
        run = Path(tempfile.mkdtemp(prefix='run-', dir=private / 'runs'))
        _stale(manifest, 'monthly replay requested', monthly=False)
        stage = {'status': 'running', 'config': asdict(config), 'workers': config.workers,
            'total': 0, 'completed': 0, 'reused': 0, 'failed': 0, 'blocked': 0,
            'windows': [], 'uncovered_date_ranges': [], 'run_report_path': str(run / 'report.json')}
        manifest['monthly_replay'] = stage

        def save():
            atomic_json(run / 'report.json', stage)
            atomic_json(root / 'manifest.json', manifest)

        save()
        try:
            _, daily_nodes, daily_edges = load_workspace(root)
            plan = _plan(manifest, config)
            if plan['windows'] and manifest['status'] != 'complete':
                raise ValueError('Workspace summaries must be complete before monthly replay')
            selected = plan['windows'] if window_limit is None else plan['windows'][:window_limit]
            if set(seed_candidates) - {window['id'] for window in selected}:
                raise ValueError('Seed candidates must be limited to selected month windows')
            for candidate in seed_candidates.values():
                path = checked_path(candidate)
                if private / 'attempts' not in path.parents or path.name != 'monthly-result.json':
                    raise ValueError('Seed candidate must be a prior monthly attempt in this workspace')
        except Exception as error:
            stage.update(status='blocked', error_log_path=_error(private, error, agent))
            save()
            return stage
        stage.update(total=len(selected), planned_total=len(plan['windows']), window_limit=window_limit,
            pending_window_ids=[w['id'] for w in plan['windows'][len(selected):]],
            uncovered_date_ranges=plan['uncovered_date_ranges'])
        from graph_context_mem.observability.progress import current_stage,model_name,bind
        progress=current_stage()
        if progress:progress.configure(total=len(selected),workers=config.workers,unit='窗口',**({'model':model_name(agent)} if agent else {}))
        if not plan['windows']:
            stage['status'] = 'waiting'
            save()
            return stage
        save()

        def replay(window):
            row = {**window, 'status': 'blocked', 'published_current': False}
            if progress:progress.phase('读取日周产物',item_id=window['id'])
            try:
                inputs = _lower_inputs(root, manifest, daily_nodes, daily_edges, window)
            except Exception as error:
                return {**row, 'phase': 'lower_prerequisite', 'error_log_path': _error(private, error, agent)}
            row['status'] = 'failed'
            current_agent = agent
            try:
                nonempty = any(w['nodes'] for w in inputs['weeks'])
                if nonempty and current_agent is None:
                    current_agent = _DefaultAgent(config.timeout_seconds, config.construction_language)
                if progress:
                    progress.configure(model=model_name(current_agent) or '无需模型（空窗口）')
                    progress.phase('处理月窗口',item_id=window['id'])
                signature = _signature(current_agent) if nonempty else {'empty_calendar': 'v1'}
                fingerprint = _fingerprint(inputs, config, signature)
                checkpoint = private / 'checkpoints' / (window['id'] + '.json')
                public = root / f'replay-{window["id"]}.json'
                if checkpoint.exists() and window['id'] not in seed_candidates:
                    binding, value, result = _cached(root, window)
                    if signature is not None and binding['fingerprint'] == fingerprint:
                        atomic_json(public, compact_replay(value))
                        return {**row, 'status': 'reused', 'published_current': True,
                            'fingerprint': fingerprint, 'result_path': str(public), 'private_result_path': str(result)}
                attempt = Path(tempfile.mkdtemp(prefix=window['id'] + '-', dir=private / 'attempts'))
                batch = run_monthly_replay(inputs['weeks'], inputs['days'], start_date=window['start_date'],
                    end_date=window['end_date'], output_dir=attempt, edges=inputs['edges'], agent=current_agent,
                    config=MonthlyReplayConfig(step_days=config.step_days, workers=1, timeout_seconds=config.timeout_seconds,
                        construction_language=config.construction_language,
                        max_corrections=config.max_corrections, max_regenerations=config.max_regenerations),
                    seed_candidates={window['id']: seed_candidates[window['id']]} if window['id'] in seed_candidates else None)
                atomic_json(attempt / 'batch.json', batch)
                outcome = batch['windows'][0]
                if outcome['status'] not in {'passed', 'empty'}:
                    return {**outcome, 'published_current': False, 'attempt_path': str(attempt)}
                result = Path(outcome['result_path'])
                value = _read_json(result)
                _check_month(value, inputs)
                atomic_json(checkpoint, {'format': 'calendar-monthly-checkpoint-v1', 'inputs': inputs,
                    'config': asdict(config), 'agent': signature, 'fingerprint': fingerprint,
                    'prompt': callable_source_identity(build_monthly_prompt),
                    'result': str(result.relative_to(private)), 'output_digest': digest(value)})
                atomic_json(public, compact_replay(value))
                return {**outcome, 'status': 'completed' if nonempty else 'empty', 'published_current': True,
                    'fingerprint': fingerprint, 'result_path': str(public), 'private_result_path': str(result)}
            except Exception as error:
                return {**row, 'error_log_path': _error(private, error, current_agent)}

        def observed(window):
            row=replay(window)
            if progress:progress.item(row['id'],row['status'],error_log_path=row.get('error_log_path'))
            return row

        # Report worker completion immediately; keep published metadata chronological.
        with ThreadPoolExecutor(max_workers=config.workers) as pool:
            futures=[pool.submit(bind(observed),window) for window in selected]
            for future in futures:
                row=future.result()
                stage['windows'].append(row)
                stage['completed'] += row['status'] in SUCCESS
                stage['reused'] += row['status'] == 'reused'
                stage['failed'] += row['status'] == 'failed'
                stage['blocked'] += row['status'] == 'blocked'
                save()
        stage['status'] = ('failed' if stage['failed'] else 'blocked' if stage['blocked']
                           else 'sampled' if window_limit is not None else 'complete')
        save()
        return stage


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.workspace_monthly_replay')
del _preserve_public_identity
