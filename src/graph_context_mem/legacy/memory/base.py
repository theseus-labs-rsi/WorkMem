"""Shared validation, lossless batching, and provenance for typed builders."""
from dataclasses import asdict, dataclass, field, replace
from datetime import date
import hashlib
import json
import math
from typing import Any, Protocol
from contextlib import contextmanager
from copy import deepcopy
from graph_context_mem.legacy.evolution_recovery import (GeneratedOutputValidationError, validated_response,
    build_feedback, INPUT_RESERVE, MEMORY_RECOVERY_POLICY, diagnostic_binding,
    validation_error_data, FailureRecorder)
from graph_context_mem.legacy.derived_models import ProjectEvolution, DecisionThread, ReplayEntry, Granularity
from graph_context_mem.providers.generation import TextGenerator, input_char_limit
from graph_context_mem.legacy.prompts import MEMORY_SYSTEMS, render_memory_prompt
from graph_context_mem.legacy.memory_references import memory_reference_catalog, resolve_memory_references
from graph_context_mem.legacy.memory.models import MemoryCandidate, MemoryKind, MemoryScope

BUILDER_VERSION = 'typed-memory-v1'
CANDIDATE_CONTRACT_VERSION = 'complete-candidate-content-v2'
MEMORY_REFERENCE_CONTRACT_VERSION = 'request-local-readable-memory-references-v1'
MEMORY_VALIDATION_FEEDBACK_CONTRACT_VERSION = 'memory-full-validation-feedback-v1'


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
        'history_policy':'nearest earlier same-layer Replay/current Evolution; full history in artifacts'}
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
                'memory_reference_catalog':memory_reference_catalog(source.project.project_id,
                    tuple(d for d in source.decisions if source_type=='decision' and d.decision_id==source_id)),
                'granularity':str(focus),'source_type':source_type,'source_id':source_id,
                'source_version':fields['version'],
                'window_id':e.window_id,'source_granularity':str(e.granularity),
                'context_only':False,'supporting_context':context}
            # Localized provenance batches bound large evidence lists too. Each
            # batch gets the complete field text; never clip a support ID or tail.
            batches=[]; batch=[]
            for node_id in ids:
                if batch and len(json.dumps([*batch,node_id],ensure_ascii=False))>budget//8:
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


def _scope_authority(source):
    return {'project_ids':[source.project.project_id],
        'entity_ids':sorted(set(source.known_entity_ids)|set(source.project.actor_ids))}


def _within_reference_scope(ids, allowed):
    return set(ids)<=set(allowed)


def _candidate_support(entries, ids):
    supporting=tuple(e for e in entries if set(ids).intersection(e.evidence_node_ids))
    return supporting,tuple(dict.fromkeys(e.window_id for e in supporting))


def _backed_decisions(source, ids, windows):
    return {d.decision_id:d for d in source.decisions
        if set(ids).intersection(d.evidence_node_ids) and set(windows).intersection(d.window_ids)}


def _reference_errors(payload, source, entries, *, raw=None, catalog=None):
    """Report raw references without altering rows or validating a repaired shadow."""
    errors=[]
    if not isinstance(payload,dict) or not isinstance(payload.get('candidates'),list): return errors
    authority=_scope_authority(source)
    evidence={n for e in entries for n in e.evidence_node_ids}
    def inspect(index, field, value, allowed, message):
        try: ids=_strings(value)
        except ValueError as error: message=str(error)
        else:
            if _within_reference_scope(ids,allowed): return
        error=GeneratedOutputValidationError(
            message.replace(' ','_'),message,f'candidates[{index}].{field}',value,allowed)
        if raw is not None: _wire_reference_error(error,raw,catalog)
        errors.append(validation_error_data(error))
    for index,row in enumerate(payload['candidates']):
        if not isinstance(row,dict): continue
        scope=row.get('scope',{})
        if isinstance(scope,dict):
            for field,allowed in authority.items():
                if field in scope: inspect(index,'scope.'+field,scope[field],allowed,'unknown scope ID')
        # Decision authority needs authenticated original evidence and windows.
        try: ids=_strings(row.get('evidence_node_ids',()))
        except ValueError: continue
        if not ids or not set(ids)<=evidence: continue
        supporting,actual_windows=_candidate_support(entries,ids)
        try: windows=_strings(row.get('source_window_ids',actual_windows))
        except ValueError: continue
        if not windows or not set(windows)<=set(actual_windows): continue
        supporting=tuple(e for e in supporting if e.window_id in windows)
        if not set(ids)<={n for e in supporting for n in e.evidence_node_ids}: continue
        if 'decision_thread_ids' in row:
            inspect(index,'decision_thread_ids',row['decision_thread_ids'],
                sorted(_backed_decisions(source,ids,windows)),
                'unknown or unsupported candidate decision')
    return errors


