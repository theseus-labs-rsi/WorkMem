"""Durable incremental vector cache and atomically published Replay snapshots.

Only this sidecar is writable. Source nodes and Replay publications are never edited.
"""
from __future__ import annotations

from array import array
from dataclasses import asdict
from datetime import datetime, timezone, date
import fcntl
import json
import math
import os
from pathlib import Path
try:
    import sqlite3
except ModuleNotFoundError:  # Some managed Linux Python builds omit _sqlite3.
    import pysqlite3 as sqlite3

from graph_context_mem.build.workspace import checked_path, private_directory
from graph_context_mem.retrieval.vector.documents import VectorConfig, canonical, digest, vector_documents, KINDS


def vector(values):
    if not isinstance(values,(list,tuple)) or not values:
        raise ValueError('Empty or invalid embedding vector')
    if any(isinstance(v,bool) for v in values):
        raise ValueError('Invalid embedding vector')
    result = [float(v) for v in values]
    norm = math.sqrt(sum(v*v for v in result))
    if not math.isfinite(norm) or norm == 0:
        raise ValueError('Embedding vector must have finite, nonzero norm')
    return array('f', (v/norm for v in result))


class VectorStore:
    def __init__(self, path):
        self.path = checked_path(path)

    def _connect(self, *, write=False):
        if not write:
            db = sqlite3.connect(self.path.as_uri()+'?mode=ro', uri=True, timeout=30)
        else:
            private_directory(self.path.parent)
            if not self.path.exists():
                fd=os.open(self.path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(fd)
            db=sqlite3.connect(self.path,timeout=30)
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS vectors(key TEXT PRIMARY KEY, model TEXT, dimension INTEGER, value BLOB);
                CREATE TABLE IF NOT EXISTS snapshots(id TEXT PRIMARY KEY, source TEXT, model TEXT, config TEXT,
                    stage TEXT, status TEXT, report TEXT);
                CREATE TABLE IF NOT EXISTS documents(snapshot TEXT, id TEXT, cache_key TEXT, metadata TEXT,
                    PRIMARY KEY(snapshot,id));
                CREATE TABLE IF NOT EXISTS current_pointer(id INTEGER PRIMARY KEY CHECK(id=1), snapshot TEXT);
                CREATE INDEX IF NOT EXISTS by_snapshot ON documents(snapshot);
                CREATE INDEX IF NOT EXISTS by_kind ON documents(snapshot,json_extract(metadata,'$.kind'));
            ''')
        db.row_factory=sqlite3.Row
        return db

    def info(self):
        if not self.path.exists():
            return dict(status='not_built')
        with self._connect() as db:
            row=db.execute('SELECT s.* FROM snapshots s JOIN current_pointer p ON p.snapshot=s.id WHERE p.id=1').fetchone()
            if row is None:return dict(status='not_built')
            return {**json.loads(row['report']), 'status':'ready', 'snapshot_id':row['id'],
                'source_snapshot_id':row['source'], 'model':row['model'], 'stage':row['stage']}

    def sync(self, snapshot, *, provider, model, config=VectorConfig(), stage='final', batch_size=32, progress=None):
        if type(batch_size) is not int or batch_size<1:raise ValueError('batch_size must be positive')
        if not isinstance(model,str) or not model:raise ValueError('model identity is required')
        private_directory(self.path.parent)
        lockpath=checked_path(self.path.with_suffix(self.path.suffix+'.lock'))
        fd=os.open(lockpath,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        try:
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:raise ValueError('Vector index writer is active') from None
            return self._sync(snapshot,provider,model,config,stage,batch_size,progress)
        finally:os.close(fd)

    def _sync(self, snapshot, provider, model, config, stage, batch_size, progress):
        from graph_context_mem.observability.progress import current_stage,model_name
        telemetry=current_stage()
        sid=digest([snapshot.dataset,snapshot.snapshot_id,model,asdict(config),stage])
        report=dict(documents=0,embedded=0,reused=0,errors=[],kind_counts={},
                    source_snapshot_id=snapshot.snapshot_id,started_at=datetime.now(timezone.utc).isoformat())
        with self._connect(write=True) as db:
            old=db.execute('SELECT status,report FROM snapshots WHERE id=?',(sid,)).fetchone()
            if old and old['status']=='complete':
                db.execute('INSERT OR REPLACE INTO current_pointer VALUES(1,?)',(sid,));db.commit()
                result=json.loads(old['report'])
                if telemetry:
                    total=result.get('unique_texts',result['documents'])
                    telemetry.configure(total=total,workers=0,model='未调用（复用已有向量）',unit='向量')
                    telemetry.set_counts(total,reused=total)
                return {**result,'embedded':0,'reused':result['documents']}
            db.execute('INSERT OR REPLACE INTO snapshots VALUES(?,?,?,?,?,?,?)',
                (sid,snapshot.snapshot_id,model,canonical(asdict(config)),stage,'building',canonical(report)))
            db.commit()
            try:
                docs=list(vector_documents(snapshot,config=config,stage=stage))
                report['documents']=len(docs)
                for doc in docs:report['kind_counts'][doc['kind']]=report['kind_counts'].get(doc['kind'],0)+1
                pending={}
                # A document is versioned separately from its reusable vector content.
                known={r[0] for r in db.execute('SELECT key FROM vectors WHERE model=?',(model,))}
                for doc in docs:
                    key=digest([model,doc['text']])
                    if key not in known:pending[key]=doc['text']
                    db.execute('INSERT OR REPLACE INTO documents VALUES(?,?,?,?)',
                        (sid,doc['document_id'],key,canonical(doc)))
                report['reused']=len(docs)-sum(digest([model,d['text']]) not in known for d in docs)
                db.commit()
                entries=list(pending.items())
                report['unique_texts']=len({digest([model,d['text']]) for d in docs})
                report['within_build_duplicates']=len(docs)-report['unique_texts']
                cached_vectors=report['unique_texts']-len(entries)
                if telemetry:
                    telemetry.configure(total=report['unique_texts'],workers=getattr(getattr(provider,'config',None),'max_workers',None),
                        model=model_name(provider) or model,unit='向量')
                    telemetry.set_counts(cached_vectors,reused=cached_vectors)
                dimension=db.execute('SELECT dimension FROM vectors WHERE model=? LIMIT 1',(model,)).fetchone()
                dimension=dimension[0] if dimension else None
                for start in range(0,len(entries),batch_size):
                    batch=entries[start:start+batch_size]
                    values=provider.embed([text for _,text in batch])
                    if not isinstance(values,list) or len(values)!=len(batch):
                        raise ValueError('Embedding count differs from documents')
                    normalized=[vector(v) for v in values]
                    dims={len(v) for v in normalized}
                    if len(dims)!=1 or dimension is not None and dims!={dimension}:
                        raise ValueError('Embedding dimension changed')
                    dimension=len(normalized[0])
                    for (key,_),v in zip(batch,normalized):
                        db.execute('INSERT OR IGNORE INTO vectors VALUES(?,?,?,?)',(key,model,dimension,v.tobytes()))
                    report['embedded']+=len(batch)
                    db.execute('UPDATE snapshots SET report=? WHERE id=?',(canonical(report),sid));db.commit()
                    if telemetry:telemetry.set_counts(cached_vectors+report['embedded'],reused=cached_vectors)
                    if progress:progress(dict(report,status='building'))
                report.update(status='complete',finished_at=datetime.now(timezone.utc).isoformat())
                db.execute('UPDATE snapshots SET status=?,report=? WHERE id=?',('complete',canonical(report),sid))
                db.execute('INSERT OR REPLACE INTO current_pointer VALUES(1,?)',(sid,));db.commit()
            except Exception as error:
                # Provider errors must never serialize text, credentials, or response bodies.
                message=str(error)
                for key in (os.environ.get('WORKMEM_API_KEY',''),getattr(getattr(provider,'config',None),'api_key','')):
                    if key:message=message.replace(key,'[REDACTED]')
                report.update(status='failed',errors=[dict(type=type(error).__name__, reason=message,
                    completed_vectors=report['embedded'])])
                db.execute('UPDATE snapshots SET status=?,report=? WHERE id=?',('failed',canonical(report),sid));db.commit()
        return report

    def _current(self, db, expected_snapshot=None):
        row=db.execute('SELECT s.* FROM snapshots s JOIN current_pointer p ON p.snapshot=s.id WHERE p.id=1').fetchone()
        if row is None or row['status']!='complete':raise ValueError('Vector index is not built')
        if expected_snapshot is not None and row['source']!=expected_snapshot:
            raise ValueError('Vector index snapshot is stale; run index-vectors')
        return row

    @staticmethod
    def _visible(doc, cutoff):
        result=dict(doc)
        result['links']=[l for l in doc['links'] if not cutoff or l.get('available_from') and l['available_from']<=cutoff]
        for level in ('day','week','month'):
            result[level+'_ids']=sorted({l['id'] for l in result['links'] if l['level']==level and l['kind']=='window'})
        result['project_ids']=sorted({l['id'] for l in result['links'] if l['kind']=='project'})
        return result

    def search(self, query, *, provider, model, kinds=None, levels=None, project_ids=None, memory_kinds=None,
               statuses=None, start_date=None, end_date=None, as_of=None, limit=10, expected_snapshot=None):
        if not isinstance(query,str) or not query.strip():raise ValueError('query must be nonempty')
        if limit is not None and (type(limit) is not int or not 1<=limit<=10000):raise ValueError('invalid search limit')
        if kinds is not None and (not isinstance(kinds,list) or set(kinds)-set(KINDS)):raise ValueError('unknown vector kind')
        for value in (start_date,end_date,as_of):
            if value is not None and (not isinstance(value,str) or date.fromisoformat(value).isoformat()!=value):
                raise ValueError('invalid date')
        if start_date and end_date and start_date>end_date:raise ValueError('invalid date range')
        with self._connect() as db:
            current=self._current(db,expected_snapshot)
            if current['model']!=model:raise ValueError('Embedding model differs from built index')
            qvalues=provider.embed([query])
            if not isinstance(qvalues,list) or len(qvalues)!=1:raise ValueError('Invalid query embedding count')
            q=vector(qvalues[0]);hits=[]
            conditions=['d.snapshot=?'];params=[current['id']]
            for field,values in [('kind',kinds),('level',levels),('memory_kind',memory_kinds),('status',statuses)]:
                if values is not None:
                    if not values:return []
                    conditions.append("json_extract(d.metadata,'$."+field+"') IN ("+','.join('?' for _ in values)+')')
                    params.extend(values)
            for field,op,value in [('available_from','<=',as_of),('end_date','>=',start_date),('start_date','<=',end_date)]:
                if value is not None:
                    conditions.append("json_extract(d.metadata,'$."+field+"')"+op+'?');params.append(value)
            sql='SELECT d.metadata,v.dimension,v.value FROM documents d JOIN vectors v ON d.cache_key=v.key WHERE '+' AND '.join(conditions)
            for row in db.execute(sql,params):
                doc=json.loads(row['metadata'])
                if kinds is not None and doc['kind'] not in kinds:continue
                if levels is not None and doc['level'] not in levels:continue
                if as_of and doc['available_from']>as_of:continue
                if start_date and doc['end_date']<start_date or end_date and doc['start_date']>end_date:continue
                if memory_kinds is not None and doc['memory_kind'] not in memory_kinds:continue
                if statuses is not None and doc['status'] not in statuses:continue
                if statuses is None and doc['kind'] in {'project','memory'} and doc['status'] in {'merged','superseded','retracted'}:continue
                doc=self._visible(doc,as_of)
                if project_ids is not None and not set(project_ids).intersection(doc['project_ids']):continue
                if row['dimension']!=len(q):raise ValueError('Query embedding dimension differs')
                v=array('f');v.frombytes(row['value'])
                doc['score']=sum(a*b for a,b in zip(v,q));hits.append(doc)
            return sorted(hits,key=lambda h:(-h['score'],h['document_id']))[:limit]

    def get(self, document_id, *, view='text', offset=0, limit=50, as_of=None, expected_snapshot=None):
        if view not in {'text','links'} or type(offset) is not int or offset<0 or type(limit) is not int or limit<1:
            raise ValueError('Invalid vector record view or offset')
        with self._connect() as db:
            current=self._current(db,expected_snapshot)
            row=db.execute('SELECT metadata FROM documents WHERE snapshot=? AND id=?',(current['id'],document_id)).fetchone()
            if row is None:raise ValueError('Unknown vector document')
            doc=json.loads(row['metadata'])
            if as_of and doc['available_from']>as_of:raise ValueError('Vector source is unavailable at as_of')
            doc=self._visible(doc,as_of)
            if view=='links':
                links=doc['links'];end=min(len(links),offset+limit)
                return dict(document_id=document_id,items=links[offset:end],total=len(links),next_offset=end if end<len(links) else None)
            return doc


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.hierarchical_vectors')
del _preserve_public_identity
