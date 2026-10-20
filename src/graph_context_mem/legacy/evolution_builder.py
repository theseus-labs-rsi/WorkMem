"""Cutoff-safe, evidence-backed reconstruction with immutable version history."""
from dataclasses import dataclass, replace, asdict
from datetime import date
import hashlib
import json
from typing import Sequence
from copy import deepcopy
from contextlib import contextmanager
from graph_context_mem.legacy.evolution_recovery import (EvolutionValidationError, validated_response,
    build_feedback, row_validation, INPUT_RESERVE, RECOVERY_POLICY, diagnostic_binding)
from graph_context_mem.legacy.derived_models import ReplayEntry, ProjectEvolution, DecisionThread, WindowRelation
from graph_context_mem.providers.generation import TextGenerator, input_char_limit
from graph_context_mem.legacy.prompts import EVOLUTION_SYSTEM

EVOLUTION_INPUT_CONTRACT = 'evolution-current-window-owner-catalog-v2'
EVOLUTION_FEEDBACK_CONTRACT = 'evolution-full-validation-feedback-v1'
STATUSES = {'open', 'decided', 'implemented', 'revised', 'rejected', 'superseded'}
SEMANTIC_RELATIONS = {'continues','branches','merges','supplements','revises',
    'conflicts','depends_on','blocks','transitions','supports','contradicts','resolves'}

def ordered_union(*values):
    return tuple(dict.fromkeys(x for group in values for x in group))

def stable_id(kind, anchor, name):
    return kind + '-' + hashlib.sha256(json.dumps([anchor,name],ensure_ascii=False).encode()).hexdigest()[:24]

@dataclass(frozen=True, slots=True)
class DecisionUpdate:
    window_id: str
    evidence_node_ids: tuple[str, ...]
    available_from: str
    status: str
    options: tuple[str, ...] = ()
    discussion: str = ''
    decision: str | None = None
    execution: str | None = None
    outcome: str | None = None
    project_id: str | None = None

def next_decision_version(previous, update):
    if update.status not in STATUSES:
        raise ValueError('invalid decision status')
    if update.project_id is not None and previous.project_id and update.project_id!=previous.project_id:
        raise ValueError('cannot reassign an owned decision')
    candidate=replace(previous, project_id=previous.project_id if update.project_id is None else update.project_id,
        options=ordered_union(previous.options,update.options),
        discussion=update.discussion or previous.discussion,
        decision=update.decision if update.decision is not None else previous.decision,
        execution=update.execution if update.execution is not None else previous.execution,
        outcome=update.outcome if update.outcome is not None else previous.outcome,
        status=update.status,window_ids=ordered_union(previous.window_ids,(update.window_id,)),
        evidence_node_ids=ordered_union(previous.evidence_node_ids,update.evidence_node_ids),
        available_from=max(previous.available_from,update.available_from))
    return previous if candidate == previous else replace(candidate,version=previous.version+1)

@dataclass(frozen=True, slots=True)
class EvolutionState:
    projects: tuple[ProjectEvolution, ...] = ()
    decisions: tuple[DecisionThread, ...] = ()
    semantic_relations: tuple[WindowRelation, ...] = ()
    project_versions: tuple[ProjectEvolution, ...] = ()
    decision_versions: tuple[DecisionThread, ...] = ()

def _text(row,key,default='',nullable=False):
    value=row.get(key,default)
    if nullable and value is None: return None
    if not isinstance(value,str): raise EvolutionValidationError('invalid_string', 'invalid string: '+key, key, value)
    return value

def _strings(row,key):
    value=row.get(key,[])
    if not isinstance(value,list) or any(not isinstance(x,str) or not x for x in value):
        raise EvolutionValidationError('invalid_string_array', 'invalid string array: '+key, key, value)
    return tuple(dict.fromkeys(value))

def _latest(versions,key,cutoff):
    result={}
    for v in versions:
        if v.available_from <= cutoff and (getattr(v,key) not in result or result[getattr(v,key)].version < v.version):
            result[getattr(v,key)]=v
    return result

def sketch_project(project):
    """Compact identity and current state, never full historical versions."""
    return {k:getattr(project,k) for k in ('project_id','name','aliases','goal','current_state','version','window_ids','evidence_node_ids')}

