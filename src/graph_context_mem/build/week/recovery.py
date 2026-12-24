"""Bounded weekly output repair; transport and immutable-source errors are terminal."""
from __future__ import annotations

import inspect
import json
import os
import re
import time


def _session(report):
    if isinstance(report, dict):
        value = report.get('claudeSessionId')
        if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,256}', value):
            return value
    return None


def _initial(agent, workspace, prompt, remaining):
    # Keep filesystem-only injected agents compatible, without catching TypeError
    # raised *inside* their run method and accidentally executing twice.
    parameters = inspect.signature(agent.run).parameters
    if 'remaining_timeout' in parameters:
        return agent.run(workspace, prompt, remaining_timeout=remaining)
    return agent.run(workspace, prompt)


def explore_with_recovery(workspace, first, last, members, relations, agent, config,
                          metadata, *, initial_hashes):
    from graph_context_mem.build.week.runner import (_failure_receipt, _json_text, _read_json, _snapshot,
        _validate_coverage, _validate_result, _verify_snapshot, _write_private)
    from graph_context_mem.build.week.prompt import build_weekly_prompt

    original = workspace
    metadata.update(generation_count=0, correction_count=0, validation_errors=[])
    ids = {node['node_id'] for node, _ in members}
    for generation in range(config.max_regenerations + 1):
        if generation:
            parent = original.parent / (original.name + f'.generation-{generation + 1}')
            parent.mkdir(mode=0o700)
            workspace = parent / original.name
            workspace.mkdir(mode=0o700)
            hashes = _snapshot(workspace, first, last, members, relations)
        else:
            hashes = initial_hashes
        metadata.update(generation_count=generation + 1, workspace_path=str(workspace),
                        coverage_path=str(workspace / 'coverage.json'))
        deadline = time.monotonic() + config.timeout_seconds
        report = None
        session = None
        feedback = None
        for correction in range(config.max_corrections + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Weekly generation deadline exhausted')
            try:
                if correction:
                    metadata['correction_count'] += 1
                    report = agent.correct(workspace, feedback, correction,
                        config.max_corrections, remaining, session=session)
                else:
                    report = _initial(agent, workspace,
                        build_weekly_prompt(str(first), str(last), construction_language=config.construction_language), remaining)
                    session = _session(report)
            finally:
                # Tampering is terminal even if the model's outputs are malformed.
                _verify_snapshot(workspace, hashes)
            if time.monotonic() >= deadline:
                raise TimeoutError('Weekly generation deadline exhausted')
            filename = 'weekly-result.json'
            try:
                payload = _read_json(workspace / filename)
                _validate_result(payload, ids, nodes=[n for n, _ in members], require_project_summaries=bool(
                    getattr(agent, 'requires_project_summaries', False)))
                filename = 'coverage.json'
                coverage = _read_json(workspace / filename)
                dates = _read_json(workspace / 'manifest.json')['dates']
                _validate_coverage(coverage, dates)
                _verify_snapshot(workspace, hashes)
                return workspace, hashes, payload, coverage
            except (ValueError, FileNotFoundError, UnicodeError) as error:
                # A source error must never enter output repair.
                _verify_snapshot(workspace, hashes)
                archive = workspace / '.validation-attempts'
                if archive.is_symlink():
                    raise ValueError('Validation archive must not be a symlink')
                archive.mkdir(mode=0o700, exist_ok=True)
                attempt = archive / f'attempt-{correction:02d}'
                attempt.mkdir(mode=0o700)
                retained = {}
                for name in ('weekly-result.json', 'coverage.json'):
                    path = workspace / name
                    if path.is_symlink():
                        raise ValueError('Output file must not be a symlink')
                    if path.is_file():
                        # Preserve even invalid UTF-8 output losslessly with private mode.
                        target = attempt / name
                        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                        data = path.read_bytes()
                        keys = {os.environ.get('WORKMEM_API_KEY', '')}
                        environment = getattr(agent, 'env', {})
                        if isinstance(environment, dict):
                            keys.add(environment.get('WORKMEM_API_KEY', ''))
                        for key in keys:
                            if isinstance(key, str) and key:
                                for variant in (key, json.dumps(key)[1:-1],
                                                json.dumps(key, ensure_ascii=False)[1:-1]):
                                    data = data.replace(variant.encode(), b'[REDACTED]')
                        with os.fdopen(descriptor, 'wb') as handle:
                            handle.write(data)
                        path.chmod(0o600)
                        retained[name] = str(target)
                error_path = _failure_receipt(attempt, error, agent)
                entry = {'generation': generation + 1, 'correction': correction,
                    'file': filename, 'error_log_path': error_path,
                    'invalid_result_path': retained.get('weekly-result.json'),
                    'invalid_coverage_path': retained.get('coverage.json')}
                metadata['validation_errors'].append(entry)
                # Retained error text is already credential-redacted.
                detail = _read_json(error_path)['message']
                entry.update(error_type=type(error).__name__, error=detail)
                feedback = (f'Validation failed in {filename}: {detail}\n'
                    f'Error report: {error_path}\nRetained invalid files: {_json_text(retained)}'
                    f'Original evidence manifest: {workspace / "manifest.json"}\n'
                    'Correct weekly-result.json and coverage.json in this same workspace. '
                    'Use exact original manifest node IDs. Retained files are invalid outputs, '
                    'not new evidence. Do not modify original or derived reference files.')
                if (correction == config.max_corrections or not session
                        or not callable(getattr(agent, 'correct', None))
                        or not getattr(agent, 'supports_correction', True)):
                    break
        if generation == config.max_regenerations:
            raise ValueError('Weekly validation exhausted correction and regeneration budgets: ' + detail)


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.weekly_replay_recovery')
del _preserve_public_identity
