"""Stage hooks and no-generation backfill entrypoint for hierarchical vectors."""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import os
import traceback
from uuid import uuid4

from graph_context_mem.retrieval.vector.documents import VectorConfig, vector_documents
from graph_context_mem.build.workspace import atomic_json, checked_path
from graph_context_mem.retrieval.catalog import load_replay_snapshot


def embedding_identity(provider):
    config=getattr(provider,'config',None)
    if config is None:raise ValueError('Embedding model identity must be explicit')
    return config.base_url.rstrip('/')+'|'+config.model


def sync_workspace_vectors(workspace, *, stage='final', dataset=None, provider=None, model=None,
                           path=None, config=VectorConfig(), batch_size=32, dry_run=False,
                           final_store=None, progress=None):
    root=checked_path(workspace)
    snapshot=load_replay_snapshot(root,dataset=dataset,final_store=final_store)
    if dry_run:
        counts=Counter();missing=[]
        from graph_context_mem.retrieval.vector.documents import body_sections
        for node in snapshot.nodes.values():
            if not body_sections(node):missing.append(node['node_id'])
        for doc in vector_documents(snapshot,stage=stage,config=config):counts[doc['kind']]+=1
        return dict(status='dry_run',dataset=snapshot.dataset,source_snapshot_id=snapshot.snapshot_id,
            documents=sum(counts.values()),kind_counts=dict(counts),nodes=len(snapshot.nodes),
            levels=snapshot.levels,nodes_without_body_count=len(missing),nodes_without_body=missing,
            month_ownership='earliest_containing_published_window',diagnostics=snapshot.diagnostics)
    owned=provider is None
    if owned:
        from graph_context_mem.providers.embeddings import EmbeddingConfig,OpenAICompatibleEmbeddingProvider
        provider=OpenAICompatibleEmbeddingProvider(EmbeddingConfig.from_env())
    from graph_context_mem.retrieval.vector.hierarchical import VectorStore
    destination=checked_path(path or root/'.pipeline/vectors/index.sqlite3')
    def notify(value):
        atomic_json(destination.with_suffix('.progress.json'),value)
        if progress:progress(value)
    try:
        report=VectorStore(destination).sync(snapshot,provider=provider,model=model or embedding_identity(provider),
            config=config,stage=stage,batch_size=batch_size,progress=notify)
        report.update(dataset=snapshot.dataset,index_path=str(destination),stage=stage,
            final_store=str(checked_path(final_store)) if final_store else None)
        atomic_json(destination.with_suffix('.report.json'),report)
        if report['status']=='complete':
            atomic_json(destination.with_suffix('.binding.json'),dict(workspace=str(root),dataset=snapshot.dataset,
                final_store=report['final_store'],source_snapshot_id=snapshot.snapshot_id))
        return report
    finally:
        if owned:provider.close()


def sync_vectors_after_stage(args,stage):
    try:
        return sync_workspace_vectors(args.workspace,stage=stage,dataset=getattr(args,'vector_dataset',None),
            path=getattr(args,'vector_index',None),final_store=getattr(args,'vector_final_store',None),
            dry_run=getattr(args,'dry_run',False),batch_size=getattr(args,'embedding_batch_size',32),
            config=VectorConfig(chunk_chars=getattr(args,'chunk_chars',3000),overlap_chars=getattr(args,'overlap_chars',0)))
    except Exception as error:
        reason=str(error);trace=traceback.format_exc()
        for name in ('WORKMEM_API_KEY','OPENAI_API_KEY','ANTHROPIC_API_KEY'):
            key=os.environ.get(name)
            if key:reason=reason.replace(key,'[REDACTED]');trace=trace.replace(key,'[REDACTED]')
        path=checked_path(args.workspace)/'.pipeline/vectors'/('failure-'+uuid4().hex+'.json')
        report=dict(status='failed',stage=stage,error_type=type(error).__name__,reason=reason,error_log_path=str(path))
        atomic_json(path,{**report,'traceback':trace})
        return report


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.workspace_vectors')
del _preserve_public_identity
