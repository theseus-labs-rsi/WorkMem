"""Bounded evidence paging and validated, resumable Replay construction.

Every layer consumes its own raw slice. Page entries are retained rather than
lossily reducing an arbitrarily large window into a single model context.
"""
from __future__ import annotations
from dataclasses import asdict, dataclass, is_dataclass
import hashlib
import json
from pathlib import Path
import os
import tempfile
from .derived_models import ReplayEntry
from .prompts import REPLAY_SYSTEM, PROMPT_VERSION, render_replay_prompt

@dataclass(frozen=True, slots=True)
class ReplayBuildConfig:
    max_input_chars: int = 32000
    page_chars: int = 8000
    max_output_chars: int = 16000
    max_merge_rounds: int = 8
    def __post_init__(self):
        if self.page_chars < 1 or self.max_input_chars < 1500 or self.max_output_chars < 1 or self.max_merge_rounds < 1:
            raise ValueError('Invalid Replay prompt budget')

def _digest(value):
    digest=hashlib.sha256()
    for piece in json.JSONEncoder(sort_keys=True,ensure_ascii=False,separators=(',', ':')).iterencode(value):
        digest.update(piece.encode())
    return digest.hexdigest()

def _strings(value, path=()):
    if isinstance(value,str):
        if value.strip(): yield path,value
    elif isinstance(value,dict):
        for key in sorted(value): yield from _strings(value[key],path+(key,))
    elif isinstance(value,(list,tuple)):
        for index,item in enumerate(value): yield from _strings(item,path+(index,))

def _raw(item):
    if hasattr(item,'raw'): return item.raw
    return asdict(item) if is_dataclass(item) else vars(item)

def _atomic(path, payload):
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,name=tempfile.mkstemp(dir=path.parent,prefix='.checkpoint-')
    try:
        with os.fdopen(fd,'w') as stream:
            json.dump(payload,stream,ensure_ascii=False)
            stream.flush(); os.fsync(stream.fileno())
        os.replace(name,path)
    finally:
        if os.path.exists(name): os.unlink(name)

def validate_replay_payload(payload, graph_slice, *, allowed_ids=None):
    if not isinstance(payload,dict) or not isinstance(payload.get('entries'),list):
        raise ValueError('Invalid Replay entries payload')
    window=graph_slice.window
    allowed=set(graph_slice.node_ids if allowed_ids is None else allowed_ids)
    result=[]
    fields=('project_ids','state_changes','unresolved_questions','decision_thread_ids','evidence_node_ids')
    for row in payload['entries']:
        if not isinstance(row,dict): raise ValueError('Invalid Replay entry')
        for name in ('title','narrative'):
            if not isinstance(row.get(name),str) or not row[name].strip(): raise ValueError('Replay text must be nonempty')
        for name in fields:
            if not isinstance(row.get(name),list) or any(not isinstance(v,str) or not v.strip() for v in row[name]):
                raise ValueError('Invalid Replay field type: '+name)
        if not row['evidence_node_ids']: raise ValueError('Replay evidence must be nonempty')
        if not set(row['evidence_node_ids'])<=allowed: raise ValueError('Replay evidence outside the window')
        identity=[graph_slice.run_id,window.window_id,sorted(row['project_ids']),row['title'],sorted(row['evidence_node_ids'])]
        # Same title/project/evidence can legitimately describe multiple evidence pages.
        # Deduplication below combines their narratives under the stable specified ID.
        result.append(ReplayEntry('replay-'+_digest(identity)[:24],window.window_id,window.granularity,window.start_date,window.end_date,window.available_from,row['title'],row['narrative'],*(tuple(row[n]) for n in fields),1))
    return tuple(result)