def _wire_reference_error(error, raw, catalog):
    """Keep semantic validator diagnostics in the model's original field names."""
    fields={'scope.project_ids':('scope.project_refs','projects'),
        'decision_thread_ids':('decision_thread_refs','decisions'),
        'attributes.source_authority':('attributes.source_authority_ref','decisions')}
    for field,(ref,directory) in fields.items():
        if not error.field_path.endswith('].'+field): continue
        index=int(error.field_path.split('[')[1].split(']')[0])
        target=raw['candidates'][index]
        parts=ref.split('.')
        if len(parts)==2: target=target.get(parts[0],{})
        if not isinstance(target,dict) or parts[-1] not in target: break
        error.field_path=error.field_path[:-len(field)]+ref
        error.bad_value=deepcopy(target[parts[-1]])
        if isinstance(error.allowed_scope,(list,tuple,set)):
            error.allowed_scope=[key for key,value in catalog[directory].items() if value in error.allowed_scope]
        break
    return error


def _check_fact_grounding(attributes, source, supporting, ids, backed, invalid, checked):
    """Apply the same source-authority and state checks in strict and feedback paths."""
    effect=attributes.get('task_effect')
    background=effect not in {'state','constraint','responsibility','decision'}
    authority=attributes.get('source_authority')
    metadata_authorities={source.evidence_metadata[n]['source_authority'] for n in ids
        if isinstance(source.evidence_metadata.get(n,{}).get('source_authority'),str)
        and source.evidence_metadata[n]['source_authority'].strip()
        and (background or source.evidence_metadata[n].get('task_effect')==effect)}
    authorities=set(metadata_authorities)
    authorities.update(d.decision_id for d in backed.values()
        if d.status in {'decided','implemented','revised'} and d.decision)
    if not background or 'source_authority' in attributes and authority not in (None,''):
        checked_authority=checked(_text,'attributes.source_authority',authority,sorted(authorities))
        if checked_authority is not None and authority not in authorities:
            invalid('unsupported fact source authority','attributes.source_authority',authority,sorted(authorities))
    state_text=attributes.get('current_state')
    source_texts=[text for e in supporting for text in (e.narrative,*e.state_changes)]
    if set(ids).intersection(source.project.evidence_node_ids):
        source_texts.append(source.project.current_state)
    source_texts.extend(d.decision or '' for d in backed.values())
    metadata_states=[source.evidence_metadata[n]['current_state'] for n in ids
        if 'current_state' in source.evidence_metadata.get(n,{})]
    if not background or 'current_state' in attributes and state_text not in (None,''):
        allowed_states=[*source_texts,*metadata_states]
        checked_state=checked(_text,'attributes.current_state',state_text,allowed_states)
        if checked_state is not None and (not (any(state_text in text for text in source_texts) or state_text in metadata_states) or
            isinstance(authority,str) and authority not in metadata_authorities
            and authority in backed and backed[authority].decision!=state_text):
            invalid('unsupported fact current state','attributes.current_state',state_text,allowed_states)
    return background


