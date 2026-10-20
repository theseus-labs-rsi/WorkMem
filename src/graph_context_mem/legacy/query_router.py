"""Conservative bilingual routing over eligible historical identities only."""
from dataclasses import asdict, replace
from datetime import date
import json
import re
from graph_context_mem.legacy.derived_index import LANES, DRILLDOWN_LANES
from graph_context_mem.legacy.memory.models import MemoryKind
from graph_context_mem.legacy.query_models import TaskProfile,LaneBudget,SearchPlan,freeze_task_context
from graph_context_mem.legacy.prompts import TASK_PROFILE_SYSTEM


# These aliases interpret actual task wording. Eligible historical labels decide
# which spelling is returned; their mere presence never supplies task values.
_LABEL_ALIASES = {
    'drafting': ('drafting', 'draft', '起草', '撰写', '草拟'),
    'review': ('review', 'reviewing', '审阅', '评审', '审核'),
    'planning': ('planning', 'plan', '规划', '计划'),
    'report': ('report', '报告', '汇报', '总结'),
    'leadership': ('leadership', '领导'),
    'team': ('team', '团队', '项目组'),
    'email': ('email', '邮件'),
    'presentation': ('presentation', 'slides', '演示文稿', '幻灯片'),
}


def _mentioned(label, query):
    normalized = re.sub(r'[_-]+', ' ', label.casefold())
    return bool(normalized and (re.search(r'(?<!\w)'+re.escape(normalized)+r'(?!\w)', query)
        if normalized.isascii() else normalized in query))


def _identity_mentioned(identity, query):
    normalized = re.sub(r'[_-]+', ' ', identity.casefold())
    return bool(normalized and re.search(
        r'(?<!\w)' + re.escape(normalized) + r'(?!\w)', query))


def _label_aliases(label):
    return next((terms for terms in _LABEL_ALIASES.values()
        if label.casefold() in terms), (label,))


def _scalar_label(labels, query, defaults=()):
    matches = [label for label in dict.fromkeys(labels) if any(_mentioned(alias, query)
        for alias in _label_aliases(label))]
    if not matches and defaults:
        return _scalar_label(defaults,query)
    return matches[0] if len(matches) == 1 else None