def sketch_decision(decision):
    return {k:getattr(decision,k) for k in ('decision_id','project_id','question','status','decision','version','window_ids','evidence_node_ids')}

def _batches(rows, budget):
    """Pack complete facts within a window/project group; never cut a fact."""
    batch=[]
    size=0
    for row in rows:
        cost=len(json.dumps(asdict(row),ensure_ascii=False,separators=(',',':')))+1
        key=(row.window_id,row.project_ids)
        if batch and (key!=(batch[0].window_id,batch[0].project_ids) or size+cost>budget):
            yield batch
            batch=[]; size=0
        batch.append(row); size+=cost
    if batch: yield batch

def _bounded_prompts(payload, budget):
    """Render complete oversized source as numbered JSON text fragments.

    Offsets are in the original serialized source, so fragments reassemble exactly.
    Identity/provenance accompanies every fragment, without clipping source fields.
    """
    encode=lambda value: json.dumps(value,ensure_ascii=False,separators=(',',':'))
    source=encode(payload)
    if len(source)<=budget:
        yield source
        return
    header={'current_window_id':payload['current_window_id'],
        'entries':[{'entry_id':e['entry_id'],'window_id':e['window_id'],
        'evidence_node_ids':e['evidence_node_ids']} for e in payload['entries']],
        'project_catalog':[{'project_id':p['project_id']} for p in payload['project_catalog']],
        'decision_catalog':[{'decision_id':d['decision_id'],'project_id':d['project_id']} for d in payload['decision_catalog']],
        'known_windows':payload['known_windows'],'known_evidence':payload['known_evidence']}
    offset=0
    while offset<len(source):
        low=1; high=len(source)-offset; best=None
        while low<=high:
            length=(low+high)//2
            value=encode({**header,'source_fragment':{'format':'serialized-json',
                'offset':offset,'total_chars':len(source),'text':source[offset:offset+length]}})
            if len(value)<=budget: best=(length,value); low=length+1
            else: high=length-1
        if best is None: raise ValueError('evolution input budget too small for provenance header')
        yield best[1]
        offset+=best[0]


def _authenticate(response,envelope,entry):
    response=deepcopy(response)
    if not isinstance(response,dict): raise EvolutionValidationError.from_message('invalid evolution JSON')
    output={'projects':[],'decisions':[],'relations':[]}
    # Authenticate every response against its own supplied page,
    # before accumulation or any updates expand the allowed map.
    local_refs={}
    page_projects={p['project_id'] for p in envelope['project_catalog']}
    page_decisions={d['decision_id'] for d in envelope['decision_catalog']}
    for key in output:
        values=response.get(key,[])
        if not isinstance(values,list): raise EvolutionValidationError.from_message('invalid evolution array',key,values)
        for index,row in enumerate(values):
            with row_validation(key,index,row):
                if not isinstance(row,dict): raise EvolutionValidationError.from_message('invalid evolution object')
                ids=_strings(row,'evidence_node_ids')
                if not ids or not set(ids)<=set(envelope['known_evidence']):
                    raise EvolutionValidationError.from_message('unknown evidence outside response prompt')
                if _text(row,'window_id',entry.window_id) not in envelope['known_windows']:
                    raise EvolutionValidationError.from_message('unknown or future window outside response prompt')
                if key=='relations':
                    for endpoint in ('from_id','to_id'):
                        if _text(row,endpoint) not in envelope['known_windows']:
                            raise EvolutionValidationError.from_message('unknown or future window outside response prompt',endpoint,row.get(endpoint))
                    continue
                existing=_text(row,'existing_id')
                if existing and existing not in (page_projects if key=='projects' else page_decisions):
                    raise EvolutionValidationError.from_message('unknown existing ID outside response prompt')
                if key=='projects':
                    ref=_text(row,'local_ref')
                    if ref:
                        if ref in local_refs: raise EvolutionValidationError.from_message('duplicate response-local project reference')
                        local_refs[ref]=existing or stable_id('project',ids[0],_text(row,'name'))
                else:
                    ref=_text(row,'project_ref')
                    pid=_text(row,'project_id')
                    if ref:
                        if ref not in local_refs: raise EvolutionValidationError.from_message('unknown response-local project reference')
                        if pid and pid!=local_refs[ref]: raise EvolutionValidationError.from_message('conflicting project reference')
                        row['project_id']=local_refs[ref]
                    elif pid and pid not in page_projects:
                        raise EvolutionValidationError.from_message('unknown project ID outside response prompt')
        output[key].extend(values)
    return output

