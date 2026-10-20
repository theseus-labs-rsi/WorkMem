"""Resumable construction with window-local invalidation and atomic publication."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from dataclasses import asdict, replace
import json
import shutil
import fcntl
import os
from pathlib import Path
from typing import Sequence

from graph_context_mem.legacy.artifact_store import DerivedArtifactStore
from graph_context_mem.legacy.derived_models import BuildManifest, Granularity, ReplayEntry, ProjectEvolution, DecisionThread, WindowRelation, WindowSpec
from graph_context_mem.legacy.derived_index import DerivedCatalog, build_derived_index
from graph_context_mem.legacy.evolution_builder import EvolutionState
from graph_context_mem.legacy.index import GraphIndex
from graph_context_mem.legacy.memory.base import MemoryBuilderInput, CANDIDATE_CONTRACT_VERSION
from graph_context_mem.legacy.memory.models import MemoryCandidate, ReconcileState
from graph_context_mem.legacy.memory.reconciler import current_view
from graph_context_mem.legacy.memory.store import MemoryStore
from graph_context_mem.legacy.memory.quarantine import (COVERAGE_PATH, coverage_row, is_exhausted_memory_output,
    record_verified_quarantine, reuse_verified_quarantine, memory_construction_summary,
    has_quarantine_receipt, inherit_verified_quarantine, verify_quarantine_receipt)
from graph_context_mem.legacy.evolution_recovery import GeneratedOutputValidationError
from graph_context_mem.providers.generation import GenerationParseError
from graph_context_mem.legacy.prompts import PROMPT_VERSION, MEMORY_SYSTEMS, EVOLUTION_SYSTEM
from graph_context_mem.legacy.replay_builder import _digest, _atomic, ReplayStageCancellation
from graph_context_mem.storage.references import LOWER_REPLAY_POLICY, select_lower_replay, reference_provenance
from graph_context_mem.legacy.windowing import slice_graph, build_window_relations

STAGES=('plan_windows','build_replay','build_evolution','build_memory_candidates','reconcile_memory','build_indexes','validate_build','publish')
DOWNSTREAM_CHECKPOINT_POLICY='effective-input-checkpoints-and-results-v1'

def _result_fingerprint(replay, projects, decisions, relations, candidates, memory):
    """Bind index/publication reuse to actual effective objects, including quarter."""
    return _digest([[asdict(row) for row in rows] for rows in
        (replay,projects,decisions,relations,sorted(candidates,key=lambda c:c.candidate_id),memory.versions,memory.current)])

def _signature(component):
    signature=getattr(component,'cache_signature',None)
    if callable(signature): signature=signature()
    generator=getattr(component,'generator',None)
    if signature is None and generator is not None:
        signature=getattr(generator,'cache_signature',None)
        if callable(signature): signature=signature()
    return {'type':type(component).__module__+'.'+type(component).__qualname__,
            'signature':signature,'budget':getattr(component,'max_input_chars',None),
            'model':getattr(component,'model',getattr(getattr(component,'config',None),'model',None)),
            'endpoint':getattr(getattr(component,'config',None),'base_url',None)}

def _latest(rows, key, cutoff):
    result={}
    for row in rows:
        if row.available_from<=cutoff and row.valid_from<=cutoff:
            old=result.get(getattr(row,key))
            if old is None or (row.available_from,row.version)>(old.available_from,old.version): result[getattr(row,key)]=row
    return result

def _merge_versions(previous, rebuilt, key, *, authoritative=False):
    """Retain audit history and allocate collision-free object revisions."""
    history=list(previous); result=[]
    for row in rebuilt:
        peers=[p for p in history if getattr(p,key)==getattr(row,key)]
        if authoritative:
            eligible=[p for p in peers if p.available_from<=row.available_from]
            latest=max(eligible,key=lambda p:(p.available_from,p.version),default=None)
            # Reusing an identical old body cannot reactivate it when a later
            # eligible withdrawal shadows that revision at this timestamp.
            identical=latest if latest and replace(latest,version=1)==replace(row,version=1) else None
        else:
            identical=next((p for p in peers if replace(p,version=1)==replace(row,version=1)),None)
        revised=identical or replace(row,version=max((p.version for p in peers),default=0)+1)
        if identical is None: history.append(revised)
        result.append(revised)
    return tuple(history),tuple(result)

def _affected_dependencies(*, parent, windows, old_windows, changed, removed,
                           node_fingerprints, topology_fingerprints, old_active,
                           active, old_projects, windowing_config):
    """Resolve source changes and structural window support to canonical IDs.

    Appending evidence to a shared quarter does not itself change an unaffected
    project's support. Changed boundaries/configuration and removed windows do.
    """
    old_nodes=parent.provenance.get('node_fingerprints',{}) if parent else {}
    nodes={n for n in set(old_nodes)|set(node_fingerprints) if old_nodes.get(n)!=node_fingerprints.get(n)}
    old_topology=parent.provenance.get('topology_fingerprints',{}) if parent else {}
    nodes.update(n for w in windows if w.window_id in changed and w.window_id in old_topology and old_topology[w.window_id]!=topology_fingerprints[w.window_id] for n in w.node_ids)
    old_specs={w.window_id:w for w in old_windows}
    structural=set(removed)
    for w in windows:
        old=old_specs.get(w.window_id)
        if old and replace(old,node_ids=())!=replace(w,node_ids=()): structural.add(w.window_id)
    if parent and parent.provenance.get('windowing_config',windowing_config)!=windowing_config:
        structural.update(changed&set(old_specs))
    old_rows={e.entry_id:e for e in old_active}; new_rows={e.entry_id:e for e in active}
    for entry_id in set(old_rows)|set(new_rows):
        old=old_rows.get(entry_id); new=new_rows.get(entry_id)
        if old and new and replace(old,version=1)==replace(new,version=1): continue
        nodes.update(n for e in (old,new) if e for n in e.evidence_node_ids)
    projects={p.project_id for p in old_projects if set(p.evidence_node_ids)&nodes or set(p.window_ids)&structural}
    return nodes,projects,structural

def _entry_affected(entry, projects, nodes, structural, old_projects):
    return bool(entry.window_id in structural or set(entry.evidence_node_ids)&nodes or
        any(p.project_id in projects and set(p.evidence_node_ids)&set(entry.evidence_node_ids) for p in old_projects))

def _project_replay_history(entries, project, decisions, cutoff):
    """Keep complete eligible project history and all Evolution support."""
    evidence=set(project.evidence_node_ids)
    for decision in decisions: evidence.update(decision.evidence_node_ids)
    return tuple(e for e in entries if e.end_date<=cutoff and e.available_from<=cutoff
        and (project.project_id in e.project_ids or evidence.intersection(e.evidence_node_ids)))

class ConstructionPipeline:
    def __init__(self, *, graph, graph_fingerprint, store, planner, replay_builder,
                 evolution_builder, memory_builders:Sequence, reconciler, embedding_provider,
                 workers=1, feedback_root=None, data_source_id=None):
        if workers<1: raise ValueError('workers must be positive')
        self.graph=graph; self.graph_fingerprint=graph_fingerprint; self.store=store
        self.planner=planner; self.replay_builder=replay_builder; self.evolution_builder=evolution_builder
        self.memory_builders=tuple(memory_builders); self.reconciler=reconciler
        self.embedding_provider=embedding_provider; self.workers=workers
        self.feedback_root=feedback_root; self.data_source_id=data_source_id
        self._candidate_checkpoint_contract=None

    def candidate_checkpoint_key(self, source):
        """Expose this run's exact candidate path key to offline coverage proofs."""
        if self._candidate_checkpoint_contract is None: raise ValueError('Candidate checkpoint contract is not bound to a run')
        return _digest([asdict(source),*self._candidate_checkpoint_contract])

    def status(self):
        current=self.store.load_current_manifest()
        path=self.store.root/'status.json'
        progress=json.loads(path.read_text()) if path.exists() else {'status':'idle','stage':None,'completed':0,'total':0}
        return {**progress,'current_build_id':current.build_id if current else None}

    def _progress(self, build_id, stage, completed=0, total=0, status='running'):
        _atomic(self.store.root/'status.json',dict(build_id=build_id,stage=stage,completed=completed,total=total,status=status))

    def _rows(self, build, path, kind):
        return tuple(self.store.read_jsonl(build,path,kind)) if build and (build/path).exists() else ()

    def _replay_state(self, previous, parent):
        """Audit rows allocate revisions; only the authoritative set is reused."""
        history=self._rows(previous,'replay.jsonl',ReplayEntry)
        if previous is None: return history,()
        if (previous/'replay_active.jsonl').exists(): return history,self._rows(previous,'replay_active.jsonl',ReplayEntry)
        # Compatibility with builds published before the active-set artifact.
        catalog=DerivedCatalog.load(previous/parent.files['derived_catalog'])
        keys={(row['object_id'],row['version']) for row in catalog.items.values() if row['lane'].startswith('replay:')}
        latest={}
        for row in history:
            if (row.entry_id,row.version) in keys and (row.entry_id not in latest or row.version>latest[row.entry_id].version): latest[row.entry_id]=row
        return history,tuple(latest.values())

    def _construction_build(self, identity, parent, force):
        from uuid import uuid4
        build_id='build-'+_digest([identity,parent.build_id if parent else None])[:32]
        build=self.store.builds/build_id
        if force or (build/'manifest.json').exists():
            build_id+='-'+uuid4().hex[:12]; build=self.store.builds/build_id
        if not build.exists(): build=self.store.begin_build(build_id)
        self.store._build(build,writable=True)
        return build_id,build

    def run(self, start_date, end_date, *, force=False):
        self.store.root.mkdir(parents=True,exist_ok=True)
        path=self.store.root/'.construction.lock'
        descriptor=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        try:
            fcntl.flock(descriptor,fcntl.LOCK_EX)
            from graph_context_mem.legacy.feedback import merge_feedback_graph
            base_graph=self.graph
            self.graph=merge_feedback_graph(base_graph,self.feedback_root,self.data_source_id,end_date=end_date)
            try: return self._run(start_date,end_date,force=force)
            finally: self.graph=base_graph
        finally:
            fcntl.flock(descriptor,fcntl.LOCK_UN); os.close(descriptor)

    def _run(self, start_date, end_date, *, force=False):
        windows=self.planner.plan(self.graph,start_date,end_date)
        slices={w.window_id:slice_graph(self.graph,w) for w in windows}
        signatures={'replay':self.replay_builder.cache_signature,'evolution':_signature(self.evolution_builder),
            'candidate_contract':CANDIDATE_CONTRACT_VERSION,
            'memory':[_signature(b) for b in self.memory_builders],'reconciler':_signature(self.reconciler),
            'embedding':_signature(self.embedding_provider),'prompts':[PROMPT_VERSION,EVOLUTION_SYSTEM,MEMORY_SYSTEMS]}
        # Freeze once before any tracked builder callback. Construction and its
        # coverage observer must use the same contract even if a live component
        # later mutates its signature or a global prompt mapping changes.
        self._candidate_checkpoint_contract=json.loads(json.dumps([
            signatures['candidate_contract'],signatures['memory'],signatures['prompts'][2]]))
        fingerprints={w.window_id:_digest([asdict(slices[w.window_id]),signatures['replay'],asdict(self.planner.config)]) for w in windows}
        node_fingerprints={n:_digest(asdict(node)) for n,node in self.graph.nodes.items()}
        topology_fingerprints={w.window_id:_digest([asdict(e) for e in slices[w.window_id].edges]+[asdict(c) for c in slices[w.window_id].channels]) for w in windows}
        overlay_fingerprint=_digest([self.data_source_id, {n:value for n,value in node_fingerprints.items() if self.graph.nodes[n].node_type=='agent_evidence'}])
        source_fingerprints=dict(fingerprints)
        input_identity=_digest([start_date,end_date,self.graph_fingerprint,source_fingerprints,signatures,overlay_fingerprint,LOWER_REPLAY_POLICY,DOWNSTREAM_CHECKPOINT_POLICY])
        identity=input_identity
        parent=self.store.load_current_manifest()
        policy_parent=bool(parent and ('memory_extraction_coverage' in parent.files or
            'memory_extraction' in parent.provenance))
        if policy_parent and ('memory_extraction_coverage' not in parent.files or
                'memory_extraction' not in parent.provenance):
            raise ValueError('Published Memory extraction coverage contract is incomplete')
        old_signatures=parent.provenance.get('signatures',{}) if parent else {}
        evolution_changed=bool(parent and (old_signatures.get('evolution')!=signatures['evolution'] or old_signatures.get('prompts',[None,None])[1]!=EVOLUTION_SYSTEM))
        memory_changed=bool(parent and (old_signatures.get('candidate_contract')!=CANDIDATE_CONTRACT_VERSION or old_signatures.get('memory')!=signatures['memory'] or old_signatures.get('prompts',[None,None,None])[2]!=MEMORY_SYSTEMS))
        reconcile_changed=bool(parent and (old_signatures.get('reconciler')!=signatures['reconciler'] or old_signatures.get('embedding')!=signatures['embedding']))
        previous=self.store.builds/parent.build_id if parent else None
        old_replay,old_active=self._replay_state(previous,parent)
        if parent and parent.provenance.get('construction_input_fingerprint')==input_identity and not force:
            expected={w.window_id:reference_provenance(slices[w.window_id],select_lower_replay(w,old_active)) for w in windows}
            stored_memory=MemoryStore(self.store).load_build(previous)
            results=_result_fingerprint(old_active,self._rows(previous,'projects.jsonl',ProjectEvolution),
                self._rows(previous,'decisions.jsonl',DecisionThread),self._rows(previous,'semantic_relations.jsonl',WindowRelation),
                MemoryStore(self.store).load_candidates(previous),stored_memory)
            if (parent.provenance.get('replay_reference_dependencies')==expected
                    and parent.provenance.get('construction_result_fingerprint')==results
                    and parent.provenance.get('construction_fingerprint')==_digest([input_identity,expected,results])):
                if 'memory_extraction_coverage' in parent.files:
                    coverage=self.store.read_jsonl(previous,parent.files['memory_extraction_coverage'])
                    if memory_construction_summary(coverage)!=parent.provenance.get('memory_extraction'):
                        raise ValueError('Published Memory extraction coverage mismatch')
                    expected={str(b.kind) for b in self.memory_builders if hasattr(b,'kind')}
                    if expected:
                        checkpoints={path.stem:path for path in (previous/'checkpoints/memory').glob('*.jsonl')
                            if not path.name.endswith('.coverage.jsonl')}
                        if {row['checkpoint_key'] for row in coverage}!=set(checkpoints):
                            raise ValueError('Published Memory extraction coverage groups are incomplete')
                        for key in checkpoints:
                            group=[row for row in coverage if row['checkpoint_key']==key]
                            recorded=self.store.read_jsonl(previous,'checkpoints/memory/'+key+'.coverage.jsonl')
                            output=self._rows(previous,'checkpoints/memory/'+key+'.jsonl',MemoryCandidate)
                            if (len(group)!=len(expected) or {row['kind'] for row in group}!=expected
                                    or sorted(group,key=lambda row:row['kind'])!=sorted(recorded,key=lambda row:row['kind'])
                                    or any(row['candidate_count']!=sum(str(c.kind)==row['kind'] for c in output) for row in group)):
                                raise ValueError('Published Memory extraction coverage checkpoint mismatch')
                    for row in coverage:
                        if row['status']=='quarantined':
                            verify_quarantine_receipt(previous,row['checkpoint_key'],row['kind'],
                                source_input_digest=row['input_digest'])
                return parent
        build_id,build=self._construction_build(input_identity,parent,force)
        old_fingerprints=parent.provenance.get('window_fingerprints',{}) if parent else {}
        old_source_fingerprints=parent.provenance.get('replay_source_fingerprints',{}) if parent else {}
        old_reference_dependencies=parent.provenance.get('replay_reference_dependencies',{}) if parent else {}
        changed={w.window_id for w in windows if force or old_source_fingerprints.get(w.window_id)!=source_fingerprints[w.window_id]}
        removed=set(old_fingerprints)-set(fingerprints)
        old_active_by_window={}
        for row in old_active: old_active_by_window.setdefault(row.window_id,[]).append(row)
        old_latest={}
        for row in old_replay:
            if row.entry_id not in old_latest or row.version>old_latest[row.entry_id].version: old_latest[row.entry_id]=row
        try:
            private=build/'private'
            private.mkdir(mode=0o700,exist_ok=True)
            if private.is_symlink(): raise OSError('Private construction path cannot be a symlink')
            os.chmod(private,0o700)
            if previous and not force and (previous/'replay-cache').exists():
                shutil.copytree(previous/'replay-cache',build/'replay-cache',dirs_exist_ok=True)
            self._progress(build_id,STAGES[0],len(windows),len(windows))
            self.store.write_jsonl(build,'windows.jsonl',windows)
            relations=build_window_relations(windows)
            self.store.write_jsonl(build,'window_relations.jsonl',relations)
            self._progress(build_id,STAGES[1],0,len(windows))
            active=[]; done=0
            reference_dependencies={}
            cancellation=ReplayStageCancellation()
            def replay_rows(window, references):
                path='checkpoints/replay/'+window.window_id+'.jsonl'
                dependency_path=build/('checkpoints/replay/'+window.window_id+'.dependencies.json')
                dependency={'fingerprint':fingerprints[window.window_id],'lower_level_replay':reference_dependencies[window.window_id]}
                try:
                    if (build/path).exists() and json.loads(dependency_path.read_text())==json.loads(json.dumps(dependency)):
                        return self._rows(build,path,ReplayEntry)
                except (OSError,ValueError,TypeError): pass
                if window.window_id not in changed:
                    rows=tuple(old_active_by_window.get(window.window_id,()))
                else:
                    rows=self.replay_builder.build_window(slices[window.window_id],build/'replay-cache',lower_level_replay=references)
                    adjusted=[]
                    for e in rows:
                        old=old_latest.get(e.entry_id)
                        adjusted.append(replace(e,version=old.version if old and replace(old,version=1)==replace(e,version=1) else old.version+1 if old else 1))
                    rows=tuple(adjusted)
                self.store.write_jsonl(build,path,rows)
                _atomic(dependency_path,dependency)
                return rows
            def replay(window, references):
                try:
                    cancellation.admit()
                    return replay_rows(window,references)
                except Exception as error:
                    # Set cancellation in the worker before it can take queued work.
                    cancellation.cancel(error)
                    raise
            # Layer barriers let higher layers reuse evidence extraction cached by fine.
            diagnostics=getattr(self.replay_builder,'validation_diagnostics',None)
            binding=getattr(self.replay_builder,'generation_cancellation',None)
            # One shared recorder for the entire stage; request context belongs
            # to each call, never to a per-window mutation of the shared builder.
            with (diagnostics(build/'private'/'replay-validation') if diagnostics else nullcontext()), \
                 (binding(cancellation) if binding else nullcontext()):
                for kind in Granularity:
                    group=[w for w in windows if w.granularity==kind]
                    snapshot=tuple(active)
                    lower={w.window_id:select_lower_replay(w,snapshot) for w in group}
                    for window in group:
                        dependency=reference_provenance(slices[window.window_id],lower[window.window_id])
                        reference_dependencies[window.window_id]=dependency
                        fingerprints[window.window_id]=_digest([source_fingerprints[window.window_id],dependency])
                        if old_reference_dependencies.get(window.window_id)!=dependency: changed.add(window.window_id)
                    with ThreadPoolExecutor(max_workers=self.workers) as pool:
                        futures=[pool.submit(replay,window,lower[window.window_id]) for window in group]
                        results={}
                        try:
                            for future in as_completed(futures): results[future]=future.result()
                        except Exception as error:
                            cancellation.cancel(error)
                            for future in futures: future.cancel()
                            # A cancelled sibling may be observed first; the worker
                            # already retained the actual first terminal failure.
                            raise cancellation.error
                        # Completion order must not affect IDs, versions or progress.
                        for future in futures:
                            rows=results[future]
                            active.extend(rows); done+=1; self._progress(build_id,STAGES[1],done,len(windows))
            history={(e.entry_id,e.version):e for e in old_replay}
            history.update({(e.entry_id,e.version):e for e in active})
            self.store.write_jsonl(build,'replay.jsonl',history.values())
            self.store.write_jsonl(build,'replay_active.jsonl',active)
            old_projects=self._rows(previous,'projects.jsonl',ProjectEvolution)
            old_decisions=self._rows(previous,'decisions.jsonl',DecisionThread)
            affected_nodes,affected_projects,structural=_affected_dependencies(parent=parent,windows=windows,
                old_windows=self._rows(previous,'windows.jsonl',WindowSpec),changed=changed,removed=removed,
                node_fingerprints=node_fingerprints,topology_fingerprints=topology_fingerprints,old_active=old_active,
                active=active,old_projects=old_projects,windowing_config=asdict(self.planner.config))
            if force or evolution_changed or memory_changed or parent and old_signatures.get('replay')!=signatures['replay']:
                affected_projects.update(p.project_id for p in old_projects)
                affected_nodes.update(n for e in (*active,*old_replay) for n in e.evidence_node_ids)
            affected_projects.update(d.project_id for d in old_decisions if set(d.evidence_node_ids)&affected_nodes or set(d.window_ids)&structural)
            changed_dates=[w.end_date for w in windows if w.window_id in changed]+[e.end_date for e in old_replay if e.window_id in removed]
            cutoff=min(changed_dates) if changed_dates else end_date
            if force or evolution_changed or memory_changed: cutoff=start_date
            evolution_rebuild=bool(changed or removed or evolution_changed or force)
            def retain(row): return not evolution_rebuild or row.project_id not in affected_projects or row.available_from<cutoff
            ph=tuple(p for p in old_projects if retain(p)); dh=tuple(d for d in old_decisions if retain(d))
            semantic=self._rows(previous,'semantic_relations.jsonl',WindowRelation)
            semantic=tuple(r for r in semantic if not ({r.from_id,r.to_id}&(changed|removed)))
            state=EvolutionState(projects=tuple(_latest(ph,'project_id',cutoff).values()),decisions=tuple(_latest(dh,'decision_id',cutoff).values()),project_versions=ph,decision_versions=dh,semantic_relations=semantic)
            chronological=sorted(active,key=lambda e:(e.end_date,list(Granularity).index(e.granularity),e.window_id,e.entry_id))
            suffix=[e for e in chronological if (changed or removed or evolution_changed or force) and e.end_date>=cutoff and _entry_affected(e,affected_projects,affected_nodes,structural,old_projects)]
            evolution_groups={}
            for e in suffix: evolution_groups.setdefault((e.end_date,e.granularity,e.window_id),[]).append(e)
            self._progress(build_id,STAGES[2],0,len(evolution_groups))
            for i,entries in enumerate(evolution_groups.values()):
                dependency=_digest([[asdict(e) for e in entries],asdict(state),
                    [asdict(r) for r in relations],signatures['evolution'],EVOLUTION_SYSTEM])
                path='checkpoints/evolution/'+str(i)+'-'+dependency+'.jsonl'
                if (build/path).exists(): state=self._rows(build,path,EvolutionState)[0]
                else:
                    diagnostics=getattr(self.evolution_builder,'validation_diagnostics',None)
                    with diagnostics(build/'private'/'evolution-validation') if diagnostics else nullcontext():
                        state=self.evolution_builder.replay(tuple(entries),state,window_relations=relations)
                    self.store.write_jsonl(build,path,(state,))
                self._progress(build_id,STAGES[2],i+1,len(evolution_groups))
            old_project_ids={p.project_id for p in old_projects}
            affected_projects.update(p.project_id for p in state.project_versions if p.project_id not in old_project_ids or set(p.evidence_node_ids)&affected_nodes or set(p.window_ids)&structural)
            old_project_history=self._rows(previous,'project_history.jsonl',ProjectEvolution) or old_projects
            old_decision_history=self._rows(previous,'decision_history.jsonl',DecisionThread) or old_decisions
            project_history,rebuilt_projects=_merge_versions(old_project_history,state.project_versions,'project_id')
            decision_history,rebuilt_decisions=_merge_versions(old_decision_history,state.decision_versions,'decision_id')
            # Old invalidated suffix stays auditable, but is not candidate input.
            state=replace(state,project_versions=rebuilt_projects,decision_versions=rebuilt_decisions)
            final_cutoff=max((e.end_date for e in chronological),default=end_date)
            state=replace(state,projects=tuple(_latest(rebuilt_projects,'project_id',final_cutoff).values()),decisions=tuple(_latest(rebuilt_decisions,'decision_id',final_cutoff).values()))
            self.store.write_jsonl(build,'projects.jsonl',rebuilt_projects)
            self.store.write_jsonl(build,'decisions.jsonl',rebuilt_decisions)
            self.store.write_jsonl(build,'project_history.jsonl',project_history)
            self.store.write_jsonl(build,'decision_history.jsonl',decision_history)
            self.store.write_jsonl(build,'semantic_relations.jsonl',state.semantic_relations)
            old_candidates=MemoryStore(self.store).load_candidates(previous) if previous else ()
            def invalid_candidate(c):
                project_hit=bool(set(c.scope.project_ids)&affected_projects) or any(p.project_id in affected_projects and set(p.evidence_node_ids)&set(c.evidence_node_ids) for p in old_projects)
                return bool(set(c.source_window_ids)&structural or set(c.evidence_node_ids)&affected_nodes) or project_hit and c.available_from>=cutoff
            candidates=[c for c in old_candidates if not invalid_candidate(c)]
            # A legacy manifest proves no per-job outcomes. On an incremental
            # publication, account its Memory jobs once under the current policy.
            # Replace their proposals together; never retain old proposals beside
            # regenerated or quarantined replacements. Upstream reuse is unchanged.
            if previous and not policy_parent: candidates=[]
            groups={}
            # Retain unchanged historical extraction accounting with the same
            # candidate invalidation boundary; no private diagnostic is public.
            coverage=[]
            if previous and 'memory_extraction_coverage' in parent.files:
                prior_coverage=self.store.read_jsonl(previous,parent.files['memory_extraction_coverage'])
                if memory_construction_summary(prior_coverage)!=parent.provenance['memory_extraction']:
                    raise ValueError('Published Memory extraction coverage mismatch')
            else: prior_coverage=[]
            for e in chronological:
                for p in _latest(state.project_versions,'project_id',e.end_date).values():
                    if set(p.evidence_node_ids)&set(e.evidence_node_ids): groups.setdefault((p.project_id,e.granularity,e.end_date),[]).append(e)
            self._progress(build_id,STAGES[3],0,len(groups))
            for i,((project_id,kind,day),entries) in enumerate(sorted(groups.items(),key=lambda x:(x[0][2],str(x[0][1]),x[0][0]))):
                project=_latest(state.project_versions,'project_id',day)[project_id]
                decisions=tuple(d for d in _latest(state.decision_versions,'decision_id',day).values() if d.project_id==project_id)
                eligible=_project_replay_history(chronological,project,decisions,day)
                evidence={n for e in eligible for n in e.evidence_node_ids}
                # Only explicit source metadata; never elevate Agent completion.
                metadata={n:self.graph.nodes[n].raw['evidence_metadata'] for n in evidence if n in self.graph.nodes and isinstance(self.graph.nodes[n].raw.get('evidence_metadata'),dict)}
                targets=tuple(dict.fromkeys(e.window_id for e in entries))
                source=MemoryBuilderInput(project,decisions,eligible,tuple(sorted(evidence)),metadata,(),day,kind,targets)
                dependency=self.candidate_checkpoint_key(source)
                path='checkpoints/memory/'+dependency+'.jsonl'
                coverage_path='checkpoints/memory/'+dependency+'.coverage.jsonl'
                def verify_group_coverage(group_coverage, rows):
                    expected={str(b.kind) for b in self.memory_builders if hasattr(b,'kind')}
                    if ({r['kind'] for r in group_coverage}!=expected or len(group_coverage)!=len(expected)):
                        raise ValueError('Memory group coverage is incomplete')
                    for row in group_coverage:
                        expected_row=coverage_row(source,dependency,row['kind'],row['status'],
                            sum(str(c.kind)==row['kind'] for c in rows))
                        if row!=expected_row: raise ValueError('Memory group coverage dependency/count mismatch')
                    memory_construction_summary(group_coverage)
                if policy_parent and (project_id not in affected_projects or
                        day<cutoff and all(e.window_id not in changed for e in entries)):
                    inherited=[row for row in prior_coverage if row['checkpoint_key']==dependency]
                    if not (previous/path).exists():
                        raise ValueError('Inherited Memory coverage has no candidate checkpoint')
                    inherited_candidates=self._rows(previous,path,MemoryCandidate)
                    verify_group_coverage(inherited,inherited_candidates)
                    retained_by_id={c.candidate_id:c for c in candidates}
                    if any(retained_by_id.get(c.candidate_id)!=c for c in inherited_candidates):
                        raise ValueError('Inherited Memory coverage candidates differ from retained output')
                    for row in inherited:
                        if row['status']=='quarantined':
                            builder=next(b for b in self.memory_builders if str(getattr(b,'kind',None))==row['kind'])
                            inherit_verified_quarantine(previous,build,dependency,builder,source)
                    self.store.write_jsonl(build,path,inherited_candidates)
                    self.store.write_jsonl(build,coverage_path,inherited)
                    coverage.extend(inherited)
                    continue
                existing=self._rows(build,path,MemoryCandidate) if (build/path).exists() else None
                if existing is not None:
                    if (build/coverage_path).exists():
                        group_coverage=self.store.read_jsonl(build,coverage_path)
                        verify_group_coverage(group_coverage,existing)
                        for row in group_coverage:
                            builder=next(b for b in self.memory_builders if str(getattr(b,'kind',None))==row['kind'])
                            if row['status']=='quarantined' and not reuse_verified_quarantine(build,dependency,builder,source):
                                raise ValueError('Memory quarantine checkpoint has no verified receipt')
                    else:
                        if any(has_quarantine_receipt(build,dependency,b.kind) or
                                (build/('checkpoints/memory-jobs/'+dependency+'-'+str(b.kind)+'.jsonl.coverage.jsonl')).exists()
                                for b in self.memory_builders if hasattr(b,'kind')):
                            raise ValueError('Memory group coverage is missing from a policy checkpoint')
                        # Existing strict completed group checkpoints necessarily
                        # contain only successes; empty output is still success.
                        group_coverage=[coverage_row(source,dependency,b.kind,'succeeded',
                            sum(c.kind==b.kind for c in existing)) for b in self.memory_builders if hasattr(b,'kind')]
                        self.store.write_jsonl(build,coverage_path,group_coverage)
                    memory_construction_summary(group_coverage)
                    coverage.extend(group_coverage); candidates.extend(existing); continue
                memory_rows=[]
                group_coverage=[]
                for builder in self.memory_builders:
                    job_kind=getattr(builder,'kind',None)
                    job_path='checkpoints/memory-jobs/'+dependency+'-'+str(job_kind)+'.jsonl'
                    metadata_path=job_path+'.coverage.jsonl'
                    if job_kind is not None and (build/metadata_path).exists():
                        job_coverage=self.store.read_jsonl(build,metadata_path)
                        rows=self._rows(build,job_path,MemoryCandidate)
                        if len(job_coverage)!=1 or job_coverage[0]!=coverage_row(source,dependency,job_kind,'succeeded',len(rows)):
                            raise ValueError('Memory job checkpoint dependency mismatch')
                        status='succeeded'
                    elif job_kind is not None and reuse_verified_quarantine(build,dependency,builder,source):
                        rows=(); status='quarantined'
                    else:
                        diagnostics=getattr(builder,'validation_diagnostics',None)
                        try:
                            with diagnostics(build/'private'/'memory-validation') if diagnostics else nullcontext():
                                rows=tuple(builder.build(source))
                        except (GeneratedOutputValidationError,GenerationParseError) as error:
                            if not is_exhausted_memory_output(error): raise
                            record_verified_quarantine(error,source,dependency,builder,build=build)
                            rows=(); status='quarantined'
                        else:
                            status='succeeded'
                            if job_kind is not None:
                                self.store.write_jsonl(build,job_path,rows)
                                self.store.write_jsonl(build,metadata_path,
                                    [coverage_row(source,dependency,job_kind,status,len(rows))])
                    memory_rows.extend(rows)
                    if job_kind is not None:
                        group_coverage.append(coverage_row(source,dependency,job_kind,status,len(rows)))
                rows=tuple(memory_rows)
                allowed=set(targets)
                if any(c.source_granularity!=kind or not set(c.source_window_ids)<=allowed or c.available_from>day for c in rows): raise ValueError('candidate outside claimed layer/cutoff')
                self.store.write_jsonl(build,coverage_path,group_coverage)
                self.store.write_jsonl(build,path,rows); candidates.extend(rows)
                coverage.extend(group_coverage)
                self._progress(build_id,STAGES[3],i+1,len(groups))
            candidates=tuple({c.candidate_id:c for c in candidates}.values())
            self._progress(build_id,STAGES[4])
            prior_memory=MemoryStore(self.store).load_build(previous) if previous else None
            old_by_id={c.candidate_id:c for c in old_candidates}
            retained={c.candidate_id for c in candidates if old_by_id.get(c.candidate_id)==c}
            if reconcile_changed or force: retained=set()
            versions=list(prior_memory.versions if prior_memory else ())
            reprocess=set()
            if prior_memory:
                for m in prior_memory.versions:
                    if m.lifecycle not in {'active','uncertain'}: continue
                    if not set((*m.support_candidate_ids,*m.contradiction_candidate_ids))<=retained:
                        # Still-valid later candidates must rebuild the affected
                        # canonical chronology after a withdrawn earlier support.
                        reprocess.update((*m.support_candidate_ids,*m.contradiction_candidate_ids))
                        versions.append(replace(m,lifecycle='superseded',available_from=max(cutoff,m.available_from),version=max(v.version for v in versions if v.memory_id==m.memory_id)+1))
            if hasattr(self.reconciler,'reset_ledger'): self.reconciler.reset_ledger()
            new_candidates=tuple(c for c in candidates if c.candidate_id not in retained or c.candidate_id in reprocess)
            prior_candidates=tuple(c for c in candidates if c.candidate_id in retained)
            safe_versions=tuple(v for v in (prior_memory.versions if prior_memory else ()) if set((*v.support_candidate_ids,*v.contradiction_candidate_ids))<=retained)
            ordered_candidates=sorted(new_candidates,key=lambda c:(c.available_from,c.candidate_id))
            dependency=_digest([[asdict(v) for v in versions],[asdict(v) for v in safe_versions],
                [asdict(c) for c in ordered_candidates],[asdict(c) for c in prior_candidates],
                signatures['reconciler'],signatures['embedding'],cutoff])
            path='checkpoints/reconciliation/'+dependency+'.jsonl'
            if (build/path).exists(): memory=self._rows(build,path,ReconcileState)[0]
            else:
                diagnostics=getattr(self.reconciler,'validation_diagnostics',None)
                with diagnostics(build/'private'/'reconciliation-validation') if diagnostics else nullcontext():
                    rebuilt=self.reconciler.reconcile(safe_versions,ordered_candidates,prior_candidates=prior_candidates)
                complete_versions,_=_merge_versions(tuple(versions),rebuilt.versions,'memory_id',authoritative=True)
                memory=replace(rebuilt,versions=complete_versions,current=current_view(complete_versions))
                self.store.write_jsonl(build,path,(memory,))
            old_audit=self._rows(previous,'memory/candidate_history.jsonl',MemoryCandidate)
            audit={}
            for c in (*old_audit,*old_candidates,*candidates):
                if c.candidate_id in audit and audit[c.candidate_id]!=c:
                    raise ValueError('candidate ID has conflicting immutable bodies')
                audit[c.candidate_id]=c
            self.store.write_jsonl(build,'memory/candidate_history.jsonl',audit.values())
            files=MemoryStore(self.store).write_build(build,candidates=candidates,state=memory)
            coverage=list({(r['checkpoint_key'],r['kind']):r for r in coverage}.values())
            self.store.write_jsonl(build,COVERAGE_PATH,coverage)
            files['memory_extraction_coverage']=COVERAGE_PATH
            files.update(windows='windows.jsonl',window_relations='window_relations.jsonl',replay='replay.jsonl',projects='projects.jsonl',decisions='decisions.jsonl',semantic_relations='semantic_relations.jsonl')
            files['replay_active']='replay_active.jsonl'
            files['memory_candidate_history']='memory/candidate_history.jsonl'
            files.update(project_history='project_history.jsonl',decision_history='decision_history.jsonl')
            result_fingerprint=_result_fingerprint(active,rebuilt_projects,rebuilt_decisions,state.semantic_relations,candidates,memory)
            identity=_digest([input_identity,reference_dependencies,result_fingerprint])
            manifest=BuildManifest.complete(build_id=build_id,run_id=self.store.run_id,graph_fingerprint=self.graph_fingerprint,start_date=start_date,end_date=end_date,parent_build_id=parent.build_id if parent else None,files=files,counts={'windows':len(windows),'changed_windows':len(changed),'replay_entries':len(history),'projects':len(state.projects),'memory_candidates':len(candidates),'memory_versions':len(memory.versions)},provenance={'construction_fingerprint':identity,'construction_input_fingerprint':input_identity,'window_fingerprints':fingerprints,'replay_source_fingerprints':source_fingerprints,'replay_reference_dependencies':reference_dependencies,'node_fingerprints':node_fingerprints,'topology_fingerprints':topology_fingerprints,'windowing_config':asdict(self.planner.config),'signatures':signatures})
            manifest=replace(manifest,provenance={**manifest.provenance,'memory_extraction':memory_construction_summary(coverage),'construction_result_fingerprint':result_fingerprint,'downstream_checkpoint_policy':DOWNSTREAM_CHECKPOINT_POLICY,'selected_graph_fingerprint':self.graph_fingerprint,'overlay_fingerprint':overlay_fingerprint,'merged_graph_fingerprint':_digest([self.graph_fingerprint,overlay_fingerprint]),'data_source_id':self.data_source_id})
            self._progress(build_id,STAGES[5])
            reused=None
            if parent and not force and parent.provenance.get('signatures',{}).get('embedding')==signatures['embedding']:
                reused=GraphIndex.load(previous/parent.files['derived_index']).passage_records
            active_ids={e.entry_id for e in active}
            catalog=DerivedCatalog.from_artifacts(replay_entries=tuple(e for e in history.values() if e.entry_id in active_ids),projects=state.project_versions,decisions=state.decision_versions,memories=memory.versions,candidates=audit.values(),active_candidate_ids={c.candidate_id for c in candidates})
            from graph_context_mem.legacy.derived_index import INDEX_PATH, CATALOG_PATH
            if (build/INDEX_PATH).exists() and (build/CATALOG_PATH).exists() and GraphIndex.load(build/INDEX_PATH).fingerprint==identity:
                manifest=replace(manifest,files={**manifest.files,'derived_index':INDEX_PATH,'derived_catalog':CATALOG_PATH})
            else: _,manifest=build_derived_index(store=self.store,build=build,manifest=manifest,catalog=catalog,provider=self.embedding_provider,fingerprint=identity,reused_records=reused)
            self._progress(build_id,STAGES[6])
            for item in catalog.items.values():
                if not set(item.get('evidence_node_ids',()))<=set(self.graph.nodes): raise ValueError('unknown derived evidence')
                from graph_context_mem.legacy.windowing import source_available_at
                if any(not source_available_at(self.graph.nodes[n], item['available_from'])
                       for n in item.get('evidence_node_ids', ())):
                    raise ValueError('derived evidence unavailable at claimed cutoff')
            self._progress(build_id,STAGES[7])
            self.store.publish(build,manifest)
            self._progress(build_id,STAGES[7],1,1,'complete')
            return manifest
        except BaseException:
            progress=self.status()
            self._progress(build_id,progress.get('stage'),progress.get('completed',0),progress.get('total',0),status='failed')
            raise


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.construction')
del _preserve_public_identity
