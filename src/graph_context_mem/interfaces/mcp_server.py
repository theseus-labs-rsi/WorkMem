"""MCP adapter exposing Graph2.0 retrieval to Claude Code and other agents."""

from __future__ import annotations

import json
import os
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta, timezone
from dataclasses import replace
from pathlib import Path
from threading import Lock
from typing import Any
from uuid import uuid4

from mcp.server import MCPServer
from pydantic import StrictInt

from graph_context_mem.common.config import GraphContextSettings
from graph_context_mem.legacy.context_package import ContextPackageBuilder
from graph_context_mem.providers.embeddings import EmbeddingProvider, OpenAICompatibleEmbeddingProvider
from graph_context_mem.legacy.index import GraphIndex, graph_fingerprint, node_search_text
from graph_context_mem.common.loader import load_graph
from graph_context_mem.common.models import Channel, GraphData, GraphNode
from graph_context_mem.retrieval import HybridRetriever, SearchRequest
from graph_context_mem.legacy.artifact_store import DerivedArtifactStore
from graph_context_mem.legacy.derived_index import DerivedCatalog
from graph_context_mem.legacy.memory.models import MemoryKind
from graph_context_mem.legacy.query_models import UnifiedSearchRequest, TaskContext
from graph_context_mem.legacy.unified_retrieval import UnifiedRetriever
from graph_context_mem.legacy.navigation_snapshot import NavigationSnapshot, load_navigation_snapshot
from graph_context_mem.legacy.navigation import Navigation


class TraceWriter:
    def __init__(self, directory: Path | None, turn_id: str | None = None) -> None:
        self.directory = directory
        self.turn_id = turn_id
        self._sequence = 0
        self._lock = Lock()

    def call(self, tool: str, arguments: dict[str, Any], operation: Any) -> dict[str, Any]:
        started_at = datetime.now(UTC).isoformat()
        try:
            output = operation()
        except Exception as error:
            self._write(tool, arguments, None, "failed", started_at, str(error))
            raise
        self._write(tool, arguments, output, "completed", started_at, None)
        return output

    def _write(
        self,
        tool: str,
        arguments: dict[str, Any],
        output: dict[str, Any] | None,
        state: str,
        started_at: str,
        error: str | None,
    ) -> None:
        if self.directory is None:
            return
        with self._lock:
            self._sequence += 1
            sequence = self._sequence
        self.directory.mkdir(parents=True, exist_ok=True)
        trace_id = str(uuid4())
        payload = {
            "id": trace_id,
            "turn_id": self.turn_id,
            "sequence": sequence,
            "tool": tool,
            "input": arguments,
            "output": output,
            "state": state,
            "error": error,
            "started_at": started_at,
            "finished_at": datetime.now(UTC).isoformat(),
        }
        destination = self.directory / f"{sequence:04d}-{tool}-{trace_id}.json"
        temporary = destination.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", "utf-8")
        os.replace(temporary, destination)


def _serialize_channel(channel: Channel) -> dict[str, Any]:
    payload = dict(channel.raw)
    payload["channel_id"] = channel.node_id
    payload["member_count"] = len(channel.member_node_ids)
    return payload


def _serialize_node(
    node: GraphNode,
    *,
    include_snippet: bool,
    include_raw: bool = False,
    prefer_raw_text: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "node_id": node.node_id,
        "node_type": node.node_type,
        "graph_date": node.graph_date,
        "source_id": node.source_id,
        "root_id": node.root_id,
        "ref_keys": sorted(node.ref.keys()),
    }
    if include_snippet:
        raw_text = node.raw.get("text") if prefer_raw_text else None
        snippet_source = (
            raw_text
            if isinstance(raw_text, str) and raw_text.strip()
            else node_search_text(node, max_chars=800)
        )
        payload["snippet"] = snippet_source[:600]
    if include_raw:
        payload["raw"] = node.raw
    return payload


def _memory_card_metadata(item: dict[str, Any]) -> dict[str, Any]:
    from graph_context_mem.legacy.context_package import memory_card_metadata
    return memory_card_metadata(item)