def _apply(output,entry,windows,evidence,ph,dh,relations,*,row_offsets=None):
    ph=list(ph); dh=list(dh); relations=list(relations)
    projects=_latest(ph,'project_id',entry.end_date)
    decisions=_latest(dh,'decision_id',entry.end_date)
    if not isinstance(output,dict): raise EvolutionValidationError.from_message('invalid evolution JSON')
    for kind in ('projects','decisions','relations'):
        proposed=output.get(kind,[])
        if not isinstance(proposed,list): raise EvolutionValidationError.from_message('invalid evolution array')
        for index,row in enumerate(proposed):
            with row_validation(kind,index-(row_offsets or {}).get(kind,0),row):
                if not isinstance(row,dict): raise EvolutionValidationError.from_message('invalid evolution object')
                ids=_strings(row,'evidence_node_ids')
                if not ids: raise EvolutionValidationError.from_message('evidence required')
                if not set(ids)<=evidence: raise EvolutionValidationError.from_message('unknown evidence')
                wid=_text(row,'window_id',entry.window_id)
                if wid not in windows: raise EvolutionValidationError.from_message('unknown or future window')
                for key in ('available_from','valid_from'):
                    if key in row and row[key]!=entry.available_from: raise EvolutionValidationError.from_message('model cannot assign time',key,row[key])
                if kind=='relations':
                    source=_text(row,'from_id'); target=_text(row,'to_id'); rel=_text(row,'relation_type')
                    if source not in windows or target not in windows: raise EvolutionValidationError.from_message('unknown or future window')
                    if rel not in SEMANTIC_RELATIONS: raise EvolutionValidationError.from_message('invalid semantic relation')
                    relation=WindowRelation(stable_id('relation',source,[target,rel,ids]),rel,source,target,'evolution',ids)
                    if relation not in relations: relations.append(relation)
                    continue
                existing=_text(row,'existing_id')
                if kind=='projects':
                    old=projects.get(existing)
                    if existing and old is None: raise EvolutionValidationError.from_message('unknown project ID')
                    name=_text(row,'name',old.name if old else '')
                    if not name: raise EvolutionValidationError.from_message('project name required')
                    pid=existing or stable_id('project',ids[0],name)
                    old=old or projects.get(pid)
                    new=ProjectEvolution(pid,name,ordered_union(old.aliases if old else (),_strings(row,'aliases')),
                        _text(row,'goal',old.goal if old else ''),_text(row,'current_state',old.current_state if old else ''),
                        ordered_union(old.actor_ids if old else (),_strings(row,'actor_ids')),
                        ordered_union(old.task_ids if old else (),_strings(row,'task_ids')),
                        ordered_union(old.window_ids if old else (),(wid,)),old.decision_thread_ids if old else (),
                        ordered_union(old.evidence_node_ids if old else (),ids),old.valid_from if old else entry.available_from,
                        None,max(old.available_from if old else '',entry.available_from),old.version if old else 1)
                    if old and new!=old: new=replace(new,version=old.version+1)
                    if new not in ph: ph.append(new)
                    projects[pid]=new
                else:
                    old=decisions.get(existing)
                    if existing and old is None: raise EvolutionValidationError.from_message('unknown decision ID')
                    question=_text(row,'question',old.question if old else '')
                    if not question: raise EvolutionValidationError.from_message('decision question required')
                    pid=_text(row,'project_id',old.project_id if old else '')
                    if pid and pid not in projects: raise EvolutionValidationError.from_message('unknown project ID')
                    did=existing or stable_id('decision',ids[0],[pid,question])
                    old=old or decisions.get(did)
                    status=_text(row,'status')
                    if status not in STATUSES: raise EvolutionValidationError.from_message('invalid decision status')
                    update=DecisionUpdate(wid,ids,entry.available_from,status,_strings(row,'options'),_text(row,'discussion'),
                        *(_text(row,k,None,True) for k in ('decision','execution','outcome')),project_id=pid)
                    if old:
                        if update.project_id is not None and old.project_id and update.project_id!=old.project_id:
                            raise EvolutionValidationError.from_message('cannot reassign an owned decision')
                        new=next_decision_version(old,update)
                    else: new=DecisionThread(did,pid,question,update.options,update.discussion,update.decision,update.execution,update.outcome,status,
                        (wid,),ids,entry.available_from,None,entry.available_from,1)
                    if new not in dh: dh.append(new)
                    decisions[did]=new
                    if pid:
                        project=projects[pid]
                        linked=replace(project,
                            decision_thread_ids=ordered_union(project.decision_thread_ids,(did,)),
                            window_ids=ordered_union(project.window_ids,new.window_ids),
                            evidence_node_ids=ordered_union(project.evidence_node_ids,new.evidence_node_ids),
                            available_from=max(project.available_from,new.available_from))
                        if linked!=project:
                            linked=replace(linked,version=project.version+1)
                            ph.append(linked); projects[pid]=linked
    return ph,dh,relations

