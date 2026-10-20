"""Persistent lexical and vector passage index for Graph2.0 evidence."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
import gzip
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any, Iterable, Sequence

from graph_context_mem.providers.embeddings import EmbeddingProvider
from graph_context_mem.common.loader import GraphPaths
from graph_context_mem.common.models import GraphData, GraphNode


INDEX_VERSION = 2
PASSAGE_CHARS = 2_000
PASSAGE_OVERLAP = 300
MAX_PASSAGES_PER_NODE = 8
_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]+")


@dataclass(frozen=True, slots=True)
class IndexDocument:
    record_id: str
    item_id: str
    kind: str
    node_type: str
    graph_date: str | None
    match_offset: int
    text: str


@dataclass(frozen=True, slots=True)
class IndexRecord:
    record_id: str
    item_id: str
    kind: str
    node_type: str
    graph_date: str | None
    match_offset: int
    text: str
    vector: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class SearchHit:
    item_id: str
    kind: str
    node_type: str
    graph_date: str | None
    text: str
    match_offset: int = 0
    lexical_score: float = 0.0
    semantic_score: float = 0.0


@dataclass(frozen=True, slots=True)
class IndexSearchResult:
    lexical: tuple[SearchHit, ...]
    semantic: tuple[SearchHit, ...]


def _iter_strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        clean = value.strip()
        if clean:
            yield clean
    elif isinstance(value, dict):
        for child in value.values():
            yield from _iter_strings(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _iter_strings(child)


def node_search_text(node: GraphNode, max_chars: int = 6_000) -> str:
    parts = [node.node_id, node.node_type, node.graph_date or "", node.source_id or ""]
    parts.extend(_iter_strings(node.ref))
    parts.extend(_iter_strings(node.collab_info))
    text = "\n".join(part for part in parts if part)
    return text[:max_chars]


def _raw_node_text(node: GraphNode) -> str:
    return json.dumps(node.raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _node_passages(node: GraphNode) -> Iterable[tuple[str, int, str]]:
    raw = _raw_node_text(node)
    prefix = "\n".join(
        value
        for value in (
            node.node_id,
            node.node_type,
            node.graph_date or "",
            node.source_id or "",
            node.root_id or "",
        )
        if value
    )
    step = PASSAGE_CHARS - PASSAGE_OVERLAP
    natural_count = max(1, math.ceil(max(1, len(raw) - PASSAGE_OVERLAP) / step))
    passage_count = min(MAX_PASSAGES_PER_NODE, natural_count)
    last_offset = max(0, len(raw) - PASSAGE_CHARS)
    offsets = (
        [0]
        if passage_count == 1
        else sorted({
            round(index * last_offset / (passage_count - 1))
            for index in range(passage_count)
        })
    )
    for passage_index, offset in enumerate(offsets):
        content = raw[offset : offset + PASSAGE_CHARS]
        yield f"{node.node_id}#p{passage_index}", offset, f"{content}\n__NODE_METADATA__\n{prefix}"
        if offset + PASSAGE_CHARS >= len(raw):
            break


def _exact_raw_position(text: str, query: str) -> int:
    """Locate a case-insensitive substring in original-character coordinates."""
    query = query.strip()
    if not query:
        return -1
    folded_position = text.casefold().find(query.casefold())
    if folded_position < 0:
        return -1
    consumed = 0
    for position, character in enumerate(text):
        consumed += len(character.casefold())
        if consumed > folded_position:
            return position
    return -1


def tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for match in _TOKEN_RE.finditer(text.lower()):
        value = match.group(0)
        if "\u4e00" <= value[0] <= "\u9fff":
            if len(value) == 1:
                tokens.append(value)
            else:
                tokens.extend(value[index : index + 2] for index in range(len(value) - 1))
        else:
            tokens.append(value)
    return tokens


def _file_digest(hasher: Any, path: Path) -> None:
    hasher.update(str(path.name).encode())
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)


def graph_fingerprint(paths: GraphPaths) -> str:
    hasher = hashlib.sha256()
    for path in (
        paths.g1_dir / "nodes.jsonl",
        paths.g1_dir / "edges.jsonl",
        paths.g1_dir / "metadata.json",
        paths.g2_output_dir / "channel-nodes.jsonl",
        paths.g2_output_dir / "channel-memberships.jsonl",
    ):
        _file_digest(hasher, path)
    return hasher.hexdigest()


def _graph_identity(graph: GraphData) -> str:
    hasher = hashlib.sha256(graph.run_id.encode())
    for collection in (graph.nodes, graph.edges, graph.channels, graph.channel_memberships):
        for item_id in sorted(collection):
            hasher.update(item_id.encode())
    return hasher.hexdigest()


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    numerator = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    return numerator / (left_norm * right_norm)


class GraphIndex:
    @property
    def passage_records(self):
        """Complete record-ID view for incremental reuse; keep legacy .records."""
        from types import MappingProxyType
        return MappingProxyType(self._records)

    @classmethod
    def build_documents(cls, *, run_id, fingerprint, documents, path, provider,
                        reused_records=None):
        """Build v2 records; reuse only records whose complete document is unchanged."""
        documents = tuple(documents)
        if len({doc.record_id for doc in documents}) != len(documents):
            raise ValueError('Duplicate document record IDs')
        reused_records = reused_records or {}
        records = {}
        pending = []
        for doc in documents:
            old = reused_records.get(doc.record_id)
            if old is not None and all(getattr(old, key) == value for key, value in asdict(doc).items()):
                records[doc.record_id] = old
            else:
                pending.append(doc)
        vectors = provider.embed([doc.text for doc in pending]) if pending else []
        if len(vectors) != len(pending):
            raise ValueError('Embedding provider returned the wrong number of vectors')
        for doc, vector in zip(pending, vectors):
            records[doc.record_id] = IndexRecord(**asdict(doc), vector=tuple(float(v) for v in vector))
        dimensions = {len(record.vector) for record in records.values()}
        if dimensions and (0 in dimensions or len(dimensions) != 1):
            raise ValueError('Embedding vectors have inconsistent or empty dimensions')
        if any(not math.isfinite(v) for record in records.values() for v in record.vector):
            raise ValueError('Embedding vectors must be finite')
        index = cls(run_id, fingerprint, records)
        index.save(path)
        return index

    def __init__(
        self,
        run_id: str,
        fingerprint: str,
        records: dict[str, IndexRecord],
    ) -> None:
        self.run_id = run_id
        self.fingerprint = fingerprint
        self._records = records
        # Preserve the v1 public view: one representative record per graph item.
        self.records: dict[str, IndexRecord] = {}
        for record in records.values():
            current = self.records.get(record.item_id)
            if current is None or record.match_offset < current.match_offset:
                self.records[record.item_id] = record
        self._tokens = {
            record_id: tokenize(record.text) for record_id, record in records.items()
        }
        self._term_frequencies = {
            record_id: Counter(tokens) for record_id, tokens in self._tokens.items()
        }
        self._document_frequencies: Counter[str] = Counter()
        for tokens in self._tokens.values():
            self._document_frequencies.update(set(tokens))
        self._average_length = (
            sum(len(tokens) for tokens in self._tokens.values()) / len(self._tokens)
            if self._tokens
            else 0.0
        )

    @classmethod
    def build(
        cls,
        graph: GraphData,
        path: Path,
        provider: EmbeddingProvider,
        *,
        fingerprint: str | None = None,
    ) -> "GraphIndex":
        pending: list[tuple[str, str, str, str, str | None, int, str]] = []
        for node in graph.nodes.values():
            for record_id, offset, text in _node_passages(node):
                pending.append(
                    (
                        record_id,
                        node.node_id,
                        "g1",
                        node.node_type,
                        node.graph_date,
                        offset,
                        text,
                    )
                )
        for channel in graph.channels.values():
            record_id = f"{channel.node_id}#channel"
            text = "\n".join(part for part in (channel.node_id, channel.label) if part)
            pending.append(
                (record_id, channel.node_id, "channel", "channel", None, 0, text)
            )

        vectors = provider.embed([record[6] for record in pending])
        if len(vectors) != len(pending):
            raise ValueError("Embedding provider returned the wrong number of vectors")
        records = {
            record_id: IndexRecord(
                record_id=record_id,
                item_id=item_id,
                kind=kind,
                node_type=node_type,
                graph_date=graph_date,
                match_offset=offset,
                text=text,
                vector=tuple(float(value) for value in vector),
            )
            for (
                record_id,
                item_id,
                kind,
                node_type,
                graph_date,
                offset,
                text,
            ), vector in zip(pending, vectors)
        }
        index = cls(graph.run_id, fingerprint or _graph_identity(graph), records)
        index.save(path)
        return index

    def save(self, path: Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": INDEX_VERSION,
            "run_id": self.run_id,
            "fingerprint": self.fingerprint,
            "records": [
                {**asdict(record), "vector": list(record.vector)}
                for record in sorted(self._records.values(), key=lambda value: value.record_id)
            ],
        }
        with gzip.open(path, "wt", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def load(cls, path: Path) -> "GraphIndex":
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            payload = json.load(handle)
        if payload.get("version") != INDEX_VERSION:
            raise ValueError(
                f"Unsupported index version: {payload.get('version')}; rebuild the index"
            )
        records = {
            row["record_id"]: IndexRecord(
                record_id=row["record_id"],
                item_id=row["item_id"],
                kind=row["kind"],
                node_type=row["node_type"],
                graph_date=row.get("graph_date"),
                match_offset=int(row.get("match_offset", 0)),
                text=row["text"],
                vector=tuple(float(value) for value in row["vector"]),
            )
            for row in payload["records"]
        }
        return cls(payload["run_id"], payload["fingerprint"], records)

    @staticmethod
    def _deduplicate_hits(
        hits: list[SearchHit],
        *,
        top_k: int,
        score_name: str,
    ) -> tuple[SearchHit, ...]:
        hits.sort(
            key=lambda hit: (
                -getattr(hit, score_name),
                hit.item_id,
                hit.match_offset,
            )
        )
        selected: list[SearchHit] = []
        seen: set[str] = set()
        for hit in hits:
            if hit.item_id in seen:
                continue
            seen.add(hit.item_id)
            selected.append(hit)
            if len(selected) >= top_k:
                break
        return tuple(selected)

    def _lexical_hits(
        self, query: str, top_k: int, kinds: set[str] | None
    ) -> tuple[SearchHit, ...]:
        query_tokens = tokenize(query)
        if not query_tokens or not self._records:
            return ()
        total_documents = len(self._records)
        average_length = self._average_length or 1.0
        scored: list[SearchHit] = []
        for record_id, record in self._records.items():
            if kinds and record.kind not in kinds:
                continue
            frequencies = self._term_frequencies[record_id]
            document_length = len(self._tokens[record_id])
            score = 0.0
            for token in query_tokens:
                frequency = frequencies.get(token, 0)
                if frequency == 0:
                    continue
                document_frequency = self._document_frequencies[token]
                inverse_document_frequency = math.log(
                    1.0
                    + (total_documents - document_frequency + 0.5)
                    / (document_frequency + 0.5)
                )
                denominator = frequency + 1.2 * (
                    1.0 - 0.75 + 0.75 * document_length / average_length
                )
                score += inverse_document_frequency * (frequency * 2.2 / denominator)
            query_text = query.casefold().strip()
            exact_position = _exact_raw_position(record.text, query)
            if exact_position >= 0:
                score += 1.0 + len(query_text) / max(1, len(record.text))
            if score > 0.0:
                scored.append(
                    SearchHit(
                        item_id=record.item_id,
                        kind=record.kind,
                        node_type=record.node_type,
                        graph_date=record.graph_date,
                        text=record.text,
                        match_offset=record.match_offset + max(0, exact_position),
                        lexical_score=score,
                    )
                )
        return self._deduplicate_hits(
            scored, top_k=top_k, score_name="lexical_score"
        )

    def _semantic_hits(
        self, query_vector: Sequence[float], top_k: int, kinds: set[str] | None
    ) -> tuple[SearchHit, ...]:
        scored: list[SearchHit] = []
        for record in self._records.values():
            if kinds and record.kind not in kinds:
                continue
            scored.append(
                SearchHit(
                    item_id=record.item_id,
                    kind=record.kind,
                    node_type=record.node_type,
                    graph_date=record.graph_date,
                    text=record.text,
                    match_offset=record.match_offset,
                    semantic_score=_cosine(query_vector, record.vector),
                )
            )
        return self._deduplicate_hits(
            scored, top_k=top_k, score_name="semantic_score"
        )

    def search(
        self,
        query: str,
        query_vector: Sequence[float],
        top_k: int = 10,
        kinds: set[str] | None = None,
    ) -> IndexSearchResult:
        if top_k < 1:
            raise ValueError("top_k must be positive")
        return IndexSearchResult(
            lexical=self._lexical_hits(query, top_k, kinds),
            semantic=self._semantic_hits(query_vector, top_k, kinds),
        )


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.index_core')
del _preserve_public_identity
