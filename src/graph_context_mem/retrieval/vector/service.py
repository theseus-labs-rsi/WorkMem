"""Budgeted MCP-facing retrieval over already-built hierarchical vectors."""
from __future__ import annotations

import hashlib


class VectorRetrievalMixin:
    def _persistent_vectors(self):
        from graph_context_mem.retrieval.vector.hierarchical import VectorStore
        if not self.vector_path.is_file():raise ValueError('Persistent vector index not built; run workspace index-vectors')
        return VectorStore(self.vector_path)

    def _embedding_model_identity(self):
        if self.embedding_model:return self.embedding_model
        from graph_context_mem.retrieval.vector.store import embedding_identity
        return embedding_identity(self.embedding_provider)

    def search_vectors(self, *, query, kinds=None, levels=None, project_ids=None, memory_kinds=None,
                       statuses=None,start_date=None,end_date=None,as_of=None,limit=10,cursor=None,max_chars=8000):
        from graph_context_mem.retrieval.service import _json, _strings
        f=dict(project_ids=project_ids,memory_kinds=memory_kinds,statuses=statuses,start_date=start_date,
               end_date=end_date,as_of=as_of,limit=limit,cursor=cursor,max_chars=max_chars)
        self._validate(f)
        for key,value in [('kinds',kinds),('levels',levels)]:_strings(value,key)
        if levels is not None and set(levels)-{'node','day','week','month','final'}:raise ValueError('Unknown vector level')
        if memory_kinds is not None and set(memory_kinds)-{'fact','procedure','preference','experience'}:raise ValueError('Unknown memory kind')
        if self.embedding_provider is None:raise ValueError('Vector search requires an embedding provider')
        store=self._persistent_vectors()
        hits=store.search(query,provider=self.embedding_provider,model=self._embedding_model_identity(),
            kinds=kinds,levels=levels,project_ids=project_ids,memory_kinds=memory_kinds,statuses=statuses,
            start_date=start_date,end_date=end_date,as_of=as_of,limit=None,expected_snapshot=self.snapshot.snapshot_id)
        binding=hashlib.sha256(_json(['vectors',query,kinds,levels,{k:v for k,v in f.items() if k!='cursor'},
                                     store.info()['snapshot_id']]).encode()).hexdigest()
        pos=self._position(cursor,binding,len(hits));out=self._envelope();out['total_matches']=len(hits)
        out['vector_index_snapshot']=store.info()['snapshot_id']
        while pos<len(hits) and len(out['items'])<limit:
            h=hits[pos]
            card={k:h[k] for k in ('document_id','kind','level','source_id','source_ref','node_id','start_offset',
                'end_offset','section_id','day_ids','week_ids','month_ids','project_ids','memory_kind','score','read')}
            card.update(excerpt=h['text'][:600],excerpt_truncated=len(h['text'])>600,
                link_count=len(h['links']),links=h['links'][:3],links_truncated=len(h['links'])>3,
                evidence_node_ids=h['evidence_node_ids'][:5],evidence_count=len(h['evidence_node_ids']),
                details={'tool':'get_vector_record','arguments':{'document_id':h['document_id']}})
            for key in ('day_ids','week_ids','month_ids','project_ids'):
                card[key+'_count']=len(card[key]);card[key]=card[key][:5]
            candidate={**out,'items':out['items']+[card],
                'next_cursor':self._cursor(binding,pos+1) if pos+1<len(hits) else None,'truncated':True}
            if len(_json(candidate))>max_chars:
                if not out['items']:
                    out.update(status='budget_too_small',required_min_chars=len(_json(candidate)),truncated=True)
                    return out
                break
            out=candidate;pos+=1
        out['next_cursor']=self._cursor(binding,pos) if pos<len(hits) else None
        out['truncated']=bool(out['next_cursor']) or any(h['excerpt_truncated'] or h['links_truncated'] for h in out['items'])
        if len(_json(out))>max_chars:
            return dict(status='budget_too_small',required_min_chars=len(_json(out)),items=[],truncated=True)
        return out

    def get_vector_record(self, *, document_id, view='text', offset=0, limit=50,max_chars=8000,as_of=None):
        from graph_context_mem.retrieval.service import _json,_int,_date
        _int(offset,'offset',minimum=0,maximum=1000000000);_int(limit,'limit',maximum=50)
        _int(max_chars,'max_chars');_date(as_of,'as_of')
        store=self._persistent_vectors()
        doc=store.get(document_id,view=view,offset=offset,limit=limit,as_of=as_of,expected_snapshot=self.snapshot.snapshot_id)
        if view=='links':
            while len(_json(doc))>max_chars and doc['items']:
                doc['items'].pop();doc['next_offset']=offset+len(doc['items'])
            if not doc['items'] and doc['total']>offset:
                return dict(status='budget_too_small',truncated=True,items=[])
            return doc
        metadata={k:doc[k] for k in ('document_id','kind','source_ref','source_id','node_id','section_id','start_offset','end_offset','read')}
        metadata.update(snapshot_id=self.snapshot.snapshot_id,link_count=len(doc['links']),
            links_read={'tool':'get_vector_record','arguments':{'document_id':document_id,'view':'links'}})
        if 'text_layout' in doc:
            spans=doc.get('source_spans',[])
            metadata.update(text_layout=doc['text_layout'],source_span_count=len(spans),
                            source_spans=spans[:5],source_spans_truncated=len(spans)>5)
        return self._content_page(metadata,doc['text'],offset,max_chars,view='text')


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.vector_service')
del _preserve_public_identity
