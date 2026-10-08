"""Deterministic promotion gates and append-only semantic reconciliation.

Candidates are trusted outputs of the grounded typed builders, not raw model
JSON. The alignment generator has no authority over eligibility or metadata.
"""
from dataclasses import asdict, replace
from datetime import date
import hashlib
import json
import math
from .models import CanonicalMemory, MemoryCandidate, MemoryKind, MemoryScope, ReconcileDecision, ReconcileState
from .base import _field_prompts

ACTIONS = {'new','reinforce','revise','conflict','supersede','defer'}

def _union(*values):
    return tuple(dict.fromkeys(x for value in values for x in value))

def scopes_overlap(a, b):
    return all(not getattr(a,k) or not getattr(b,k) or
        set(getattr(a,k)).intersection(getattr(b,k)) for k in MemoryScope.__dataclass_fields__)

def _validate(c):
    if not isinstance(c,MemoryCandidate) or not isinstance(c.kind,MemoryKind) or not isinstance(c.scope,MemoryScope):
        raise ValueError('invalid candidate contract')
    if not c.candidate_id or not c.statement.strip() or not c.evidence_node_ids or not c.source_window_ids:
        raise ValueError('candidate provenance required')
    if c.builder_version != 'typed-memory-v1': raise ValueError('grounded builder candidate required')
    for d in (c.valid_from,c.available_from,c.valid_to):
        if d is not None: date.fromisoformat(d)
    if c.valid_from>c.available_from or c.valid_to is not None and c.valid_to<c.valid_from:
        raise ValueError('invalid candidate dates')
    if type(c.explicit) is not bool or type(c.outcome_verified) is not bool: raise ValueError('invalid gates')
    if c.kind==MemoryKind.FACT and (c.attributes.get('task_effect') not in {'state','constraint','responsibility','decision'}
        or not c.attributes.get('source_authority') or not c.attributes.get('current_state')
        or not c.attributes.get('effective_time')): raise ValueError('grounded task fact required')
    if c.kind==MemoryKind.PROCEDURE and any(not c.attributes.get(k) for k in ('preconditions','steps','checks','exceptions')):
        raise ValueError('complete procedure required')
    if c.kind==MemoryKind.EXPERIENCE and any(not c.attributes.get(k) for k in ('context','action','outcome','lesson','transfer_conditions')):
        raise ValueError('complete experience required')

def globally_eligible(candidate, related):
    if candidate.kind==MemoryKind.PREFERENCE and not any(getattr(candidate.scope,k) for k in MemoryScope.__dataclass_fields__):
        return False
    if candidate.explicit and candidate.kind in {MemoryKind.PREFERENCE,MemoryKind.FACT,MemoryKind.PROCEDURE}: return True
    if candidate.outcome_verified: return True
    items=(candidate,*related)
    return any(set(a.source_window_ids)!=set(b.source_window_ids) and
        set(a.evidence_node_ids)-set(b.evidence_node_ids) and set(b.evidence_node_ids)-set(a.evidence_node_ids)
        for i,a in enumerate(items) for b in items[i+1:])

def current_view(versions):
    latest={}
    for m in versions:
        if m.memory_id not in latest or (m.available_from,m.version)>(latest[m.memory_id].available_from,latest[m.memory_id].version): latest[m.memory_id]=m
    return tuple(m for m in latest.values() if m.lifecycle in {'active','uncertain'})

