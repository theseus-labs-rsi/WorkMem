"""Cutoff-first retrieval with RRF and scope factors inside each lane."""
from datetime import date
from graph_context_mem.legacy.query_models import UnifiedMatch,UnifiedRetrievalResult
from graph_context_mem.legacy.query_router import QueryRouter
from graph_context_mem.legacy.context_package import build_unified_package
from graph_context_mem.retrieval.types import RetrievalMatch,RetrievalResult
from graph_context_mem.legacy.retrieval_engine import date_allowed

def scope_match(scope,profile):
    """Known disagreement excludes; missing query dimensions remain uncertain."""
    dimensions={'project_ids':profile.project_ids,'task_types':profile.task_types,
        'stages':(profile.stage,) if profile.stage else (),
        'deliverable_types':(profile.deliverable_type,) if profile.deliverable_type else (),
        'audiences':(profile.audience,) if profile.audience else (), 'entity_ids':profile.entities}
    uncertain=False
    for key,query_values in dimensions.items():
        scoped=scope.get(key,())
        if not scoped: continue
        if not query_values: uncertain=True
        elif not {str(v).casefold() for v in scoped}&{str(v).casefold() for v in query_values}: return 0.,False
    return (.5 if uncertain else 1.),uncertain

def memory_score(item,profile,base_score,cutoff):
    scope,uncertain=scope_match(item.get('scope',{}),profile)
    kind=item['lane'].split(':')[1]
    attrs=item.get('attributes',{})
    factor=1.
    if kind=='fact':
        age=max(0,(date.fromisoformat(cutoff)-date.fromisoformat(item['available_from'])).days)
        factor=1/(1+age/365)
    elif kind=='procedure':
        factor=1. if attrs.get('steps') else .7
    elif kind=='preference':
        factor=(1. if item.get('explicit') else .6)*(1. if not item.get('contradiction_candidate_ids') else .5)
    elif kind=='experience':
        factor=(1. if item.get('outcome_verified') else .5)*(1. if attrs.get('transfer_conditions') else .7)
    return base_score*scope*factor,uncertain

def _fuse(hits):
    fused={}
    for name,sequence in (('lexical',hits.lexical),('semantic',hits.semantic)):
        for rank,hit in enumerate(sequence,1):
            entry=fused.setdefault(hit.item_id,{'score':0.,'hit':hit,'lexical_rank':None,'semantic_rank':None})
            entry['score']+=1/(60+rank); entry[name+'_rank']=rank
    return fused

