"""Deterministic date windows and evidence-preserving graph slices."""
from __future__ import annotations

import calendar
import hashlib
import math
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone

from graph_context_mem.legacy.derived_models import Granularity, WindowRelation, WindowSpec
from graph_context_mem.common.models import Channel, GraphData, GraphEdge, GraphNode

LOCAL = timezone(timedelta(hours=8))


def _date(value: str) -> date:
    """Interpret dates and ISO timestamps as natural UTC+8 dates."""
    if len(value) == 10:
        return date.fromisoformat(value)
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=LOCAL)
    return stamp.astimezone(LOCAL).date()


def _id(*parts: str) -> str:
    return hashlib.sha256('\0'.join(parts).encode()).hexdigest()


def source_available_date(node: GraphNode) -> date | None:
    """Earliest safe source date: every independently supplied clock must pass."""
    if not node.graph_date or not node.graph_date.strip():
        return None
    days = [_date(node.graph_date)]
    for key in ('event_time_ms', 'timestamp_ms'):
        value = node.raw.get(key)
        if value is None: continue
        if type(value) not in (int, float) or not math.isfinite(value): return None
        try: days.append(datetime.fromtimestamp(value / 1000, LOCAL).date())
        except (ValueError, OverflowError, OSError): return None
    return max(days)


def source_available_at(node: GraphNode, cutoff: str) -> bool:
    day = source_available_date(node)
    return day is not None and day <= _date(cutoff)


@dataclass(frozen=True, slots=True)
class WindowingConfig:
    base_days: int = 14
    min_days: int = 7
    max_days: int = 28
    dense_node_threshold: int = 400
    sparse_node_threshold: int = 20

    def __post_init__(self) -> None:
        if not 0 < self.min_days <= self.base_days <= self.max_days:
            raise ValueError('Require 0 < min_days <= base_days <= max_days')
        if not 0 <= self.sparse_node_threshold <= self.dense_node_threshold:
            raise ValueError('Require 0 <= sparse threshold <= dense threshold')