class GraphContextService:
    def __init__(self, graph: GraphData, index: GraphIndex, embedding_provider: EmbeddingProvider,
                 *, catalog: DerivedCatalog | None = None, derived_index: GraphIndex | None = None,
                 reference_time: str | None = None, navigation_snapshot: NavigationSnapshot | None = None,
                 navigation_diagnostics: tuple[str, ...] = ()) -> None:
        self.graph = graph
        self.index = index
        self.embedding_provider = embedding_provider
        self.retriever = HybridRetriever(index, graph)
        self.package_builder = ContextPackageBuilder(graph)
        if navigation_snapshot is not None and catalog is not None and (
                catalog.items != navigation_snapshot.catalog.items or
                catalog.active_candidate_ids != navigation_snapshot.catalog.active_candidate_ids):
            raise ValueError('Catalog does not match authoritative navigation snapshot publication')
        self._legacy_catalog = (catalog or DerivedCatalog({})) if navigation_snapshot is None else None
        self.derived_index = derived_index
        self.reference_time = reference_time
        if reference_time is not None:
            date.fromisoformat(reference_time)
        self.derived_status = 'ready' if derived_index is not None else 'not_built'
        if navigation_snapshot is not None and navigation_snapshot.run_id != graph.run_id:
            raise ValueError('Navigation snapshot run identifier does not match graph')
        self.navigation_snapshot = navigation_snapshot
        self.navigation_diagnostics = tuple(navigation_diagnostics)
        self._navigation_state = Navigation(self, navigation_snapshot, navigation_diagnostics)

    @property
    def navigation_snapshot(self):
        return self._navigation_snapshot

    @navigation_snapshot.setter
    def navigation_snapshot(self, value):
        if (hasattr(self, '_navigation_snapshot') and value is not self._navigation_snapshot
                and self.derived_index is not None):
            raise ValueError('Cannot replace navigation snapshot with a derived index; construct a fresh service from the complete publication')
        self._navigation_snapshot = value

    def _publication_catalog(self):
        """Internal navigation, detail and search retain one captured authority."""
        if self.navigation_snapshot is not None:
            return self._navigation().catalog
        if self._legacy_catalog is None:
            self._legacy_catalog = DerivedCatalog({})
        return self._legacy_catalog

    @property
    def catalog(self):
        """Detach snapshot-backed public access; preserve legacy writable access."""
        selected = self._publication_catalog()
        return deepcopy(selected) if self.navigation_snapshot is not None else selected

    @catalog.setter
    def catalog(self, value):
        if self.navigation_snapshot is not None:
            raise ValueError('Replace navigation_snapshot to change the authoritative publication catalog')
        self._legacy_catalog = value

    def _navigation(self):
        if self._navigation_state.snapshot is not self.navigation_snapshot:
            if self.navigation_snapshot is not None and self.navigation_snapshot.run_id != self.graph.run_id:
                raise ValueError('Navigation snapshot run identifier does not match graph')
            self._navigation_state = Navigation(self, self.navigation_snapshot, self.navigation_diagnostics)
            if self.navigation_snapshot is not None:
                self._legacy_catalog = None
        return self._navigation_state

    def browse_index(self, *, kind: str, reference_time: str | None = None,
                     start_date: str | None = None, end_date: str | None = None,
                     granularity: str | None = None, memory_kinds: list[str] | None = None,
                     task_context: dict | None = None, limit: int = 20,
                     max_chars: int = 8000, cursor: str | None = None) -> dict:
        return self._navigation().browse(kind=kind, reference_time=reference_time,
            start_date=start_date, end_date=end_date, granularity=granularity, memory_kinds=memory_kinds,
            task_context=task_context, limit=limit, max_chars=max_chars, cursor=cursor)

    def expand_index(self, *, handle: str, relation: str,
                     reference_time: str | None = None, task_context: dict | None = None,
                     limit: int = 20, max_chars: int = 8000, cursor: str | None = None) -> dict:
        return self._navigation().expand(handle=handle, relation=relation, reference_time=reference_time,
            task_context=task_context, limit=limit, max_chars=max_chars, cursor=cursor)

    def _cutoff(self, requested: str | None) -> str | None:
        if requested is not None:
            date.fromisoformat(requested)
        return min(requested, self.reference_time) if requested and self.reference_time else requested or self.reference_time

    @staticmethod
    def _record_allowed(node: GraphNode, cutoff: str) -> bool:
        from graph_context_mem.legacy.windowing import source_available_at
        return source_available_at(node, cutoff)

    def _grounded_catalog(self, catalog: DerivedCatalog | None = None):
        """Also gate legacy catalogs built before construction provenance checks."""
        from graph_context_mem.legacy.windowing import source_available_date
        selected = self._publication_catalog() if catalog is None else catalog
        dates={key:source_available_date(node) for key,node in self.graph.nodes.items()}
        return DerivedCatalog({key:item for key,item in selected.items.items()
            if all(dates.get(n) is not None and dates[n].isoformat()<=item['available_from']
                   for n in item.get('evidence_node_ids',()))},active_candidate_ids=selected.active_candidate_ids)

    def _graph_at(self, cutoff: str | None, *, topology_only: bool = False) -> GraphData:
        if cutoff is None:
            return self.graph
        nodes = {key: node for key, node in self.graph.nodes.items() if self._record_allowed(node, cutoff)}
        edges = {}
        for key, edge in self.graph.edges.items():
            if edge.from_node_id not in nodes or edge.to_node_id not in nodes:
                continue
            if not (edge.graph_date and edge.graph_date.strip()) and edge.event_time_ms is None:
                continue
            if edge.graph_date and edge.graph_date.strip() and edge.graph_date > cutoff:
                continue
            if edge.event_time_ms is not None and datetime.fromtimestamp(
                edge.event_time_ms / 1000, timezone(timedelta(hours=8))).date().isoformat() > cutoff:
                continue
            edges[key] = edge
        channels = {}
        for key, channel in self.graph.channels.items():
            members = tuple(node_id for node_id in channel.member_node_ids if node_id in nodes)
            if not members:
                continue
            metadata_available = all(not isinstance(channel.raw.get(field), str) or
                                     channel.raw[field][:10] <= cutoff
                                     for field in ('available_from', 'graph_date', 'end_date'))
            if len(members) == len(channel.member_node_ids) and metadata_available:
                channels[key] = channel
            elif topology_only:
                channels[key] = replace(channel, label='', summary='', status=None, relation_origin=None,
                    im_anchors=(), member_node_ids=members,
                    raw={'channel_id': key, 'member_node_ids': list(members), 'metadata_clipped': True})
        memberships = {key: value for key, value in self.graph.channel_memberships.items()
                       if value.from_node_id in nodes and value.to_node_id in channels}
        return GraphData(self.graph.run_id, {}, nodes, edges, channels, memberships)

    @staticmethod
    def load_derived(settings: GraphContextSettings, graph: GraphData) -> tuple[DerivedCatalog | None, GraphIndex | None]:
        catalog, index, _, _ = GraphContextService._load_published(settings, graph)
        return catalog, index

    @staticmethod
    def _load_published(settings: GraphContextSettings, graph: GraphData):
        """Validate a complete published build without initializing model clients."""
        catalog, derived_index = None, None
        snapshot, diagnostics = None, ()
        if settings.derived_root is not None:
            store = DerivedArtifactStore(settings.derived_root, graph.run_id)
            manifest = store.load_current_manifest()
            if manifest is not None:
                required = {'derived_catalog', 'derived_index'}
                if not required <= manifest.files.keys():
                    raise ValueError('Complete derived manifest requires full historical catalog and index')
                if manifest.graph_fingerprint != graph_fingerprint(settings.paths):
                    raise ValueError('Derived manifest source fingerprint does not match selected graph')
                build = store.builds / manifest.build_id
                for relative in manifest.files.values():
                    if not store._path(build, relative).is_file():
                        raise ValueError('Complete derived manifest contains missing artifact')
                catalog = DerivedCatalog.load(store._path(build, manifest.files['derived_catalog']))
                derived_index = GraphIndex.load(store._path(build, manifest.files['derived_index']))
                if derived_index.run_id != graph.run_id:
                    raise ValueError('Derived index run identifier does not match graph')
                catalog_ids = set(catalog.items)
                if set(derived_index.records) != catalog_ids:
                    raise ValueError('Derived index and full historical catalog identities do not match')
                expected = manifest.provenance.get('construction_fingerprint')
                if expected is not None and derived_index.fingerprint != expected:
                    raise ValueError('Derived index construction fingerprint does not match manifest')
                snapshot, diagnostics = load_navigation_snapshot(store, build, manifest, catalog)
        return catalog, derived_index, snapshot, diagnostics

    @classmethod
    def from_settings(cls, settings: GraphContextSettings,
                      *, embedding_provider: EmbeddingProvider | None = None) -> GraphContextService:
        if not settings.index_path.is_file():
            raise FileNotFoundError(
                f"Index not found at {settings.index_path}; run `graph-context index` before starting MCP"
            )
        graph = load_graph(settings.paths)
        index = GraphIndex.load(settings.index_path)
        provider = embedding_provider or OpenAICompatibleEmbeddingProvider(settings.embedding)
        catalog, derived_index, snapshot, diagnostics = cls._load_published(settings, graph)
        from graph_context_mem.legacy.feedback import merge_feedback_graph
        graph = merge_feedback_graph(graph, getattr(settings, 'feedback_root', None),
            getattr(settings, 'data_source_id', None), end_date=settings.reference_time)
        return cls(graph=graph, index=index, embedding_provider=provider, catalog=catalog,
                   derived_index=derived_index, reference_time=settings.reference_time,
                   navigation_snapshot=snapshot, navigation_diagnostics=diagnostics)

    def query_workspace(self, *, query: str, reference_time: str | None = None,
                        start_date: str | None = None, end_date: str | None = None,
                        top_k: int = 12, max_chars: int = 8_000,
                        memory_kinds: list[str] | None = None,
                        task_context: dict[str, Any] | None = None) -> dict[str, Any]:
        cutoff = self._cutoff(reference_time) or date.today().isoformat()
        graph = self._graph_at(cutoff)
        request = UnifiedSearchRequest(query=query, reference_time=cutoff, start_date=start_date,
            end_date=end_date, top_k=top_k, max_chars=max_chars,
            memory_kinds=tuple(MemoryKind(kind) for kind in memory_kinds or ()), task_context=task_context)
        # An empty public index supplies the same unified path for legacy builds.
        derived_index = self.derived_index or GraphIndex(run_id=graph.run_id, fingerprint='', records={})
        result = UnifiedRetriever(derived_index=derived_index, catalog=self._grounded_catalog(),
            provider=self.embedding_provider, raw_retriever=HybridRetriever(self.index, graph),
            memory_extraction_coverage=(self.navigation_snapshot.memory_extraction_coverage
                if self.navigation_snapshot else None)).search(request)
        return result.context_package.to_dict()

    def search_memory(self, *, query: str, memory_kinds: list[str] | None = None,
                      reference_time: str | None = None, top_k: int = 8,
                      task_context: dict[str, Any] | None = None) -> dict[str, Any]:
        cutoff = self._cutoff(reference_time) or date.today().isoformat()
        derived_index = self.derived_index or GraphIndex(run_id=self.graph.run_id, fingerprint='', records={})
        result = UnifiedRetriever(derived_index=derived_index, catalog=self._grounded_catalog(),
            provider=self.embedding_provider,memory_extraction_coverage=(self.navigation_snapshot.memory_extraction_coverage
                if self.navigation_snapshot else None)).search(UnifiedSearchRequest(query=query, reference_time=cutoff,
                memory_kinds=tuple(MemoryKind(kind) for kind in memory_kinds or ()), top_k=top_k,
                task_context=task_context))
        memory = [{**row, **_memory_card_metadata(self._publication_catalog().get(row['handle']['object_id']))}
                  for row in result.context_package.to_dict()['memory']]
        return {'reference_time': cutoff, 'memory': memory,
                'candidates':result.context_package.to_dict().get('candidates',[]),
                'coverage': result.coverage, 'truncated': result.context_package.to_dict()['truncated']}

    def _derived_object(self, identifier: str, *, replay: bool, reference_time: str | None,
                        offset: int, max_chars: int) -> dict[str, Any]:
        if offset < 0 or not 1 <= max_chars <= 50_000:
            raise ValueError('offset must be nonnegative and max_chars between 1 and 50000')
        cutoff = self._cutoff(reference_time) or date.today().isoformat()
        allowed = {key: item for key, item in self._grounded_catalog().items.items()
                   if item['available_from'] <= cutoff and item['lane'].startswith('replay:') == replay}
        if identifier in self._publication_catalog().items:
            if identifier not in allowed:
                raise ValueError(f'Derived version unavailable at reference_time: {identifier}')
            key = identifier
        else:
            candidates = [(item['available_from'], item.get('version', 1), key)
                          for key, item in allowed.items() if item.get('object_id') == identifier]
            if not candidates:
                raise ValueError(f'Derived object unavailable at reference_time: {identifier}')
            key = max(candidates)[2]
        item = deepcopy(allowed[key])
        item.setdefault('source_window_ids', item.get('window_ids', [item['window_id']] if item.get('window_id') else []))
        item.setdefault('evidence_node_ids', [])
        serialized = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        content = serialized[offset:offset + max_chars]
        next_offset = offset + len(content)
        more = next_offset < len(serialized)
        tool, argument = ('get_replay_entry', 'entry_id') if replay else ('get_evolution_object', 'object_id')
        metadata = {name: item[name] for name in ('object_id', 'memory_id', 'entry_id', 'project_id',
            'decision_id', 'version', 'lane', 'available_from') if name in item}
        metadata.update(_memory_card_metadata(item))
        candidate_metadata={}
        if item['lane'].startswith('candidate:'):
            current=item['object_id'] in self._publication_catalog().active_candidate_ids
            candidate_metadata=dict(promotion_state=item.get('promotion_state','task_local'),
                globally_promoted=False,candidate_current=current,
                use_scope='scope_check_required' if current else 'audit_only')
        for field, count_name in (('source_window_ids', 'source_window_count'),
                                  ('evidence_node_ids', 'evidence_node_count')):
            values = item[field]
            metadata[count_name] = len(values)
            representative = []
            for value in values[:4]:
                if len(json.dumps(representative + [value], ensure_ascii=False)) > 400:
                    break
                representative.append(value)
            metadata[field] = representative
            metadata[field.removesuffix('_ids') + '_omitted_count'] = len(values) - len(representative)
        # Small objects remain directly readable; oversized objects are lossless JSON pages.
        return {**(item if len(serialized) <= max_chars and offset == 0 else metadata),
            **candidate_metadata,
            'version_id': key, 'reference_time': cutoff, 'offset': offset, 'content': content,
            'offset_unit': 'serialized_unicode_characters', 'total_chars': len(serialized),
            'next_offset': next_offset if more else None,
            'continuation': {argument: key, 'reference_time': cutoff, 'offset': next_offset,
                             'max_chars': max_chars} if more else None,
            'continuation_tool': tool if more else None}

    def get_replay_entry(self, *, entry_id: str, reference_time: str | None = None,
                         offset: int = 0, max_chars: int = 8_000) -> dict[str, Any]:
        return self._derived_object(entry_id, replay=True, reference_time=reference_time,
                                    offset=offset, max_chars=max_chars)

    def get_evolution_object(self, *, object_id: str, reference_time: str | None = None,
                             offset: int = 0, max_chars: int = 8_000) -> dict[str, Any]:
        return self._derived_object(object_id, replay=False, reference_time=reference_time,
                                    offset=offset, max_chars=max_chars)

    def search_context(
        self,
        *,
        query: str,
        top_k: int = 8,
        start_date: str | None = None,
        end_date: str | None = None,
        node_types: list[str] | None = None,
        expand_hops: int = 1,
        max_neighbors: int = 8,
        relation_types: list[str] | None = None,
        max_chars: int = 6_000,
        reference_time: str | None = None,
    ) -> dict[str, Any]:
        cutoff = self._cutoff(reference_time)
        effective_end = min(end_date, cutoff) if end_date and cutoff else end_date or cutoff
        graph = self._graph_at(effective_end)
        request = SearchRequest(
            query=query,
            top_k=top_k,
            start_date=start_date,
            end_date=effective_end,
            node_types=frozenset(node_types) if node_types else None,
            expand_hops=expand_hops,
            max_neighbors=max_neighbors,
            relation_types=frozenset(relation_types) if relation_types else None,
        )
        query_vector = self.embedding_provider.embed([query])[0]
        result = HybridRetriever(self.index, graph).search(request, query_vector)
        return ContextPackageBuilder(graph).build(result, request, max_chars=max_chars).to_dict()

    def list_channels(self, *, reference_time: str | None = None) -> dict[str, Any]:
        graph = self._graph_at(self._cutoff(reference_time), topology_only=True)
        channels = [
            _serialize_channel(graph.channels[channel_id])
            for channel_id in sorted(graph.channels)
        ]
        return {
            "run_id": self.graph.run_id,
            "channel_count": len(channels),
            "channels": channels,
        }

    def get_channel_nodes(
        self,
        *,
        channel_id: str,
        include_raw: bool = False,
        reference_time: str | None = None,
    ) -> dict[str, Any]:
        graph = self._graph_at(self._cutoff(reference_time), topology_only=True)
        channel = graph.channels.get(channel_id)
        if channel is None:
            raise ValueError(f"Channel unavailable or unknown: {channel_id}")
        nodes: list[dict[str, Any]] = []
        missing_node_ids: list[str] = []
        for node_id in channel.member_node_ids:
            node = graph.nodes.get(node_id)
            if node is None:
                missing_node_ids.append(node_id)
                continue
            nodes.append(
                _serialize_node(
                    node,
                    include_snippet=True,
                    include_raw=include_raw,
                    prefer_raw_text=True,
                )
            )
        return {
            "channel_id": channel.node_id,
            "channel": _serialize_channel(channel),
            "member_count": len(channel.member_node_ids),
            "returned_node_count": len(nodes),
            "missing_member_node_ids": missing_node_ids,
            "nodes": nodes,
        }

    def expand_channel(
        self,
        *,
        channel_id: str,
        max_members: int = 20,
        include_snippets: bool = True,
        reference_time: str | None = None,
    ) -> dict[str, Any]:
        if max_members < 1 or max_members > 100:
            raise ValueError("max_members must be between 1 and 100")
        graph = self._graph_at(self._cutoff(reference_time), topology_only=True)
        channel = graph.channels.get(channel_id)
        if channel is None:
            raise ValueError(f"Channel unavailable or unknown: {channel_id}")
        members: list[dict[str, Any]] = []
        for node_id in channel.member_node_ids[:max_members]:
            node = graph.nodes.get(node_id)
            if node is None:
                continue
            members.append(
                _serialize_node(node, include_snippet=include_snippets)
            )
        return {
            "channel_id": channel.node_id,
            "label": channel.label,
            "summary": channel.summary,
            "status": channel.status,
            "relation_origin": channel.relation_origin,
            "member_count": len(channel.member_node_ids),
            "members": members,
            "truncated": len(members) < len(channel.member_node_ids),
        }

    def read_evidence(self, *, node_id: str, offset: int = 0, max_chars: int = 8_000,
                      reference_time: str | None = None) -> dict[str, Any]:
        if offset < 0:
            raise ValueError("offset must not be negative")
        if max_chars < 1 or max_chars > 50_000:
            raise ValueError("max_chars must be between 1 and 50000")
        node = self.graph.nodes.get(node_id)
        if node is None:
            raise ValueError(f"Unknown node_id: {node_id}")
        cutoff = self._cutoff(reference_time)
        if cutoff is not None and not self._record_allowed(node, cutoff):
            raise ValueError(f"Evidence unavailable at reference_time: {node_id}")
        raw = json.dumps(node.raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        content = raw[offset : offset + max_chars]
        next_offset = offset + len(content)
        return {
            "node_id": node.node_id,
            "node_type": node.node_type,
            "graph_date": node.graph_date,
            "source_id": node.source_id,
            "root_id": node.root_id,
            "offset": offset,
            "content": content,
            "next_offset": next_offset if next_offset < len(raw) else None,
            "total_chars": len(raw),
        }


def create_server(
    service: GraphContextService,
    *,
    trace_dir: Path | None = None,
    turn_id: str | None = None,
) -> MCPServer:
    trace_writer = TraceWriter(trace_dir, turn_id)
    server = MCPServer(
        name="graph-context-mem",
        title="GraphContextMem",
        description="Hybrid retrieval and evidence expansion over Graph2.0 artifacts.",
    )

    @server.tool(description='Browse projects, windows, typed memory or raw Channels without embedding. Supply only actual task_context; scope is never inferred from a selected directory item. Continue with next_cursor using unchanged filters.', structured_output=True)
    def browse_index(kind: str, reference_time: str | None = None,
                     start_date: str | None = None, end_date: str | None = None,
                     granularity: str | None = None, memory_kinds: list[str] | None = None,
                     task_context: TaskContext | None = None, limit: StrictInt = 20,
                     max_chars: StrictInt = 8000, cursor: str | None = None) -> dict[str, Any]:
        arguments = dict(kind=kind, reference_time=reference_time, start_date=start_date, end_date=end_date,
            granularity=granularity, memory_kinds=memory_kinds,
            task_context=task_context.model_dump(exclude_unset=True) if task_context is not None else None,
            limit=limit, max_chars=max_chars, cursor=cursor)
        return trace_writer.call('browse_index', arguments, lambda: service.browse_index(**arguments))

    @server.tool(description='Expand an immutable directory handle along an explicit relation without embedding. Relations and evidence are cutoff and scope checked; supply only actual task_context.', structured_output=True)
    def expand_index(handle: str, relation: str, reference_time: str | None = None,
                     task_context: TaskContext | None = None, limit: StrictInt = 20,
                     max_chars: StrictInt = 8000, cursor: str | None = None) -> dict[str, Any]:
        arguments = dict(handle=handle, relation=relation, reference_time=reference_time,
            task_context=task_context.model_dump(exclude_unset=True) if task_context is not None else None,
            limit=limit, max_chars=max_chars, cursor=cursor)
        return trace_writer.call('expand_index', arguments, lambda: service.expand_index(**arguments))

    @server.tool(description='Query layered workspace memory; inspect coverage before drilling down. Optional task_context supplies entities, project_ids, task_types, stage, deliverable_type and audience from actual task requirements. Unknown dimensions stay absent or null; never manufacture scope solely to recall a candidate.', structured_output=True)
    def query_workspace(query: str, reference_time: str | None = None,
                        start_date: str | None = None, end_date: str | None = None,
                        top_k: int = 12, max_chars: int = 8_000,
                        memory_kinds: list[str] | None = None,
                        task_context: TaskContext | None = None) -> dict[str, Any]:
        arguments = dict(query=query, reference_time=reference_time, start_date=start_date,
                         end_date=end_date, top_k=top_k, max_chars=max_chars, memory_kinds=memory_kinds,
                         task_context=task_context.model_dump(exclude_unset=True) if task_context is not None else None)
        return trace_writer.call('query_workspace', arguments, lambda: service.query_workspace(**arguments))

    @server.tool(description='Search typed fact, procedure, preference and experience Memory. Optional task_context contains only actual task requirements for entities, project_ids, task_types, stage, deliverable_type and audience; never manufacture scope solely to recall a candidate.', structured_output=True)
    def search_memory(query: str, memory_kinds: list[str] | None = None,
                      reference_time: str | None = None, top_k: int = 8,
                      task_context: TaskContext | None = None) -> dict[str, Any]:
        arguments = dict(query=query, memory_kinds=memory_kinds, reference_time=reference_time, top_k=top_k,
            task_context=task_context.model_dump(exclude_unset=True) if task_context is not None else None)
        return trace_writer.call('search_memory', arguments, lambda: service.search_memory(**arguments))

    @server.tool(description='Read full Replay entry by canonical or immutable version handle, with Unicode JSON pagination.', structured_output=True)
    def get_replay_entry(entry_id: str, reference_time: str | None = None,
                         offset: int = 0, max_chars: int = 8_000) -> dict[str, Any]:
        arguments = dict(entry_id=entry_id, reference_time=reference_time, offset=offset, max_chars=max_chars)
        return trace_writer.call('get_replay_entry', arguments, lambda: service.get_replay_entry(**arguments))

    @server.tool(description='Read full Project, Decision or Memory attributes by version handle, with Unicode JSON pagination.', structured_output=True)
    def get_evolution_object(object_id: str, reference_time: str | None = None,
                             offset: int = 0, max_chars: int = 8_000) -> dict[str, Any]:
        arguments = dict(object_id=object_id, reference_time=reference_time, offset=offset, max_chars=max_chars)
        return trace_writer.call('get_evolution_object', arguments, lambda: service.get_evolution_object(**arguments))

    @server.tool(
        description="Search Channels and G1 evidence, then optionally expand explicit graph neighbors.",
        structured_output=True,
    )
    def search_context(
        query: str,
        top_k: int = 8,
        start_date: str | None = None,
        end_date: str | None = None,
        node_types: list[str] | None = None,
        expand_hops: int = 1,
        max_neighbors: int = 8,
        relation_types: list[str] | None = None,
        max_chars: int = 6_000,
        reference_time: str | None = None,
    ) -> dict[str, Any]:
        arguments = {
            "query": query,
            "top_k": top_k,
            "start_date": start_date,
            "end_date": end_date,
            "node_types": node_types,
            "expand_hops": expand_hops,
            "max_neighbors": max_neighbors,
            "relation_types": relation_types,
            "max_chars": max_chars,
            "reference_time": reference_time,
        }
        return trace_writer.call(
            "search_context",
            arguments,
            lambda: service.search_context(**arguments),
        )

    @server.tool(
        description="List every G2 Channel with its complete source record.",
        structured_output=True,
    )
    def list_channels(reference_time: str | None = None) -> dict[str, Any]:
        return trace_writer.call(
            "list_channels",
            {'reference_time': reference_time},
            lambda: service.list_channels(reference_time=reference_time),
        )

    @server.tool(
        description=(
            "Return every G1 member node in a Channel; raw node data is opt-in."
        ),
        structured_output=True,
    )
    def get_channel_nodes(
        channel_id: str,
        include_raw: bool = False,
        reference_time: str | None = None,
    ) -> dict[str, Any]:
        arguments = {
            "channel_id": channel_id,
            "include_raw": include_raw,
            "reference_time": reference_time,
        }
        return trace_writer.call(
            "get_channel_nodes",
            arguments,
            lambda: service.get_channel_nodes(**arguments),
        )

    @server.tool(
        description="Expand a G2 Channel into its grounding G1 members.",
        structured_output=True,
    )
    def expand_channel(
        channel_id: str,
        max_members: int = 20,
        include_snippets: bool = True,
        reference_time: str | None = None,
    ) -> dict[str, Any]:
        arguments = {
            "channel_id": channel_id,
            "max_members": max_members,
            "include_snippets": include_snippets,
            "reference_time": reference_time,
        }
        return trace_writer.call(
            "expand_channel",
            arguments,
            lambda: service.expand_channel(**arguments),
        )

    @server.tool(
        description="Read a raw G1 evidence node with character-based pagination.",
        structured_output=True,
    )
    def read_evidence(node_id: str, offset: int = 0, max_chars: int = 8_000,
                      reference_time: str | None = None) -> dict[str, Any]:
        arguments = {"node_id": node_id, "offset": offset, "max_chars": max_chars,
                     'reference_time': reference_time}
        return trace_writer.call(
            "read_evidence",
            arguments,
            lambda: service.read_evidence(**arguments),
        )

    return server


def main() -> None:
    import sys
    if (os.environ.get('GRAPH_CONTEXT_REPLAY_WORKSPACE') or
            any(value == '--workspace' or value.startswith('--workspace=') for value in sys.argv[1:])):
        from graph_context_mem.interfaces.workspace_mcp import main as workspace_main
        return workspace_main()
    settings = GraphContextSettings.from_env()
    trace_dir_value = os.environ.get("GRAPH_CONTEXT_TRACE_DIR")
    trace_dir = Path(trace_dir_value).resolve() if trace_dir_value else None
    create_server(
        GraphContextService.from_settings(settings),
        trace_dir=trace_dir,
        turn_id=os.environ.get("GRAPH_CONTEXT_TURN_ID"),
    ).run("stdio")




# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.mcp_server')
del _preserve_public_identity

if __name__ == "__main__":
    main()