class UnifiedRetriever:
    def __init__(self, *, derived_index, catalog, provider, raw_retriever=None, router=None,
                 memory_extraction_coverage=None):
        self.derived_index,self.catalog,self.provider=derived_index,catalog,provider
        self.raw_retriever=raw_retriever
        self.router=router or QueryRouter(catalog=catalog)
        from copy import deepcopy
        self.memory_extraction_coverage=deepcopy(memory_extraction_coverage)

    def search(self,request):
        cutoff=request.reference_time or date.today().isoformat()
        profile,plan=self.router.plan(request.query,reference_time=cutoff,top_k=request.top_k,
            max_chars=request.max_chars,start_date=request.start_date,end_date=request.end_date,memory_kinds=request.memory_kinds,
            task_context=request.task_context)
        end=min(cutoff,profile.end_date) if profile.end_date else cutoff
        vector=self.provider.embed([request.query])[0]
        grouped={}; unknown=[]; counts={}; raw_result=None; candidate_exclusions={}
        canonical_ids=self.catalog.eligible_ids(as_of=cutoff,lanes={'memory:'+k.value for k in profile.requested_memory_kinds})
        represented={cid for key in canonical_ids for field in ('support_candidate_ids','contradiction_candidate_ids')
            for cid in self.catalog.get(key).get(field,())}
        for budget in plan.lane_budgets:
            lane=budget.lane
            if lane=='raw': continue
            eligible=self.catalog.eligible_ids(as_of=cutoff,lanes={lane})
            if lane.startswith('replay:'):
                eligible={key for key in eligible if
                    self.catalog.get(key).get('start_date',self.catalog.get(key)['available_from'])<=end and
                    (not profile.start_date or self.catalog.get(key).get('end_date',self.catalog.get(key)['available_from'])>=profile.start_date)}
            else:
                # Availability is an as-of construction gate, not the event
                # date of an enduring preference or current project state.
                eligible={key for key in eligible if
                    (not self.catalog.get(key).get('valid_from') or self.catalog.get(key)['valid_from']<=end) and
                    (not profile.start_date or not self.catalog.get(key).get('valid_to') or
                     self.catalog.get(key)['valid_to']>=profile.start_date)}
            # Scope exclusion also precedes candidate truncation.
            if lane.startswith('memory:'):
                eligible={key for key in eligible if scope_match(self.catalog.get(key).get('scope',{}),profile)[0]>0}
            if lane.startswith('candidate:'):
                # Aggregate diagnostics over historical eligible rows only.
                # No excluded candidate or future identity is exported.
                for key in eligible:
                    item=self.catalog.get(key)
                    factor,uncertain=scope_match(item.get('scope',{}),profile)
                    reason=('represented_by_memory' if item['object_id'] in represented else
                        'undeclared_scope' if not any(item.get('scope',{}).values()) else
                        'scope_mismatch' if factor==0 else
                        'missing_task_dimensions' if uncertain else
                        'expired' if item.get('valid_to') and item['valid_to']<cutoff else None)
                    if reason: candidate_exclusions[reason]=candidate_exclusions.get(reason,0)+1
                # Candidates apply only inside a fully known, declared scope.
                # Matching cannot confer promotion or revive withdrawn evidence.
                eligible={key for key in eligible if
                    self.catalog.get(key)['object_id'] not in represented
                    and any(self.catalog.get(key).get('scope',{}).values())
                    and scope_match(self.catalog.get(key).get('scope',{}),profile)==(1.,False)
                    and (not self.catalog.get(key).get('valid_to') or self.catalog.get(key)['valid_to']>=cutoff)}
            counts[lane]=len(eligible)
            hits=self.derived_index.search(request.query,vector,top_k=max(budget.top_k,len(eligible)),kinds={lane},allowed_item_ids=eligible)
            matches=[]
            for key,entry in _fuse(hits).items():
                item=self.catalog.get(key); score=entry['score']; uncertain=False
                if lane.startswith(('memory:','candidate:')): score,uncertain=memory_score(item,profile,score,cutoff)
                elif lane=='project': score*=1. if item.get('object_id') in profile.project_ids else .8
                elif lane=='decision': score*=1. if item.get('status') in ('open','decided','implemented','revised') else .8
                matches.append(UnifiedMatch(item.get('object_id',key),key,lane,score,item,
                    tuple(item.get('evidence_node_ids',())),entry['lexical_rank'],entry['semantic_rank'],uncertain))
            grouped[lane]=tuple(sorted(matches,key=lambda m:(-m.score,m.item_id))[:budget.top_k])
            unknown.extend(m.item_id for m in grouped[lane] if m.scope_uncertain)
        if self.raw_retriever:
            raw=self.raw_retriever
            allowed={key for key,node in raw.graph.nodes.items() if date_allowed(node.graph_date,profile.start_date,end)}
            hits=raw.index.search(request.query,vector,top_k=request.top_k,kinds={'g1'},allowed_item_ids=allowed)
            matches=[]
            for key,entry in _fuse(hits).items():
                hit=entry['hit']
                matches.append(RetrievalMatch(key,'g1',hit.node_type,hit.graph_date,hit.text,hit.match_offset,
                    entry['score'],entry['lexical_rank'],entry['semantic_rank'],hit.lexical_score,hit.semantic_score,(key,)))
            matches=tuple(sorted(matches,key=lambda m:(-m.final_score,m.item_id))[:request.top_k])
            paths=raw.expand_nodes([m.item_id for m in matches],hops=1,max_neighbors=request.top_k,
                start_date=profile.start_date,end_date=end,seed_scores={m.item_id:m.final_score for m in matches})
            raw_result=RetrievalResult(request.query,matches,paths)
        handles=[]; seen=set()
        for matches in grouped.values():
            for match in matches:
                for node_id in match.evidence_node_ids:
                    if self.raw_retriever:
                        node=self.raw_retriever.graph.nodes.get(node_id)
                        if node is None or not date_allowed(node.graph_date,None,cutoff): continue
                    if node_id not in seen:
                        seen.add(node_id); handles.append({'tool':'read_evidence','node_id':node_id,'reference_time':cutoff})
        if raw_result:
            for match in raw_result.matches:
                for node_id in match.evidence_node_ids:
                    if node_id not in seen:
                        seen.add(node_id); handles.append({'tool':'read_evidence','node_id':node_id,
                            'offset':match.match_offset if node_id==match.item_id else 0,'reference_time':cutoff})
            for path in raw_result.expansion_paths:
                if path.to_node_id not in seen:
                    seen.add(path.to_node_id); handles.append({'tool':'read_evidence','node_id':path.to_node_id,'offset':0,'reference_time':cutoff})
        coverage={'eligible_counts':counts,'uncertain_scope_ids':unknown,
            'missing_task_dimensions':[key for key in ('entities','project_ids','task_types','stage','deliverable_type','audience')
                if not getattr(profile,key)],
            'candidate_exclusion_reasons':candidate_exclusions,
            'empty_lanes':[lane for lane,matches in grouped.items() if not matches],
            'raw_available':self.raw_retriever is not None}
        from graph_context_mem.legacy.memory.quarantine import memory_construction_summary
        coverage['memory_construction']=memory_construction_summary(
            self.memory_extraction_coverage,cutoff=cutoff)
        package=build_unified_package(profile=profile,plan=plan,lane_matches=grouped,coverage=coverage,
            reference_time=cutoff,max_chars=request.max_chars,raw_result=raw_result,
            graph=self.raw_retriever.graph if self.raw_retriever else None,query=request.query,
            task_context=None if request.task_context is None else dict(request.task_context))
        return UnifiedRetrievalResult(profile,plan,grouped,coverage,tuple(handles),package,raw_result)


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.unified_retrieval')
del _preserve_public_identity