class WindowPlanner:
    def __init__(self, config: WindowingConfig = WindowingConfig()) -> None:
        self.config = config
        self.diagnostics: dict[str, int] = {}

    def plan(self, graph: GraphData, start_date: str, end_date: str) -> tuple[WindowSpec, ...]:
        start, end = _date(start_date), _date(end_date)
        if start > end:
            raise ValueError('start_date must not exceed end_date')
        dated = {key: day for key, node in graph.nodes.items() if (day := source_available_date(node)) is not None}
        self.diagnostics = {'undated_node_count': len(graph.nodes) - len(dated)}

        def members(a: date, b: date) -> tuple[str, ...]:
            return tuple(sorted(key for key, day in dated.items() if start <= day <= end and a <= day <= b))

        def spec(kind: Granularity, a: date, b: date) -> WindowSpec:
            sa, sb = a.isoformat(), b.isoformat()
            return WindowSpec(_id('window', graph.run_id, kind.value, sa, sb), kind, sa, sb, sb, members(a, b))

        def split(a: date, b: date) -> list[tuple[date, date]]:
            days = (b-a).days + 1
            if len(members(a,b)) <= self.config.dense_node_threshold or days <= self.config.min_days:
                return [(a,b)]
            # Split into minimum-sized children, retaining the final short remainder.
            out = []
            while a <= b:
                last = min(b, a + timedelta(days=self.config.min_days-1))
                out.append((a,last))
                a = last + timedelta(days=1)
            return out

        base = []
        cursor = start
        while cursor <= end:
            last = min(end,cursor+timedelta(days=self.config.base_days-1))
            base.extend(split(cursor,last))
            cursor = last+timedelta(days=1)
        merged: list[tuple[date,date]] = []
        for a,b in base:
            if merged:
                x,y = merged[-1]
                if len(members(x,y)) <= self.config.sparse_node_threshold and len(members(a,b)) <= self.config.sparse_node_threshold and (b-x).days+1 <= self.config.max_days and len(members(x,b)) <= self.config.sparse_node_threshold:
                    merged[-1] = (x,b)
                    continue
            merged.append((a,b))
        windows = [spec(Granularity.FINE, d,d) for d in sorted(set(dated.values())) if start <= d <= end]
        windows.extend(spec(Granularity.BASE,a,b) for a,b in merged)
        cursor = start.replace(day=1)
        quarters = set()
        while cursor <= end:
            last = cursor.replace(day=calendar.monthrange(cursor.year,cursor.month)[1])
            windows.append(spec(Granularity.MONTH,cursor,last))
            q = cursor.replace(month=((cursor.month-1)//3)*3+1)
            quarters.add(q)
            cursor = last+timedelta(days=1)
        for a in sorted(quarters):
            m = a.month+2
            windows.append(spec(Granularity.QUARTER,a,date(a.year,m,calendar.monthrange(a.year,m)[1])))
        rank = {g:i for i,g in enumerate(Granularity)}
        result = []
        for w in windows:
            parents = tuple(sorted(p.window_id for p in windows if rank[p.granularity] > rank[w.granularity] and p.start_date <= w.start_date and w.end_date <= p.end_date))
            peers = sorted((p for p in windows if p.granularity == w.granularity),key=lambda p:p.start_date)
            index = peers.index(w)
            result.append(replace(w,parent_ids=parents,previous_id=peers[index-1].window_id if index else None))
        return tuple(result)


def build_window_relations(windows: tuple[WindowSpec,...]) -> tuple[WindowRelation,...]:
    rank = {g:i for i,g in enumerate(Granularity)}
    relations = []
    for parent in windows:
        for child in windows:
            if rank[parent.granularity] > rank[child.granularity] and parent.start_date <= child.start_date and child.end_date <= parent.end_date:
                relations.append(WindowRelation(_id('contains',parent.window_id,child.window_id),'contains',parent.window_id,child.window_id,'rule',child.node_ids))
    for kind in Granularity:
        peers = sorted((w for w in windows if w.granularity == kind),key=lambda w:(w.start_date,w.window_id))
        for earlier,later in zip(peers,peers[1:]):
            relations.append(WindowRelation(_id('follows',later.window_id,earlier.window_id),'follows',later.window_id,earlier.window_id,'rule'))
    return tuple(sorted(relations,key=lambda r:r.relation_id))


@dataclass(frozen=True, slots=True)
class GraphSlice:
    window: WindowSpec
    node_ids: tuple[str,...]
    edge_ids: tuple[str,...]
    channel_ids: tuple[str,...]
    run_id: str = ''
    nodes: tuple[GraphNode,...] = ()
    edges: tuple[GraphEdge,...] = ()
    channels: tuple[Channel,...] = ()


def slice_graph(graph: GraphData, window: WindowSpec) -> GraphSlice:
    start,end = _date(window.start_date),_date(window.end_date)
    if start > end:
        raise ValueError('Invalid window bounds')
    nodes = tuple(n for _,n in sorted(graph.nodes.items()) if n.node_id in window.node_ids
        and (day := source_available_date(n)) is not None and start <= day <= end
        and source_available_at(n, window.available_from))
    selected = {n.node_id for n in nodes}
    edges = []
    for _,edge in sorted(graph.edges.items()):
        if edge.from_node_id not in selected or edge.to_node_id not in selected:
            continue
        days = []
        if edge.graph_date and edge.graph_date.strip():
            days.append(_date(edge.graph_date))
        if edge.event_time_ms is not None:
            days.append(datetime.fromtimestamp(edge.event_time_ms/1000,LOCAL).date())
        if days and all(start <= d <= end for d in days):
            edges.append(edge)
    channels = []
    for _,channel in sorted(graph.channels.items()):
        members = tuple(sorted(set(channel.member_node_ids) & selected))
        if not members:
            continue
        complete = set(channel.member_node_ids) <= selected
        # Partial Channels expose topology only: global prose/raw can encode future evidence.
        topology = {'node_id':channel.node_id,'member_node_ids':list(members)}
        channels.append(replace(channel,member_node_ids=members,raw=topology) if complete else replace(channel,member_node_ids=members,label='',summary='',status=None,relation_origin=None,im_anchors=(),raw=topology))
    return GraphSlice(window,tuple(n.node_id for n in nodes),tuple(e.edge_id for e in edges),tuple(c.node_id for c in channels),graph.run_id,nodes,tuple(edges),tuple(channels))


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.windowing')
del _preserve_public_identity
