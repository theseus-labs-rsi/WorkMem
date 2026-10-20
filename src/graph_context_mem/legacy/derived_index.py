"""Version-aware derived catalog and documents for the public filtered index."""
from __future__ import annotations

from dataclasses import asdict, replace
from datetime import date
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Mapping

from graph_context_mem.legacy.index import GraphIndex, IndexDocument
from graph_context_mem.legacy.index_core import PASSAGE_CHARS, PASSAGE_OVERLAP

INDEX_PATH = 'indexes/derived-index.json.gz'
CATALOG_PATH = 'catalog/items.jsonl'
LANES = {'replay:fine', 'replay:base', 'replay:month', 'replay:quarter', 'project', 'decision',
         'memory:fact', 'memory:procedure', 'memory:preference', 'memory:experience'}
DRILLDOWN_LANES = {'candidate:fact', 'candidate:procedure', 'candidate:preference', 'candidate:experience'}

class DerivedCatalog:
    def __init__(self, items: Mapping[str, dict[str, Any]], *, active_candidate_ids=None) -> None:
        self.items = {key: dict(value) for key, value in items.items()}
        self.active_candidate_ids=frozenset(active_candidate_ids if active_candidate_ids is not None else
            (item['object_id'] for item in self.items.values() if item['lane'] in DRILLDOWN_LANES))
        for item in self.items.values():
            if item['lane'] not in LANES | DRILLDOWN_LANES:
                raise ValueError('Unknown derived lane')
            date.fromisoformat(item['available_from'])

    def get(self, item_id: str) -> dict[str, Any]:
        try:
            return self.items[item_id]
        except KeyError as exc:
            raise ValueError(f'Unknown derived item: {item_id}') from exc

    def eligible_ids(self, *, as_of: str, lanes: set[str], latest_only=True) -> set[str]:
        """Select latest eligible revision per canonical object before ranking.

        latest_only=False exposes every eligible historical revision explicitly.
        """
        cutoff = date.fromisoformat(as_of)
        eligible = {key: value for key, value in self.items.items()
                    if value['lane'] in lanes and date.fromisoformat(value['available_from']) <= cutoff
                    and (value['lane'] not in DRILLDOWN_LANES or value['object_id'] in self.active_candidate_ids)}
        if not latest_only:
            return set(eligible)
        latest = {}
        for key, value in eligible.items():
            identity = (value['lane'], value.get('object_id', key))
            order = (value['available_from'], value.get('version', 1), key)
            if identity not in latest or order > latest[identity][0]:
                latest[identity] = (order, key)
        return {entry[1] for entry in latest.values()
                if not self.items[entry[1]]['lane'].startswith('memory:') or
                (self.items[entry[1]].get('lifecycle') in {'active','uncertain'}
                 and self.items[entry[1]]['valid_from'] <= as_of
                 and (self.items[entry[1]].get('valid_to') is None or self.items[entry[1]]['valid_to'] >= as_of))}

    @classmethod
    def from_artifacts(cls, *, replay_entries=(), projects=(), decisions=(), memories=(), candidates=(), active_candidate_ids=None):
        items = {}
        for lane, artifacts, id_field in [('replay', replay_entries, 'entry_id'),
                                          ('project', projects, 'project_id'),
                                          ('decision', decisions, 'decision_id'),
                                          ('memory', memories, 'memory_id'),
                                          ('candidate', candidates, 'candidate_id')]:
            for artifact in artifacts:
                row = asdict(artifact)
                if lane == 'candidate': row['version'] = 1
                object_id = row[id_field]
                item_id = f'{object_id}@v{row["version"]}'
                row.update(object_id=object_id, canonical_id=object_id,
                           lane=f'replay:{row["granularity"]}' if lane == 'replay' else
                           f'{lane}:{row["kind"]}' if lane in {'memory','candidate'} else lane)
                if item_id in items and items[item_id] != row:
                    raise ValueError(f'Conflicting derived version: {item_id}')
                items[item_id] = row
        return cls(items,active_candidate_ids=active_candidate_ids)

    @classmethod
    def load(cls, path):
        with Path(path).open(encoding='utf-8') as handle:
            rows=list(map(json.loads,handle))
        # Discovery membership is build-local index metadata, never part of an
        # immutable candidate body. Legacy files remain drillable but fail closed
        # for candidate discovery until rebuilt with authoritative membership.
        return cls({row['item_id']:row['item'] for row in rows},active_candidate_ids={
            row['item']['object_id'] for row in rows if row.get('candidate_current') is True})

def sketch_item(item):
    """Compact identity/state for routing; full scope and evidence stay in catalog."""
    return {key: item[key] for key in ('object_id', 'lane', 'version', 'title', 'name', 'current_state', 'status') if key in item}

def render_documents(catalog):
    documents = []
    for item_id, item in catalog.items.items():
        # Metadata keys as well as values are searchable, including type/scope.
        text = json.dumps(item, ensure_ascii=False, sort_keys=True)
        for passage, offset in enumerate(range(0, max(1, len(text)), PASSAGE_CHARS - PASSAGE_OVERLAP)):
            documents.append(IndexDocument(f'{item_id}#p{passage}', item_id, item['lane'],
                item['lane'].split(':')[0], item['available_from'], offset,
                text[offset:offset + PASSAGE_CHARS]))
            if offset + PASSAGE_CHARS >= len(text):
                break
    return documents

def build_derived_index(*, store, build, manifest, catalog, provider, fingerprint, reused_records=None):
    """Write only unpublished artifacts and return an updated, unpublished manifest."""
    build = store._build(build, writable=True)
    destination = store._path(build, INDEX_PATH)
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=destination.parent)
    os.close(descriptor)
    temporary = Path(temporary)
    try:
        index = GraphIndex.build_documents(run_id=manifest.run_id, fingerprint=fingerprint,
            documents=render_documents(catalog), path=temporary, provider=provider,
            reused_records=reused_records)
        with store._build_lock(build):
            store._build(build, writable=True)
            store._path(build, INDEX_PATH)
            os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    store.write_jsonl(build, CATALOG_PATH,
        ({'item_id': key, 'item': item, **({'candidate_current':item['object_id'] in catalog.active_candidate_ids}
            if item['lane'] in DRILLDOWN_LANES else {})} for key, item in catalog.items.items()))
    return index, replace(manifest, files={**manifest.files, 'derived_index': INDEX_PATH, 'derived_catalog': CATALOG_PATH})


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.derived_index')
del _preserve_public_identity