def _validation_errors(raw, kind, source, entries, cutoff, catalog, *, envelope=None,
        fragment_prompt=None, fragment_entries=None, reference_errors=()):
    """Collect errors independently established by the original raw rows.

    Decoding and strict validation below operate on copies. A row whose
    references cannot decode is never given a guessed or repaired identity.
    """
    errors=[]
    seen=set()
    def add(error):
        data=validation_error_data(error)
        identity=(data['code'],data['field_path'],data['wrong_value_json'])
        if identity not in seen:
            seen.add(identity)
            errors.append(data)
    def invalid(message,path,value,allowed=None):
        add(GeneratedOutputValidationError(message.replace(' ','_'),message,path,value,allowed))
    def checked(predicate,path,value,allowed=None):
        try: return predicate(value)
        except ValueError as error:
            invalid(str(error),path,value,allowed)
            return None
    for data in reference_errors:
        identity=(data['code'],data['field_path'],data['wrong_value_json'])
        if identity not in seen:
            seen.add(identity)
            errors.append(deepcopy(data))
    if not isinstance(raw,dict) or not isinstance(raw.get('candidates'),list):
        invalid('invalid candidate payload','candidates',
            raw.get('candidates') if isinstance(raw,dict) else raw)
        return errors
    scope_allowed=_scope_authority(source)
    if envelope is not None and envelope.get('context_only') and raw['candidates']:
        invalid('context-only prompt cannot produce Memory candidates','candidates',raw['candidates'],[])
    try: resolve_memory_references(raw,catalog)
    except GeneratedOutputValidationError as error:
        for data in error.reference_errors:
            identity=(data['code'],data['field_path'],data['wrong_value_json'])
            if identity not in seen:
                seen.add(identity)
                errors.append(deepcopy(data))
    for index,row in enumerate(raw['candidates']):
        prefix=f'candidates[{index}]'
        def path(field): return prefix+('.'+field if field else '')
        if not isinstance(row,dict):
            invalid('invalid candidate object',prefix,row)
            continue
        try: decoded=resolve_memory_references({'candidates':[row]},catalog)
        except GeneratedOutputValidationError: decoded=None
        semantic_row=decoded['candidates'][0] if decoded is not None else row
        if envelope is not None and 'source_type' in envelope and not envelope.get('context_only'):
            for field,allowed,message in (
                    ('evidence_node_ids',set(envelope['evidence_node_ids']),'candidate outside prompt evidence'),
                    ('source_window_ids',{envelope['window_id']},'candidate outside prompt window')):
                if field=='source_window_ids' and field not in row: continue
                value=row.get(field,())
                local_ids=checked(_strings,path(field),value,sorted(allowed))
                if local_ids is not None and not set(local_ids)<=allowed:
                    invalid(message,path(field),value,sorted(allowed))
        row_entries=entries
        if entries is None and fragment_prompt is not None:
            try:
                row_entries=_response_entries(fragment_prompt,{'candidates':[row]},fragment_entries)
            except GeneratedOutputValidationError as error:
                error.field_path=error.field_path.replace('candidates[0]',prefix,1)
                add(error)
                row_entries=None
        evidence=None if row_entries is None else {n for entry in row_entries for n in entry.evidence_node_ids}
        checked(_text,path('statement'),row.get('statement'))
        ids=checked(_strings,path('evidence_node_ids'),row.get('evidence_node_ids',()),
            sorted(evidence) if evidence is not None else None)
        if evidence is not None and ids is not None and (not ids or not set(ids)<=evidence):
            invalid('unknown or absent candidate evidence',path('evidence_node_ids'),
                row.get('evidence_node_ids'),sorted(evidence))
        for key in ('explicit','outcome_verified'):
            if key in row and type(row[key]) is not bool:
                invalid('invalid candidate boolean',path(key),row[key],[False,True])
        confidence=row.get('confidence',.5)
        if type(confidence) not in (int,float) or not math.isfinite(confidence) or not 0<=confidence<=1:
            invalid('invalid candidate confidence',path('confidence'),confidence,[0,1])
        scope=row.get('scope',{})
        scope_keys=set(MemoryScope.__dataclass_fields__)
        if not isinstance(scope,dict) or set(scope)-scope_keys-{'project_refs'}:
            invalid('invalid candidate scope',path('scope'),scope,sorted(scope_keys | {'project_refs'}))
        if isinstance(scope,dict):
            for key in MemoryScope.__dataclass_fields__:
                if key not in scope: continue
                values=checked(_strings,path('scope.'+key),scope[key],scope_allowed.get(key))
                if values is not None and key in scope_allowed and not _within_reference_scope(values,scope_allowed[key]):
                    invalid('unknown scope ID',path('scope.'+key),scope[key],scope_allowed[key])
        dates={}
        for key in ('available_from','valid_from','valid_to'):
            if key in row and (key!='valid_to' or row[key] is not None):
                dates[key]=checked(_date,path(key),row[key])
        if dates.get('valid_from') is not None and dates.get('valid_to') is not None:
            if dates['valid_to']<dates['valid_from']:
                invalid('invalid candidate validity range',path('valid_to'),row['valid_to'],
                    {'at_or_after':dates['valid_from']})
        for key in ('source_window_ids','decision_thread_ids'):
            if key in row:
                checked(_strings,path(key),row[key])
        # Evidence and windows must be authorized by this exact row's prompt
        # before computing dates, decisions, or Fact grounding.
        support_context=None
        if (evidence is not None and ids and set(ids)<=evidence
                and (decoded is not None or 'decision_thread_refs' not in row)):
            supporting,actual_windows=_candidate_support(row_entries,ids)
            windows=checked(_strings,path('source_window_ids'),
                row.get('source_window_ids',actual_windows),list(actual_windows))
            if windows is not None:
                if not windows or not set(windows)<=set(actual_windows):
                    invalid('unknown or unsupported candidate window',path('source_window_ids'),
                        row.get('source_window_ids'),list(actual_windows))
                else:
                    supporting=tuple(entry for entry in supporting if entry.window_id in windows)
                    supported_nodes={n for entry in supporting for n in entry.evidence_node_ids}
                    if not set(ids)<=supported_nodes:
                        invalid('unbacked candidate evidence',path('evidence_node_ids'),
                            row.get('evidence_node_ids'),sorted(supported_nodes))
                    else:
                        backed=_backed_decisions(source,ids,windows)
                        decisions=checked(_strings,path('decision_thread_ids'),
                            semantic_row.get('decision_thread_ids',()))
                        if decisions is not None:
                            if not _within_reference_scope(decisions,backed):
                                invalid('unknown or unsupported candidate decision',
                                    path('decision_thread_ids'),semantic_row.get('decision_thread_ids'),sorted(backed))
                            else:
                                support_context=(supporting,windows,backed,decisions)
                                available=max(source.project.available_from,
                                    *(entry.end_date for entry in supporting),
                                    *(entry.available_from for entry in supporting),
                                    *(backed[decision].available_from for decision in decisions))
                                if dates.get('available_from') is not None and dates['available_from']!=available:
                                    invalid('model cannot assign availability',path('available_from'),
                                        row['available_from'],[available])
                                valid_from=dates.get('valid_from')
                                if valid_from is not None and valid_from>available:
                                    invalid('future candidate validity',path('valid_from'),valid_from,
                                        {'at_or_before':available})
        attributes=row.get('attributes',{})
        if not isinstance(attributes,dict):
            invalid('invalid candidate attributes',path('attributes'),attributes)
        elif kind==MemoryKind.PROCEDURE:
            for key in ('preconditions','steps','checks','exceptions'):
                values=checked(_strings,path('attributes.'+key),attributes.get(key,()))
                if values == ():
                    invalid('procedure attribute required',path('attributes.'+key),attributes.get(key))
        elif kind==MemoryKind.EXPERIENCE:
            for key in ('context','action','outcome','lesson'):
                checked(_text,path('attributes.'+key),attributes.get(key))
            values=checked(_strings,path('attributes.transfer_conditions'),
                attributes.get('transfer_conditions',()))
            if values == ():
                invalid('experience transfer conditions required',
                    path('attributes.transfer_conditions'),attributes.get('transfer_conditions'))
        elif kind==MemoryKind.FACT:
            effect=attributes.get('task_effect')
            if isinstance(effect,str) and effect in {'state','constraint','responsibility','decision'} and 'effective_time' in attributes:
                checked(_date,path('attributes.effective_time'),attributes['effective_time'])
        if (kind==MemoryKind.FACT and support_context is not None and isinstance(attributes,dict)
                and (decoded is not None or 'source_authority_ref' not in attributes)
                and isinstance(attributes.get('task_effect'),(str,type(None)))):
            supporting,windows,backed,decisions=support_context
            def fact_invalid(message,field,value,allowed=None):
                error=GeneratedOutputValidationError(message.replace(' ','_'),message,
                    'candidates[0].'+field,value,allowed)
                _wire_reference_error(error,{'candidates':[row]},catalog)
                error.field_path=error.field_path.replace('candidates[0]',prefix,1)
                add(error)
            def fact_checked(predicate,field,value,allowed=None):
                try: return predicate(value)
                except ValueError as error:
                    fact_invalid(str(error),field,value,allowed)
                    return None
            fact_attributes=semantic_row.get('attributes',{})
            background=_check_fact_grounding(fact_attributes,source,supporting,ids,backed,
                fact_invalid,fact_checked)
            if not background:
                effective=checked(_date,path('attributes.effective_time'),attributes.get('effective_time'))
                if effective is not None:
                    available=max(source.project.available_from,
                        *(entry.end_date for entry in supporting),
                        *(entry.available_from for entry in supporting),
                        *(backed[decision].available_from for decision in decisions))
                    if effective>available:
                        invalid('future fact effective time',path('attributes.effective_time'),effective,
                            {'at_or_before':available})
                    known_dates={value for entry in supporting for value in (entry.start_date,entry.end_date)}
                    known_dates.update(decision.valid_from for decision in backed.values())
                    known_dates.update(source.evidence_metadata[n]['effective_time'] for n in ids
                        if 'effective_time' in source.evidence_metadata.get(n,{}))
                    if effective not in known_dates:
                        invalid('ungrounded fact effective time',path('attributes.effective_time'),effective,
                            sorted(known_dates))
                    if dates.get('valid_to') is not None and dates['valid_to']<effective:
                        invalid('fact validity precedes effective time',path('valid_to'),row['valid_to'],
                            {'at_or_after':effective})
        # The original decoder enforces wire conflicts and types. Only rows
        # which decode exactly can reach the full semantic validator.
        if row_entries is None or decoded is None: continue
        try:
            validate_candidates(decoded,kind,source,row_entries,cutoff)
        except GeneratedOutputValidationError as error:
            _wire_reference_error(error,{'candidates':[row]},catalog)
            error.field_path=error.field_path.replace('candidates[0]',prefix,1)
            add(error)
    return errors


