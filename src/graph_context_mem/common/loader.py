"""Load paired G1 and G2 artifacts directly from the configured graph root."""

from __future__ import annotations

from graph_context_mem.common.runtime import required
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any, Iterable

from graph_context_mem.common.models import Channel, ChannelMembership, GraphData, GraphEdge, GraphNode


def graph_root() -> Path:
    return Path(required("GRAPH_CONTEXT_ROOT")).expanduser()


_RUN_END_RE = re.compile(r"(\d{8})$")


def _has_g1(g1_dir: Path) -> bool:
    return all((g1_dir / name).is_file() for name in ("nodes.jsonl", "edges.jsonl", "metadata.json"))


def _has_g2(output_dir: Path) -> bool:
    return all(
        (output_dir / name).is_file()
        for name in ("channel-nodes.jsonl", "channel-memberships.jsonl", "graph-delta.json")
    )


def _run_end(run_id: str) -> str:
    match = _RUN_END_RE.search(run_id)
    return match.group(1) if match else run_id


def discover_run_ids(root: Path | None = None) -> list[str]:
    """Return G1/G2 run identifiers that have all required files."""
    root = Path(root) if root is not None else graph_root()
    g1_root = root / "g1_views"
    g2_root = root / "g2_runs"
    if not g1_root.is_dir() or not g2_root.is_dir():
        return []
    paired = [
        entry.name
        for entry in g1_root.iterdir()
        if entry.is_dir() and _has_g1(entry) and _has_g2(g2_root / entry.name / "output")
    ]
    return sorted(paired, key=lambda run_id: (_run_end(run_id), run_id))


@dataclass(frozen=True, slots=True)
class GraphPaths:
    root: Path
    run_id: str
    g1_dir: Path
    g2_output_dir: Path

    @classmethod
    def resolve(cls, root: Path | None = None, run_id: str | None = None) -> "GraphPaths":
        root = Path(root) if root is not None else graph_root()
        paired = discover_run_ids(root)
        selected = run_id or (paired[-1] if paired else None)
        if selected is None or selected not in paired:
            raise FileNotFoundError(f"No paired G1/G2 artifacts for run {selected!r} under {root}")
        return cls(
            root=root,
            run_id=selected,
            g1_dir=root / "g1_views" / selected,
            g2_output_dir=root / "g2_runs" / selected / "output",
        )


def _read_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return value


def _read_jsonl(path: Path) -> Iterable[dict[str, Any]]:
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON at {path}:{line_number}: {exc.msg}") from exc
            if not isinstance(value, dict):
                raise ValueError(f"Expected JSON object at {path}:{line_number}")
            yield value


def _require(row: dict[str, Any], key: str, path: Path) -> Any:
    value = row.get(key)
    if value is None or value == "":
        raise ValueError(f"Missing {key!r} in {path}")
    return value


def load_graph(paths: GraphPaths) -> GraphData:
    """Load a paired run while preserving raw source records."""
    nodes_path = paths.g1_dir / "nodes.jsonl"
    edges_path = paths.g1_dir / "edges.jsonl"
    channels_path = paths.g2_output_dir / "channel-nodes.jsonl"
    memberships_path = paths.g2_output_dir / "channel-memberships.jsonl"

    nodes: dict[str, GraphNode] = {}
    for row in _read_jsonl(nodes_path):
        node_id = str(_require(row, "node_id", nodes_path))
        nodes[node_id] = GraphNode(
            node_id=node_id,
            node_type=str(_require(row, "node_type", nodes_path)),
            graph_date=row.get("graph_date"),
            source_id=row.get("source_id"),
            root_id=row.get("root_id"),
            ref=row.get("ref") or {},
            collab_info=row.get("collab_info") or {},
            raw=row,
        )

    edges: dict[str, GraphEdge] = {}
    for row in _read_jsonl(edges_path):
        edge_id = str(_require(row, "edge_id", edges_path))
        edges[edge_id] = GraphEdge(
            edge_id=edge_id,
            from_node_id=str(_require(row, "from_node_id", edges_path)),
            to_node_id=str(_require(row, "to_node_id", edges_path)),
            relation_type=str(_require(row, "relation_type", edges_path)),
            graph_date=row.get("graph_date"),
            event_time_ms=row.get("event_time_ms"),
            producer_type=row.get("producer_type"),
            ref=row.get("ref") or {},
            raw=row,
        )

    channels: dict[str, Channel] = {}
    for row in _read_jsonl(channels_path):
        node_id = str(_require(row, "node_id", channels_path))
        channels[node_id] = Channel(
            node_id=node_id,
            label=str(row.get("label") or ""),
            summary=str(row.get("summary") or ""),
            member_node_ids=tuple(str(value) for value in (row.get("member_node_ids") or [])),
            status=row.get("status"),
            relation_origin=row.get("relation_origin"),
            im_anchors=tuple(row.get("im_anchors") or []),
            raw=row,
        )

    memberships: dict[str, ChannelMembership] = {}
    for row in _read_jsonl(memberships_path):
        edge_id = str(_require(row, "edge_id", memberships_path))
        membership = ChannelMembership(
            edge_id=edge_id,
            from_node_id=str(_require(row, "from_node_id", memberships_path)),
            to_node_id=str(_require(row, "to_node_id", memberships_path)),
            relation_type=str(_require(row, "relation_type", memberships_path)),
            relation_origin=row.get("relation_origin"),
            raw=row,
        )
        if membership.from_node_id not in channels:
            raise ValueError(f"Channel membership references missing channel {membership.from_node_id}")
        if membership.to_node_id not in nodes:
            raise ValueError(f"Channel membership references missing G1 node {membership.to_node_id}")
        memberships[edge_id] = membership

    return GraphData(
        run_id=paths.run_id,
        metadata=_read_json(paths.g1_dir / "metadata.json"),
        nodes=nodes,
        edges=edges,
        channels=channels,
        channel_memberships=memberships,
    )


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.loader')
del _preserve_public_identity
