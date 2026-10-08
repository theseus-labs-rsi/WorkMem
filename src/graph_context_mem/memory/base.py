"""Shared validation, lossless batching, and provenance for typed builders."""
from dataclasses import asdict, dataclass, field, replace
from datetime import date
import hashlib
import json
import math
from typing import Any, Protocol
from ..derived_models import ProjectEvolution, DecisionThread, ReplayEntry, Granularity
from ..generation import TextGenerator
from ..prompts import MEMORY_SYSTEMS, render_memory_prompt
from .models import MemoryCandidate, MemoryKind, MemoryScope

BUILDER_VERSION = 'typed-memory-v1'
CANDIDATE_CONTRACT_VERSION = 'complete-candidate-content-v2'


@dataclass(frozen=True, slots=True)
class MemoryBuilderInput:
    project: ProjectEvolution
    decisions: tuple[DecisionThread, ...]
    replay_entries: tuple[ReplayEntry, ...]
    known_entity_ids: tuple[str, ...] = ()
    # Trusted caller facts keyed by original G1 ID; never populate from model output.
    evidence_metadata: dict[str, dict[str, Any]] = field(default_factory=dict)
    verified_outcome_ids: tuple[str, ...] = ()
    reference_time: str | None = None
    source_granularity: Granularity | None = None
    target_window_ids: tuple[str, ...] = ()


class MemoryBuilder(Protocol):
    kind: MemoryKind
    def build(self, source: MemoryBuilderInput) -> tuple[MemoryCandidate, ...]: ...


def _date(value):
    if not isinstance(value, str): raise ValueError('invalid memory date')
    try: parsed = date.fromisoformat(value)
    except ValueError: raise ValueError('invalid memory date') from None
    if parsed.isoformat() != value: raise ValueError('invalid memory date')
    return value


def _strings(value):
    if not isinstance(value, (list, tuple)) or any(not isinstance(x, str) or not x.strip() for x in value):
        raise ValueError('invalid memory string array')
    return tuple(dict.fromkeys(value))


def _text(value):
    if not isinstance(value, str) or not value.strip(): raise ValueError('nonempty memory text required')
    return value


def validate_source(source):
    if not isinstance(source, MemoryBuilderInput) or not isinstance(source.project, ProjectEvolution):
        raise ValueError('invalid memory input')
    p = source.project
    _text(p.project_id)
    for name in ('name', 'goal', 'current_state'): _text(getattr(p, name))
    for name in ('aliases', 'actor_ids', 'task_ids', 'window_ids', 'decision_thread_ids', 'evidence_node_ids'):
        _strings(getattr(p, name))
    windows = {}; evidence = set()
    for e in source.replay_entries:
        if not isinstance(e, ReplayEntry): raise ValueError('invalid Replay source')
        for name in ('entry_id', 'window_id', 'title', 'narrative'): _text(getattr(e, name))
        if not isinstance(e.granularity, Granularity): raise ValueError('invalid source granularity')
        if type(e.version) is not int or e.version < 1: raise ValueError('invalid Replay version')
        for name in ('project_ids','state_changes','unresolved_questions','decision_thread_ids','evidence_node_ids'):
            _strings(getattr(e,name))
        if not e.evidence_node_ids: raise ValueError('source evidence required')
        for value in (e.start_date,e.end_date,e.available_from): _date(value)
        if not e.start_date <= e.available_from <= e.end_date: raise ValueError('invalid Replay date range')
        if e.window_id in windows and windows[e.window_id] != (e.granularity,e.start_date,e.end_date,e.available_from):
            raise ValueError('conflicting source window')
        windows[e.window_id] = (e.granularity,e.start_date,e.end_date,e.available_from)
        evidence.update(e.evidence_node_ids)
    if not windows: raise ValueError('Replay sources required')
    if source.source_granularity is not None and not isinstance(source.source_granularity,Granularity): raise ValueError('invalid claimed layer')
    if source.target_window_ids:
        if not set(_strings(source.target_window_ids))<=windows.keys(): raise ValueError('unknown target window')
        if any(windows[w][0]!=source.source_granularity for w in source.target_window_ids): raise ValueError('target window outside claimed layer')
    cutoff = _date(source.reference_time) if source.reference_time else max(e.end_date for e in source.replay_entries)
    if any(e.end_date > cutoff or e.available_from > cutoff for e in source.replay_entries):
        raise ValueError('future Replay source')
    decision_ids = set()
    for obj in (p, *source.decisions):
        if obj is not p:
            if not isinstance(obj, DecisionThread) or obj.project_id != p.project_id: raise ValueError('invalid decision source')
            _text(obj.decision_id); _text(obj.question); _strings(obj.options)
            if not isinstance(obj.discussion,str): raise ValueError('invalid discussion')
            for name in ('decision','execution','outcome'):
                if getattr(obj,name) is not None: _text(getattr(obj,name))
            if obj.status not in {'open','decided','implemented','revised','rejected','superseded'}:
                raise ValueError('invalid decision status')
            decision_ids.add(obj.decision_id)
        _date(obj.valid_from); _date(obj.available_from)
        if obj.valid_to is not None:
            _date(obj.valid_to)
            if obj.valid_to < obj.valid_from: raise ValueError('invalid source validity')
        if obj.valid_from > obj.available_from or obj.available_from > cutoff: raise ValueError('future evolution source')
        if type(obj.version) is not int or obj.version < 1: raise ValueError('invalid source version')
        if not _strings(obj.window_ids) or not set(obj.window_ids) <= windows.keys(): raise ValueError('unknown source window')
        if not _strings(obj.evidence_node_ids) or not set(obj.evidence_node_ids) <= evidence: raise ValueError('unknown source evidence')
        supporting = {n for e in source.replay_entries if e.window_id in obj.window_ids for n in e.evidence_node_ids}
        if not set(obj.evidence_node_ids) <= supporting: raise ValueError('unbacked source evidence')
    if not set(p.decision_thread_ids) <= decision_ids: raise ValueError('unknown project decision')
    _strings(source.known_entity_ids); _strings(source.verified_outcome_ids)
    if not set(source.verified_outcome_ids) <= evidence: raise ValueError('unknown verification evidence')
    if not isinstance(source.evidence_metadata, dict) or not set(source.evidence_metadata) <= evidence:
        raise ValueError('unknown metadata evidence')
    for metadata in source.evidence_metadata.values():
        if not isinstance(metadata,dict): raise ValueError('invalid evidence metadata')
        for key in ('explicit_preference','outcome_verified'):
            if key in metadata and type(metadata[key]) is not bool: raise ValueError('invalid metadata boolean')
        if 'effective_time' in metadata: _date(metadata['effective_time'])
        if 'current_state' in metadata: _text(metadata['current_state'])
    return cutoff


