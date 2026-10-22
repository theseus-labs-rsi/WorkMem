"""Bounded retries of native merge invocations, only for typed timeout failures."""
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import tempfile
import time
import traceback

from graph_context_mem.build.workspace import atomic_json, checked_path, private_directory, read_object
from graph_context_mem.build.month.runner import _redact


def is_merge_timeout(workspace, result):
    """Never infer retryability from free-text model output or an arbitrary file."""
    if not isinstance(result, dict) or result.get('status') != 'failed':
        return False
    paths = result.get('error_paths', [])
    if not isinstance(paths, list):
        return False
    paths = list(paths)
    if result.get('error_log_path') is not None:
        paths.append(result['error_log_path'])
    if not paths or not all(isinstance(p, str) for p in paths):
        return False
    private = checked_path(Path(workspace) / '.pipeline/project-evolution')
    for filename in paths:
        try:
            path = checked_path(filename)
            if private not in path.parents:
                return False
            error = read_object(path)
        except (ValueError, OSError, UnicodeError):
            return False
        if error.get('exception_type') not in {'TimeoutError', 'TimeoutExpired'}:
            return False
    return True


def _safe(value, agent):
    if isinstance(value, str):
        return _redact(value, agent)
    if isinstance(value, dict):
        return {key: _safe(item, agent) for key, item in value.items()}
    if isinstance(value, list):
        return [_safe(item, agent) for item in value]
    return value


def run_merge_with_timeout_retries(workspace, operation, *, timeout_retries=3, agent=None):
    """Each operation reopens native CURRENT; never delete or synthesize checkpoints.

    Three retries means four calls including the initial attempt. An exhausted
    native failure remains failed; an exhausted raised timeout is re-raised.
    """
    if type(timeout_retries) is not int or not 0 <= timeout_retries <= 3:
        raise ValueError('timeout_retries must be an integer in [0, 3]')
    private = private_directory(Path(workspace) / '.pipeline/project-evolution/timeout-retries')
    run = Path(tempfile.mkdtemp(prefix='run-', dir=private))
    policy = dict(max_retries=timeout_retries, max_attempts=timeout_retries + 1,
        started_at=datetime.now(timezone.utc).isoformat(), attempts=0, status='running')
    atomic_json(run / 'policy.json', policy)
    for attempt in range(1, timeout_retries + 2):
        started = time.monotonic()
        receipt = dict(attempt=attempt, started_at=datetime.now(timezone.utc).isoformat(), status='running')
        path = run / f'attempt-{attempt:02d}.json'
        atomic_json(path, receipt)
        result, raised = None, None
        try:
            result = operation()
            timed_out = is_merge_timeout(workspace, result)
            receipt.update(result=result, status=result.get('status', 'unknown'))
        except Exception as error:
            raised = error
            timed_out = isinstance(error, (TimeoutError, subprocess.TimeoutExpired))
            receipt.update(status='failed', exception=dict(exception_type=type(error).__name__,
                message=str(error), traceback=traceback.format_exc()))
        retry = timed_out and attempt <= timeout_retries
        receipt.update(retryable_timeout=timed_out, will_retry=retry,
            elapsed_seconds=round(time.monotonic() - started, 6))
        atomic_json(path, _safe(receipt, agent))
        policy.update(attempts=attempt, status='retrying' if retry else receipt['status'],
            exhausted=timed_out and not retry)
        atomic_json(run / 'policy.json', policy)
        if retry:
            from graph_context_mem.observability.progress import phase
            phase('合并超时，复用提交检查点重试', retry=attempt, max_retries=timeout_retries,
                previous_attempt=str(path))
            continue
        if raised is not None:
            raise raised
        return {**result, 'timeout_retry': dict(attempts=attempt, retries=attempt - 1,
            max_retries=timeout_retries, exhausted=timed_out, log_dir=str(run))}