def validate_candidates(payload, kind, source, entries, cutoff, *, excluded_rows=None):
    payload=deepcopy(payload)
    def fail(message,field,value,allowed=None):
        raise GeneratedOutputValidationError(message.replace(' ','_'),message,field,value,allowed)
    if not isinstance(payload,dict) or not isinstance(payload.get('candidates'),list):
        fail('invalid candidate payload','candidates',payload.get('candidates') if isinstance(payload,dict) else payload)
    result=[]
    evidence={n for e in entries for n in e.evidence_node_ids}
    scope_allowed=_scope_authority(source)
    for index,row in enumerate(payload['candidates']):
        prefix=f'candidates[{index}]'
        def invalid(message,field,value,allowed=None): fail(message,prefix+('.'+field if field else ''),value,allowed)
        def checked(function,field,value,allowed=None):
            try: return function(value)
            except ValueError as error: invalid(str(error),field,value,allowed)
        if not isinstance(row,dict): invalid('invalid candidate object','',row)
        statement=checked(_text,'statement',row.get('statement'))
        ids=checked(_strings,'evidence_node_ids',row.get('evidence_node_ids',()),sorted(evidence))
        if not ids or not set(ids)<=evidence: invalid('unknown or absent candidate evidence','evidence_node_ids',row.get('evidence_node_ids'),sorted(evidence))
        for key in ('explicit','outcome_verified'):
            row.setdefault(key,False)
            if type(row[key]) is not bool: invalid('invalid candidate boolean',key,row[key],[False,True])
        confidence=row.get('confidence',.5)
        if type(confidence) not in (int,float) or not math.isfinite(confidence) or not 0<=confidence<=1:
            invalid('invalid candidate confidence','confidence',confidence,[0,1])
        scope_data=row.get('scope',{})
        if not isinstance(scope_data,dict) or set(scope_data)-set(MemoryScope.__dataclass_fields__):
            invalid('invalid candidate scope','scope',scope_data,sorted(MemoryScope.__dataclass_fields__))
        scope=MemoryScope(**{key:checked(_strings,'scope.'+key,value,scope_allowed.get(key)) for key,value in scope_data.items()})
        if not _within_reference_scope(scope.project_ids,scope_allowed['project_ids']):
            invalid('unknown scope ID','scope.project_ids',scope_data.get('project_ids'),scope_allowed['project_ids'])
        if not _within_reference_scope(scope.entity_ids,scope_allowed['entity_ids']):
            invalid('unknown scope ID','scope.entity_ids',scope_data.get('entity_ids'),scope_allowed['entity_ids'])
        supporting,actual_windows=_candidate_support(entries,ids)
        windows=checked(_strings,'source_window_ids',row.get('source_window_ids',actual_windows),list(actual_windows))
        if not windows or not set(windows)<=set(actual_windows): invalid('unknown or unsupported candidate window','source_window_ids',row.get('source_window_ids'),list(actual_windows))
        supporting=tuple(e for e in supporting if e.window_id in windows)
        if not set(ids)<={n for e in supporting for n in e.evidence_node_ids}:
            invalid('unbacked candidate evidence','evidence_node_ids',row.get('evidence_node_ids'),sorted({n for e in supporting for n in e.evidence_node_ids}))
        decisions=checked(_strings,'decision_thread_ids',row.get('decision_thread_ids',()))
        backed=_backed_decisions(source,ids,windows)
        if not _within_reference_scope(decisions,backed): invalid('unknown or unsupported candidate decision','decision_thread_ids',row.get('decision_thread_ids'),sorted(backed))
        available=max(source.project.available_from,*(e.end_date for e in supporting),
            *(e.available_from for e in supporting),*(backed[d].available_from for d in decisions))
        if 'available_from' in row and checked(_date,'available_from',row['available_from'])!=available:
            invalid('model cannot assign availability','available_from',row['available_from'],[available])
        valid_from=checked(_date,'valid_from',row.get('valid_from',min(e.start_date for e in supporting)))
        valid_to=row.get('valid_to')
        if valid_from>available: invalid('future candidate validity','valid_from',valid_from,{'at_or_before':available})
        if valid_to is not None:
            checked(_date,'valid_to',valid_to)
            if valid_to<valid_from: invalid('invalid candidate validity range','valid_to',valid_to,{'at_or_after':valid_from})
        attributes=row.get('attributes',{})
        if not isinstance(attributes,dict): invalid('invalid candidate attributes','attributes',attributes)
        row['attributes']=attributes
        explicit=_grounded_explicit(row,kind,source,supporting,ids)
        verified=row['outcome_verified'] and any(n in source.verified_outcome_ids or
            source.evidence_metadata.get(n,{}).get('outcome_verified') is True for n in ids)
        state='eligible'
        if kind==MemoryKind.FACT:
            background=_check_fact_grounding(attributes,source,supporting,ids,backed,invalid,checked)
            if background:
                if excluded_rows is not None:
                    excluded_rows.append({'index':index,'field_path':prefix+'.attributes.task_effect',
                        'reason':'non_task_fact_background'})
                continue
            effective=checked(_date,'attributes.effective_time',attributes.get('effective_time'))
            if effective>available: invalid('future fact effective time','attributes.effective_time',effective,{'at_or_before':available})
            known_dates={v for e in supporting for v in (e.start_date,e.end_date)}
            known_dates.update(d.valid_from for d in backed.values())
            known_dates.update(source.evidence_metadata[n]['effective_time'] for n in ids
                if 'effective_time' in source.evidence_metadata.get(n,{}))
            if effective not in known_dates: invalid('ungrounded fact effective time','attributes.effective_time',effective,sorted(known_dates))
            valid_from=effective
            if valid_to is not None and valid_to < effective: invalid('fact validity precedes effective time','valid_to',valid_to,{'at_or_after':effective})
        elif kind==MemoryKind.PROCEDURE:
            for key in ('preconditions','steps','checks','exceptions'):
                if not checked(_strings,'attributes.'+key,attributes.get(key,())):
                    invalid('procedure attribute required','attributes.'+key,attributes.get(key))
        elif kind==MemoryKind.EXPERIENCE:
            for key in ('context','action','outcome','lesson'): checked(_text,'attributes.'+key,attributes.get(key))
            if not checked(_strings,'attributes.transfer_conditions',attributes.get('transfer_conditions',())):
                invalid('experience transfer conditions required','attributes.transfer_conditions',attributes.get('transfer_conditions'))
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
        raise GeneratedOutputValidationError('invalid_candidate_payload','invalid candidate payload','candidates',
            response.get('candidates') if isinstance(response,dict) else response)
    if envelope['context_only'] and response['candidates']:
        raise GeneratedOutputValidationError('context_only','context-only prompt cannot produce Memory candidates','candidates',response['candidates'],[])
    allowed=set(envelope['evidence_node_ids'])
    window=envelope['window_id']
    for index,row in enumerate(response['candidates']):
        def invalid(message,field,value,scope):
            raise GeneratedOutputValidationError(message.replace(' ','_'),message,f'candidates[{index}]'+('.'+field if field else ''),value,scope)
        if not isinstance(row,dict): invalid('invalid candidate object','',row,None)
        for field,scope,message in (('evidence_node_ids',allowed,'candidate outside prompt evidence'),
                ('source_window_ids',{window},'candidate outside prompt window')):
            if field=='source_window_ids' and field not in row: continue
            try: ids=_strings(row.get(field,()))
            except ValueError as error: invalid(str(error),field,row.get(field),sorted(scope))
            if not set(ids)<=scope: invalid(message,field,row.get(field),sorted(scope))
    return tuple(replace(e,evidence_node_ids=tuple(n for n in e.evidence_node_ids if n in allowed))
        for e in entries if e.window_id==window and set(e.evidence_node_ids)&allowed
        and (envelope['source_type']!='replay' or e.entry_id==envelope['source_id']))