def _validation_errors(response,envelope,entry,base):
    """Read independently checkable failures, without committing response rows.

    Only this request page and strictly valid project declarations supply IDs.
    Schema/business failures remain the strict validator's primary exception.
    """
    if not isinstance(response,dict): return []
    page_projects={p['project_id'] for p in envelope['project_catalog']}
    page_decisions={d['decision_id'] for d in envelope['decision_catalog']}
    windows=set(envelope['known_windows']); evidence=set(envelope['known_evidence'])
    local_refs={}
    project_rows=response.get('projects',[])
    if isinstance(project_rows,list):
        for row in project_rows:
            if not isinstance(row,dict): continue
            ref=row.get('local_ref','')
            if not isinstance(ref,str) or not ref or ref in local_refs: continue
            try:
                candidate=_authenticate({'projects':[row]},envelope,entry)
                _apply(candidate,entry,windows,evidence,*base)
            except EvolutionValidationError:
                continue
            existing=row.get('existing_id','')
            # The strict trial derives the canonical ID for new declarations.
            local_refs[ref]=existing or stable_id('project',row['evidence_node_ids'][0],row['name'])
    errors=[]; seen_refs=set()
    def add(message,kind,index,field,value,allowed):
        error=EvolutionValidationError.from_message(message)
        errors.append({'code':error.code,'field_path':f'{kind}[{index}].{field}',
            'bad_value':deepcopy(value),'allowed_scope':sorted(allowed)})
    for kind in ('projects','decisions','relations'):
        rows=response.get(kind,[])
        if not isinstance(rows,list): continue
        for index,row in enumerate(rows):
            if not isinstance(row,dict): continue
            ids=row.get('evidence_node_ids',[])
            if isinstance(ids,list) and all(isinstance(v,str) and v for v in ids):
                if not ids or not set(ids)<=evidence:
                    add('unknown evidence outside response prompt',kind,index,'evidence_node_ids',ids,evidence)
            wid=row.get('window_id',entry.window_id)
            if isinstance(wid,str) and wid not in windows:
                add('unknown or future window outside response prompt',kind,index,'window_id',wid,windows)
            if kind=='relations':
                for field in ('from_id','to_id'):
                    value=row.get(field,'')
                    if isinstance(value,str) and value not in windows:
                        add('unknown or future window outside response prompt',kind,index,field,value,windows)
                rel=row.get('relation_type','')
                if isinstance(rel,str) and rel not in SEMANTIC_RELATIONS:
                    add('invalid semantic relation',kind,index,'relation_type',rel,SEMANTIC_RELATIONS)
                continue
            existing=row.get('existing_id','')
            catalog=page_projects if kind=='projects' else page_decisions
            if isinstance(existing,str) and existing and existing not in catalog:
                add('unknown existing ID outside response prompt',kind,index,'existing_id',existing,catalog)
            if kind=='projects':
                ref=row.get('local_ref','')
                if isinstance(ref,str) and ref:
                    if ref in seen_refs:
                        add('duplicate response-local project reference',kind,index,'local_ref',ref,())
                    seen_refs.add(ref)
                continue
            ref=row.get('project_ref',''); pid=row.get('project_id','')
            if isinstance(ref,str) and ref and ref not in local_refs:
                add('unknown response-local project reference',kind,index,'project_ref',ref,local_refs)
            if isinstance(pid,str) and pid:
                if isinstance(ref,str) and ref in local_refs:
                    if pid!=local_refs[ref]:
                        add('conflicting project reference',kind,index,'project_id',pid,(local_refs[ref],))
                elif pid not in page_projects:
                    add('unknown project ID outside response prompt',kind,index,'project_id',pid,page_projects)
            status=row.get('status','')
            if isinstance(status,str) and status not in STATUSES:
                add('invalid decision status',kind,index,'status',status,STATUSES)
    return errors


