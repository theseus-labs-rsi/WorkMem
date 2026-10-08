"""Conservative bilingual routing over eligible historical identities only."""
from dataclasses import asdict, replace
from datetime import date
import json
import re
from .derived_index import LANES
from .memory.models import MemoryKind
from .query_models import TaskProfile,LaneBudget,SearchPlan
from .prompts import TASK_PROFILE_SYSTEM

class QueryRouter:
    def __init__(self, *, catalog=None, generator=None):
        self.catalog, self.generator = catalog, generator

    def plan(self, query, *, reference_time=None, top_k=12, max_chars=8000,
             start_date=None, end_date=None, memory_kinds=()):
        cutoff=reference_time or date.today().isoformat()
        date.fromisoformat(cutoff)
        eligible=self.catalog.eligible_ids(as_of=cutoff,lanes=LANES) if self.catalog else set()
        inventory=[self.catalog.get(key) for key in sorted(eligible)] if self.catalog else []
        projects=[]; entities=[]; scoped_tasks=[]; direct=bool(re.search(r'\d{4}-\d{2}-\d{2}|(?:node|doc|im|meeting)[_:-]\w+',query,re.I))
        q=query.casefold()
        for item in inventory:
            # Scope IDs are known identities too; word boundaries prevent
            # a short ID such as A from matching the word "Plan".
            for dimension,target in (('project_ids',projects),('entity_ids',entities),('task_types',scoped_tasks)):
                for identity in item.get('scope',{}).get(dimension,()):
                    normalized=re.sub(r'[_-]+',' ',identity.casefold())
                    if normalized and re.search(r'(?<!\w)'+re.escape(normalized)+r'(?!\w)',q): target.append(identity)
            names=[item.get(k) for k in ('name','title','object_id')]
            names.extend(item.get('aliases',()))
            if any(isinstance(name,str) and name and
                   (bool(re.search(r'(?<!\w)'+re.escape(name.casefold())+r'(?!\w)',q))
                    if name.isascii() else name.casefold() in q) for name in names):
                direct=True
                identity=item.get('object_id')
                if item['lane']=='project': projects.append(identity)
                else: entities.append(identity)
        report=any(word in q for word in ('report','汇报','报告','总结'))
        planning=any(word in q for word in ('plan','规划','计划'))
        profile=TaskProfile(intent='report' if report else 'plan' if planning else 'retrieve',
            project_ids=tuple(dict.fromkeys(projects)),entities=tuple(dict.fromkeys(entities)),
            start_date=start_date,end_date=end_date,task_types=tuple(dict.fromkeys((['report'] if report else ['plan'] if planning else [])+scoped_tasks)),
            deliverable_type='report' if report else None,
            audience='leadership' if any(w in q for w in ('leadership','领导')) else None)
        if self.generator:
            try:
                sketches=[{k:v for k,v in item.items() if k in ('object_id','lane','name','title','aliases')} for item in inventory]
                generated=self.generator.generate_json(system=TASK_PROFILE_SYSTEM,prompt=json.dumps({'query':query,'eligible_inventory':sketches},ensure_ascii=False))
                if not isinstance(generated,dict) or set(generated)-set(asdict(profile)): raise ValueError('Unknown profile fields')
                values=asdict(profile); values.update(generated)
                for key in ('entities','project_ids','task_types','requested_memory_kinds'):
                    if not isinstance(values[key],(tuple,list)) or any(not isinstance(v,str) for v in values[key]): raise ValueError('Invalid profile list')
                    values[key]=tuple(values[key])
                known={item.get('object_id') for item in inventory}
                if (set(values['entities'])|set(values['project_ids']))-known: raise ValueError('Unknown profile identity')
                known_projects={item.get('object_id') for item in inventory if item['lane']=='project'}
                if set(values['project_ids'])-known_projects: raise ValueError('Invalid project identity')
                for key in ('start_date','end_date'):
                    if values[key] is not None: date.fromisoformat(values[key])
                if values['start_date'] and values['end_date'] and values['start_date']>values['end_date']: raise ValueError('Inverted range')
                for key in ('intent','stage','deliverable_type','audience'):
                    if values[key] is not None and not isinstance(values[key],str): raise ValueError('Invalid scalar')
                values['requested_memory_kinds']=tuple(MemoryKind(k) for k in values['requested_memory_kinds']) or tuple(MemoryKind)
                profile=TaskProfile(**values)
            except Exception:
                profile=replace(profile,requested_memory_kinds=tuple(MemoryKind))
        if memory_kinds: profile=replace(profile,requested_memory_kinds=tuple(MemoryKind(k) for k in memory_kinds))
        # The caller's explicit dates dominate generated dates.
        profile=replace(profile,start_date=start_date or profile.start_date,end_date=end_date or profile.end_date)
        lanes=['raw','replay:base','project','decision']
        if direct: lanes.append('replay:fine')
        if report or planning or any(w in q for w in ('quarter','month','季度','月')): lanes.extend(['replay:month','replay:quarter'])
        lanes.extend('memory:'+kind.value for kind in profile.requested_memory_kinds)
        budgets=tuple(LaneBudget(lane,top_k,max(1,max_chars//len(lanes))) for lane in dict.fromkeys(lanes))
        return profile,SearchPlan(profile,budgets,direct)