class GeneratedMemoryBuilder:
    kind: MemoryKind
    def __init__(self, generator: TextGenerator, *, max_input_chars=None):
        max_input_chars=input_char_limit(generator,max_input_chars)
        if max_input_chars<512: raise ValueError('invalid prompt budget')
        self.generator=generator
        self.max_input_chars=max_input_chars
        self._record_failure=lambda *args: None

    @property
    def cache_signature(self):
        signature=getattr(self.generator,'cache_signature',None)
        if callable(signature): signature=signature()
        result={'generator':signature,'recovery_policy':MEMORY_RECOVERY_POLICY,'input_reserve':INPUT_RESERVE,
            'reference_contract':MEMORY_REFERENCE_CONTRACT_VERSION,
            'validation_feedback_contract':MEMORY_VALIDATION_FEEDBACK_CONTRACT_VERSION,
            'scope_recovery_contract':'memory-scope-reference-guidance-v1'}
        if self.kind==MemoryKind.FACT:
            result['grounding_contract']='strict-fact-authority-state-v2'
            result['authority_recovery_contract']='fact-no-authority-guidance-v1'
            result['state_recovery_contract']='fact-state-grounding-guidance-v1'
        return result

    def _validation_feedback(self,error):
        feedback=build_feedback(error)
        if any(
                (item.get('code')=='invalid_candidate_scope'
                    and item.get('field_path','').endswith('.scope'))
                or (item.get('code')=='conflicting_memory_reference_fields'
                    and item.get('field_path','').endswith(
                        ('.scope.project_refs','.scope.project_ids')))
                for item in feedback.get('validation_errors',[])):
            feedback['scope_reference_guidance'] = (
                'Repair scope using only this request. scope.project_refs selects keys of '
                'memory_reference_catalog.projects; omit scope.project_ids when using refs, even empty. '
                'Legacy scope.project_ids uses exact catalog values, never guessed or historical IDs. '
                'Keep the original applicable scope; do not empty it merely to bypass errors. '
                'decision_thread_refs/decision_thread_ids belong at candidate top level, not inside scope, '
                'and require candidate evidence/window support. Empty project scope is legal only '
                'when originally global. Repair all rows and errors; preserve statements and evidence. '
                'All strict validation still applies.')
        if self.kind==MemoryKind.FACT:
            for item in feedback.get('validation_errors',[]):
                if (item.get('code') in {'unsupported_fact_source_authority','nonempty_memory_text_required'}
                        and item.get('allowed_scope')==[]
                        and item.get('field_path','').endswith(
                            ('.attributes.source_authority','.attributes.source_authority_ref'))):
                    item['recovery_guidance']='fact_no_authority_guidance'
                    feedback['fact_no_authority_guidance']=(
                        'No eligible authority exists for this supported row. Keep the row, original statement, '
                        'scope and evidence; never invent or borrow authority or emit empty placeholders. '
                        'If evidence only supports background, use task_effect=background and '
                        'omit source_authority/source_authority_ref; retain grounded state. '
                        'Repair all other errors; every other field still must pass strict validation.')
                if (item.get('code') in {'unsupported_fact_current_state','nonempty_memory_text_required'}
                        and item.get('field_path','').endswith('.attributes.current_state')):
                    item['recovery_guidance']='fact_state_grounding_guidance'
                    feedback['fact_state_grounding_guidance']=(
                        'Repair every reported row and error; keep each original statement, scope and evidence. '
                        'Retain grounded current_state. For a row already supported only as background, '
                        'omit unsupported optional current_state; never invent state or emit placeholders. '
                        'Do not change task_effect to background merely to bypass a state error. '
                        'Task-related current_state remains required and grounded in the allowed source text '
                        'or trusted metadata. With a decision authority, current_state must exactly equal '
                        'that authority decision, not another allowed text. All other fields still require strict validation.')
        return feedback

    @contextmanager
    def validation_diagnostics(self,root):
        with diagnostic_binding(self,root,'memory',str(self.kind)): yield

    def build(self, source: MemoryBuilderInput) -> tuple[MemoryCandidate, ...]:
        cutoff=validate_source(source)
        result={}
        for granularity in Granularity:
            if source.source_granularity is not None and granularity != source.source_granularity: continue
            entries=tuple(e for e in source.replay_entries if e.granularity==granularity)
            if source.target_window_ids: entries=tuple(e for e in entries if e.window_id in source.target_window_ids)
            if not entries: continue
            rows={}
            for prompt in _bounded_prompts(self.kind,source,entries,self.max_input_chars-len(MEMORY_SYSTEMS[self.kind])-INPUT_RESERVE):
                request_envelope=json.loads(prompt)
                catalog=request_envelope['memory_reference_catalog']
                excluded_rows=[]
                # Validate each fragment response before combining; invalid rows never disappear in deduplication.
                def validate(response):
                    excluded_rows.clear()
                    try: local_entries=_response_entries(prompt,response,entries)
                    except GeneratedOutputValidationError as error:
                        error.validation_errors=_validation_errors(response,self.kind,source,None,cutoff,catalog,
                            envelope=request_envelope,fragment_prompt=prompt,fragment_entries=entries)
                        raise
                    try: decoded=resolve_memory_references(response,catalog)
                    except GeneratedOutputValidationError as error:
                        error.validation_errors=_validation_errors(response,self.kind,source,local_entries,cutoff,
                            catalog,envelope=request_envelope,reference_errors=error.reference_errors)
                        raise
                    try: return validate_candidates(decoded,self.kind,source,local_entries,cutoff,
                        excluded_rows=excluded_rows)
                    except GeneratedOutputValidationError as error:
                        error.reference_errors=_reference_errors(decoded,source,local_entries,
                            raw=response,catalog=catalog)
                        _wire_reference_error(error,response,catalog)
                        error.validation_errors=_validation_errors(response,self.kind,source,local_entries,cutoff,
                            catalog,envelope=request_envelope,reference_errors=error.reference_errors)
                        raise
                def observe(original,response,result,attempt,context):
                    if not excluded_rows: return None
                    exclusions=[{**item,'row':deepcopy(response['candidates'][item['index']])}
                        for item in excluded_rows]
                    recorder=getattr(self._record_failure,'__self__',None)
                    if isinstance(recorder,FailureRecorder):
                        recorder.excluded(original,response,exclusions,context,attempt)
                    return {'excluded_rows':exclusions}
                candidates=validated_response(self.generator,MEMORY_SYSTEMS[self.kind],prompt,validate,
                    self._record_failure,self._validation_feedback,self.max_input_chars,stage='memory',kind=str(self.kind),
                    observe_success=observe if self.kind==MemoryKind.FACT else None)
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


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.memory.base')
del _preserve_public_identity
