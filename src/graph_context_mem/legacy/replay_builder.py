"""Bounded evidence paging and validated, resumable Replay construction.

Every layer consumes its own raw slice. Page entries are retained rather than
lossily reducing an arbitrarily large window into a single model context.
"""
from __future__ import annotations
from dataclasses import asdict, dataclass, is_dataclass, replace
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import os
import tempfile
import threading
from graph_context_mem.legacy.derived_models import ReplayEntry
from graph_context_mem.providers.generation import input_char_limit
from graph_context_mem.storage.references import LOWER_REPLAY_POLICY, normalize_lower_replay, reference_provenance
from graph_context_mem.legacy.prompts import REPLAY_SYSTEM, PROMPT_VERSION, render_replay_prompt, replay_output_budget
from graph_context_mem.legacy.evolution_recovery import (GeneratedOutputValidationError, validated_response,
    diagnostic_binding, build_feedback, INPUT_RESERVE, REPLAY_RECOVERY_POLICY)

SYNTHESIS_PACKING_POLICY='output-aware-evidence-packing-v1'
SYNTHESIS_EVIDENCE_FLOOR=1024
SYNTHESIS_OUTPUT_DIVISOR=2
MIN_REPLAY_INPUT_CHARS=1500
SYNTHESIS_INPUT_POLICY='bounded-legacy-synthesis-feedback-reserve-v1'

class ReplayStageCancelled(RuntimeError):
    """A sibling failed before this Replay request was admitted."""

class ReplayStageCancellation:
    """One construction stage's first terminal error and admission boundary."""
    def __init__(self):
        self.lock=threading.Lock()
        self.error=None

    def admit(self):
        with self.lock:
            if self.error is not None: raise ReplayStageCancelled('Replay stage cancelled after sibling failure')

    def cancel(self,error):
        with self.lock:
            if self.error is None and not isinstance(error,ReplayStageCancelled): self.error=error

@dataclass(frozen=True, slots=True)
class ReplayBuildConfig:
    max_input_chars: int | None = None
    page_chars: int = 8000
    max_output_chars: int = 16000
    max_merge_rounds: int = 8
    synthesis_evidence_chars: int | None = None
    def __post_init__(self):
        if self.page_chars < 1 or (self.max_input_chars is not None and (type(self.max_input_chars) is not int or self.max_input_chars < MIN_REPLAY_INPUT_CHARS)) or self.max_output_chars < 1 or self.max_merge_rounds < 1 or (self.synthesis_evidence_chars is not None and self.synthesis_evidence_chars < 1):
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

def _original_content(raw):
    """Select a declared content field, never an arbitrary metadata string."""
    content={'text','content','body','markdown','transcript','message'}
    metadata={'metadata','collaboration','collab_info','author','creator','permissions','links',
        'source_role','url','node_id','node_type','graph_date'}
    for path,text in _strings(raw):
        keys=[part.lower() for part in path if isinstance(part,str)]
        if any(key in metadata or key.endswith('_id') or key.endswith('_date') for key in keys): continue
        if keys and keys[-1] in content: return path,text
    return None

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
        raise GeneratedOutputValidationError('replay_invalid_entries','Invalid Replay entries payload','entries',payload.get('entries') if isinstance(payload,dict) else payload)
    window=graph_slice.window
    allowed=set(graph_slice.node_ids if allowed_ids is None else allowed_ids)
    result=[]
    fields=('project_ids','state_changes','unresolved_questions','decision_thread_ids','evidence_node_ids')
    for index,row in enumerate(payload['entries']):
        path=f'entries[{index}]'
        if not isinstance(row,dict): raise GeneratedOutputValidationError('replay_invalid_entry','Invalid Replay entry',path,row)
        for name in ('title','narrative'):
            if not isinstance(row.get(name),str) or not row[name].strip(): raise GeneratedOutputValidationError('replay_invalid_text','Replay text must be nonempty',path+'.'+name,row.get(name))
        for name in fields:
            if not isinstance(row.get(name),list) or any(not isinstance(v,str) or not v.strip() for v in row[name]):
                raise GeneratedOutputValidationError('replay_invalid_field','Invalid Replay field type: '+name,path+'.'+name,row.get(name))
        if not row['evidence_node_ids']: raise GeneratedOutputValidationError('replay_empty_evidence','Replay evidence must be nonempty',path+'.evidence_node_ids',[],sorted(allowed))
        if not set(row['evidence_node_ids'])<=allowed: raise GeneratedOutputValidationError('replay_evidence_outside_window','Replay evidence outside the window',path+'.evidence_node_ids',row['evidence_node_ids'],sorted(allowed))
        identity=[graph_slice.run_id,window.window_id,sorted(row['project_ids']),row['title'],sorted(row['evidence_node_ids'])]
        # Same title/project/evidence can legitimately describe multiple evidence pages.
        # Deduplication below combines their narratives under the stable specified ID.
        result.append(ReplayEntry('replay-'+_digest(identity)[:24],window.window_id,window.granularity,window.start_date,window.end_date,window.available_from,row['title'],row['narrative'],*(tuple(row[n]) for n in fields),1))
    return tuple(result)

