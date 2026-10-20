"""Immutable, source-isolated snapshots of completed Agent turns.

Completion is an observation of Agent output, never external verification.
Original workspaces are read only; snapshots redact credentials in memory.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from graph_context_mem.common.models import GraphData, GraphNode

UTC8 = timezone(timedelta(hours=8))
_PRIVATE = {'.mcp', '.git', '.ssh', '.aws', '.venv', 'node_modules', '.feedback', 'reports', 'traces'}
_METADATA = {'agent-task.json', 'session.json', '.mcp.json', 'mcp.json', 'credentials.json', 'auth.json', 'id_rsa', 'id_ed25519'}
_SECRET = re.compile(r'(?i)(?:[a-z0-9_]*(?:api[_-]?key|token|password|secret|credential)[a-z0-9_]*)')
_ASSIGNMENT = re.compile(r'''(?im)["']?\b([\w-]*(?:api[_-]?key|token|password|secret|credential)[\w-]*)["']?\s*[:=]\s*[^\n,}]+''')


def _redact(value):
    secrets = tuple(v for k, v in os.environ.items() if _SECRET.fullmatch(k) and v)
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, '[REDACTED]')
        return _ASSIGNMENT.sub('[REDACTED]', value)
    if isinstance(value, dict):
        return {k: _redact(v) for k, v in value.items() if not _SECRET.fullmatch(str(k))}
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    return value


@dataclass(frozen=True, slots=True)
class AgentEvidenceEvent:
    event_id: str
    data_source_id: str
    session_id: str
    turn_id: str
    question: str
    answer: str
    completed_at: str
    artifact_refs: tuple[dict[str, Any], ...]
    tool_trace_ids: tuple[str, ...]
    source_node_ids: tuple[str, ...]
    tool_traces: tuple[dict[str, Any], ...] = ()
    task_metadata: dict[str, Any] | None = None

    def to_json(self):
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_dict(cls, row):
        row = dict(row)
        for key in ('artifact_refs', 'tool_trace_ids', 'source_node_ids', 'tool_traces'):
            row[key] = tuple(row.get(key, ()))
        return cls(**row)


def _node_ids(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {'node_id', 'source_node_id'} and isinstance(item, str): yield item
            elif key in {'node_ids', 'source_node_ids', 'evidence_node_ids'} and isinstance(item, list):
                yield from (v for v in item if isinstance(v, str))
            else: yield from _node_ids(item)
    elif isinstance(value, (list, tuple)):
        for item in value: yield from _node_ids(item)


def _safe_files(workspace, directory):
    if directory.is_symlink(): return
    try: directory.resolve().relative_to(workspace)
    except ValueError: return
    for root, directories, files in os.walk(directory, followlinks=False):
        directories[:] = sorted(d for d in directories if not (Path(root)/d).is_symlink())
        for name in sorted(files):
            file = Path(root)/name
            if file.is_symlink() or not file.is_file(): continue
            try: file.resolve().relative_to(workspace)
            except ValueError: continue
            yield file


def ingest_agent_run(*, data_source_id, session_id, turn_id, question, answer,
                     workspace, feedback_root, completed_at=None, trace_dir=None,
                     task_metadata=None):
    identity = json.dumps([data_source_id, session_id, turn_id], separators=(',', ':')).encode()
    event_id = 'agent-' + hashlib.sha256(identity).hexdigest()[:32]
    events = Path(feedback_root)/'events'
    events.mkdir(parents=True, exist_ok=True)
    destination = events/(event_id+'.json')
    if destination.exists():
        return AgentEvidenceEvent.from_dict(json.loads(destination.read_text()))
    completed = datetime.fromisoformat(completed_at.replace('Z', '+00:00')) if completed_at else datetime.now(UTC8)
    if completed.tzinfo is None: raise ValueError('completed_at must have an explicit timezone')
    workspace = Path(workspace).resolve()
    artifacts = []
    for file in _safe_files(workspace, workspace):
        relative = file.relative_to(workspace)
        if any(part in _PRIVATE or part.startswith(('.env', '.mcp')) for part in relative.parts) or file.name in _METADATA or file.suffix in {'.pem', '.key', '.p12', '.pfx'}: continue
        data = file.read_bytes()
        try:
            content = _redact(data.decode('utf-8')); encoding = 'utf-8'
        except UnicodeDecodeError:
            # Binary snapshots also remove exact runtime credential values.
            for key, secret in os.environ.items():
                if _SECRET.fullmatch(key) and secret: data = data.replace(secret.encode(), b'[REDACTED]')
            content = base64.b64encode(data).decode(); encoding = 'base64'
        artifacts.append(dict(path=str(relative), sha256=hashlib.sha256(content.encode()).hexdigest(), content=content, encoding=encoding))
    traces = []
    if trace_dir:
        for file in _safe_files(workspace, Path(trace_dir)):
            if file.suffix != '.json': continue
            try: traces.append(_redact(json.loads(file.read_text())))
            except (ValueError, UnicodeDecodeError): continue
    traces.sort(key=lambda row: (row.get('sequence', 0), row.get('id', '')))
    event = AgentEvidenceEvent(event_id, data_source_id, session_id, turn_id,
        _redact(question), _redact(answer), completed.astimezone(UTC8).isoformat(),
        tuple(artifacts), tuple(str(t['id']) for t in traces if t.get('id')),
        tuple(sorted(set(_node_ids(traces)))), tuple(traces), _redact(task_metadata or {}))
    descriptor, name = tempfile.mkstemp(prefix='.event-', dir=events)
    try:
        with os.fdopen(descriptor, 'w') as stream:
            stream.write(event.to_json()); stream.flush(); os.fsync(stream.fileno())
        try: os.link(name, destination)  # Atomic create-only publication; first writer wins.
        except FileExistsError: pass
        directory_fd = os.open(events, os.O_RDONLY)
        try: os.fsync(directory_fd)
        finally: os.close(directory_fd)
    finally:
        os.unlink(name)
    return AgentEvidenceEvent.from_dict(json.loads(destination.read_text()))


def merge_feedback_graph(graph: GraphData, feedback_root, data_source_id, *, end_date=None):
    nodes = dict(graph.nodes)
    if feedback_root is not None and data_source_id:
        events = Path(feedback_root)/'events'
        for file in sorted(events.glob('agent-*.json')):
            if file.is_symlink(): continue
            event = AgentEvidenceEvent.from_dict(json.loads(file.read_text()))
            completed = datetime.fromisoformat(event.completed_at)
            if completed.tzinfo is None: raise ValueError('feedback completion timestamp must be zoned')
            day = completed.astimezone(UTC8).date().isoformat()
            if event.data_source_id != data_source_id or end_date and day > end_date: continue
            if event.event_id in graph.nodes: raise ValueError('feedback node collides with fixed graph')
            raw = asdict(event)
            raw.update(text=event.to_json(), evidence_metadata={'outcome_verified': False, 'origin': 'agent_completion'}, event_time_ms=int(completed.timestamp()*1000))
            nodes[event.event_id] = GraphNode(event.event_id, 'agent_evidence', day, event.event_id, None,
                {'source_node_ids': list(event.source_node_ids)}, {}, raw)
    return GraphData(graph.run_id, dict(graph.metadata), nodes, dict(graph.edges), dict(graph.channels), dict(graph.channel_memberships))


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.feedback')
del _preserve_public_identity
