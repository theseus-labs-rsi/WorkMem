"""Backed-up, zero-model daily-view compaction for an existing calendar."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import tempfile

from graph_context_mem.build.day.runner import CACHE_FORMAT, _digest
from graph_context_mem.build.day.schema import project_daily_nodes, validate_daily_result
from graph_context_mem.build.workspace import (atomic_json, canonical_json, checked_path, load_workspace,
                              read_object, workspace_lock)


def _bytes(value):
    return (canonical_json(value) + '\n').encode('utf-8')


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _replace(path, data):
    descriptor, temporary = tempfile.mkstemp(prefix='.daily-compact-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def compact_workspace_days(workspace, *, backup_dir):
    """Preflight all dates before writing; leave sources and higher views alone."""
    backup = checked_path(backup_dir)
    with workspace_lock(workspace) as root:
        if backup == root or root in backup.parents:
            raise ValueError('Compaction backup must be outside the source workspace')
        manifest, daily, _ = load_workspace(root, require_summaries=True)
        stage = manifest.get('daily_replay', {})
        if stage.get('status') != 'complete':
            raise ValueError('Daily Replay must be complete before compaction')
        plans, before_bytes, after_bytes, changed_days = [], 0, 0, 0
        private = root / '.pipeline/daily-replay'
        for day in manifest['days']:
            ident, relative = day['date'], day['path']
            if stage.get('days', {}).get(ident, {}).get('status') not in {'completed', 'reused'}:
                raise ValueError(f'Daily Replay is not successful: {ident}')
            public = checked_path(root / relative / 'replay.json')
            output = checked_path(private / (ident + '.json'))
            checkpoint = checked_path(private / '.daily-replay' / (ident + '.cache.json'))
            value, stored, binding = read_object(public), read_object(output), read_object(checkpoint)
            validate_daily_result(value, ident, daily[relative])
            if (stored != value or binding.get('format') != CACHE_FORMAT
                    or not isinstance(binding.get('fingerprint'), str)
                    or not re.fullmatch(r'[a-f0-9]{64}', binding['fingerprint'])
                    or binding.get('output_digest') != _digest(value)):
                raise ValueError(f'Daily Replay checkpoint mismatch: {ident}')
            current = {**value, 'nodes': project_daily_nodes(daily[relative])}
            validate_daily_result(current, ident, daily[relative], allow_legacy=False)
            old = public.read_bytes()
            before_bytes += len(old)
            if current == value:
                after_bytes += len(old)
                continue
            changed_days += 1
            after_bytes += len(_bytes(current))
            for path, payload in ((public, current), (output, current),
                                  (checkpoint, {**binding, 'output_digest': _digest(current)})):
                plans.append((path, path.read_bytes(), _bytes(payload)))
        backup.mkdir(mode=0o700, parents=True, exist_ok=False)
        report = {'status': 'prepared', 'workspace': str(root), 'backup_dir': str(backup),
                  'model_calls': 0, 'total_days': len(manifest['days']), 'changed_days': changed_days,
                  'changed_files': len(plans), 'before_bytes': before_bytes, 'after_bytes': after_bytes,
                  'files': []}
        for path, before, after in plans:
            relative = path.relative_to(root)
            retained = backup / 'files' / relative
            retained.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            descriptor = os.open(retained, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(before)
                stream.flush()
                os.fsync(stream.fileno())
            report['files'].append({'path': str(relative), 'before_sha256': _sha(before),
                                    'after_sha256': _sha(after)})
        atomic_json(backup / 'receipt.json', report)
        try:
            for path, _, after in plans:
                _replace(path, after)
            report['status'] = 'complete'
            atomic_json(backup / 'receipt.json', report)
        except BaseException:
            errors = []
            for path, before, _ in plans:
                try:
                    _replace(path, before)
                except OSError as error:
                    errors.append({'path': str(path.relative_to(root)), 'error_type': type(error).__name__})
            report.update(status='rollback_failed' if errors else 'rolled_back', rollback_errors=errors)
            atomic_json(backup / 'receipt.json', report)
            raise
        return report


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.daily_replay_migration')
del _preserve_public_identity