class MemoryReconciler:
    def __init__(self, embedding_provider, generator, *, max_input_chars=32000):
        if max_input_chars<512: raise ValueError('invalid alignment budget')
        self.embedding_provider=embedding_provider; self.generator=generator
        self.max_input_chars=max_input_chars; self._ledger={}

    def _score(self,a,b):
        # Lossless fragments also prevent huge embedding requests.
        texts=[t[i:i+8000] for t in (a,b) for i in range(0,len(t),8000)]
        vectors=self.embedding_provider.embed(texts)
        if len(vectors)!=len(texts) or not vectors: raise ValueError('invalid alignment embeddings')
        dimension=len(vectors[0])
        if not dimension or any(len(v)!=dimension or any(not math.isfinite(x) for x in v) for v in vectors): raise ValueError('invalid alignment embeddings')
        split=(len(a)+7999)//8000
        average=lambda rows:[sum(v[i] for v in rows)/len(rows) for i in range(dimension)]
        x,y=average(vectors[:split]),average(vectors[split:])
        norm=math.sqrt(sum(v*v for v in x)*sum(v*v for v in y))
        return sum(u*v for u,v in zip(x,y))/norm if norm else 0

    def _alignment(self,c,matches,history, *, target_type='memory'):
        exact=[m for m in matches if m.statement==c.statement and m.scope==c.scope]
        if len(exact)==1: return 'reinforce',exact[0]
        ranked=sorted(((self._score(c.statement,m.statement),m) for m in matches),key=lambda row:(-row[0],row[1].memory_id))
        if not ranked or ranked[0][0]<.35: return 'new',None
        # Similarity alone cannot distinguish paraphrase, revision, contradiction.
        allowed={m.memory_id:m for _,m in ranked}
        decisions=[]
        records=[('candidate',c.candidate_id,asdict(c))]
        records.extend((target_type,m.memory_id,asdict(m)) for m in history
            if m.memory_id in allowed and m.available_from<=c.available_from)
        for kind,identity,row in records:
            for field,value in row.items():
                header={'source_type':kind,'source_id':identity,'source_field':field,
                    'source_version':row.get('version'),'target_type':target_type,
                    'candidate_id':c.candidate_id,'allowed_'+target_type+'_ids':sorted(allowed)}
                for prompt in _field_prompts(header,value,self.max_input_chars):
                    response=self.generator.generate_json(system='Align attributed fragments. Return action, target_type and '+target_type+'_id. Reinforce means equivalent claims. Use new for unrelated claims and defer when insufficient; no promotion authority.',prompt=prompt)
                    action=response.get('action'); mid=response.get(target_type+'_id')
                    if response.get('target_type', 'memory')!=target_type:
                        raise ValueError('invalid alignment target type')
                    if action not in ACTIONS or (action in {'new','defer'} and mid is not None) or (action not in {'new','defer'} and mid not in allowed):
                        raise ValueError('invalid alignment action or memory ID')
                    if action!='defer': decisions.append((action,mid))
        if not decisions: return 'defer',None
        if len(set(decisions))!=1: return 'defer',None
        action,mid=decisions[0]
        return action,allowed.get(mid)

    def reconcile(self, versions, candidates, *, prior_candidates=()):
        history=list(versions); ledger=dict(self._ledger)
        for c in (*prior_candidates,*candidates):
            _validate(c)
            if c.candidate_id in ledger and ledger[c.candidate_id]!=c: raise ValueError('conflicting candidate ID')
            ledger[c.candidate_id]=c
        decisions=[]
        for c in sorted(candidates,key=lambda c:(c.available_from,c.candidate_id)):
            latest=current_view([m for m in history if m.available_from<=c.available_from])
            if any(c.candidate_id in (*m.support_candidate_ids,*m.contradiction_candidate_ids) for m in latest): continue
            related=[r for r in ledger.values() if r.candidate_id!=c.candidate_id and r.kind==c.kind
                and r.scope==c.scope and r.statement==c.statement and r.available_from<=c.available_from]
            if not globally_eligible(c,related) and (c.kind!=MemoryKind.PREFERENCE or
                any(getattr(c.scope,k) for k in MemoryScope.__dataclass_fields__)):
                # Align eligible deferred proposals separately from Canonical IDs.
                # The adapter retains their complete attributes/provenance.
                supported={cid for m in history if m.available_from<=c.available_from
                    for cid in (*m.support_candidate_ids,*m.contradiction_candidate_ids)}
                pending=[r for r in ledger.values() if r.candidate_id!=c.candidate_id
                    and r.candidate_id not in supported and r.kind==c.kind
                    and scopes_overlap(r.scope,c.scope) and r.available_from<=c.available_from
                    and r not in related]
                adapters=[CanonicalMemory(r.candidate_id,r.kind,r.statement,r.scope,'uncertain',
                    r.valid_from,r.valid_to,r.available_from,(r.candidate_id,),(),r.evidence_node_ids,1,
                    attributes=dict(r.attributes),source_window_ids=r.source_window_ids,
                    explicit=r.explicit,outcome_verified=r.outcome_verified) for r in pending]
                action,matched=self._alignment(c,adapters,adapters,target_type='candidate')
                if action=='reinforce': related.append(ledger[matched.memory_id])
            if not globally_eligible(c,related):
                decisions.append(ReconcileDecision('defer',None,c.statement,c.scope,'Insufficient grounded independent support')); continue
            matches=[m for m in latest if m.kind==c.kind and scopes_overlap(m.scope,c.scope) and m.available_from<=c.available_from]
            action,old=self._alignment(c,matches,history)
            if action=='defer':
                decisions.append(ReconcileDecision(action,None,c.statement,c.scope,'Ambiguous alignment')); continue
            support=tuple(r.candidate_id for r in (*related,c))
            evidence=_union(*(r.evidence_node_ids for r in (*related,c)))
            windows=_union(*(r.source_window_ids for r in (*related,c)))
            if old is None:
                identity=json.dumps([str(c.kind),c.statement,asdict(c.scope)],sort_keys=True)
                mid='memory-'+hashlib.sha256(identity.encode()).hexdigest()[:24]
                version=1+max((m.version for m in history if m.memory_id==mid),default=0)
                new=CanonicalMemory(mid,c.kind,c.statement,c.scope,'active',c.valid_from,c.valid_to,c.available_from,
                    support,(),evidence,version,attributes=dict(c.attributes),source_window_ids=windows,explicit=c.explicit,outcome_verified=c.outcome_verified)
            else:
                if c.available_from<old.available_from: raise ValueError('retroactive reconciliation requires rebuild')
                changes=dict(version=max(m.version for m in history if m.memory_id==old.memory_id)+1,
                    available_from=c.available_from,evidence_node_ids=_union(old.evidence_node_ids,evidence),
                    source_window_ids=_union(old.source_window_ids,windows))
                if action=='conflict': changes.update(lifecycle='uncertain',contradiction_candidate_ids=_union(old.contradiction_candidate_ids,support))
                elif action=='reinforce': changes.update(support_candidate_ids=_union(old.support_candidate_ids,support),explicit=old.explicit or c.explicit,outcome_verified=old.outcome_verified or c.outcome_verified)
                else: changes.update(statement=c.statement,scope=c.scope,lifecycle='active',valid_from=c.valid_from,valid_to=c.valid_to,
                    attributes=dict(c.attributes),support_candidate_ids=_union(old.support_candidate_ids,support),explicit=c.explicit,outcome_verified=c.outcome_verified,
                    supersedes_memory_id=old.memory_id if action=='supersede' else old.supersedes_memory_id)
                new=replace(old,**changes)
            history.append(new)
            decisions.append(ReconcileDecision(action,new.memory_id,c.statement,c.scope,'Grounded eligibility and validated alignment'))
        self._ledger=ledger
        return ReconcileState(tuple(history),current_view(history),tuple(decisions),tuple(ledger.values()))