class EvolutionBuilder:
    def __init__(self,generator:TextGenerator, *, max_input_chars=None):
        self.generator=generator
        self.max_input_chars=input_char_limit(generator,max_input_chars)
        if self.max_input_chars<512: raise ValueError('invalid prompt budget')
        self._record_failure=lambda *args: None

    @property
    def cache_signature(self):
        signature=getattr(self.generator,'cache_signature',None)
        if callable(signature): signature=signature()
        return {'generator':signature,'recovery_policy':RECOVERY_POLICY,'input_reserve':INPUT_RESERVE,
            'input_contract':EVOLUTION_INPUT_CONTRACT,
            'validation_feedback_contract':EVOLUTION_FEEDBACK_CONTRACT}

    @contextmanager
    def validation_diagnostics(self,root):
        with diagnostic_binding(self,root,'evolution'): yield

    def replay(self,entries:Sequence[ReplayEntry],previous:EvolutionState|None=None,
               window_relations:Sequence[WindowRelation]=()):
        previous=previous or EvolutionState()
        ph=list(previous.project_versions or previous.projects)
        dh=list(previous.decision_versions or previous.decisions)
        relations=list(previous.semantic_relations)
        rank={'fine':0,'base':1,'month':2,'quarter':3}
        # Validate the entire input before any model call, including later rows
        # that batching would otherwise hide behind a legitimate first row.
        for e in entries:
            for value in (e.start_date,e.end_date,e.available_from):
                if not isinstance(value,str): raise ValueError('invalid entry date')
                try: parsed=date.fromisoformat(value)
                except ValueError: raise ValueError('invalid entry date') from None
                if parsed.isoformat()!=value: raise ValueError('invalid entry date')
            if e.start_date>e.end_date: raise ValueError('invalid entry date range')
            if e.available_from>e.end_date: raise ValueError('future entry availability')
        rows=sorted(entries,key=lambda e:(e.end_date,rank[str(e.granularity)],e.window_id,e.entry_id))
        for batch in _batches(rows,max(1,self.max_input_chars-INPUT_RESERVE-4000)):
            entry=replace(batch[0],evidence_node_ids=ordered_union(*(e.evidence_node_ids for e in batch)),
                decision_thread_ids=ordered_union(*(e.decision_thread_ids for e in batch)))
            cutoff=entry.end_date
            if entry.available_from > cutoff: raise ValueError('future entry availability')
            eligible=[e for e in rows if e.end_date<=cutoff and e.available_from<=cutoff]
            windows={e.window_id for e in eligible}
            evidence={n for e in eligible for n in e.evidence_node_ids}
            projects=_latest(ph,'project_id',cutoff)
            decisions=_latest(dh,'decision_id',cutoff)
            for v in (*projects.values(),*decisions.values()):
                windows.update(v.window_ids); evidence.update(v.evidence_node_ids)
            predecessor_windows={r.to_id for r in window_relations
                if r.from_id==entry.window_id and r.to_id in windows
                and r.relation_type in {'follows','continues'}}
            text=' '.join(e.title+' '+e.narrative for e in batch)
            relevant={p.project_id for p in projects.values() if p.project_id in entry.project_ids
                or set(p.evidence_node_ids).intersection(entry.evidence_node_ids)
                or any(len(label)>3 and label in text for label in (p.name,*p.aliases))}
            selected_projects=[p for p in projects.values() if p.project_id in relevant]
            selected_decisions=[d for d in decisions.values() if d.project_id in relevant or d.decision_id in entry.decision_thread_ids
                or set(d.evidence_node_ids).intersection(entry.evidence_node_ids)
                or predecessor_windows.intersection(d.window_ids)]
            def make_payload(candidates):
                ps={v.project_id:v for v in candidates if isinstance(v,ProjectEvolution)}
                ds=[v for v in candidates if isinstance(v,DecisionThread)]
                # Close only this page's direct decision-owner dependencies from
                # the cutoff-visible state, before packing or fragmenting it.
                for decision in ds:
                    if not decision.project_id: continue
                    owner=projects.get(decision.project_id)
                    if owner is None: raise ValueError('unavailable decision owner in evolution catalog')
                    ps.setdefault(owner.project_id,owner)
                ws={entry.window_id}; ns=set(entry.evidence_node_ids)
                for v in (*ps.values(),*ds): ws.update(v.window_ids); ns.update(v.evidence_node_ids)
                return {'current_window_id':entry.window_id,'entries':[asdict(e) for e in batch],
                    'project_catalog':[sketch_project(p) for p in ps.values()],
                    'decision_catalog':[sketch_decision(d) for d in ds],
                    'topology':[asdict(r) for r in window_relations if r.from_id in ws and r.to_id in ws],
                    'known_windows':sorted(ws),'known_evidence':sorted(ns)}
            def encode(candidates):
                return json.dumps(make_payload(candidates),ensure_ascii=False,separators=(',',':'))
            pages=[]; page=[]
            for candidate in (*selected_projects,*selected_decisions):
                if len(encode([*page,candidate]))>self.max_input_chars-len(EVOLUTION_SYSTEM)-INPUT_RESERVE:
                    if page: pages.append(page); page=[]
                page.append(candidate)
            pages.append(page)
            output={'projects':[],'decisions':[],'relations':[]}
            base=(tuple(ph),tuple(dh),tuple(relations))
            for page in pages:
                for prompt in _bounded_prompts(make_payload(page),self.max_input_chars-len(EVOLUTION_SYSTEM)-INPUT_RESERVE):
                    envelope=json.loads(prompt)
                    def validate(response):
                        try:
                            candidate=_authenticate(response,envelope,entry)
                            combined={key:[*output[key],*candidate[key]] for key in output}
                            trial=_apply(combined,entry,windows,evidence,*base,
                                         row_offsets={key:len(output[key]) for key in output})
                        except EvolutionValidationError as error:
                            # Auxiliary diagnostics must never replace the original
                            # strict exception, including malformed JSON structures.
                            try:
                                error.validation_errors=_validation_errors(response,envelope,entry,base)
                                if error.allowed_scope is None:
                                    for diagnostic in error.validation_errors:
                                        if (diagnostic['code']==error.code
                                                and diagnostic['field_path']==error.field_path):
                                            error.allowed_scope=deepcopy(diagnostic['allowed_scope'])
                                            break
                            except Exception:
                                pass
                            raise
                        return combined,trial
                    output,(ph,dh,relations)=validated_response(
                        self.generator,EVOLUTION_SYSTEM,prompt,validate,
                        self._record_failure,build_feedback,self.max_input_chars)
        cutoff=max((e.end_date for e in rows),default='9999-12-31')
        visible_projects=_latest(ph,'project_id',cutoff)
        visible_decisions=_latest(dh,'decision_id',cutoff)
        visible_windows={e.window_id for e in rows if e.end_date<=cutoff and e.available_from<=cutoff}
        for v in (*visible_projects.values(),*visible_decisions.values()): visible_windows.update(v.window_ids)
        return EvolutionState(tuple(_latest(ph,'project_id',cutoff).values()),tuple(_latest(dh,'decision_id',cutoff).values()),
            tuple(r for r in relations if r.from_id in visible_windows and r.to_id in visible_windows),tuple(ph),tuple(dh))


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.evolution_builder')
del _preserve_public_identity