def _bounded_prompts(kind, source, entries, budget):
    serialized = render_memory_prompt(kind, source, entries)
    if len(serialized) <= budget:
        yield serialized
        return
    focus=entries[0].granularity
    target_windows={entry.window_id for entry in entries}
    # Evolution already persists the attributed current project/decision state.
    # Pair a bounded, explicitly labeled view of it and the nearest earlier
    # Replay with EACH target request. Historical records remain complete in
    # the source ledger/index; no stateless context-only requests are useful.
    limit=max(16,min(256,budget//32))
    def context_view(obj, id_key, fields):
        result={id_key:getattr(obj,id_key),'version':obj.version,
            'available_from':obj.available_from,'context_only':True}
        for name in fields:
            value=getattr(obj,name) or ''
            result[name]={'text':value[:limit],'total_chars':len(value),'is_excerpt':len(value)>limit}
        return result
    context={'project':context_view(source.project,'project_id',('goal','current_state')),
        'historical_replay_count':len(source.replay_entries)-len(entries),
        'history_policy':'nearest earlier same-layer Replay plus current Evolution; complete history retained in source artifacts'}
    earlier=[e for e in source.replay_entries if e.granularity==focus
        and e.window_id not in target_windows and e.end_date<=min(t.end_date for t in entries)]
    if earlier:
        context['previous_replay']=context_view(max(earlier,key=lambda e:(e.end_date,e.entry_id)),
            'entry_id',('narrative',))
    records=[('project',source.project.project_id,asdict(source.project),
        source.project.window_ids,source.project.evidence_node_ids)]
    records.extend(('decision',d.decision_id,asdict(d),d.window_ids,d.evidence_node_ids) for d in source.decisions)
    records.extend(('replay',e.entry_id,asdict(e),(e.window_id,),e.evidence_node_ids) for e in entries)
    for source_type,source_id,fields,windows,evidence in records:
        supports={}
        for e in entries:
            ids=tuple(n for n in e.evidence_node_ids if n in evidence)
            if e.window_id not in windows or not ids: continue
            # A record/window pair is one support attribution, regardless of how
            # many Replay observations repeat the same original evidence there.
            if e.window_id not in supports: supports[e.window_id]=(e,[])
            supports[e.window_id][1].extend(n for n in ids if n not in supports[e.window_id][1])
        for e,ids in supports.values():
            header={'kind':str(kind),'project_id':source.project.project_id,
                'granularity':str(focus),'source_type':source_type,'source_id':source_id,
                'source_version':fields['version'],
                'window_id':e.window_id,'source_granularity':str(e.granularity),
                'context_only':False,'supporting_context':context}
            # Localized provenance batches bound large evidence lists too. Each
            # batch gets the complete field text; never clip a support ID or tail.
            batches=[]; batch=[]
            for node_id in ids:
                if batch and len(json.dumps([*batch,node_id],ensure_ascii=False))>budget//4:
                    batches.append(batch); batch=[]
                batch.append(node_id)
            if batch: batches.append(batch)
            for number,batch in enumerate(batches):
                # Verification/extraction metadata is caller input, not model authority.
                metadata={n:source.evidence_metadata[n] for n in batch if n in source.evidence_metadata}
                inputs={'evidence_metadata':metadata,
                    'known_entity_ids':source.known_entity_ids,
                    'verified_outcome_ids':tuple(n for n in batch if n in source.verified_outcome_ids),
                    'reference_time':source.reference_time}
                # The immutable source ID/version above locates complete history.
                # Do not multiply all old provenance lists over target requests.
                local_fields={**fields,'evidence_node_ids':batch}
                if 'window_ids' in local_fields: local_fields['window_ids']=[e.window_id]
                values={**local_fields,**{'input.'+name:value for name,value in inputs.items()}}
                yield from _record_prompts({**header,'evidence_node_ids':batch,
                    'provenance_batch':number},values,budget)


def _record_prompts(header, fields, budget):
    """Pack complete fields; split only values that cannot fit individually."""
    def encode(values):
        return json.dumps({**header,'source_fields':values},ensure_ascii=False,separators=(',',':'))
    packed={}
    for name,value in fields.items():
        candidate={**packed,name:value}
        if len(encode(candidate))<=budget:
            packed=candidate
            continue
        if packed:
            yield encode(packed)
            packed={}
        if len(encode({name:value}))<=budget:
            packed={name:value}
        else:
            yield from _field_prompts({**header,'source_field':name},value,budget)
    if packed: yield encode(packed)


def _field_prompts(header, value, budget):
    serialized=json.dumps(value,ensure_ascii=False,separators=(',',':'))
    offset = 0
    while offset < len(serialized):
        low, high, best = 1, len(serialized)-offset, None
        while low <= high:
            length = (low+high)//2
            payload = json.dumps({**header, 'source_fragment':{'format':'serialized-json',
                'offset':offset,'total_chars':len(serialized),'text':serialized[offset:offset+length]}},
                ensure_ascii=False,separators=(',',':'))
            if len(payload) <= budget: best=(length,payload); low=length+1
            else: high=length-1
        if best is None: raise ValueError('memory prompt budget too small')
        yield best[1]; offset += best[0]


def _grounded_explicit(row, kind, source, entries, ids):
    if not row['explicit']: return False
    key = 'explicit_preference' if kind == MemoryKind.PREFERENCE else 'explicit'
    metadata = [source.evidence_metadata.get(n,{}) for n in ids
        if not n.startswith('agent-') and source.evidence_metadata.get(n,{}).get('source_role') != 'agent']
    if any(m.get(key) is True for m in metadata): return True
    quote = row['attributes'].get('explicit_statement')
    # Exact source quotation is required when no trusted extraction metadata exists.
    if not isinstance(quote,str) or not quote.strip() or quote.strip()!=row['statement'].strip(): return False
    # The caller authenticates source role and exact original-source spans.
    # Generated Replay/Project/Decision prose cannot establish speaker authority.
    return any(m.get('source_role') == 'user' and quote in m.get('verified_user_quotes', ())
        for m in metadata if isinstance(m.get('verified_user_quotes', ()), (tuple, list)))


def validate_candidates(payload, kind, source, entries, cutoff):
    if not isinstance(payload,dict) or not isinstance(payload.get('candidates'),list): raise ValueError('invalid candidate payload')
    result=[]
    evidence={n for e in entries for n in e.evidence_node_ids}
    entities=set(source.known_entity_ids)|set(source.project.actor_ids)
    for row in payload['candidates']:
        if not isinstance(row,dict): raise ValueError('invalid candidate object')
        statement=_text(row.get('statement'))
        ids=_strings(row.get('evidence_node_ids',()))
        if not ids or not set(ids)<=evidence: raise ValueError('unknown or absent candidate evidence')
        for key in ('explicit','outcome_verified'):
            row.setdefault(key,False)
            if type(row[key]) is not bool: raise ValueError('invalid candidate boolean')
        confidence=row.get('confidence',.5)
        if type(confidence) not in (int,float) or not math.isfinite(confidence) or not 0<=confidence<=1:
            raise ValueError('invalid candidate confidence')
        scope_data=row.get('scope',{})
        if not isinstance(scope_data,dict) or set(scope_data)-set(MemoryScope.__dataclass_fields__): raise ValueError('invalid candidate scope')
        scope=MemoryScope(**{key:_strings(value) for key,value in scope_data.items()})
        if not set(scope.project_ids)<={source.project.project_id} or not set(scope.entity_ids)<=entities:
            raise ValueError('unknown scope ID')
        supporting=tuple(e for e in entries if set(ids).intersection(e.evidence_node_ids))
        actual_windows=tuple(dict.fromkeys(e.window_id for e in supporting))
        windows=_strings(row.get('source_window_ids',actual_windows))
        if not windows or not set(windows)<=set(actual_windows): raise ValueError('unknown or unsupported candidate window')
        supporting=tuple(e for e in supporting if e.window_id in windows)
        if not set(ids)<={n for e in supporting for n in e.evidence_node_ids}: raise ValueError('unbacked candidate evidence')
        decisions=_strings(row.get('decision_thread_ids',()))
        backed={d.decision_id:d for d in source.decisions if set(ids).intersection(d.evidence_node_ids) and set(windows).intersection(d.window_ids)}
        if not set(decisions)<=backed.keys(): raise ValueError('unknown or unsupported candidate decision')
        available=max(source.project.available_from,*(e.end_date for e in supporting),
            *(e.available_from for e in supporting),*(backed[d].available_from for d in decisions))
        if 'available_from' in row and _date(row['available_from'])!=available: raise ValueError('model cannot assign availability')
        valid_from=_date(row.get('valid_from',min(e.start_date for e in supporting)))
        valid_to=row.get('valid_to')
        if valid_from>available: raise ValueError('future candidate validity')
        if valid_to is not None:
            _date(valid_to)
            if valid_to<valid_from: raise ValueError('invalid candidate validity range')
        attributes=row.get('attributes',{})
        if not isinstance(attributes,dict): raise ValueError('invalid candidate attributes')
        row['attributes']=attributes
        explicit=_grounded_explicit(row,kind,source,supporting,ids)
        verified=row['outcome_verified'] and any(n in source.verified_outcome_ids or
            source.evidence_metadata.get(n,{}).get('outcome_verified') is True for n in ids)
        state='eligible'
        if kind==MemoryKind.FACT:
            effect=attributes.get('task_effect')
            if effect not in {'state','constraint','responsibility','decision'}: continue
            authority=attributes.get('source_authority')
            grounded=any(source.evidence_metadata.get(n,{}).get('source_authority')==authority and authority
                and source.evidence_metadata.get(n,{}).get('task_effect')==effect for n in ids)
            grounded=grounded or any(d.status in {'decided','implemented','revised'} and d.decision
                and authority==d.decision_id and d.decision==attributes.get('current_state')
                for d in backed.values())
            if not grounded: continue
            _text(authority); _text(attributes.get('current_state'))
            state_text=attributes['current_state']
            source_texts=[text for e in supporting for text in (e.narrative,*e.state_changes)]
            if set(ids).intersection(source.project.evidence_node_ids):
                source_texts.append(source.project.current_state)
            source_texts.extend(d.decision or '' for d in backed.values())
            if not any(state_text in text for text in source_texts) and not any(
                source.evidence_metadata.get(n,{}).get('current_state')==state_text for n in ids): continue
            effective=_date(attributes.get('effective_time'))
            if effective>available: raise ValueError('future fact effective time')
            known_dates={v for e in supporting for v in (e.start_date,e.end_date)}
            known_dates.update(d.valid_from for d in backed.values())
            known_dates.update(source.evidence_metadata[n]['effective_time'] for n in ids
                if 'effective_time' in source.evidence_metadata.get(n,{}))
            if effective not in known_dates: raise ValueError('ungrounded fact effective time')
            valid_from=effective
            if valid_to is not None and valid_to < effective: raise ValueError('fact validity precedes effective time')
        elif kind==MemoryKind.PROCEDURE:
            for key in ('preconditions','steps','checks','exceptions'):
                if not _strings(attributes.get(key,())): raise ValueError('procedure attribute required')
        elif kind==MemoryKind.EXPERIENCE:
            for key in ('context','action','outcome','lesson'): _text(attributes.get(key))
            if not _strings(attributes.get('transfer_conditions',())): raise ValueError('experience transfer conditions required')
        else:
            supports={w:{n for e in supporting if e.window_id==w for n in ids if n in e.evidence_node_ids} for w in windows}
            independent=any(a-b and b-a for i,a in enumerate(supports.values()) for b in list(supports.values())[i+1:])
            declared=any(getattr(scope,key) for key in MemoryScope.__dataclass_fields__)
            state='eligible' if declared and (explicit or independent or verified) else 'task_local'
        # A candidate ID is an immutable revision, including computed authority,
        # temporal applicability and every other serialized contract field.
        candidate=MemoryCandidate('',kind,statement,scope,entries[0].granularity,
            windows,ids,decisions,explicit,bool(verified),float(confidence),valid_from,valid_to,
            available,state,dict(attributes),BUILDER_VERSION)
        identity=json.dumps(asdict(candidate),sort_keys=True,ensure_ascii=False)
        candidate_id='candidate-'+hashlib.sha256(identity.encode()).hexdigest()[:24]
        result.append(replace(candidate,candidate_id=candidate_id))
    return tuple(result)


def _response_entries(prompt, response, entries):
    """Bind one fallback response to the record/window/batch actually supplied."""
    envelope=json.loads(prompt)
    if 'source_type' not in envelope: return entries
    if not isinstance(response,dict) or not isinstance(response.get('candidates'),list):
        raise ValueError('invalid candidate payload')
    if envelope['context_only'] and response['candidates']:
        raise ValueError('context-only prompt cannot produce Memory candidates')
    allowed=set(envelope['evidence_node_ids'])
    window=envelope['window_id']
    for row in response['candidates']:
        if not isinstance(row,dict): raise ValueError('invalid candidate object')
        if not set(_strings(row.get('evidence_node_ids',())))<=allowed:
            raise ValueError('candidate outside prompt evidence')
        if 'source_window_ids' in row and not set(_strings(row['source_window_ids']))<={window}:
            raise ValueError('candidate outside prompt window')
    return tuple(replace(e,evidence_node_ids=tuple(n for n in e.evidence_node_ids if n in allowed))
        for e in entries if e.window_id==window and set(e.evidence_node_ids)&allowed
        and (envelope['source_type']!='replay' or e.entry_id==envelope['source_id']))


class GeneratedMemoryBuilder:
    kind: MemoryKind
    def __init__(self, generator: TextGenerator, *, max_input_chars=32000):
        if type(max_input_chars) is not int or max_input_chars<512: raise ValueError('invalid prompt budget')
        self.generator=generator
        self.max_input_chars=max_input_chars

    def build(self, source: MemoryBuilderInput) -> tuple[MemoryCandidate, ...]:
        cutoff=validate_source(source)
        result={}
        for granularity in Granularity:
            if source.source_granularity is not None and granularity != source.source_granularity: continue
            entries=tuple(e for e in source.replay_entries if e.granularity==granularity)
            if source.target_window_ids: entries=tuple(e for e in entries if e.window_id in source.target_window_ids)
            if not entries: continue
            rows={}
            for prompt in _bounded_prompts(self.kind,source,entries,self.max_input_chars):
                response=self.generator.generate_json(system=MEMORY_SYSTEMS[self.kind],prompt=prompt)
                # Validate each fragment response before combining; invalid rows never disappear in deduplication.
                local_entries=_response_entries(prompt,response,entries)
                candidates=validate_candidates(response,self.kind,source,local_entries,cutoff)
                for candidate in candidates:
                    row={key:getattr(candidate,key) for key in ('statement','explicit',
                        'outcome_verified','confidence','valid_from','valid_to')}
                    row.update(scope=asdict(candidate.scope),attributes=candidate.attributes,
                        evidence_node_ids=candidate.evidence_node_ids,
                        source_window_ids=candidate.source_window_ids,
                        decision_thread_ids=candidate.decision_thread_ids)
                    identity=json.dumps([row['statement'],row['scope'],row['attributes'],
                        row['valid_from'],row['valid_to'],row['explicit'],row['outcome_verified']],
                        sort_keys=True,ensure_ascii=False)
                    previous=rows.get(identity)
                    if previous:
                        for key in ('evidence_node_ids','source_window_ids','decision_thread_ids'):
                            row[key]=tuple(dict.fromkeys((*previous[key],*row[key])))
                        row['confidence']=min(previous['confidence'],row['confidence'])
                    rows[identity]=row
            for candidate in validate_candidates({'candidates':list(rows.values())},self.kind,source,entries,cutoff):
                result[candidate.candidate_id]=candidate
        return tuple(result.values())
