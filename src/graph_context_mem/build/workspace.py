"""Lossless Monday–Sunday workspaces; daily files are the public data interface.

Only standard-library and value-object imports belong here. Preparing or reading a
workspace never imports a model provider, embeddings, MCP, or the legacy pipeline.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import tempfile
from zoneinfo import ZoneInfo

from graph_context_mem.build.node.models import canonical_json, digest, safe_path


FORMAT = "calendar-workspace-v1"
SUMMARY_FIELDS = {"summary", "top_summary", "summary_status"}


def checked_path(path):
    if ".." in Path(path).parts:
        raise ValueError("unsafe path traversal")
    return safe_path(path)


def private_directory(path):
    """Make only new directories private; never chmod an existing user directory."""
    path = checked_path(path)
    if not path.exists():
        if not path.parent.exists():
            private_directory(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)
    if not path.is_dir():
        raise ValueError("workspace path is not a directory")
    return path


def atomic_bytes(path, data):
    path = checked_path(path)
    private_directory(path.parent)
    descriptor, temporary = tempfile.mkstemp(prefix=".workspace-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def atomic_text(path, text):
    atomic_bytes(path, text.encode("utf-8"))


def atomic_json(path, value):
    atomic_text(path, canonical_json(value) + "\n")


def rows_text(rows):
    return "".join(canonical_json(row) + "\n" for row in rows)


def _object_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _json(text):
    def invalid_constant(value):
        raise ValueError("non-finite JSON value")
    value = json.loads(text, object_pairs_hook=_object_pairs, parse_constant=invalid_constant)
    canonical_json(value)  # Also rejects overflowing finite-looking literals (1e999).
    return value


def read_object(path):
    value = _json(checked_path(path).read_text(encoding="utf-8"))
    if type(value) is not dict:
        raise ValueError("expected JSON object")
    return value


def _identity(row, field):
    value = row.get(field)
    if type(value) is not str or not value.strip():
        raise ValueError(f"invalid {field} identity")
    return value


def read_rows(path, kind):
    return _rows_from_bytes(checked_path(path).read_bytes(), kind)


def _rows_from_bytes(data, kind):
    rows, seen = [], set()
    for line in data.decode("utf-8").splitlines():
        if not line.strip():
            continue
        row = _json(line)
        if type(row) is not dict:
            raise ValueError("expected JSONL object")
        key = _identity(row, "node_id" if kind == "nodes" else "edge_id")
        if key in seen:
            raise ValueError(f"duplicate {kind} identity")
        seen.add(key)
        if kind == "edges":
            _identity(row, "from_node_id")
            _identity(row, "to_node_id")
        else:
            for field in ("source_id", "root_id"):
                if row.get(field) is not None and type(row[field]) is not str:
                    raise ValueError(f"invalid {field} source metadata")
            node_day(row)
        rows.append(row)
    return rows


def node_day(row):
    value = row.get("graph_date")
    if value is None or value == "":
        return None
    if type(value) is not str:
        raise ValueError("invalid graph_date")
    try:
        if len(value) == 10:
            result = date.fromisoformat(value)
            if result.isoformat() != value:
                raise ValueError()
            return result
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if instant.tzinfo is None:
            raise ValueError()
        return instant.astimezone(ZoneInfo("Asia/Shanghai")).date()
    except (ValueError, OverflowError):
        raise ValueError("invalid graph_date") from None


def _range(nodes, start, end):
    if (start is None) != (end is None):
        raise ValueError("start_date and end_date must be supplied together")
    dates = [node_day(row) for row in nodes if node_day(row) is not None]
    if start is None:
        if not dates:
            raise ValueError("no dated nodes; an explicit date range is required")
        return min(dates), max(dates)
    try:
        start, end = date.fromisoformat(start), date.fromisoformat(end)
    except (ValueError, TypeError):
        raise ValueError("invalid requested date range") from None
    if start > end:
        raise ValueError("start date exceeds end date")
    return start, end


def _layout(nodes, edges, start, end):
    first = start - timedelta(days=start.weekday())
    last = end + timedelta(days=6 - end.weekday())
    weeks, days, partitions = [], [], {}
    current = first
    while current <= last:
        week_end = current + timedelta(days=6)
        name = current.isoformat() + "_" + week_end.isoformat()
        weeks.append({"path": name, "start_date": current.isoformat(), "end_date": week_end.isoformat()})
        for offset in range(7):
            day = current + timedelta(days=offset)
            chosen = [row for row in nodes if start <= day <= end and node_day(row) == day]
            ids = {row["node_id"] for row in chosen}
            incident = [row for row in edges if row["from_node_id"] in ids or row["to_node_id"] in ids]
            path = name + "/" + day.isoformat()
            days.append({"date": day.isoformat(), "path": path, "out_of_scope": not start <= day <= end,
                         "node_count": len(chosen), "edge_count": len(incident)})
            partitions[path] = (chosen, incident)
        current += timedelta(days=7)
    undated = [row for row in nodes if node_day(row) is None]
    counts = {"source_nodes": len(nodes), "source_edges": len(edges),
              "selected_nodes": sum(day["node_count"] for day in days), "undated_nodes": len(undated),
              "unselected_dated_nodes": sum(node_day(row) is not None and not start <= node_day(row) <= end for row in nodes)}
    return weeks, days, partitions, undated, counts


def _assert_no_symlinks(workspace):
    checked_path(workspace)
    if workspace.exists():
        for path in workspace.rglob("*"):
            if path.is_symlink():
                raise ValueError("unsafe workspace symlink")


@contextmanager
def workspace_lock(workspace, *, create=False):
    """One lock covers validation, runner checkpoints, and all daily publication."""
    workspace = checked_path(workspace)
    _assert_no_symlinks(workspace)
    if not create and not (workspace / "manifest.json").is_file():
        raise ValueError("unrecognized workspace directory")
    private_directory(workspace)
    private_directory(workspace / ".pipeline")
    lock_path = checked_path(workspace / ".pipeline/workspace.lock")
    try:
        descriptor = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise ValueError("workspace already has a writer; verify stale lock manually") from None
    try:
        os.close(descriptor)
        yield workspace
    finally:
        lock_path.unlink()


def _immutable(manifest):
    from graph_context_mem.build.language import validate_language
    language = validate_language(manifest.get('construction_language', 'zh'))
    value = {key: manifest[key] for key in ("format", "timezone", "requested_start", "requested_end", "source", "weeks", "days", "counts")}
    # Preserve the exact legacy Chinese identity; English cannot impersonate it.
    if language != 'zh':
        value['construction_language'] = language
    return value


def raw_fields(row):
    return {key: value for key, value in row.items() if key not in SUMMARY_FIELDS}


def load_workspace(workspace, *, require_summaries=False):
    """Internal loader; caller must hold workspace_lock. Never rereads a source path."""
    workspace = checked_path(workspace)
    _assert_no_symlinks(workspace)
    try:
        manifest = read_object(workspace / "manifest.json")
        binding = read_object(workspace / ".pipeline/identity.json")
        if manifest.get("format") != FORMAT or binding != {"identity": digest(_immutable(manifest))}:
            raise ValueError("workspace manifest identity mismatch")
        if manifest["status"] not in {"prepared", "summarizing", "complete", "failed"}:
            raise ValueError("invalid workspace status")
        originals = {}
        for kind in ("nodes", "edges"):
            record = manifest["source"][kind]
            if record["snapshot"] != f".pipeline/sources/{kind}.jsonl":
                raise ValueError("invalid source snapshot path")
            data = checked_path(workspace / record["snapshot"]).read_bytes()
            if hashlib.sha256(data).hexdigest() != record["sha256"]:
                raise ValueError("modified source snapshot")
            originals[kind] = _rows_from_bytes(data, kind)
        for index, record in enumerate(manifest["source"]["attachments"]):
            if record["snapshot"] != f".pipeline/sources/attachment-{index:04d}.bin":
                raise ValueError("invalid attachment path")
            if hashlib.sha256((workspace / record["snapshot"]).read_bytes()).hexdigest() != record["sha256"]:
                raise ValueError("modified source attachment snapshot")
        start, end = _range(originals["nodes"], manifest["requested_start"], manifest["requested_end"])
        weeks, days, parts, undated, counts = _layout(originals["nodes"], originals["edges"], start, end)
        if (manifest["timezone"] != "Asia/Shanghai" or manifest["weeks"] != weeks
                or manifest["days"] != days or manifest["counts"] != counts):
            raise ValueError("modified workspace calendar layout")
        if digest(read_rows(workspace / "undated-nodes.jsonl", "nodes")) != digest(undated):
            raise ValueError("modified undated nodes")
        daily_nodes, daily_edges = {}, {}
        for day in days:
            relative = day["path"]
            rows = read_rows(workspace / relative / "nodes.jsonl", "nodes")
            edges = read_rows(workspace / relative / "edges.jsonl", "edges")
            expected_nodes, expected_edges = parts[relative]
            if (digest([raw_fields(row) for row in rows]) != digest([raw_fields(row) for row in expected_nodes])
                    or digest(edges) != digest(expected_edges)):
                raise ValueError("modified workspace original fields or day edges")
            daily_nodes[relative], daily_edges[relative] = rows, edges
        if manifest["status"] == "complete":
            hashes = manifest.get("published_node_hashes")
            expected_hashes = {path: digest(rows) for path, rows in daily_nodes.items()}
            if hashes != expected_hashes:
                raise ValueError("modified published summaries")
            from graph_context_mem.common.content_status import contentless_ids
            for rows in daily_nodes.values():
                blocked = contentless_ids(rows)
                for row in rows:
                    if row['node_id'] not in blocked and (not isinstance(row.get('summary'), list)
                            or not row['summary'] or not row.get('top_summary')):
                        raise ValueError('incomplete node summaries')
        if require_summaries and manifest["status"] != "complete":
            raise ValueError("workspace must be complete before downstream reading")
        return manifest, daily_nodes, daily_edges
    except (KeyError, TypeError, OSError) as error:
        raise ValueError("invalid or incomplete workspace") from error


def _source_file(path, snapshot, workspace):
    path = checked_path(path)
    if not path.is_file():
        raise ValueError("source is not a regular file")
    if workspace == path.parent or workspace in path.parents or path.parent in workspace.parents:
        raise ValueError("workspace overlaps source artifact directory")
    data = path.read_bytes()
    return {"path": str(path), "sha256": hashlib.sha256(data).hexdigest(), "snapshot": snapshot}, data


def prepare_workspace(nodes_file, edges_file, workspace, *, start_date=None, end_date=None,
                      source_identity=None, source_attachments=None, construction_language='zh'):
    """Validate and snapshot sources once; repeat prepare preserves existing summaries.

    source_attachments is a mapping of descriptive labels to file paths, or a list
    of file paths. Attachments remain opaque bytes and never become daily records.
    """
    from graph_context_mem.build.language import validate_language, check_workspace_language
    validate_language(construction_language)
    workspace = checked_path(workspace)
    node_record, node_bytes = _source_file(nodes_file, ".pipeline/sources/nodes.jsonl", workspace)
    edge_record, edge_bytes = _source_file(edges_file, ".pipeline/sources/edges.jsonl", workspace)
    nodes, edges = _rows_from_bytes(node_bytes, "nodes"), _rows_from_bytes(edge_bytes, "edges")
    start, end = _range(nodes, start_date, end_date)
    weeks, days, parts, undated, counts = _layout(nodes, edges, start, end)
    attachments, attachment_bytes = [], []
    items = source_attachments.items() if isinstance(source_attachments, dict) else enumerate(source_attachments or [])
    for index, (label, path) in enumerate(items):
        record, data = _source_file(path, f".pipeline/sources/attachment-{index:04d}.bin", workspace)
        attachments.append({**record, "label": str(label)})
        attachment_bytes.append(data)
    source = {"nodes": node_record, "edges": edge_record, "attachments": attachments, "identity": source_identity}
    manifest = {"format": FORMAT, "timezone": "Asia/Shanghai", "requested_start": start.isoformat(),
                "requested_end": end.isoformat(), "source": source, "weeks": weeks, "days": days,
                "counts": counts, "status": "prepared", "construction_language": construction_language}
    # Fail before creating any path when source data or output identity is invalid.
    if workspace.exists():
        if not workspace.is_dir():
            raise ValueError("workspace is not a directory")
        if (workspace / ".pipeline/workspace.lock").exists():
            raise ValueError("workspace already has a writer; verify stale lock manually")
        if any(workspace.iterdir()) and not (workspace / "manifest.json").is_file():
            raise ValueError("unrecognized nonempty workspace directory")
    with workspace_lock(workspace, create=True):
        if (workspace / "manifest.json").exists():
            existing, _, _ = load_workspace(workspace)
            check_workspace_language(existing, construction_language)
            if digest(_immutable(existing)) != digest(_immutable(manifest)):
                raise ValueError("workspace source identity collision; choose a new workspace")
            return existing
        try:
            atomic_bytes(workspace / node_record["snapshot"], node_bytes)
            atomic_bytes(workspace / edge_record["snapshot"], edge_bytes)
            for record, data in zip(attachments, attachment_bytes):
                atomic_bytes(workspace / record["snapshot"], data)
            atomic_text(workspace / "undated-nodes.jsonl", rows_text(undated))
            for path, (day_nodes, day_edges) in parts.items():
                atomic_text(workspace / path / "nodes.jsonl", rows_text(day_nodes))
                atomic_text(workspace / path / "edges.jsonl", rows_text(day_edges))
            atomic_json(workspace / ".pipeline/identity.json", {"identity": digest(_immutable(manifest))})
            atomic_json(workspace / "manifest.json", manifest)
            return manifest
        except Exception as error:
            # Preserve the original failure if storage is too broken even to record it.
            try:
                atomic_json(workspace / "manifest.json", {**manifest, "status": "failed",
                    "failure": {"phase": "prepare", "error_type": type(error).__name__, "error": str(error)}})
            except OSError:
                pass
            raise


def read_workspace_nodes(workspace, *, require_summaries=True):
    with workspace_lock(workspace) as root:
        _, days, _ = load_workspace(root, require_summaries=require_summaries)
        return [row for rows in days.values() for row in rows]


def read_workspace_node(workspace, node_id, *, require_summaries=True):
    for row in read_workspace_nodes(workspace, require_summaries=require_summaries):
        if row["node_id"] == node_id:
            return row
    raise KeyError(node_id)


def read_workspace_edges(workspace, *, day=None, require_summaries=True):
    """Read incident edges; global reads deduplicate and restore source edge order."""
    with workspace_lock(workspace) as root:
        manifest, _, days = load_workspace(root, require_summaries=require_summaries)
        if day is not None:
            matches = [item["path"] for item in manifest["days"] if item["date"] == day]
            if not matches:
                raise ValueError("day is outside workspace calendar")
            return days[matches[0]]
        by_id = {row["edge_id"]: row for rows in days.values() for row in rows}
        # Snapshotted input order is authoritative; no original source access.
        source = read_rows(root / ".pipeline/sources/edges.jsonl", "edges")
        return [by_id[row["edge_id"]] for row in source if row["edge_id"] in by_id]


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.graph_workspace')
del _preserve_public_identity
