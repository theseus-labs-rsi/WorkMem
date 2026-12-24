"""Read-only search and progressive disclosure over a captured Replay workspace."""
from __future__ import annotations

import base64
from collections import Counter, defaultdict, deque
from copy import deepcopy
from datetime import date
from difflib import SequenceMatcher
import hashlib
import hmac
import json
import math
import re
from secrets import token_bytes
from threading import RLock
import os
from pathlib import Path

from graph_context_mem.retrieval.catalog import load_replay_snapshot
from graph_context_mem.retrieval.vector.service import VectorRetrievalMixin

LEVELS = ('final', 'month', 'week', 'day', 'node')
KINDS = ('fact', 'procedure', 'preference', 'experience')


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _date(value, field):
    if value is not None:
        if not isinstance(value, str):
            raise ValueError(f'{field} must be YYYY-MM-DD')
        try:
            if date.fromisoformat(value).isoformat() != value:
                raise ValueError()
        except ValueError:
            raise ValueError(f'{field} must be YYYY-MM-DD') from None
    return value


def _int(value, field, minimum=1, maximum=50000):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f'{field} must be an integer in [{minimum}, {maximum}]')
    return value


def _strings(value, field):
    if value is not None and (not isinstance(value, list) or any(not isinstance(v, str) or not v for v in value)):
        raise ValueError(f'{field} must be a list of nonempty strings')
    return value


def _tokens(text):
    text = text.casefold()
    result = re.findall(r'[a-z0-9_]+', text)
    for run in re.findall(r'[\u3400-\u9fff]+', text):
        result.extend([run] if len(run) == 1 else [run[i:i+2] for i in range(len(run)-1)])
    return result


def _body_sections(node, *, deduplicate=True):
    """Include actual document Content and table Text, not edit-log descriptions."""
    sections, seen = [], set()
    def visit(value, path):
        if isinstance(value, dict):
            for key, child in value.items():
                if key in {'summary', 'top_summary', 'topsummary', 'Changes', 'changes'}:
                    continue
                where = path + '/' + key.replace('~', '~0').replace('/', '~1')
                if key in {'text', 'markdown', 'transcript', 'body', 'Content', 'Text'} and isinstance(child, str) and child.strip():
                    if not deduplicate or child not in seen:
                        sections.append(dict(id=where, text=child)); seen.add(child)
                elif isinstance(child, (dict, list)):
                    visit(child, where)
        elif isinstance(value, list):
            for i, child in enumerate(value):
                visit(child, path + '/' + str(i))
    visit(node, '')
    return sections


