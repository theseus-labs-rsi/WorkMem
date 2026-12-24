"""Audited output-only repairs followed by bounded monthly Agent recovery."""
from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
import re
import tempfile
import time
import traceback


def _session(report):
    value = report.get('claudeSessionId') if isinstance(report, dict) else None
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,256}', value) else None


def _start(agent, workspace, prompt, remaining):
    method = getattr(agent, 'start', None) or agent.run
    if 'remaining_timeout' in inspect.signature(method).parameters:
        return method(workspace, prompt, remaining_timeout=remaining)
    return method(workspace, prompt)


def _replace(path, payload):
    from graph_context_mem.build.month.runner import _json
    if path.is_symlink() or not path.is_file():
        raise ValueError('Candidate must be a regular file')
    fd, name = tempfile.mkstemp(prefix='.normalized-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(_json(payload))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def recover_monthly(workspace, prompt, nodes, memories, projects, agent, config,
                    metadata, *, materialize, seeded=False):
    from graph_context_mem.build.month.runner import _publish, _redact, _snapshot, _validate_result, _write
    from graph_context_mem.build.month.repair import read_repair_candidate
    from graph_context_mem.observability.progress import phase

    original = workspace
    metadata.update(generation_count=0, correction_count=0, model_calls=0,
                    validation_errors=[], automatic_repairs=[])
    for generation in range(config.max_regenerations + 1):
        if generation:
            parent = original.parent / (original.name + f'.generation-{generation + 1}')
            parent.mkdir(mode=0o700)
            workspace = parent / original.name
            prompt = materialize(workspace)
        metadata.update(generation_count=generation + 1, workspace_path=str(workspace))
        protected = _snapshot(workspace)
        deadline = time.monotonic() + config.timeout_seconds
        session = None
        feedback = None
        for correction in range(config.max_corrections + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Monthly generation deadline exhausted')
            skip_initial = seeded and generation == 0 and correction == 0
            phase('月窗口纠正' if correction else '月窗口重新生成' if generation else '等待月窗口 Agent 返回',
                item_id=original.name,generation=generation,correction=correction,max_corrections=config.max_corrections)
            if not skip_initial:
                try:
                    if correction:
                        if session and callable(getattr(agent, 'correct', None)):
                            metadata['correction_count'] += 1
                            metadata['model_calls'] += 1
                            report = agent.correct(workspace, feedback, correction,
                                config.max_corrections, remaining, session=session)
                        elif seeded and generation == 0 and correction == 1:
                            # The old candidate stays untouched. Start a fresh repair
                            # session over its authenticated copy and current sources.
                            metadata['correction_count'] += 1
                            metadata['model_calls'] += 1
                            report = _start(agent, workspace, prompt + '\n校验器反馈：\n' + feedback, remaining)
                        else:
                            metadata.setdefault('skipped_corrections', []).append({
                                'generation': generation + 1, 'reason': 'No resumable session/correction interface'})
                            break
                    else:
                        metadata['model_calls'] += 1
                        report = _start(agent, workspace, prompt, remaining)
                    session = _session(report) or session
                finally:
                    for path in workspace.rglob('*'):
                        if not path.is_symlink():
                            path.chmod(0o700 if path.is_dir() else 0o600)
                    if _snapshot(workspace) != protected:
                        raise ValueError('Immutable source snapshot changed during Agent execution')
                if time.monotonic() >= deadline:
                    raise TimeoutError('Monthly generation deadline exhausted')
            if _snapshot(workspace) != protected:
                raise ValueError('Immutable source snapshot changed before candidate validation')
            archive = workspace / '.validation-attempts'
            if archive.is_symlink():
                raise ValueError('Validation archive must not be a symlink')
            archive.mkdir(mode=0o700, exist_ok=True)
            attempt = archive / f'attempt-{correction:02d}'
            attempt.mkdir(mode=0o700)
            candidate = workspace / 'monthly-result.json'
            if candidate.is_symlink():
                raise ValueError('Candidate must not be a symlink')
            retained = None
            if candidate.is_file():
                retained = attempt / 'raw-monthly-result.json'
                data = candidate.read_bytes()
                keys = {os.environ.get('WORKMEM_API_KEY', '')}
                environment = getattr(agent, 'env', {})
                if isinstance(environment, dict):
                    keys.add(environment.get('WORKMEM_API_KEY', ''))
                for key in keys:
                    if isinstance(key, str) and key:
                        for literal in (key, json.dumps(key)[1:-1], json.dumps(key, ensure_ascii=False)[1:-1]):
                            data = data.replace(literal.encode(), b'[REDACTED]')
                fd = os.open(retained, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(data)
            try:
                phase('校验月窗口结果',item_id=original.name,generation=generation,correction=correction)
                payload, repairs = read_repair_candidate(candidate, memories)
                _publish(attempt / 'repair-report.json', {'repairs': repairs,
                    'raw_candidate_path': str(retained) if retained else None})
                if repairs:
                    metadata['automatic_repairs'].extend({'generation': generation + 1,
                        'correction': correction, **event} for event in repairs)
                    _replace(candidate, payload)
                _validate_result(payload, nodes, memories, projects, require_project_summaries=bool(
                    getattr(agent, 'requires_project_summaries', False)))
                if _snapshot(workspace) != protected:
                    raise ValueError('Immutable source snapshot changed during validation')
                if time.monotonic() >= deadline:
                    raise TimeoutError('Monthly generation deadline exhausted during candidate validation')
                return workspace, payload
            except (ValueError, FileNotFoundError, UnicodeError) as error:
                phase('月窗口校验失败',item_id=original.name,reason=str(error),generation=generation,correction=correction)
                if _snapshot(workspace) != protected:
                    raise ValueError('Immutable source snapshot changed during validation') from error
                receipt = {k: _redact(v, agent) for k, v in {
                    'exception_type': type(error).__name__, 'message': str(error),
                    'traceback': traceback.format_exc()}.items()}
                error_path = attempt / 'error-report.json'
                _publish(error_path, receipt)
                entry = {'generation': generation + 1, 'correction': correction,
                    'error': receipt['message'], 'error_log_path': str(error_path),
                    'invalid_result_path': str(retained) if retained else None}
                metadata['validation_errors'].append(entry)
                feedback = (f"Monthly output validation failed: {receipt['message']}\n"
                    f'Complete error report: {error_path}\nRetained raw output: {retained}\n'
                    f'Original evidence: {workspace / "manifest.json"}\n'
                    'Fix monthly-result.json using current original evidence and exact catalog IDs. '
                    'The current candidate already includes safe deterministic repairs; retained raw output is '
                    'diagnostic history, not new evidence, and must not overwrite those repairs. '
                    'Do not modify reference files, guess IDs or discard supported content. '
                    'The mapped monthly project need not retain every weekly project node. '
                    'The full validator will run again after this edit.')
                _write(attempt / 'feedback.txt', feedback, text=True)
                detail = receipt['message']
        if generation == config.max_regenerations:
            raise ValueError('Monthly validation exhausted correction and regeneration limits: ' + detail)


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.monthly_replay_recovery')
del _preserve_public_identity
