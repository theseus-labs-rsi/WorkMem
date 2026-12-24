"""Optional, context-local construction telemetry; never changes build artifacts."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import threading
import time
import traceback
from uuid import uuid4

from graph_context_mem.build.workspace import checked_path,private_directory

LABELS={'prepare':'组织原始数据','node':'构建节点 Summary','day':'日级 Replay',
    'week':'周级 Replay','month':'月级 Replay','merge':'月度累计合并','vectors':'补建向量索引',
    'node_vectors':'原文切片向量','day_vectors':'节点摘要向量','week_vectors':'日摘要向量',
    'month_vectors':'周摘要向量','final_vectors':'月摘要／项目／Memory 向量'}
SUCCESS={'completed','complete','passed','committed','reused','empty'}
_run=ContextVar('build_run',default=None)
_stage=ContextVar('build_stage',default=None)


def current_run():return _run.get()
def current_stage():return _stage.get()


def configure(**fields):
    if current_stage():current_stage().configure(**fields)


def item(ident,status,**fields):
    if current_stage():current_stage().item(ident,status,**fields)


def phase(label,**fields):
    if current_stage():current_stage().phase(label,**fields)


def bind(fn):
    context=copy_context()
    return lambda *a,**k:context.run(fn,*a,**k)


def model_name(provider):
    if provider is None:return None
    for name in ('generation_config','config'):
        config=getattr(provider,name,None)
        secret=getattr(config,'api_key',None)
        if secret and current_run():current_run().secrets.add(secret)
        value=getattr(config,'model',None)
        if isinstance(value,str):return value
    signature=getattr(provider,'cache_signature',{})
    signature=signature() if callable(signature) else signature
    if isinstance(signature,dict) and isinstance(signature.get('model'),str):return signature['model']
    return type(provider).__name__+'（未声明模型）'


class BuildRun:
    def __init__(self,workspace,steps,*,mode='auto',stream=None,log_dir=None,heartbeat_seconds=10):
        if mode not in {'auto','bar','plain','off'}:raise ValueError('Unknown progress mode')
        self.workspace=checked_path(workspace);self.steps=list(steps)
        self.stream=stream if stream is not None else sys.stderr
        self.mode=('bar' if self.stream.isatty() else 'plain') if mode=='auto' else mode
        ident=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-')+uuid4().hex[:8]
        self.run_id=ident;self.command_failed=False
        self.log_dir=checked_path(log_dir or self.workspace.parent/'.build-logs'/self.workspace.name/ident)
        self.lock=threading.RLock();self.stages=[];self.sequence=0
        self.secrets={v for k,v in os.environ.items() if v and k in {'WORKMEM_API_KEY','OPENAI_API_KEY','ANTHROPIC_API_KEY'}}
        self.stop=threading.Event();self.interval=heartbeat_seconds;self.started=time.monotonic()

    def clean(self,value):
        if isinstance(value,str):
            for secret in self.secrets:value=value.replace(secret,'[REDACTED]')
            return value
        if isinstance(value,dict):
            return {k:'[REDACTED]' if k.lower() in {'api_key','authorization','prompt','raw','content','text'} else self.clean(v) for k,v in value.items()}
        if isinstance(value,(list,tuple)):return [self.clean(v) for v in value]
        return value

    def emit(self,event,stage=None,message='',**fields):
        with self.lock:
            self.sequence+=1
            record=dict(event=event,sequence=self.sequence,timestamp=datetime.now(timezone.utc).isoformat(),
                run_id=self.run_id,elapsed_seconds=round(time.monotonic()-self.started,3),message=message,**fields)
            if stage:record.update(stage=stage.key,step=stage.number,steps=len(self.steps))
            record=self.clean(record)
            for filename,data in [('events.jsonl',json.dumps(record,ensure_ascii=False,allow_nan=False)),
                                   ('build.log',record['timestamp']+' '+(record.get('stage','run'))+' '+event+' '+json.dumps(record,ensure_ascii=False))]:
                path=checked_path(self.log_dir/filename)
                fd=os.open(path,os.O_WRONLY|os.O_APPEND|os.O_CREAT|os.O_NOFOLLOW,0o600)
                with os.fdopen(fd,'a',encoding='utf8') as stream:stream.write(data+'\n');stream.flush()
            return record

    def write(self,text):
        if self.mode=='off':return
        self.stream.write(self.clean(text)+'\n');self.stream.flush()

    def __enter__(self):
        private_directory(self.log_dir)
        self.token=_run.set(self)
        try:self.emit('run_start',workspace=str(self.workspace),plan=self.steps)
        except BaseException:
            _run.reset(self.token);raise
        if self.interval>0:
            self.thread=threading.Thread(target=self._heartbeat,daemon=True);self.thread.start()
        return self

    def _heartbeat(self):
        while not self.stop.wait(self.interval):
            with self.lock:
                for stage in self.stages:
                    if not stage.closed:stage.snapshot(heartbeat=True)

    def __exit__(self,kind,error,tb):
        self.stop.set()
        if hasattr(self,'thread'):self.thread.join(timeout=1)
        for stage in self.stages:
            if not stage.closed:stage.finish('failed' if error else 'interrupted')
        status='failed' if error or self.command_failed or any(s.status in {'failed','blocked','conflict'} for s in self.stages) else 'finished'
        try:
            self.emit('run_end',status=status)
            self.write(f'构建结束：{status} ｜ 总耗时 {time.monotonic()-self.started:.1f}s ｜ 日志：{self.log_dir}')
        finally:_run.reset(self.token)

    @contextmanager
    def step(self,key,**settings):
        stage=Stage(self,key);self.stages.append(stage);token=_stage.set(stage)
        try:
            stage.configure(**settings)
            yield stage
        except BaseException as error:
            self.emit('exception',stage,reason=str(error),traceback=traceback.format_exc())
            stage.finish('failed');raise
        finally:
            try:
                if not stage.closed:stage.finish(stage.status if stage.status!='running' else 'failed' if stage.failed else 'complete')
            finally:_stage.reset(token)


class Stage:
    def __init__(self,run,key):
        self.run=run;self.key=key;self.parent=key.replace('_vectors','')
        if self.parent=='final':self.parent='merge'
        self.number=run.steps.index(self.parent)+1 if self.parent in run.steps else 1
        self.label=LABELS.get(key,('  ↳ '+LABELS.get(self.parent,self.parent)+'向量构建') if key.endswith('_vectors') else key)
        self.total=None;self.workers=None;self.model=None;self.unit='项';self.done=0;self.failed=0
        self.new=0;self.reused=0;self.empty=0;self.items={};self.closed=False
        self.bar=None;self.status='running';self.last_phase='准备';self.started=time.monotonic();self.last_plain=0

    def configure(self,**fields):
        with self.run.lock:
            before=(self.total,self.workers,self.model,self.unit)
            for k in ('total','workers','model','unit'):
                if k in fields:setattr(self,k,fields[k])
            if hasattr(self,'configured') and before==(self.total,self.workers,self.model,self.unit):return
            self.configured=True
            self.run.emit('stage_configure',self,total=self.total,workers=self.workers,model=self.model,unit=self.unit)
            self.run.write(f'[步骤 {self.number}/{len(self.run.steps)}] {self.label} ｜ 并发：{self.workers if self.workers is not None else "待确定"} ｜ 模型：{self.model or "待初始化"}')
            if self.run.mode=='bar':
                if self.bar is None:
                    from tqdm import tqdm
                    self.bar=tqdm(total=self.total,initial=self.done,desc=f'[步骤 {self.number}/{len(self.run.steps)}] {self.label}',
                        unit=self.unit,file=self.run.stream,dynamic_ncols=True,mininterval=.2,leave=True,
                        bar_format='{desc} |{bar}| {n_fmt}/{total_fmt} {unit} [{elapsed}<{remaining}, {rate_fmt}] {postfix}')
                else:self.bar.total=self.total;self.bar.unit=self.unit
            self.snapshot(force=True)

    def counters(self):
        return dict(done=self.done,total=self.total,new=self.new,reused=self.reused,empty=self.empty,failed=self.failed)

    def snapshot(self,*,force=False,heartbeat=False):
        with self.run.lock:
            summary=f'新完成 {self.new} 复用 {self.reused} 空 {self.empty} 失败 {self.failed} ｜ {self.last_phase}'
            if self.bar is not None:
                self.bar.n=self.done;self.bar.set_postfix_str(self.run.clean(summary),refresh=False)
                if force or heartbeat:self.bar.refresh()
                else:self.bar.update(0)
            now=time.monotonic()
            if self.run.mode=='plain' and (force or heartbeat or now-self.last_plain>=self.run.interval):
                self.run.write(f'  {self.label} {self.done}/{self.total if self.total is not None else "?"} {self.unit} ｜ {summary} ｜ 已耗时 {now-self.started:.1f}s')
                self.last_plain=now
            if heartbeat:self.run.emit('heartbeat',self,phase=self.last_phase,**self.counters())

    def set_counts(self,done,*,reused=0,new=None,empty=0,failed=0):
        with self.run.lock:
            self.done=done;self.reused=reused;self.empty=empty;self.failed=failed
            self.new=done-reused-empty if new is None else new
            self.run.emit('progress',self,**self.counters());self.snapshot()

    def item(self,ident,status,**fields):
        with self.run.lock:
            if self.items.get(ident)==status:return
            self.items[ident]=status
            self.done=sum(s in SUCCESS for s in self.items.values())
            self.failed=sum(s in {'failed','blocked','conflict'} for s in self.items.values())
            self.reused=sum(s=='reused' for s in self.items.values());self.empty=sum(s=='empty' for s in self.items.values())
            self.new=self.done-self.reused-self.empty
            self.last_phase=str(ident)+' '+status
            self.run.emit('item',self,item_id=ident,status=status,**self.counters(),**fields);self.snapshot()

    def phase(self,label,**fields):
        with self.run.lock:
            self.last_phase=label+(' '+str(fields['item_id']) if 'item_id' in fields else '')
            if fields.get('correction'):
                self.last_phase+=f' {fields["correction"]}/{fields.get("max_corrections","?")}'
            self.run.emit('phase',self,phase=label,**fields);self.snapshot()

    def finish(self,status):
        if self.closed:return
        self.closed=True;self.status=status;self.last_phase=status;self.snapshot(force=True)
        if self.bar is not None:self.bar.close()
        self.run.emit('stage_end',self,status=status,**self.counters(),duration_seconds=round(time.monotonic()-self.started,3))


def call_step(key,operation,*args,**kwargs):
    if current_run() is None:return operation(*args,**kwargs)
    provider=kwargs.get('generator') or kwargs.get('agent')
    model=model_name(provider)
    if model is None and key in {'node','day','week','month','merge'}:
        from graph_context_mem.providers.generation import generation_model
        model=generation_model({'node':'node_summary','day':'daily_replay','week':'weekly_replay','month':'monthly_replay','merge':'monthly_merge'}[key])
    config=kwargs.get('config')
    settings=dict(workers=getattr(config,'workers',1 if key=='merge' else 0 if key=='prepare' else None),
                  model='无需模型' if key=='prepare' else model)
    with current_run().step(key,**settings) as stage:
        result=operation(*args,**kwargs)
        if key=='prepare':
            stage.configure(total=1,workers=0,model='无需模型',unit='工作区');stage.item('workspace','completed')
        if isinstance(result,dict):
            if stage.total is None and 'total' in result:stage.configure(total=result['total'])
            status=result.get('status','complete')
            if status in {'failed','blocked','conflict','error'}:
                stage.phase('阶段失败',reason=result.get('failure') or result.get('blocked_reasons') or result.get('errors'),
                    error_log_path=result.get('error_log_path'),error_paths=result.get('error_paths'),
                    diagnostics_dir=result.get('diagnostics_dir'))
            stage.finish(status)
        return result


def plan(command,window_limit=None):
    if command=='build':return ['prepare','node','day','week','month']+([] if window_limit else ['merge'])
    return {'prepare':['prepare'],'summarize':['node'],'replay-days':['day'],'replay-weeks':['week'],
        'replay-months':['month']+([] if window_limit else ['merge']),'merge-months':['merge'],'index-vectors':['vectors']}[command]


def merge_schedule(windows,prior,mode,finalize_tail=False):
    """Count exactly the batches executable by the existing native schedule."""
    old=len(prior['batches']);cursor=len(prior['processed_window_ids']);count=old
    if mode=='incremental_single':
        if cursor==0 and len(windows)<2:return count
        while cursor<len(windows):
            cursor+=1 if cursor else 2;count+=1
    elif mode=='incremental_pairs':
        while cursor<len(windows):cursor+=min(2,len(windows)-cursor);count+=1
    else:
        cursor=cursor-1 if cursor else 0
        while cursor+3<=len(windows) or (finalize_tail and count and len(windows)-cursor==2):
            size=min(3,len(windows)-cursor);count+=1;cursor+=size-1
    return count


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.build_progress')
del _preserve_public_identity
