"""Typed in-memory representation of Graph2.0 artifacts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class GraphNode:
    node_id: str
    node_type: str
    graph_date: str | None
    source_id: str | None
    root_id: str | None
    ref: dict[str, Any]
    collab_info: dict[str, Any]
    raw: dict[str, Any] = field(repr=False)


@dataclass(frozen=True, slots=True)
class GraphEdge:
    edge_id: str
    from_node_id: str
    to_node_id: str
    relation_type: str
    graph_date: str | None
    event_time_ms: int | None
    producer_type: str | None
    ref: dict[str, Any]
    raw: dict[str, Any] = field(repr=False)


@dataclass(frozen=True, slots=True)
class Channel:
    node_id: str
    label: str
    summary: str
    member_node_ids: tuple[str, ...]
    status: str | None
    relation_origin: str | None
    im_anchors: tuple[dict[str, Any], ...]
    raw: dict[str, Any] = field(repr=False)


@dataclass(frozen=True, slots=True)
class ChannelMembership:
    edge_id: str
    from_node_id: str
    to_node_id: str
    relation_type: str
    relation_origin: str | None
    raw: dict[str, Any] = field(repr=False)


@dataclass(slots=True)
class GraphData:
    run_id: str
    metadata: dict[str, Any]
    nodes: dict[str, GraphNode]
    edges: dict[str, GraphEdge]
    channels: dict[str, Channel]
    channel_memberships: dict[str, ChannelMembership]



# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.models')
del _preserve_public_identity
