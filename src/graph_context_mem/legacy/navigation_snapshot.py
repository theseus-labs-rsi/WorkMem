"""Navigation objects captured from one already verified immutable publication."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date

from graph_context_mem.legacy.derived_index import DerivedCatalog
from graph_context_mem.legacy.derived_models import WindowSpec, WindowRelation
from graph_context_mem.legacy.memory.models import freeze_attributes


@dataclass(frozen=True)
class NavigationSnapshot:
    run_id: str
    build_id: str
    source_fingerprint: str
    catalog: DerivedCatalog
    windows: tuple[WindowSpec, ...] = ()
    window_relations: tuple[WindowRelation, ...] = ()
    semantic_relations: tuple[WindowRelation, ...] = ()
    diagnostics: tuple[str, ...] = field(default_factory=tuple)
    memory_extraction_coverage: tuple[dict, ...] | None = None

    def __post_init__(self):
        if not self.run_id or not self.build_id:
            raise ValueError('Navigation snapshot requires published run/build identity')
        object.__setattr__(self, 'catalog', DerivedCatalog(deepcopy(self.catalog.items),
            active_candidate_ids=self.catalog.active_candidate_ids))
        for name in ('windows', 'window_relations', 'semantic_relations', 'diagnostics'):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        if self.memory_extraction_coverage is not None:
            from graph_context_mem.legacy.memory.quarantine import memory_construction_summary
            rows=tuple(freeze_attributes(deepcopy(row)) for row in self.memory_extraction_coverage)
            memory_construction_summary(rows)
            object.__setattr__(self,'memory_extraction_coverage',rows)
        ids = [w.window_id for w in self.windows]
        if len(ids) != len(set(ids)):
            raise ValueError('Navigation snapshot contains duplicate window identities')
        for w in self.windows:
            for value in (w.start_date, w.end_date, w.available_from):
                date.fromisoformat(value)
            if w.start_date > w.end_date:
                raise ValueError('Navigation snapshot contains inverted window bounds')


def load_navigation_snapshot(store, build, manifest, catalog):
    """Do not reread current: caller supplies its validated publication manifest."""
    required = {'windows', 'window_relations', 'semantic_relations'}
    missing = required - manifest.files.keys()
    if missing:
        return None, ('missing_navigation_artifacts:' + ','.join(sorted(missing)),)
    return NavigationSnapshot(run_id=manifest.run_id, build_id=manifest.build_id,
        source_fingerprint=manifest.graph_fingerprint, catalog=catalog,
        windows=tuple(store.read_jsonl(build, manifest.files['windows'], WindowSpec)),
        window_relations=tuple(store.read_jsonl(build, manifest.files['window_relations'], WindowRelation)),
        semantic_relations=tuple(store.read_jsonl(build, manifest.files['semantic_relations'], WindowRelation)),
        memory_extraction_coverage=(tuple(store.read_jsonl(build,manifest.files['memory_extraction_coverage']))
            if 'memory_extraction_coverage' in manifest.files else None)), ()


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.navigation_snapshot')
del _preserve_public_identity