class QueryRouter:
    def __init__(self, *, catalog=None, generator=None):
        self.catalog, self.generator = catalog, generator

    def plan(self, query, *, reference_time=None, top_k=12, max_chars=8000,
             start_date=None, end_date=None, memory_kinds=(), task_context=None):
        context = freeze_task_context(task_context)
        cutoff=reference_time or date.today().isoformat()
        date.fromisoformat(cutoff)
        for value in (start_date,end_date):
            if value is not None: date.fromisoformat(value)
        if start_date and end_date and start_date>end_date: raise ValueError('Inverted explicit date range')
        eligible=self.catalog.eligible_ids(as_of=cutoff,lanes=LANES|DRILLDOWN_LANES) if self.catalog else set()
        inventory=[self.catalog.get(key) for key in sorted(eligible)] if self.catalog else []
        inventory=[item for item in inventory if
            (not item.get('valid_from') or item['valid_from'] <= cutoff) and
            (not item.get('valid_to') or item['valid_to'] >= cutoff)]
        known_projects={item['object_id'] for item in inventory if item['lane']=='project'}
        known_entities={item['object_id'] for item in inventory}
        labels={key:[] for key in ('stages','deliverable_types','audiences')}
        for item in inventory:
            known_projects.update(item.get('scope',{}).get('project_ids',()))
            known_entities.update(item.get('scope',{}).get('entity_ids',()))
            for key in labels: labels[key].extend(item.get('scope',{}).get(key,()))
        if context:
            for key,known in (('project_ids',known_projects),('entities',known_entities)):
                if set(context.get(key,()))-known:
                    raise ValueError('task_context contains an unknown or ineligible '+key+' identity')
        projects=[]; entities=[]; scoped_tasks=[]; direct=bool(re.search(r'\d{4}-\d{2}-\d{2}|(?:node|doc|im|meeting)[_:-]\w+',query,re.I))
        q=re.sub(r'[_-]+',' ',query.casefold())
        for item in inventory:
            # Unicode word boundaries keep short IDs out of longer words.
            # Only task labels use natural-language substring/alias matching.
            for dimension,target in (('project_ids',projects),('entity_ids',entities),('task_types',scoped_tasks)):
                for identity in item.get('scope',{}).get(dimension,()):
                    terms=_label_aliases(identity) if dimension=='task_types' else (identity,)
                    matcher=_mentioned if dimension=='task_types' else _identity_mentioned
                    if any(matcher(term,q) for term in terms): target.append(identity)
            identity=item.get('object_id')
            names=[item.get(k) for k in ('name','title')]
            names.extend(item.get('aliases',()))
            if (isinstance(identity,str) and _identity_mentioned(identity,q)) or any(
                   isinstance(name,str) and name and _mentioned(name,q) for name in names):
                direct=True
                if item['lane']=='project': projects.append(identity)
                else: entities.append(identity)
        report=any(word in q for word in ('report','汇报','报告','总结'))
        planning=any(word in q for word in ('plan','规划','计划'))
        profile=TaskProfile(intent='report' if report else 'plan' if planning else 'retrieve',
            project_ids=tuple(dict.fromkeys(projects)),entities=tuple(dict.fromkeys(entities)),
            start_date=start_date,end_date=end_date,task_types=tuple(dict.fromkeys((['report'] if report else ['plan'] if planning else [])+scoped_tasks)),
            stage=_scalar_label(labels['stages'],q),
            deliverable_type=_scalar_label(labels['deliverable_types'],q,('report',)),
            audience=_scalar_label(labels['audiences'],q,('leadership',)))
        if self.generator:
            try:
                sketches=[{k:v for k,v in item.items() if k in ('object_id','lane','name','title','aliases')} for item in inventory]
                generated=self.generator.generate_json(system=TASK_PROFILE_SYSTEM,prompt=json.dumps({'query':query,'eligible_inventory':sketches},ensure_ascii=False))
                if not isinstance(generated,dict) or set(generated)-set(asdict(profile)): raise ValueError('Unknown profile fields')
                values=asdict(profile); values.update(generated)
                for key in ('entities','project_ids','task_types','requested_memory_kinds'):
                    if not isinstance(values[key],(tuple,list)) or any(not isinstance(v,str) for v in values[key]): raise ValueError('Invalid profile list')
                    values[key]=tuple(values[key])
                if set(values['entities'])-known_entities: raise ValueError('Unknown profile identity')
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
        if context is not None:
            profile=replace(profile,**context)
        if memory_kinds: profile=replace(profile,requested_memory_kinds=tuple(MemoryKind(k) for k in memory_kinds))
        # The caller's explicit dates dominate generated dates.
        merged_start=start_date or profile.start_date
        merged_end=end_date or profile.end_date
        if merged_start and merged_end and merged_start>merged_end:
            # Explicit bounds are authoritative; discard incompatible inferred
            # bounds instead of silently producing an impossible time window.
            merged_start,merged_end=start_date,end_date
        profile=replace(profile,start_date=merged_start,end_date=merged_end)
        report=report or profile.intent=='report' or profile.deliverable_type=='report' or 'report' in profile.task_types
        planning=planning or profile.intent in ('plan','planning') or 'plan' in profile.task_types or 'planning' in profile.task_types
        long_range=bool(profile.start_date and profile.end_date and
            (date.fromisoformat(profile.end_date)-date.fromisoformat(profile.start_date)).days>=28)
        lanes=['raw','replay:base','project','decision']
        if direct: lanes.append('replay:fine')
        if report or planning or long_range or any(w in q for w in ('quarter','month','季度','月')): lanes.extend(['replay:month','replay:quarter'])
        lanes.extend('memory:'+kind.value for kind in profile.requested_memory_kinds)
        candidate_lanes={item['lane'] for item in inventory if item['lane'].startswith('candidate:')}
        lanes.extend('candidate:'+kind.value for kind in profile.requested_memory_kinds
            if 'candidate:'+kind.value in candidate_lanes)
        budgets=tuple(LaneBudget(lane,top_k,max(1,max_chars//len(lanes))) for lane in dict.fromkeys(lanes))
        return profile,SearchPlan(profile,budgets,direct)


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.query_router')
del _preserve_public_identity