class ReplayWorkspaceService(VectorRetrievalMixin):
    def __init__(self, workspace, *, dataset=None, embedding_provider=None,vector_path=None,embedding_model=None,final_store=None):
        self.full_read_max_chars = int(os.environ.get('WORKMEM_GENERATION_MAX_INPUT_CHARS', '262144'))
        _int(self.full_read_max_chars, 'WORKMEM_GENERATION_MAX_INPUT_CHARS', maximum=1000000000)
        self.vector_path = Path(vector_path or os.environ.get('GRAPH_CONTEXT_VECTOR_INDEX') or Path(workspace)/'.pipeline/vectors/index.sqlite3')
        binding=self.vector_path.with_suffix('.binding.json')
        if binding.is_file():
            from graph_context_mem.build.workspace import read_object,checked_path
            value=read_object(checked_path(binding))
            if value.get('workspace')!=str(checked_path(workspace)):
                raise ValueError('Vector index belongs to a different workspace')
            if final_store is None:final_store=value.get('final_store')
            if dataset is None:dataset=value.get('dataset')
        self.snapshot = (load_replay_snapshot(workspace,dataset=dataset,final_store=final_store) if final_store is not None
                         else load_replay_snapshot(workspace,dataset=dataset))
        self.embedding_provider = embedding_provider
        self.embedding_model = embedding_model
        self._cursor_key = token_bytes(32)
        self._vectors = {}
        self._vector_lock = RLock()
        self._nodes = {r['id']: r for r in self.snapshot.records.values() if r['kind'] == 'node'}
        self._projects = [r for r in self.snapshot.records.values() if r['kind'] == 'project']
        self._project_ids = defaultdict(list)
        self._node_projects = defaultdict(set)
        for project in self._projects:
            self._project_ids[project['id']].append(project)
            for ident in project.get('node_ids', []):
                self._node_projects[ident].add(project['id'])
        self._texts = {r['ref']: self._search_text(r) for r in self.snapshot.records.values()}
        self._adjacency = defaultdict(list)
        for edge in self.snapshot.edges:
            source, target = self._edge_nodes(edge)
            if source in self._nodes and target in self._nodes:
                self._adjacency[source].append((target, 'out', edge))
                self._adjacency[target].append((source, 'in', edge))

    @staticmethod
    def _edge_nodes(edge):
        return (edge.get('source_id', edge.get('from_node_id')),
                edge.get('target_id', edge.get('to_node_id')))

    def _envelope(self):
        return dict(dataset=self.snapshot.dataset, snapshot_id=self.snapshot.snapshot_id,
                    index_status='ready', items=[], next_cursor=None, truncated=False,
                    diagnostics=deepcopy(self.snapshot.diagnostics[:10]),
                    diagnostics_count=len(self.snapshot.diagnostics))

    def _record(self, ref):
        if not isinstance(ref, str) or ref not in self.snapshot.records:
            raise ValueError('Unknown record ref or different workspace snapshot')
        return self.snapshot.records[ref]

    def _validate(self, filters):
        allowed={'start_date','end_date','as_of','limit','max_chars','raw_max_chars','project_ids','node_types',
                 'memory_kinds','statuses','include_raw','window_match','mode','within_ref','cursor'}
        if set(filters)-allowed:raise ValueError('Unknown retrieval filter: '+','.join(sorted(set(filters)-allowed)))
        for field in ('start_date', 'end_date', 'as_of'):
            _date(filters.get(field), field)
        if filters.get('start_date') and filters.get('end_date') and filters['start_date'] > filters['end_date']:
            raise ValueError('start_date must not follow end_date')
        _int(filters.get('limit', 10), 'limit', maximum=50)
        _int(filters.get('max_chars', 8000), 'max_chars')
        _int(filters.get('raw_max_chars', 4000), 'raw_max_chars')
        for field in ('project_ids', 'node_types', 'memory_kinds', 'statuses'):
            _strings(filters.get(field), field)
        if type(filters.get('include_raw', False)) is not bool:
            raise ValueError('include_raw must be a boolean')
        if filters.get('window_match', 'overlap') not in {'overlap', 'contained'}:
            raise ValueError('window_match must be overlap or contained')
        if filters.get('mode', 'lexical') not in {'lexical', 'semantic', 'hybrid'}:
            raise ValueError('mode must be lexical, semantic or hybrid')
        if filters.get('within_ref') is not None:
            self._record(filters['within_ref'])
        for ident in filters.get('project_ids') or []:
            if ident not in self._project_ids:
                raise ValueError('Unknown project ID; discover it with search_projects')

    def _eligible(self, record, f):
        start, end, cutoff = f.get('start_date'), f.get('end_date'), f.get('as_of')
        a, b = record.get('start_date'), record.get('end_date')
        available = record.get('available_from') or b
        if cutoff and (not available or available > cutoff):
            return False
        if (start or end) and (not a or not b):
            return False
        if start and b < start or end and a > end:
            return False
        if f.get('window_match') == 'contained' and (start and a < start or end and b > end):
            return False
        nodes = set(record.get('node_ids', []))
        if f.get('within_ref'):
            within = self._record(f['within_ref'])
            if record['ref'] != within['ref'] and not nodes.intersection(within.get('node_ids', [])):
                return False
        if f.get('node_types') and record['kind'] == 'node':
            raw = self.snapshot.nodes[record['id']]
            if raw.get('node_type') not in f['node_types']:
                return False
        if f.get('project_ids'):
            members = {n for ident in f['project_ids'] for p in self._project_ids[ident]
                       if self._eligible(p, dict(as_of=cutoff)) for n in p.get('node_ids', [])}
            scope = record.get('scope') or {}
            scoped = scope.get('project_ids') if isinstance(scope, dict) else None
            if record['kind'] == 'memory' and scoped:
                values = {scoped} if isinstance(scoped, str) else set(scoped)
                if not values.intersection(f['project_ids']):
                    return False
            elif not nodes.intersection(members):
                return False
        return True

    def _search_text(self, record):
        payload = record.get('payload') or {}
        parts = [record.get('id', ''), record.get('title', ''), record.get('summary', ''), record.get('aliases', [])]
        if record['kind'] == 'node':
            node = self.snapshot.nodes[record['id']]
            parts.extend([node.get('summary', []), node.get('top_summary', node.get('topsummary', ''))])
        if record['kind'] == 'memory':
            parts.extend([payload.get('statement', ''), record.get('scope', {})])
        return ' '.join(x if isinstance(x, str) else _json(x) for x in parts)

    def _lexical(self, rows, query):
        if not query.strip():
            priority={'window':0,'summary':1,'project':2,'memory':3,'node':4}
            return [(r, dict(mode='browse')) for r in sorted(rows, key=lambda r:(r.get('start_date') or '',priority.get(r['kind'],5),r['ref']))]
        terms = Counter(_tokens(query)); q = query.casefold()
        documents = {r['ref']: Counter(_tokens(self._texts[r['ref']])) for r in rows}
        df = Counter(t for counts in documents.values() for t in counts)
        avg = sum(sum(c.values()) for c in documents.values()) / max(1,len(rows)) or 1
        out = []
        for r in rows:
            text = self._texts[r['ref']].casefold(); counts=documents[r['ref']]
            score=8.0 if q in text else 0.0; matched=[]
            for term in terms:
                freq=counts[term]
                if freq:
                    idf=math.log(1+(len(rows)-df[term]+.5)/(df[term]+.5))
                    score+=idf*freq*2.2/(freq+1.2*(.25+.75*sum(counts.values())/avg));matched.append(term)
                elif len(term)>=4 and term.isascii() and any(SequenceMatcher(None,term,t).ratio()>=.82 for t in counts if t.isascii()):
                    score+=.35;matched.append(term)
            if score>0:
                fields=[k for k in ('title','summary','aliases') if q in str(r.get(k,'')).casefold()]
                out.append((r,dict(mode='lexical',score=score,fields=fields,terms=matched)))
        return sorted(out,key=lambda x:(-x[1]['score'],x[0]['ref']))

    @staticmethod
    def _valid_vectors(values, count):
        if not isinstance(values, list) or len(values)!=count:
            raise ValueError('embedding provider returned wrong vector count')
        vectors=[]
        for row in values:
            if not isinstance(row,(list,tuple)) or not row:
                raise ValueError('embedding provider returned invalid vector')
            try: vector=[float(v) for v in row]
            except (TypeError,ValueError):raise ValueError('embedding vector is not numeric') from None
            if not all(math.isfinite(v) for v in vector):raise ValueError('embedding vector is not finite')
            vectors.append(vector)
        if len({len(v) for v in vectors})>1:raise ValueError('embedding vector dimensions differ')
        return vectors

    def _rank(self, rows, query, mode):
        if not isinstance(query,str):raise ValueError('query must be a string')
        if mode not in {'lexical','semantic','hybrid'}:raise ValueError('Unknown retrieval mode')
        if not rows:return []
        lexical = self._lexical(rows,query)
        if not query.strip() or mode=='lexical':return lexical
        if self.embedding_provider is None:raise ValueError('semantic/hybrid search requires an embedding provider; use lexical or configure embedding')
        with self._vector_lock:
            missing=[r for r in rows if r['ref'] not in self._vectors]
            for i in range(0,len(missing),32):
                batch=missing[i:i+32]
                vectors=self._valid_vectors(self.embedding_provider.embed([self._texts[r['ref']] for r in batch]),len(batch))
                self._vectors.update({r['ref']:v for r,v in zip(batch,vectors)})
            q=self._valid_vectors(self.embedding_provider.embed([query]),1)[0]
            if any(len(self._vectors[r['ref']])!=len(q) for r in rows):raise ValueError('embedding query/document dimensions differ')
            def cosine(r):
                v=self._vectors[r['ref']];denom=math.sqrt(sum(x*x for x in v)*sum(x*x for x in q))
                return sum(x*y for x,y in zip(v,q))/denom if denom else 0.0
            semantic=sorted([(r,dict(mode='semantic',score=cosine(r))) for r in rows],key=lambda x:(-x[1]['score'],x[0]['ref']))
        if mode=='semantic':return semantic
        scores=defaultdict(float)
        for ranking in (lexical,semantic):
            for rank,(r,_) in enumerate(ranking,1):scores[r['ref']]+=1/(60+rank)
        return [(r,dict(mode='hybrid',score=scores[r['ref']],fusion='RRF')) for r in sorted(rows,key=lambda r:(-scores[r['ref']],r['ref']))]

    def _card(self, record, *, include_raw=False, raw_max_chars=4000, reason=None, filters=None):
        summary=record.get('summary') or ''
        if not isinstance(summary,str):summary=_json(summary)
        card={k:deepcopy(record[k]) for k in ('ref','id','level','kind','title','status','summary_status','memory_kind','scope','aliases','evidence_basis') if k in record}
        visible_projects={p['id'] for p in self._projects
            if self._eligible(p,dict(as_of=(filters or {}).get('as_of')))}
        card.update(summary=summary[:1600],summary_truncated=len(summary)>1600,
            time_range=dict(start_date=record.get('start_date'),end_date=record.get('end_date')),
            project_ids=sorted((set(record.get('project_ids',[]))|{p for n in record.get('node_ids',[]) for p in self._node_projects[n]}) & visible_projects),
            evidence_count=len(record.get('evidence_node_ids',[])),child_count=len(self.snapshot.children.get(record['ref'],[])),
            source_refs=list(record.get('source_refs',[]))[:20],source_ref_count=len(record.get('source_refs',[])))
        if reason:card['match_reason']=deepcopy(reason)
        card['evidence_node_ids']=list(record.get('evidence_node_ids',[]))[:5]
        card['evidence_ids_truncated']=len(record.get('evidence_node_ids',[]))>5
        if record['kind']=='node':
            card['node_id']=record['id']
            card['actions']={'read':{'tool':'read_node_content','arguments':{'node_id':record['id']}}}
        elif record['kind']!='relation':
            card['actions']={'read':{'tool':'get_record','arguments':{'ref':record['ref'],'view':'detail'}}}
            if record['kind'] in {'window','summary','project','memory'}:
                card['actions']['expand']={'tool':'list_children','arguments':{'parent_ref':record['ref']}}
            if record['kind']=='project':
                card['actions']['expand']={'tool':'list_project_nodes','arguments':{'project_id':record['id'],'level':record['level']}}
            origin=next((r['ref'] for r in self.snapshot.records.values() if r['kind']=='window'
                         and r['level']==record['level'] and r['id']==record.get('origin_id')),None)
            if origin:card['origin_ref']=origin
        if include_raw and record['kind']=='node':
            raw=self.snapshot.nodes[record['id']];text=_json(raw)
            card.update(raw_total_chars=len(text),raw_truncated=len(text)>raw_max_chars)
            if len(text)<=raw_max_chars:card['raw']=deepcopy(raw)
            else:card.update(raw_excerpt=text[:raw_max_chars],raw_offset=0,raw_next_offset=raw_max_chars,
                raw_read=dict(node_id=record['id'],format='json',offset=raw_max_chars))
        return card

    def _cursor(self, binding, pos):
        text=_json(dict(snapshot=self.snapshot.snapshot_id,binding=binding,position=pos))
        data=base64.urlsafe_b64encode(text.encode()).decode().rstrip('=')
        return data+'.'+hmac.new(self._cursor_key,data.encode(),hashlib.sha256).hexdigest()

    def _position(self, cursor, binding, count):
        if cursor is None:return 0
        try:
            if not isinstance(cursor,str) or len(cursor)>1024:raise ValueError()
            data,signature=cursor.split('.')
            if not hmac.compare_digest(signature,hmac.new(self._cursor_key,data.encode(),hashlib.sha256).hexdigest()):raise ValueError()
            value=json.loads(base64.urlsafe_b64decode(data+'='*(-len(data)%4)))
            pos=value['position']
            if value['snapshot']!=self.snapshot.snapshot_id or value['binding']!=binding or type(pos) is not int or not 0<=pos<count:raise ValueError()
            return pos
        except (ValueError,KeyError,TypeError,UnicodeError):raise ValueError('Invalid cursor or changed snapshot/query/filter/budget') from None

    def _page(self, ranked, operation, f, *, extras=None, compact=False):
        self._validate(f)
        binding=hashlib.sha256(_json([operation,{k:v for k,v in f.items() if k!='cursor'},[r['ref'] for r,_ in ranked]]).encode()).hexdigest()
        pos=self._position(f.get('cursor'),binding,len(ranked));out=self._envelope();out['total_matches']=len(ranked)
        if extras:out.update(deepcopy(extras))
        budget=f.get('max_chars',8000);limit=f.get('limit',10)
        if not ranked and len(_json(out))>budget:
            return dict(out,status='budget_too_small',truncated=True,required_min_chars=len(_json(out)))
        def trial(card, position):
            value={**out,'items':out['items']+[card]}
            value['next_cursor']=self._cursor(binding,position+1) if position+1<len(ranked) else None
            value['truncated']=bool(value['next_cursor']) or any(x.get('raw_truncated') or x.get('summary_truncated') for x in value['items'])
            return value
        while pos<len(ranked) and len(out['items'])<limit:
            record,reason=ranked[pos]
            if compact:
                summary=record.get('summary') or ''
                if not isinstance(summary,str):summary=_json(summary)
                card={k:deepcopy(record[k]) for k in ('id','ref','title','level','kind','status') if k in record}
                card.update(summary=summary[:240],summary_truncated=len(summary)>240,
                    node_count=len(record.get('node_ids',[])),
                    time_range=dict(start_date=record.get('start_date'),end_date=record.get('end_date')),
                    actions={'read':{'tool':'get_record','arguments':{'ref':record['ref'],'view':'detail'}},
                             'expand':{'tool':'list_project_nodes','arguments':{'project_id':record['id'],'level':record['level']}}})
                if record['kind']=='node':
                    card['node_id']=record['id']
                    card['actions']={'read':{'tool':'read_node_content','arguments':{'node_id':record['id']}}}
            else:
                card=self._card(record,include_raw=f.get('include_raw',False),raw_max_chars=f.get('raw_max_chars',4000),reason=reason,filters=f)
            if (f.get('start_date') and record.get('start_date','')<f['start_date'] or f.get('end_date') and record.get('end_date','')>f['end_date']):
                card['partial_time_overlap']=True;card['summary_scope']='whole_record'
            if reason and reason.get('expansion_reason'):card['expansion_reason']=reason['expansion_reason']
            if len(_json(trial(card,pos)))>budget:
                if out['items']:break
                card['summary']=card.get('summary','')[:120];card['summary_truncated']=len(record.get('summary') or '')>120
                for field,count in (('project_ids',5),('source_refs',3),('aliases',3)):
                    values=card.get(field)
                    if isinstance(values,list) and len(values)>count:
                        card[field+'_count']=len(values);card[field+'_truncated']=True
                        card[field]=values[:count]
                if card.get('raw') is not None or card.get('raw_excerpt'):
                    rawtext=_json(self.snapshot.nodes[record['id']]);card.pop('raw',None)
                    card.update(raw_excerpt='',raw_offset=0,raw_next_offset=0,raw_truncated=True,
                        raw_read=dict(node_id=record['id'],format='json',offset=0))
                    low,high=0,min(len(rawtext),f.get('raw_max_chars',4000))
                    while low<high:
                        mid=(low+high+1)//2;card.update(raw_excerpt=rawtext[:mid],raw_next_offset=mid)
                        card['raw_read']['offset']=mid
                        if len(_json(trial(card,pos)))<=budget:low=mid
                        else:high=mid-1
                    card.update(raw_excerpt=rawtext[:low],raw_next_offset=low);card['raw_read']['offset']=low
                if len(_json(trial(card,pos)))>budget:
                    out.update(status='budget_too_small',truncated=True,required_min_chars=len(_json(trial(card,pos))));return out
            out=trial(card,pos);pos+=1
        if pos<len(ranked):out['next_cursor']=self._cursor(binding,pos)
        out['truncated']=bool(out['next_cursor']) or any(x.get('raw_truncated') or x.get('summary_truncated') for x in out['items'])
        return out

    def _search(self, level=None, kind=None, *, query='', mode='lexical', **filters):
        if not isinstance(query,str):raise ValueError('query must be a string')
        if level is not None and level not in LEVELS:raise ValueError('Unknown level')
        f=dict(filters,mode=mode);self._validate(f)
        rows=[r for r in self.snapshot.records.values() if (level is None or r['level']==level) and (kind is None or r['kind']==kind) and self._eligible(r,f)]
        ranked=self._rank(rows,query,mode)
        return self._page(ranked,dict(search_level=level,kind=kind,query=query),f,
            extras=dict(level=level,level_status=self.snapshot.levels.get(level,'available') if level else 'available'))

    def search_final(self, *, query='', mode='lexical', **filters):return self._search('final',query=query,mode=mode,**filters)
    def search_months(self, *, query='', mode='lexical', **filters):return self._search('month',query=query,mode=mode,**filters)
    def search_weeks(self, *, query='', mode='lexical', **filters):return self._search('week',query=query,mode=mode,**filters)
    def search_days(self, *, query='', mode='lexical', **filters):return self._search('day',query=query,mode=mode,**filters)
    def search_nodes(self, *, query='', mode='lexical', include_raw=False, **filters):return self._search('node','node',query=query,mode=mode,include_raw=include_raw,**filters)

    def get_index_overview(self):
        out=self._envelope()
        out.update(levels={level:dict(status=self.snapshot.levels.get(level,'not_built'),
            record_count=sum(r['level']==level for r in self.snapshot.records.values()),
            window_count=sum(r['level']==level and r['kind']=='window' for r in self.snapshot.records.values()),
            start_date=min((r['start_date'] for r in self.snapshot.records.values() if r['level']==level and r.get('start_date')),default=None),
            end_date=max((r['end_date'] for r in self.snapshot.records.values() if r['level']==level and r.get('end_date')),default=None)) for level in LEVELS},
            node_count=len(self.snapshot.nodes),relation_count=len(self.snapshot.edges),
            relation_types=sorted({str(e.get('relation_type') or 'unknown') for e in self.snapshot.edges}),
            embedding_available=self.embedding_provider is not None,timezone='Asia/Shanghai')
        out['persistent_vectors']={'status':'not_built'}
        if self.vector_path.is_file():
            info=self._persistent_vectors().info()
            out['persistent_vectors']={k:info[k] for k in ('status','documents','kind_counts','model','stage') if k in info}
            if info.get('source_snapshot_id')!=self.snapshot.snapshot_id:
                out['persistent_vectors']['status']='stale'
        out['vector_month_ownership']='earliest_containing_published_window'
        return out

    def get_record(self, *, ref=None, level=None, id=None, kind=None, view='summary', offset=0, max_chars=8000, as_of=None):
        if view not in {'summary','detail','full'}:raise ValueError('view must be summary, detail or full')
        _int(offset,'offset',minimum=0,maximum=1000000000)
        if ref is not None:
            rows=[self._record(ref)]
            if id is not None and rows[0]['id']!=id or level is not None and rows[0]['level']!=level or kind is not None and rows[0]['kind']!=kind:raise ValueError('ref disagrees with supplied id, level or kind')
        else:
            if not isinstance(id,str) or not id:raise ValueError('Supply ref or exact id')
            rows=[r for r in self.snapshot.records.values() if r['id']==id and (level is None or r['level']==level) and (kind is None or r['kind']==kind)]
            if not rows:raise ValueError('Unknown exact record ID')
        f=dict(as_of=as_of,max_chars=max_chars);self._validate(f)
        rows=[r for r in rows if self._eligible(r,f)]
        out=self._page([(r,{}) for r in rows],dict(read=ref,id=id,level=level,kind=kind,view=view,offset=offset),f,
            extras=dict(status='ambiguous_record') if len(rows)>1 else None)
        if len(rows)>1:return out
        if view!='summary' and rows and out.get('status')!='budget_too_small':
            out=self._content_page(out,_json(rows[0].get('payload',{})),offset,max_chars,format='json')
        return out

    @staticmethod
    def _content_page(envelope,text,offset,budget,**metadata):
        if offset>len(text):raise ValueError('offset exceeds content length')
        def trial(count):
            end=offset+count
            return dict(envelope,**metadata,content=text[offset:end],offset=offset,total_chars=len(text),
                        next_offset=end if end<len(text) else None,truncated=end<len(text))
        if len(_json(trial(0)))>budget:
            return dict(envelope,status='budget_too_small',truncated=True,required_min_chars=len(_json(trial(0))))
        low,high=0,len(text)-offset
        while low<high:
            mid=(low+high+1)//2
            if len(_json(trial(mid)))<=budget:low=mid
            else:high=mid-1
        if low==0 and offset<len(text):
            return dict(envelope,status='budget_too_small',truncated=True,required_min_chars=len(_json(trial(1))))
        return trial(low)

    def list_children(self, *, parent_ref, target_level=None, query='', mode='lexical', **filters):
        parent=self._record(parent_ref)
        if parent['kind']=='project' and target_level in (None,'node'):
            if not self._eligible(parent,dict(as_of=filters.get('as_of'))):
                return self._page([],dict(children=parent_ref,target='node'),filters)
            return self.list_project_nodes(project_id=parent['id'],level=parent['level'],query=query,mode=mode,**filters)
        if target_level is None:
            idx=LEVELS.index(parent['level']);target_level=LEVELS[idx+1] if idx<len(LEVELS)-1 else 'node'
        if target_level not in LEVELS:raise ValueError('Unknown target_level')
        self._validate(filters)
        if not self._eligible(parent,dict(as_of=filters.get('as_of'))):return self._page([],dict(children=parent_ref,target=target_level),filters)
        seeds=list(self.snapshot.children.get(parent_ref,[]))
        if parent['kind']!='window' and not seeds:
            for r in self.snapshot.records.values():
                if r['kind']=='window' and r['level']==parent['level'] and r['id']==parent.get('origin_id'):
                    seeds.extend(self.snapshot.children.get(r['ref'],[]))
        visited=set();pending=deque(seeds);rows=[]
        while pending:
            ref=pending.popleft()
            if ref in visited:continue
            visited.add(ref);r=self._record(ref)
            if r['level']==target_level and (r['kind']=='window' or target_level=='node'):
                if self._eligible(r,filters) and self._eligible(r,dict(within_ref=parent_ref)):rows.append(r)
            else:pending.extend(self.snapshot.children.get(ref,[]))
        return self._page(self._rank(rows,query,mode),dict(children=parent_ref,target=target_level,query=query,mode=mode),filters)

    def get_lineage(self, *, ref, direction='both', depth=1, **filters):
        record=self._record(ref);_int(depth,'depth',maximum=5)
        if direction not in {'parents','children','both'}:raise ValueError('Invalid lineage direction')
        self._validate(filters)
        if not self._eligible(record,dict(as_of=filters.get('as_of'))):return self._page([],dict(lineage=ref),filters)
        seen={ref};front=[ref];rows=[]
        reverse=defaultdict(list)
        for r in self.snapshot.records.values():
            for source in r.get('source_refs',[]):reverse[source].append(r['ref'])
        for _ in range(depth):
            new=[]
            for current in front:
                r=self._record(current);refs=[]
                if direction in {'parents','both'}:refs.extend(self.snapshot.parents.get(current,[])+reverse.get(current,[]))
                if direction in {'children','both'}:
                    refs.extend(self.snapshot.children.get(current,[])+r.get('source_refs',[]))
                    refs.extend(self._nodes[n]['ref'] for n in r.get('evidence_node_ids',[]) if n in self._nodes)
                for target in sorted(set(refs)):
                    if target in seen or target not in self.snapshot.records:continue
                    seen.add(target);child=self._record(target)
                    if self._eligible(child,filters):new.append(target);rows.append((child,dict(direction=direction)))
            front=new
        return self._page(rows,dict(lineage=ref,direction=direction,depth=depth),filters)

    def list_projects(self, *, level=None, view='compact', **filters):
        if view not in {'compact','detail'}:raise ValueError('view must be compact or detail')
        filters={k:v for k,v in filters.items() if v is not None or k not in {'limit','max_chars','cursor'}}
        self._validate(filters)
        if level is None:
            level = next((candidate for candidate in LEVELS if any(
                p['level'] == candidate and self._eligible(p, filters) for p in self._projects)), 'final')
        if level not in LEVELS:raise ValueError('Unknown level')
        rows=[p for p in self._projects if p['level']==level and self._eligible(p,filters)]
        ranked=self._rank(rows,'','lexical')
        if view=='compact' and not any(k in filters for k in ('limit','max_chars','cursor')):
            out=self._envelope()
            for project,_ in ranked:
                summary=project.get('summary') or ''
                if not isinstance(summary,str):summary=_json(summary)
                out['items'].append(dict(id=project['id'],title=project.get('title',''),
                    summary=summary[:240],summary_truncated=len(summary)>240,
                    node_count=len(project.get('node_ids',[]))))
            out.update(level=level,view=view,pagination_mode='all',catalog_complete=True,
                total_matches=len(rows),returned_count=len(out['items']),
                summaries_truncated=any(x['summary_truncated'] for x in out['items']),
                detail_hint='Use id with list_project_nodes(project_id=id) or search_projects(query=id).')
            return out
        out=self._page(ranked,dict(projects='',level=level,view=view),filters,
            extras=dict(level=level,view=view,pagination_mode='paged',returned_count=50,catalog_complete=False),
            compact=view=='compact')
        out.update(pagination_mode='paged',returned_count=len(out['items']),
            catalog_complete=out.get('next_cursor') is None and out.get('status')!='budget_too_small')
        return out

    def search_projects(self, *, query='', level=None, mode='lexical', **filters):
        self._validate(dict(filters,mode=mode))
        rows=[p for p in self._projects if (level is None or p['level']==level) and self._eligible(p,filters)]
        exact=[p for p in rows if query and query.casefold() in {str(p.get('id','')).casefold(),str(p.get('title','')).casefold(),str(p.get('payload',{}).get('name','')).casefold(),*[str(a).casefold() for a in p.get('aliases',[])]}]
        return self._page(self._rank(exact or rows,query,mode),dict(projects=query,level=level,mode=mode),filters)

    def list_project_nodes(self, *, project_id=None, project_name=None, level=None, query='', mode='lexical', view='compact', **filters):
        if view not in {'compact','detail'}:raise ValueError('view must be compact or detail')
        if filters.get('include_raw'):view='detail'
        self._validate(dict(filters,mode=mode))
        if project_id is not None:
            candidates=[p for p in self._project_ids.get(project_id,[]) if level is None or p['level']==level]
            if not candidates:raise ValueError('Unknown project ID')
        elif isinstance(project_name,str) and project_name:
            # Resolve against the complete eligible catalog, never a presentation
            # page whose budget can hide a second name match.
            available=[p for p in self._projects if (level is None or p['level']==level)
                       and self._eligible(p,filters)]
            exact=[p for p in available if project_name.casefold() in {str(p.get('title','')).casefold(),str(p.get('payload',{}).get('name','')).casefold(),*[str(x).casefold() for x in p.get('aliases',[])]}]
            candidates=exact or [p for p,_ in self._lexical(available,project_name)]
        else:raise ValueError('Supply project_id or project_name')
        if project_name and project_id and not any(project_name.casefold() in {str(p.get('title','')).casefold(),*[str(x).casefold() for x in p.get('aliases',[])]} for p in candidates):
            raise ValueError('Project ID and name disagree')
        if len(candidates)!=1:
            out=self._page([(p,{}) for p in candidates],dict(project_name=project_name,project_id=project_id,level=level),filters,
                extras=dict(status='ambiguous_project',candidate_count=len(candidates),candidates=[]))
            out.update(candidates=out['items'],items=[]);return out
        project=candidates[0];seen=set()
        while True:
            if not self._eligible(project,dict(as_of=filters.get('as_of'))):return self._page([],dict(project=project['ref']),filters)
            if project['id'] in seen:raise ValueError('Project merge cycle')
            seen.add(project['id'])
            if project.get('status')!='merged':break
            target=project.get('merged_into') or project.get('payload',{}).get('merged_into')
            targets=[p for p in self._project_ids.get(target,[]) if p['level']==project['level']]
            if len(targets)!=1:raise ValueError('Project merge target is unavailable or ambiguous')
            project=targets[0]
        rows=[self._nodes[n] for n in project.get('node_ids',[]) if n in self._nodes and self._eligible(self._nodes[n],filters)]
        return self._page(self._rank(rows,query,mode),dict(project=project['ref'],query=query,mode=mode,view=view),filters,
            extras=dict(project_ref=project['ref'],project_id=project['id'],view=view),compact=view=='compact')

    def search_memory(self, *, query='', memory_kinds=None, level=None, task_context=None, statuses=None, mode='lexical', **filters):
        f=dict(filters,memory_kinds=memory_kinds,statuses=statuses,mode=mode);self._validate(f)
        if memory_kinds and any(x not in KINDS for x in memory_kinds):raise ValueError('Unknown memory kind')
        if task_context is not None and not isinstance(task_context,dict):raise ValueError('task_context must be an object')
        for key,actual in (task_context or {}).items():
            if key not in {'entities','project_ids','task_types','stage','deliverable_type','audience'}:raise ValueError('Unknown task_context dimension')
            if actual is not None and not isinstance(actual,(str,list)):raise ValueError('Invalid task_context value')
            if isinstance(actual,list) and any(not isinstance(v,str) or not v for v in actual):raise ValueError('task_context lists must contain strings')
        def scope_match(record):
            scope=record.get('scope') or {}
            if not isinstance(scope,dict):return not bool(task_context)
            for key,actual in (task_context or {}).items():
                if key not in {'entities','project_ids','task_types','stage','deliverable_type','audience'}:raise ValueError('Unknown task_context dimension')
                if actual is None:continue
                if not isinstance(actual,(str,list)):raise ValueError('Invalid task_context value')
                allowed=scope.get(key)
                if not allowed:continue
                a=set(actual) if isinstance(actual,list) else {actual};b=set(allowed) if isinstance(allowed,list) else {allowed}
                if not a.intersection(b):return False
            return True
        rows=[r for r in self.snapshot.records.values() if r['kind']=='memory' and (level is None or r['level']==level)
            and (not memory_kinds or r.get('memory_kind') in memory_kinds)
            and (r.get('status','active') in statuses if statuses is not None else r.get('status','active') not in {'superseded','retired','rejected','merged'})
            and self._eligible(r,f) and scope_match(r)]
        return self._page(self._rank(rows,query,mode),dict(memory=query,level=level,kinds=memory_kinds,task_context=task_context,statuses=statuses,mode=mode),f)

    def list_relations(self, *, ref=None, node_id=None, project_id=None, relation_types=None, direction='both', **filters):
        if direction not in {'in','out','both'}:raise ValueError('Invalid relation direction')
        _strings(relation_types,'relation_types');self._validate(filters)
        targets=set()
        if ref:targets.add(self._record(ref)['ref'])
        if node_id:
            if node_id not in self._nodes:raise ValueError('Unknown node ID')
            targets.add(self._nodes[node_id]['ref'])
        if project_id:
            if project_id not in self._project_ids:raise ValueError('Unknown project ID')
            targets.update(r['ref'] for r in self._project_ids[project_id])
        ranked=[]
        for i,e in enumerate(self.snapshot.edges):
            s,t=e.get('source_ref'),e.get('target_ref')
            if s not in self.snapshot.records or t not in self.snapshot.records:continue
            if targets and not ((direction in {'out','both'} and s in targets) or (direction in {'in','both'} and t in targets)):continue
            if relation_types and e.get('relation_type') not in relation_types:continue
            if not self._eligible(self._record(s),filters) or not self._eligible(self._record(t),filters):continue
            ident=str(e.get('id',e.get('edge_id',i)));r=dict(ref='edge:'+self.snapshot.snapshot_id+':'+hashlib.sha256(ident.encode()).hexdigest(),
                id=ident,level='node' if e.get('origin') in {'explicit_graph','raw_graph'} else 'final',kind='relation',title=e.get('relation_type','unknown'),
                summary='',node_ids=[],evidence_node_ids=e.get('evidence_node_ids',[]),source_refs=[],payload=e)
            ranked.append((r,dict(edge=deepcopy(e))))
        out=self._page(ranked,dict(relations=sorted(targets),types=relation_types,direction=direction),filters)
        for item in out['items']:item.update(item.pop('match_reason')['edge'])
        return out

    def get_neighbors(self, *, node_id, mode='graph', hops=1, direction='both', relation_types=None, before=5, after=5, **filters):
        if node_id not in self._nodes:raise ValueError('Unknown node ID')
        if mode not in {'graph','temporal','time'}:raise ValueError('mode must be graph or temporal')
        if direction not in {'in','out','both'}:raise ValueError('Invalid neighbor direction')
        _int(hops,'hops',maximum=3);_int(before,'before',minimum=0,maximum=50);_int(after,'after',minimum=0,maximum=50)
        _strings(relation_types,'relation_types');self._validate(filters)
        seed=self._nodes[node_id];rows=[]
        if self._eligible(seed,{k:v for k,v in filters.items() if k!='node_types'}):
            if mode in {'temporal','time'}:
                ordered=sorted([r for r in self._nodes.values() if r['id']==node_id or self._eligible(r,filters)],key=lambda r:(self.snapshot.node_dates.get(r['id']) or '',r['id']))
                pos=next(i for i,r in enumerate(ordered) if r['id']==node_id)
                for r in ordered[max(0,pos-before):pos]+ordered[pos+1:pos+1+after]:
                    rows.append((r,dict(expansion_reason='temporal',anchor_node_id=node_id)))
            else:
                seen={node_id};queue=deque([(node_id,[])])
                while queue:
                    current,path=queue.popleft()
                    if len(path)>=hops:continue
                    for target,orientation,edge in sorted(self._adjacency[current],key=lambda x:(x[0],str(x[2].get('id','')))):
                        if target in seen or direction!='both' and orientation!=direction or relation_types and edge.get('relation_type') not in relation_types:continue
                        r=self._nodes[target]
                        if not self._eligible(r,filters):continue
                        source_id,target_id=self._edge_nodes(edge)
                        seen.add(target);new=path+[dict(id=edge.get('id',edge.get('edge_id')),relation_type=edge.get('relation_type'),
                            source_id=source_id,target_id=target_id,traversal_from=current,traversal_to=target,origin=edge.get('origin'))]
                        rows.append((r,dict(expansion_reason='graph',hops=len(new),path=new)));queue.append((target,new))
        return self._page(rows,dict(neighbors=node_id,mode=mode,hops=hops,direction=direction,relation_types=relation_types,before=before,after=after),filters)

    def list_node_sections(self, *, node_id=None, ref=None, query='', limit=50, cursor=None, max_chars=8000, as_of=None):
        from graph_context_mem.retrieval.evidence import list_node_sections
        return list_node_sections(self,node_id=node_id,ref=ref,query=query,limit=limit,cursor=cursor,max_chars=max_chars,as_of=as_of)

    def read_node_contents(self, *, node_ids, cursor=None, max_chars=24000, as_of=None):
        from graph_context_mem.retrieval.evidence import read_node_contents
        return read_node_contents(self,node_ids=node_ids,cursor=cursor,max_chars=max_chars,as_of=as_of)

    def read_node_content(self, *, node_id=None, ref=None, offset=0, max_chars=None, format='text', section_id=None, as_of=None):
        from graph_context_mem.retrieval.evidence import resolve_node
        node_id=resolve_node(self,node_id=node_id,ref=ref,as_of=as_of)
        _int(offset,'offset',minimum=0,maximum=1000000000)
        if max_chars is not None:_int(max_chars,'max_chars')
        _date(as_of,'as_of')
        if format not in {'text','json'}:raise ValueError('format must be text or json')
        if node_id not in self._nodes:raise ValueError('Unknown node ID')
        record=self._nodes[node_id]
        if not self._eligible(record,dict(as_of=as_of)):raise ValueError('Node is not available at as_of')
        raw=self.snapshot.nodes[node_id];sections=_body_sections(raw)
        from graph_context_mem.common.node_text import NODE_TEXT_SECTION, node_text_view
        if section_id == NODE_TEXT_SECTION:
            if format != 'text':raise ValueError('Node text section requested for JSON')
            text,_=node_text_view(raw)
            sections=[dict(id=NODE_TEXT_SECTION,text=text)]
        elif section_id is not None:
            selected=[s for s in sections if s['id']==section_id]
            if not selected or format!='text':raise ValueError('Unknown text section or section requested for JSON')
            text=selected[0]['text']
        elif format=='json':text=_json(raw)
        else:text='\n\n'.join('['+s['id']+']\n'+s['text'] for s in sections)
        metadata=dict(dataset=self.snapshot.dataset,snapshot_id=self.snapshot.snapshot_id,node_id=node_id,
            sections=[dict(id=s['id'],chars=len(s['text'])) for s in sections[:20]] if format=='text' else [],
            section_count=len(sections),sections_truncated=len(sections)>20,
            content_sha256=hashlib.sha256(text.encode()).hexdigest())
        if max_chars is None:
            if offset>len(text):raise ValueError('offset exceeds content length')
            full = dict(metadata, format=format, section_id=section_id, offset=offset,
                content=text[offset:], total_chars=len(text), next_offset=None, truncated=False,
                full_content=offset==0, read_mode='full')
            required = len(_json(full))
            if required > self.full_read_max_chars:
                return dict(metadata, format=format, section_id=section_id, offset=offset,
                    content='', total_chars=len(text), next_offset=offset, truncated=True,
                    full_content=False, read_mode='full', status='content_too_large',
                    required_chars=required, max_full_chars=self.full_read_max_chars,
                    message='Full source exceeds the model character limit; no prefix was returned. Use explicit bounded pages or a returned section_id.',
                    suggested_read=dict(node_id=node_id, format=format, section_id=section_id,
                        offset=offset, max_chars=min(50000,self.full_read_max_chars), as_of=as_of))
            return full
        if len(_json(metadata))+180>max_chars and metadata['sections']:
            metadata.update(sections=[],sections_truncated=True)
        return self._content_page(metadata,text,offset,max_chars,format=format,section_id=section_id)


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.replay_workspace_service')
del _preserve_public_identity
