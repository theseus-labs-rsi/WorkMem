"""Authenticate an explicitly selected external merge without publishing it upstream."""
from __future__ import annotations

import hashlib
from pathlib import Path

from graph_context_mem.build.workspace import checked_path, read_object
from graph_context_mem.storage.revisions import load_current_state, digest
from graph_context_mem.storage.node_references import materialize_replay, compact_replay, compact_state, node_digest


def load_external_final(merge_dir, nodes, provenance_path=None):
    root=checked_path(merge_dir)
    store=root/'evolution' if (root/'evolution/CURRENT.json').is_file() else root
    provenance=checked_path(provenance_path or root/'monthly-input-provenance.json')
    if not provenance.is_file():raise ValueError('External merge requires monthly source provenance')
    pointer=checked_path(store/'CURRENT.json');before=pointer.read_bytes()
    state=load_current_state(store)
    if set(state['nodes'])!=set(nodes) or any(node_digest(n)!=node_digest(nodes[k]) for k,n in state['nodes'].items()):
        raise ValueError('External final and workspace node versions differ')
    # The native loader verifies every immutable revision artifact's SHA-256.
    revision=read_object(pointer)['revision']
    from graph_context_mem.build.month.runner import _read_json
    rows=_read_json(provenance)
    if not isinstance(rows,list) or [r['id'] for r in rows]!=state['processed_window_ids']:
        raise ValueError('External provenance must exactly match processed monthly source order')
    monthly={};captured={str(pointer):hashlib.sha256(before).hexdigest(),str(provenance):hashlib.sha256(provenance.read_bytes()).hexdigest()}
    for row in rows:
        path=checked_path(row['path']);raw=path.read_bytes();sha=hashlib.sha256(raw).hexdigest()
        if sha!=row['artifact_sha256']:raise ValueError('External monthly source artifact changed')
        value=_read_json(path)
        expanded=materialize_replay(value,state['nodes'])
        if (expanded['id']!=row['id'] or digest(expanded)!=state['source_fingerprints'][row['id']]
                or row['fingerprint']!=state['source_fingerprints'][row['id']]):
            raise ValueError('External monthly source fingerprint mismatch')
        monthly[row['id']]=compact_replay(expanded)
        captured[str(path)]=sha
    if pointer.read_bytes()!=before:raise ValueError('External CURRENT changed during snapshot read')
    value=compact_state({k:state[k] for k in ('summary','memory','projects','project_relations','nodes')})
    value.update(status='complete',revision=revision,processed_window_ids=state['processed_window_ids'])
    return dict(final=value,monthly=monthly,captured=captured)


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.vector_sources')
del _preserve_public_identity
