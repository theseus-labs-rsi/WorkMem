"""Value objects and private persistence for the independent node summary index."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any


@dataclass(frozen=True)
class NodeSummaryConfig:
    summary_max_chars: int = 1000
    top_summary_max_chars: int = 1000
    workers: int = 24
    construction_language: str = 'zh'

    def __post_init__(self):
        from graph_context_mem.build.language import validate_language
        validate_language(self.construction_language)
        for name in ("summary_max_chars", "top_summary_max_chars", "workers"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 1:
                raise ValueError(f"{name} must be a positive integer")


@dataclass(frozen=True)
class NodeSummary:
    summary: tuple[str, ...]
    top_summary: str
    summary_status: str | None = None

    def as_dict(self):
        value = {"summary": list(self.summary), "top_summary": self.top_summary}
        if self.summary_status is not None:
            value['summary_status'] = self.summary_status
        return value


class NodeSummaryError(RuntimeError):
    """Safe public code. Full inputs and provider output belong in diagnostics."""


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def source_record(node) -> dict:
    from graph_context_mem.common.content_status import DERIVED_SUMMARY_FIELDS
    return {key: value for key, value in node.raw.items() if key not in DERIVED_SUMMARY_FIELDS}


def validate_node_summary(value, config):
    """Persisted controller envelope; model JSON keeps its original strict schema."""
    from graph_context_mem.common.content_status import CONTENTLESS_STATUSES
    if type(value) is dict and set(value) == {'summary', 'top_summary', 'summary_status'}:
        if (value['summary_status'] not in CONTENTLESS_STATUSES
                or value['summary'] != [] or value['top_summary'] != ''):
            raise ValueError('Invalid contentless node summary')
        return NodeSummary((), '', value['summary_status'])
    return validate_summary(value, config)


def validate_summary(value: Any, config: NodeSummaryConfig, *, allow_empty=False) -> NodeSummary:
    if type(value) is not dict or set(value) != {"summary", "top_summary"}:
        raise ValueError("expected exactly summary and top_summary fields")
    items, top = value["summary"], value["top_summary"]
    if type(items) is not list or type(top) is not str:
        raise ValueError("summary must be a list and top_summary must be a string")
    cleaned = []
    for index, item in enumerate(items):
        if type(item) is not str or not item.strip():
            raise ValueError(f"summary[{index}] must be a nonempty string")
        item = item.strip()
        if len(item) > config.summary_max_chars:
            raise ValueError(f"summary[{index}] exceeds {config.summary_max_chars} Unicode characters")
        if item in cleaned:
            raise ValueError(f"summary[{index}] duplicates an earlier item")
        cleaned.append(item)
    top = top.strip()
    if len(top) > config.top_summary_max_chars:
        raise ValueError(f"top_summary exceeds {config.top_summary_max_chars} Unicode characters")
    if not cleaned and not top and allow_empty:
        return NodeSummary((), "")
    if not cleaned or not top:
        raise ValueError("summary and top_summary must both be nonempty")
    return NodeSummary(tuple(cleaned), top)


def safe_path(path: Path) -> Path:
    """Reject existing symlinks in any component before creating private files."""
    path = Path(os.path.abspath(path))
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError("unsafe symlink path")
    return path


def private_directory(path: Path) -> Path:
    path = safe_path(path)
    if not path.parent.exists():
        private_directory(path.parent)
    path.mkdir(exist_ok=True, mode=0o700)
    if not path.is_dir():
        raise ValueError("unsafe non-directory path")
    path.chmod(0o700)
    return path


def atomic_text(path: Path, text: str):
    path = safe_path(path)
    private_directory(path.parent)
    descriptor, temporary = tempfile.mkstemp(prefix=".node-summary-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def atomic_json(path: Path, value: Any):
    atomic_text(path, canonical_json(value) + "\n")


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.node_summary_models')
del _preserve_public_identity
