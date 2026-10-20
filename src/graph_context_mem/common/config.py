"""Runtime configuration loaded without persisting credentials."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

from graph_context_mem.providers.embeddings import EmbeddingConfig
from graph_context_mem.common.loader import DEFAULT_SECONDARY_ROOT, GraphPaths


@dataclass(frozen=True, slots=True)
class GraphContextSettings:
    paths: GraphPaths
    index_path: Path
    embedding: EmbeddingConfig
    derived_root: Path | None = None
    reference_time: str | None = None
    data_source_id: str | None = None
    feedback_root: Path | None = None

    @classmethod
    def from_env(cls) -> "GraphContextSettings":
        root = Path(os.environ.get("GRAPH_CONTEXT_ROOT", str(DEFAULT_SECONDARY_ROOT)))
        run_id = os.environ.get("GRAPH_CONTEXT_RUN_ID") or None
        index_path = Path(
            os.environ.get("GRAPH_CONTEXT_INDEX", str(Path.cwd() / "indexes" / "context-index.json.gz"))
        )
        return cls(
            paths=GraphPaths.resolve(root, run_id),
            index_path=index_path,
            embedding=EmbeddingConfig.from_env(),
            derived_root=Path(os.environ.get('GRAPH_CONTEXT_DERIVED_ROOT', str(Path.cwd() / 'indexes' / 'derived'))),
            reference_time=os.environ.get('GRAPH_REFERENCE_TIME') or None,
            data_source_id=os.environ.get('GRAPH_CONTEXT_DATA_SOURCE_ID') or None,
            feedback_root=Path(os.environ['GRAPH_CONTEXT_FEEDBACK_ROOT']) if os.environ.get('GRAPH_CONTEXT_FEEDBACK_ROOT') else None,
        )


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.config')
del _preserve_public_identity