class ReplayBuilder:
    def __init__(self, generator, config=None):
        self.generator=generator
        config=config or ReplayBuildConfig()
        self.config=replace(config,max_input_chars=input_char_limit(generator,config.max_input_chars))
        self._record_failure=lambda *args: None
        self._admit_generation=None

    @property
    def input_reserve(self):
        # Small legacy budgets retain room for their provenance envelopes. If a
        # correction still cannot fit, recovery records that fact and stops.
        if self.config.max_input_chars<3000: return 0
        return min(INPUT_RESERVE,max(0,(self.config.max_input_chars-len(REPLAY_SYSTEM)-1000)//2))

    @property
    def request_input_limit(self):
        return self.config.max_input_chars-self.input_reserve

    @property
    def synthesis_evidence_limit(self):
        configured=self.config.synthesis_evidence_chars
        return configured if configured is not None else max(SYNTHESIS_EVIDENCE_FLOOR,self.config.max_output_chars//SYNTHESIS_OUTPUT_DIVISOR)

    @property
    def synthesis_input_reserve(self):
        # Preserve page packing and its legacy reserve. Synthesis alone reserves
        # half the capacity above the minimum valid input envelope for feedback.
        # Actual complete feedback still fails closed if it cannot fit.
        return self.input_reserve or min(INPUT_RESERVE,max(0,(self.config.max_input_chars-MIN_REPLAY_INPUT_CHARS)//2))

    @property
    def synthesis_input_limit(self):
        return self.config.max_input_chars-self.synthesis_input_reserve

    def validation_diagnostics(self,root):
        return diagnostic_binding(self,root,'replay')

    @contextmanager
    def generation_cancellation(self,cancellation):
        previous=self._admit_generation
        self._admit_generation=cancellation.admit
        try: yield
        finally: self._admit_generation=previous

    def _synthesis_prompt(self,graph_slice,records,phase,lower_level_replay=()):
        return render_replay_prompt(graph_slice,records,phase=phase,max_output_chars=self.config.max_output_chars,
            lower_level_replay=lower_level_replay,
            synthesis_packing={'policy':SYNTHESIS_PACKING_POLICY,'max_chars':self.synthesis_evidence_limit,
                'measurement':'len(json.dumps(evidence, ensure_ascii=False, separators=(",", ":")))'})

    def _generate(self, prompt, graph_slice, *, allowed_ids, phase, page_id):
        if len(REPLAY_SYSTEM)+len(prompt)>self.config.max_input_chars:
            raise ValueError('Replay prompt exceeds configured budget')
        def validate(payload):
            actual=len(json.dumps(payload,ensure_ascii=False))
            if actual>self.config.max_output_chars:
                error=GeneratedOutputValidationError('replay_output_budget','Replay generated payload exceeds configured budget',
                    'output_budget',actual,{'max_chars':self.config.max_output_chars})
                error.actual_chars=actual; error.allowed_chars=self.config.max_output_chars
                raise error
            validate_replay_payload(payload,graph_slice,allowed_ids=allowed_ids)
            return payload
        return validated_response(self.generator,REPLAY_SYSTEM,prompt,validate,self._record_failure,
            build_feedback,self.config.max_input_chars,stage='replay',
            admit_generation=self._admit_generation,
            request_context={'replay_phase':phase,'window_id':graph_slice.window.window_id,'page_id':page_id})

    @property
    def cache_signature(self):
        signature=getattr(self.generator,'cache_signature',None)
        if callable(signature): signature=signature()
        if signature is None:
            signature={'generator':type(self.generator).__module__+'.'+type(self.generator).__qualname__}
        # Explicit signature contract: callers provide only nonsecret model/provider fields.
        return {'generator':signature,'prompt':REPLAY_SYSTEM,'version':PROMPT_VERSION,'config':asdict(self.config),
            'recovery_policy':REPLAY_RECOVERY_POLICY,'output_contract':'serialized-json-chars-v1',
            'input_budget':{'policy':'bounded-feedback-reserve-v1','reserve':self.input_reserve,
                'synthesis':{'policy':SYNTHESIS_INPUT_POLICY,'reserve':self.synthesis_input_reserve,
                    'limit':self.synthesis_input_limit}},
            'lower_level_replay':LOWER_REPLAY_POLICY,
            'lower_reference_anchor_contract':'original-content-fragment-v2',
            'synthesis_packing':{'policy':SYNTHESIS_PACKING_POLICY,'default_output_divisor':SYNTHESIS_OUTPUT_DIVISOR,
                'minimum_chars':SYNTHESIS_EVIDENCE_FLOOR,'max_evidence_chars':self.synthesis_evidence_limit}}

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
                    if length<1 or candidate_chars>self.request_input_limit:
                        if page['fragments']:
                            yield page
                            page={'kind':'node','id':node.node_id,'fragments':[]}
                            text_chars=0
                            encoded_chars=0
                            continue
                        while overhead+fragment_chars>self.request_input_limit:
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
        return json.dumps({'task':'Extract source-grounded observations from this evidence page. Do not infer other dates or future outcomes.', 'output_budget':replay_output_budget(self.config.max_output_chars), 'allowed_node_ids':[page['id']], 'evidence_page':page},ensure_ascii=False,separators=(',', ':'))

    def _topology(self, graph_slice):
        for edge in graph_slice.edges:
            yield {'edge_id':edge.edge_id,'from_node_id':edge.from_node_id,'to_node_id':edge.to_node_id,'relation_type':edge.relation_type}
        for channel in graph_slice.channels:
            for node_id in channel.member_node_ids:
                yield {'channel_id':channel.node_id,'member_node_id':node_id}

    def _synthesis_fits(self, graph_slice, records, phase):
        return (len(json.dumps(records,ensure_ascii=False,separators=(',', ':')))<=self.synthesis_evidence_limit
            and len(REPLAY_SYSTEM)+len(self._synthesis_prompt(graph_slice,records,phase))<=self.synthesis_input_limit)

    def _synthesis_batches(self, graph_slice, records, *, phase='window'):
        batch=[]
        for record in records:
            candidate=batch+[record]
            if self._synthesis_fits(graph_slice,candidate,phase):
                batch=candidate
                continue
            if batch: yield batch
            if self._synthesis_fits(graph_slice,[record],phase):
                batch=[record]
                continue
            # Large model outputs are split as text with explicit original IDs;
            # never truncate a tail or allow a single merge call to exceed budget.
            serialized=json.dumps(record,ensure_ascii=False,separators=(',', ':'))
            offset=0
            while offset<len(serialized):
                length=min(self.config.page_chars,self.synthesis_evidence_limit,len(serialized)-offset)
                part={'record_node_ids':record.get('evidence_node_ids',[]),'record_offset':offset,'record_text':serialized[offset:offset+length]}
                # IDs and offsets are never shortened to manufacture capacity.
                if not self._synthesis_fits(graph_slice,[dict(part,record_text='')],phase):
                    raise ValueError('Synthesis metadata exceeds evidence or prompt budget')
                while not self._synthesis_fits(graph_slice,[part],phase):
                    length//=2
                    if not length: raise ValueError('Synthesis metadata exceeds evidence or prompt budget')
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
                if len(REPLAY_SYSTEM)+len(self._synthesis_prompt(graph_slice,[record],phase))<=self.request_input_limit:
                    yield record
                    break
                limit//=2
                if not limit: raise ValueError('Topology endpoint context exceeds prompt budget')

    def _cached_synthesis_request(self, graph_slice, checkpoint_dir, *, prompt, allowed, key, phase, provenance=None):
        """Validate the actual request's support before reuse and atomic save."""
        path=checkpoint_dir/'synthesis'/(key+'.json')
        payload=None
        try:
            stored=json.loads(path.read_text())
            if stored['fingerprint']==key:
                validate_replay_payload(stored['payload'],graph_slice,allowed_ids=allowed)
                payload=stored['payload']
        except (OSError,ValueError,KeyError,TypeError): pass
        if payload is None:
            payload=self._generate(prompt,graph_slice,allowed_ids=allowed,phase=phase,page_id=key)
            validate_replay_payload(payload,graph_slice,allowed_ids=allowed)
            _atomic(path,{'fingerprint':key,'payload':payload,**(provenance or {})})
        return validate_replay_payload(payload,graph_slice,allowed_ids=allowed)

    def _synthesize(self, graph_slice, checkpoint_dir, records, fingerprint, *, phase='window', context=None):
        results=[]
        # A bounded synthesis combines observations across nodes in each batch;
        # all page facts remain in final output, so no reduction drops evidence.
        from itertools import chain
        local_records=self._relation_records(graph_slice,context or {},phase=phase)
        for batch in self._synthesis_batches(graph_slice,chain(records,local_records),phase=phase):
            allowed = {n for record in batch for n in record.get('evidence_node_ids', record.get('record_node_ids', ()))}
            prompt=self._synthesis_prompt(graph_slice,batch,phase)
            key=_digest({'window_fingerprint':fingerprint,'phase':phase,'batch':batch})
            results.extend(self._cached_synthesis_request(graph_slice,checkpoint_dir,
                prompt=prompt,allowed=allowed,key=key,phase=phase))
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

    def _reference_batches(self, graph_slice, entries):
        """Send complete context or every ordered offset, beside actual raw support.

        The anchor is a bounded original fragment, not an authorization borrowed
        from the contextual Replay. Complete raw facts take their normal path.
        """
        nodes={node.node_id:node for node in graph_slice.nodes}
        # Check all anchors before admitting any lower-reference generation.
        for entry in entries:
            for node_id in entry.evidence_node_ids:
                if node_id not in nodes: raise ValueError('Lower Replay has no original source node')
                if _original_content(_raw(nodes[node_id])) is None:
                    raise ValueError('Lower Replay has no original source content')
        for entry in entries:
            # Each cited original has its own bounded request-local anchor.
            for node_id in entry.evidence_node_ids:
                yield from self._reference_node_batches(graph_slice,entry,node_id,nodes)

    def _reference_node_batches(self,graph_slice,entry,node_id,nodes):
        node=nodes.get(node_id)
        if node is None: raise ValueError('Lower Replay has no original source node')
        original=_original_content(_raw(node))
        if original is None: raise ValueError('Lower Replay has no original source content')
        content_path,text=original
        fragment={'content_path':content_path,'offset':0,'text':text[:256],
            'original_chars':len(text),'is_excerpt':len(text)>256}
        anchor={'evidence_node_ids':[node_id],'original_fragment':fragment}
        record=asdict(entry)
        def fits(context):
            return (len(json.dumps([anchor,context],ensure_ascii=False,separators=(',',':')))<=self.synthesis_evidence_limit
                and len(REPLAY_SYSTEM)+len(self._synthesis_prompt(graph_slice,[anchor],'lower-reference',[context]))<=self.synthesis_input_limit)
        # Preserve as much actual original text as the immutable envelope
        # permits; only this explicitly labeled raw excerpt can be shorter.
        metadata={'entry_id':entry.entry_id,'version':entry.version,'reference_offset':0,
            'reference_total_chars':len(json.dumps(record,ensure_ascii=False,separators=(',',':'))),'reference_text':''}
        while not fits(metadata) and len(fragment['text'])>1:
            fragment['text']=fragment['text'][:max(1,len(fragment['text'])//2)]
            fragment['is_excerpt']=True
        if fits(record):
            yield [anchor],[record]
            return
        serialized=json.dumps(record,ensure_ascii=False,separators=(',',':'))
        offset=0
        while offset<len(serialized):
            length=min(self.config.page_chars,self.synthesis_evidence_limit,len(serialized)-offset)
            part={'entry_id':entry.entry_id,'version':entry.version,'reference_offset':offset,
                'reference_total_chars':len(serialized),'reference_text':serialized[offset:offset+length]}
            if not fits(dict(part,reference_text='')): raise ValueError('Lower Replay reference metadata exceeds budget')
            while not fits(part):
                length//=2
                if not length: raise ValueError('Lower Replay reference metadata exceeds budget')
                part['reference_text']=serialized[offset:offset+length]
            yield [anchor],[part]
            offset+=length

    def _synthesize_references(self, graph_slice, checkpoint_dir, entries, fingerprint):
        results=[]
        for records,context in self._reference_batches(graph_slice,entries):
            allowed={n for record in records for n in record['evidence_node_ids']}
            prompt=self._synthesis_prompt(graph_slice,records,'lower-reference',context)
            key=_digest({'window_fingerprint':fingerprint,'phase':'lower-reference','batch':records,'context':context})
            results.extend(self._cached_synthesis_request(graph_slice,checkpoint_dir,
                prompt=prompt,allowed=allowed,key=key,phase='lower-reference',
                provenance={'lower_level_replay':context}))
        return results

    def build_window(self, graph_slice, checkpoint_dir, *, lower_level_replay=()):
        lower_level_replay=normalize_lower_replay(graph_slice,lower_level_replay)
        references=reference_provenance(graph_slice,lower_level_replay)
        checkpoint_dir=Path(checkpoint_dir)
        signature=self.cache_signature
        page_signature={key:value for key,value in signature.items()
            if key not in {'lower_level_replay','lower_reference_anchor_contract'}}
        fingerprint=_digest({'window':asdict(graph_slice.window),'run_id':graph_slice.run_id,'node_ids':graph_slice.node_ids,'edge_ids':graph_slice.edge_ids,'channel_ids':graph_slice.channel_ids,'nodes':[_raw(n) for n in graph_slice.nodes],'edges':[_raw(e) for e in graph_slice.edges],'channels':[_raw(c) for c in graph_slice.channels],'signature':signature,'lower_level_replay':references})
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
            key=_digest({'page':page,'signature':page_signature,'run_id':graph_slice.run_id})
            path=checkpoint_dir/'pages'/(key+'.json')
            entries=read(path,key,allowed)
            if entries is None:
                payload=self._generate(self._page_prompt(page),graph_slice,allowed_ids=allowed,phase='page',page_id=key)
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
        synthesized.extend(self._synthesize_references(graph_slice,checkpoint_dir,lower_level_replay,fingerprint))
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
        _atomic(checkpoint,{'fingerprint':fingerprint,'payload':payload,'lower_level_replay':references,'coverage':{'distinct_pages':page_count,'global_synthesis_converged':converged,'max_merge_rounds':self.config.max_merge_rounds,'retains_page_and_intermediate_facts':True}})
        return entries


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.replay_builder')
del _preserve_public_identity
