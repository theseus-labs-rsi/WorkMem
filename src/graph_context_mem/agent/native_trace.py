"""Discover durable ClaudeCode session logs without depending on its final report."""
from datetime import datetime, timezone
import hashlib
from pathlib import Path

from graph_context_mem.build.workspace import atomic_json


def _unsafe(path, workspace):
    for parent in (path, *path.parents):
        if parent.is_symlink():
            return True
        if parent == workspace:
            return False
    return True


def save_native_trace_index(workspace, *, suffix='', process_state):
    """Index SDK-owned append-only JSONL; never rewrite or parse source messages.

    The WorkMem runner sets HOME to the task cwd. The SDK already persists session
    messages there while running, including assistant tool inputs and user tool
    results that the wrapper's in-memory normalizer may not recognize.
    """
    workspace = Path(workspace).absolute()
    private = workspace / '.agent'
    root = workspace / '.claude/projects'
    sources, rejected, errors = [], [], []
    if _unsafe(root, workspace):
        rejected.append(str(root))
    elif root.is_dir():
        for path in sorted(root.rglob('*.jsonl')):
            if _unsafe(path, workspace):
                rejected.append(str(path))
                continue
            try:
                if not path.is_file():
                    continue
                data = path.read_bytes()
            except OSError as error:
                errors.append({'path': str(path), 'error_type': type(error).__name__})
                continue
            sources.append({'path': str(path), 'bytes': len(data),
                'line_count': len(data.splitlines()),
                'sha256': hashlib.sha256(data).hexdigest()})
    report = private / f'report{suffix}.json'
    try:
        report_available = report.is_file() and report.stat().st_size > 0
    except OSError as error:
        report_available = False
        errors.append({'path': str(report), 'error_type': type(error).__name__})
    value = {'format': 'claudecode-native-trace-index-v1',
        'updated_at': datetime.now(timezone.utc).isoformat(),
        'process_state': process_state, 'native_trace_root': str(root),
        'scope': 'native session events, including previous same-session corrections',
        'trace_available': bool(sources), 'sources': sources, 'rejected_paths': rejected,
        'inventory_errors': errors, 'final_report_available': report_available,
        'note': 'Native files persist while running. This inventory is not task completion or evidence validation.'}
    atomic_json(private / f'trace-index{suffix}.json', value)
    return value


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.native_agent_trace')
del _preserve_public_identity
