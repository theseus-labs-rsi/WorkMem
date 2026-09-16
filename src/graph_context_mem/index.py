"""Persistent lexical and vector index for the small Graph2.0 working set."""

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

from .embeddings import EmbeddingProvider
from .loader import GraphPaths
from .models import GraphData, GraphNode


INDEX_VERSION = 1
_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]+")


@dataclass(frozen=True, slots=True)
class IndexRecord:
    item_id: str
    kind: str
    node_type: str
    graph_date: str | None
    text: str
    vector: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class SearchHit:
    item_id: str
    kind: str
    node_type: str
    graph_date: str | None
    text: str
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


def node_search_text(node: GraphNode, max_chars: int = 100_000) -> str:
    parts = [node.node_id, node.node_type, node.graph_date or "", node.source_id or ""]
    parts.extend(_iter_strings(node.ref))
    parts.extend(_iter_strings(node.collab_info))
    text = "\n".join(part for part in parts if part)
    return text[:max_chars]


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
    def __init__(self, run_id: str, fingerprint: str, records: dict[str, IndexRecord]) -> None:
        self.run_id = run_id
        self.fingerprint = fingerprint
        self.records = records
        self._tokens = {item_id: tokenize(record.text) for item_id, record in records.items()}
        self._term_frequencies = {item_id: Counter(tokens) for item_id, tokens in self._tokens.items()}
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
        records_without_vectors: list[tuple[str, str, str, str | None, str]] = []
        for node in graph.nodes.values():
            records_without_vectors.append(
                (node.node_id, "g1", node.node_type, node.graph_date, node_search_text(node))
            )
        for channel in graph.channels.values():
            text = "\n".join(
                part
                for part in (
                    channel.node_id,
                    channel.label,
                    channel.summary,
                    *[anchor.get("quote", "") for anchor in channel.im_anchors],
                )
                if part
            )
            records_without_vectors.append((channel.node_id, "channel", "channel", None, text))

        texts = [record[4] for record in records_without_vectors]
        vectors = provider.embed(texts)
        if len(vectors) != len(records_without_vectors):
            raise ValueError("Embedding provider returned the wrong number of vectors")
        records = {
            item_id: IndexRecord(
                item_id=item_id,
                kind=kind,
                node_type=node_type,
                graph_date=graph_date,
                text=text,
                vector=tuple(float(value) for value in vector),
            )
            for (item_id, kind, node_type, graph_date, text), vector in zip(records_without_vectors, vectors)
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
                for record in sorted(self.records.values(), key=lambda value: value.item_id)
            ],
        }
        with gzip.open(path, "wt", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def load(cls, path: Path) -> "GraphIndex":
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            payload = json.load(handle)
        if payload.get("version") != INDEX_VERSION:
            raise ValueError(f"Unsupported index version: {payload.get('version')}")
        records = {
            row["item_id"]: IndexRecord(
                item_id=row["item_id"],
                kind=row["kind"],
                node_type=row["node_type"],
                graph_date=row.get("graph_date"),
                text=row["text"],
                vector=tuple(float(value) for value in row["vector"]),
            )
            for row in payload["records"]
        }
        return cls(payload["run_id"], payload["fingerprint"], records)

    def _lexical_hits(self, query: str, top_k: int, kinds: set[str] | None) -> tuple[SearchHit, ...]:
        query_tokens = tokenize(query)
        if not query_tokens or not self.records:
            return ()
        total_documents = len(self.records)
        average_length = self._average_length or 1.0
        scored: list[SearchHit] = []
        for item_id, record in self.records.items():
            if kinds and record.kind not in kinds:
                continue
            frequencies = self._term_frequencies[item_id]
            document_length = len(self._tokens[item_id])
            score = 0.0
            for token in query_tokens:
                frequency = frequencies.get(token, 0)
                if frequency == 0:
                    continue
                document_frequency = self._document_frequencies[token]
                inverse_document_frequency = math.log(
                    1.0 + (total_documents - document_frequency + 0.5) / (document_frequency + 0.5)
                )
                denominator = frequency + 1.2 * (1.0 - 0.75 + 0.75 * document_length / average_length)
                score += inverse_document_frequency * (frequency * 2.2 / denominator)
            if score > 0.0:
                scored.append(
                    SearchHit(
                        item_id=record.item_id,
                        kind=record.kind,
                        node_type=record.node_type,
                        graph_date=record.graph_date,
                        text=record.text,
                        lexical_score=score,
                    )
                )
        return tuple(sorted(scored, key=lambda hit: (-hit.lexical_score, hit.item_id))[:top_k])

    def _semantic_hits(
        self, query_vector: Sequence[float], top_k: int, kinds: set[str] | None
    ) -> tuple[SearchHit, ...]:
        scored: list[SearchHit] = []
        for record in self.records.values():
            if kinds and record.kind not in kinds:
                continue
            score = _cosine(query_vector, record.vector)
            scored.append(
                SearchHit(
                    item_id=record.item_id,
                    kind=record.kind,
                    node_type=record.node_type,
                    graph_date=record.graph_date,
                    text=record.text,
                    semantic_score=score,
                )
            )
        return tuple(sorted(scored, key=lambda hit: (-hit.semantic_score, hit.item_id))[:top_k])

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