class ReplayBuilder:
    def __init__(self, generator, config=None):
        self.generator=generator
        self.config=config or ReplayBuildConfig()

    def _generate(self, prompt):
        if len(REPLAY_SYSTEM)+len(prompt)>self.config.max_input_chars:
            raise ValueError('Replay prompt exceeds configured budget')
        payload=self.generator.generate_json(system=REPLAY_SYSTEM,prompt=prompt)
        if len(json.dumps(payload,ensure_ascii=False))>self.config.max_output_chars:
            raise ValueError('Replay generated payload exceeds configured budget')
        return payload

    @property
    def cache_signature(self):
        signature=getattr(self.generator,'cache_signature',None)
        if callable(signature): signature=signature()
        if signature is None:
            signature={'generator':type(self.generator).__module__+'.'+type(self.generator).__qualname__}
        # Explicit signature contract: callers provide only nonsecret model/provider fields.
        return {'generator':signature,'prompt':REPLAY_SYSTEM,'version':PROMPT_VERSION,'config':asdict(self.config)}

    def _pages(self, graph_slice):
        """Pack short values while advancing through every long-value character."""
        for node in graph_slice.nodes:
            page={'kind':'node','id':node.node_id,'fragments':[]}
            # JSON arrays add exactly one comma between fragments. Encoding each
            # fragment once avoids serializing the growing candidate page O(n²).
            overhead=len(REPLAY_SYSTEM)+len(self._page_prompt(page))
            encoded_chars=0
            seen=set()
            text_chars=0
            for text_index,(content_path,text) in enumerate(_strings(_raw(node))):
                text_hash=hashlib.sha256(text.encode()).hexdigest()
                if text_hash in seen: continue
                seen.add(text_hash)
                offset=0
                while offset<len(text):
                    length=min(self.config.page_chars-text_chars,len(text)-offset)
                    fragment={'content_path':content_path,'text_index':text_index,'offset':offset,'length':length,'text':text[offset:offset+length]}
                    fragment_chars=len(json.dumps(fragment,ensure_ascii=False,separators=(',', ':')))
                    candidate_chars=overhead+encoded_chars+fragment_chars+bool(page['fragments'])
                    if length<1 or candidate_chars>self.config.max_input_chars:
                        if page['fragments']:
                            yield page
                            page={'kind':'node','id':node.node_id,'fragments':[]}
                            text_chars=0
                            encoded_chars=0
                            continue
                        while overhead+fragment_chars>self.config.max_input_chars:
                            length//=2
                            if not length: raise ValueError('Replay prompt metadata exceeds budget')
                            fragment.update(length=length,text=text[offset:offset+length])
                            fragment_chars=len(json.dumps(fragment,ensure_ascii=False,separators=(',', ':')))
                    encoded_chars+=fragment_chars+bool(page['fragments'])
                    page['fragments'].append(fragment)
                    text_chars+=length
                    offset+=length
            if page['fragments']: yield page

    def _page_prompt(self, page):
        return json.dumps({'task':'Extract source-grounded observations from this evidence page. Do not infer other dates or future outcomes.', 'allowed_node_ids':[page['id']], 'evidence_page':page},ensure_ascii=False,separators=(',', ':'))

    def _topology(self, graph_slice):
        for edge in graph_slice.edges:
            yield {'edge_id':edge.edge_id,'from_node_id':edge.from_node_id,'to_node_id':edge.to_node_id,'relation_type':edge.relation_type}
        for channel in graph_slice.channels:
            for node_id in channel.member_node_ids:
                yield {'channel_id':channel.node_id,'member_node_id':node_id}

    def _synthesis_batches(self, graph_slice, records, *, phase='window'):
        batch=[]
        for record in records:
            candidate=batch+[record]
            if len(REPLAY_SYSTEM)+len(render_replay_prompt(graph_slice,candidate,phase=phase))<=self.config.max_input_chars:
                batch=candidate
                continue
            if batch: yield batch
            if len(REPLAY_SYSTEM)+len(render_replay_prompt(graph_slice,[record],phase=phase))<=self.config.max_input_chars:
                batch=[record]
                continue
            # Large model outputs are split as text with explicit original IDs;
            # never truncate a tail or allow a single merge call to exceed budget.
            serialized=json.dumps(record,ensure_ascii=False,separators=(',', ':'))
            offset=0
            while offset<len(serialized):
                length=min(self.config.page_chars,len(serialized)-offset)
                part={'record_node_ids':record.get('evidence_node_ids',[]),'record_offset':offset,'record_text':serialized[offset:offset+length]}
                while len(REPLAY_SYSTEM)+len(render_replay_prompt(graph_slice,[part],phase=phase))>self.config.max_input_chars:
                    length//=2
                    if not length: raise ValueError('Synthesis metadata exceeds prompt budget')
                    part['record_text']=serialized[offset:offset+length]
                yield [part]
                offset+=length
            batch=[]
        if batch: yield batch

    def _relation_records(self, graph_slice, context, *, phase):
        """Keep each eligible relation beside grounded context for its endpoints.

        Excerpts are bounded and labeled; complete page assertions remain in the
        normal evidence batches and final Replay, never replaced by excerpts.
        """
        allowed=set(graph_slice.node_ids)
        for topology in self._topology(graph_slice):
            ids=[topology['from_node_id'],topology['to_node_id']] if 'edge_id' in topology else [topology['member_node_id']]
            if not set(ids)<=allowed: raise ValueError('Topology evidence outside the window')
            limit=256
            while True:
                endpoints=[]
                for node_id in ids:
                    facts=context.get(node_id,{}).get('facts',[])
                    representative=context.get(node_id,{}).get('representative',{})
                    endpoint={'node_id':node_id,'fact_excerpts':[{'title':fact.title[:limit],'narrative':fact.narrative[:limit],'original_narrative_length':len(fact.narrative)} for fact in facts[:1]],'fact_count':len(facts),'facts_are_excerpts':True}
                    if representative:
                        endpoint['representative_source_fragment']=dict(representative,text=representative['text'][:limit],representative_length=min(limit,len(representative['text'])),is_excerpt=True)
                    endpoints.append(endpoint)
                record={'evidence_node_ids':ids,'eligible_topology':topology,'endpoint_observations':endpoints}
                if len(REPLAY_SYSTEM)+len(render_replay_prompt(graph_slice,[record],phase=phase))<=self.config.max_input_chars:
                    yield record
                    break
                limit//=2
                if not limit: raise ValueError('Topology endpoint context exceeds prompt budget')

    def _synthesize(self, graph_slice, checkpoint_dir, records, fingerprint, *, phase='window', context=None):
        results=[]
        # A bounded synthesis combines observations across nodes in each batch;
        # all page facts remain in final output, so no reduction drops evidence.
        from itertools import chain
        local_records=self._relation_records(graph_slice,context or {},phase=phase)
        for batch in self._synthesis_batches(graph_slice,chain(records,local_records),phase=phase):
            allowed = {n for record in batch for n in record.get('evidence_node_ids', record.get('record_node_ids', ()))}
            prompt=render_replay_prompt(graph_slice,batch,phase=phase)
            key=_digest({'window_fingerprint':fingerprint,'phase':phase,'batch':batch})
            path=checkpoint_dir/'synthesis'/(key+'.json')
            payload=None
            try:
                stored=json.loads(path.read_text())
                if stored['fingerprint']==key:
                    validate_replay_payload(stored['payload'],graph_slice,allowed_ids=allowed)
                    payload=stored['payload']
            except (OSError,ValueError,KeyError,TypeError): pass
            if payload is None:
                payload=self._generate(prompt)
                validate_replay_payload(payload,graph_slice,allowed_ids=allowed)
                _atomic(path,{'fingerprint':key,'payload':payload})
            results.extend(validate_replay_payload(payload,graph_slice,allowed_ids=allowed))
        return results

    def _reduce(self, graph_slice, checkpoint_dir, entries, fingerprint, representatives, context):
        """Bounded cross-batch reduction; retain every prior-stage assertion."""
        retained=[]
        current=entries
        for round_index in range(self.config.max_merge_rounds):
            if len(current)<2: break
            records=[]
            for entry in current:
                record={key:value for key,value in asdict(entry).items() if key in ('title','narrative','project_ids','state_changes','unresolved_questions','decision_thread_ids','evidence_node_ids')}
                record['representative_source_pages']=[representatives[node_id] for node_id in entry.evidence_node_ids if node_id in representatives]
                records.append(record)
            reduced=self._synthesize(graph_slice,checkpoint_dir,records,fingerprint,phase='reduce-'+str(round_index),context=context)
            retained.extend(reduced)
            # A model can emit as many rows as it consumes. Bound work rather than
            # repeatedly requesting a non-shrinking reduction forever.
            if len(reduced)>=len(current): break
            current=reduced
        return retained, len(current)<2

    def build_window(self, graph_slice, checkpoint_dir):
        checkpoint_dir=Path(checkpoint_dir)
        signature=self.cache_signature
        fingerprint=_digest({'window':asdict(graph_slice.window),'run_id':graph_slice.run_id,'node_ids':graph_slice.node_ids,'edge_ids':graph_slice.edge_ids,'channel_ids':graph_slice.channel_ids,'nodes':[_raw(n) for n in graph_slice.nodes],'edges':[_raw(e) for e in graph_slice.edges],'channels':[_raw(c) for c in graph_slice.channels],'signature':signature})
        checkpoint=checkpoint_dir/(_digest(graph_slice.window.window_id)+'.json')
        def read(path,key,allowed=None):
            try:
                cached=json.loads(path.read_text())
                if cached['fingerprint']==key:
                    return validate_replay_payload(cached['payload'],graph_slice,allowed_ids=allowed)
            except (OSError,ValueError,KeyError,TypeError): pass
            return None
        cached=read(checkpoint,fingerprint)
        if cached is not None: return cached
        rows=[]
        synthesis_records=[]
        representatives={}
        node_context={}
        for page in self._pages(graph_slice):
            # Edges/Channels have no raw node IDs of their own: retain their eligible members.
            allowed=tuple(graph_slice.node_ids) if page['kind']!='node' else (page['id'],)
            key=_digest({'page':page,'signature':signature,'run_id':graph_slice.run_id})
            path=checkpoint_dir/'pages'/(key+'.json')
            entries=read(path,key,allowed)
            if entries is None:
                payload=self._generate(self._page_prompt(page))
                entries=validate_replay_payload(payload,graph_slice,allowed_ids=allowed)
                provenance=[dict(fragment,node_id=page['id'],offset_coordinates='unicode characters within raw content_path string',text_hash=hashlib.sha256(fragment['text'].encode()).hexdigest()) for fragment in page['fragments']]
                for fragment in provenance: fragment.pop('text')
                _atomic(path,{'fingerprint':key,'payload':payload,'source_page':provenance[0],'source_fragments':provenance})
            rows.extend(entries)
            if page['id'] not in representatives:
                fragment=page['fragments'][0]
                representatives[page['id']]={'node_id':page['id'],'content_path':fragment['content_path'],'text_index':fragment['text_index'],'offset':fragment['offset'],'representative_length':min(256,len(fragment['text'])),'text':fragment['text'][:256],'is_excerpt':True}
            node_context.setdefault(page['id'],{'facts':[],'representative':representatives[page['id']]})['facts'].extend(entries)
            # Representative raw evidence accompanies validated extracted facts.
            synthesis_records.append({'evidence_node_ids':[page['id']], 'source_page':page, 'observations':[{k:v for k,v in asdict(e).items() if k in ('title','narrative','project_ids','state_changes','unresolved_questions','decision_thread_ids','evidence_node_ids')} for e in entries]})
        page_count=len(synthesis_records)
        synthesized=self._synthesize(graph_slice,checkpoint_dir,synthesis_records,fingerprint,context=node_context)
        rows.extend(synthesized)
        reduced,converged=self._reduce(graph_slice,checkpoint_dir,synthesized,fingerprint,representatives,node_context)
        rows.extend(reduced)
        if not converged:
            coverage_payload={'entries':[{'title':'Replay synthesis coverage', 'narrative':'All distinct supplied evidence pages were processed. Cross-batch synthesis remained fragmented or reached its configured reduction bound; this Replay does not establish complete global consolidation. Grounded page and intermediate facts are retained.', 'project_ids':[], 'state_changes':[], 'unresolved_questions':['Global consolidation remains uncertain; inspect the retained grounded facts.'], 'decision_thread_ids':[], 'evidence_node_ids':list(graph_slice.node_ids)}]}
            if graph_slice.node_ids:
                rows.extend(validate_replay_payload(coverage_payload,graph_slice))
        # Keep every distinct page assertion under stable IDs; no unbounded model merge.
        merged={}
        for row in rows:
            old=merged.get(row.entry_id)
            if old is None: merged[row.entry_id]=row
            else:
                values=asdict(old)
                if row.narrative not in old.narrative.split('\n'): values['narrative']=old.narrative+'\n'+row.narrative
                for field in ('state_changes','unresolved_questions','decision_thread_ids'):
                    values[field]=tuple(dict.fromkeys(getattr(old,field)+getattr(row,field)))
                merged[row.entry_id]=ReplayEntry(**values)
        entries=tuple(merged.values())
        payload={'entries':[{k:v for k,v in asdict(e).items() if k in ('title','narrative','project_ids','state_changes','unresolved_questions','decision_thread_ids','evidence_node_ids')} for e in entries]}
        _atomic(checkpoint,{'fingerprint':fingerprint,'payload':payload,'coverage':{'distinct_pages':page_count,'global_synthesis_converged':converged,'max_merge_rounds':self.config.max_merge_rounds,'retains_page_and_intermediate_facts':True}})
        return entries
