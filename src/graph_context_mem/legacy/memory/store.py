"""Owned unpublished Memory artifacts; publication remains the caller's job."""
from dataclasses import asdict
import json
from graph_context_mem.legacy.memory.models import MemoryCandidate, CanonicalMemory, ReconcileState
from graph_context_mem.legacy.memory.reconciler import current_view

PATHS={'memory_candidates':'memory/candidates.jsonl','memory_versions':'memory/versions.jsonl','memory_current':'memory/current.jsonl'}

class MemoryStore:
    def __init__(self, artifact_store):
        self.artifact_store=artifact_store

    def write_build(self, build_dir, *, candidates, state):
        store=self.artifact_store
        build=store._build(build_dir,writable=True)
        ledger={c.candidate_id:c for c in state.candidates}
        for c in candidates:
            if c.candidate_id in ledger and ledger[c.candidate_id]!=c: raise ValueError('conflicting candidate ID')
            ledger[c.candidate_id]=c
        if state.current!=current_view(state.versions): raise ValueError('inconsistent Memory current view')
        groups=(tuple(ledger.values()),state.versions,state.current)
        # Consume/serialize before locking. No user generators run under the
        # publication lock; no malformed group causes a partial serialization.
        payloads={path:''.join(json.dumps(asdict(row),ensure_ascii=False,sort_keys=True,allow_nan=False)+'\n' for row in rows)
            for path,rows in zip(PATHS.values(),groups)}
        with store._build_lock(build):
            store._build(build,writable=True)
            destinations={path:store._path(build,path) for path in payloads}
            for path,payload in payloads.items():
                store._atomic_write(destinations[path],lambda handle,text=payload:handle.write(text))
        return dict(PATHS)

    def load_candidates(self,build_dir):
        return tuple(self.artifact_store.read_jsonl(build_dir,PATHS['memory_candidates'],MemoryCandidate))

    def load_build(self,build_dir):
        versions=tuple(self.artifact_store.read_jsonl(build_dir,PATHS['memory_versions'],CanonicalMemory))
        current=tuple(self.artifact_store.read_jsonl(build_dir,PATHS['memory_current'],CanonicalMemory))
        if current!=current_view(versions): raise ValueError('inconsistent stored Memory view')
        return ReconcileState(versions,current,(),self.load_candidates(build_dir))


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.memory.store')
del _preserve_public_identity
