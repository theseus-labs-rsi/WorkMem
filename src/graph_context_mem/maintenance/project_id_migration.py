"""Zero-model publication of a short-ID query snapshot, never in-place rewriting."""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import uuid

from graph_context_mem.build.workspace import atomic_json, checked_path, read_object
from graph_context_mem.build.node.models import digest
from graph_context_mem.retrieval.catalog import load_replay_snapshot
from graph_context_mem.storage import project_ids as identity


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _published_files(root, manifest):
    paths={'manifest.json','.pipeline/identity.json','undated-nodes.jsonl'}
    paths.update(manifest['source'][kind]['snapshot'] for kind in ('nodes','edges'))
    paths.update(row['snapshot'] for row in manifest['source'].get('attachments',[]))
    for day in manifest['days']:
        paths.update(day['path']+'/'+name for name in ('nodes.jsonl','edges.jsonl','replay.json')
                     if (root/day['path']/name).is_file())
    paths.update(week['path']+'/replay.json' for week in manifest['weeks']
                 if (root/week['path']/'replay.json').is_file())
    paths.update('replay-'+row['id']+'.json' for row in manifest.get('monthly_replay',{}).get('windows',[])
                 if (root/('replay-'+row['id']+'.json')).is_file())
    if (root/'replay-final.json').is_file():paths.add('replay-final.json')
    for relative in paths:
        path=checked_path(root/relative)
        if root not in path.parents or not path.is_file():
            raise ValueError(f'Invalid published source file {relative!r}')
    return sorted(paths)


_OPAQUE={'nodes','node_ids','node_digests','evidence_node_ids','source_project_refs','source_memory_refs',
         'summary','statement','name','title','aliases','raw','raw_node','raw_content'}


def rewrite_project_refs(value, mapping):
    """Exact structured references only; never rewrite prose or source evidence."""
    if isinstance(value,dict):
        return {mapping.get(k,k):(v if k in _OPAQUE else rewrite_project_refs(v,mapping)) for k,v in value.items()}
    if isinstance(value,list):return [rewrite_project_refs(v,mapping) for v in value]
    if isinstance(value,str):return mapping.get(value,value)
    return value


def _semantic_view(snapshot, mapping):
    projects=[];memory=[]
    for row in snapshot.records.values():
        if row['kind']=='project':
            projects.append([row['level'],row['origin_id'],row['title'],row.get('status'),row['summary'],
                row['node_ids'],row['evidence_node_ids'],rewrite_project_refs(row.get('aliases',[]),{})])
        elif row['kind']=='memory':
            memory.append([row['level'],row['id'],row['summary'],row.get('memory_kind'),row.get('status'),
                rewrite_project_refs(row.get('scope'),mapping),row['evidence_node_ids']])
    edges=[[edge['id'],mapping.get(edge['source_id'],edge['source_id']),
        mapping.get(edge['target_id'],edge['target_id']),edge['relation_type'],edge['origin'],edge['evidence_node_ids']]
        for edge in snapshot.edges]
    normalize=lambda rows:sorted(json.dumps(r,ensure_ascii=False,sort_keys=True) for r in rows)
    return dict(projects=normalize(projects),memory=normalize(memory),edges=normalize(edges))


def migrate_published_project_ids(workspace, output_dir):
    """Create a new validated query source; old snapshots/private jobs are retained."""
    source=checked_path(workspace);destination=checked_path(output_dir)
    if destination.exists():raise ValueError('Migration destination already exists')
    if destination==source or source in destination.parents or destination in source.parents:
        raise ValueError('Migration source and destination must be separate trees')
    if not destination.parent.is_dir():raise ValueError('Migration destination parent must exist')
    before=load_replay_snapshot(source)
    manifest=read_object(source/'manifest.json')
    files=_published_files(source,manifest);hashes={name:_sha(source/name) for name in files}
    weekly={};mapping={};owners={}
    for week in manifest['weeks']:
        relative=week['path']+'/replay.json'
        if relative not in hashes:continue
        value=read_object(source/relative)
        short=identity.project_ids_for(value['id'],value['projects'])
        for name,ident in short.items():
            identity.reserve_project_id(owners,ident,('week',value['id'],name))
            old=value.get('project_ids',{}).get(name) or f"week:{value['id']}:project:{digest(name)[:20]}"
            mapping[old]=ident
        weekly[relative]={**value,'project_ids':short}
    final=None
    if 'replay-final.json' in hashes:
        final=read_object(source/'replay-final.json')
        for project in final['projects']:
            old=project['id'];match=re.fullmatch('global-project:([0-9a-f]{64})',old)
            ident=match[1][:8] if match else old
            if not re.fullmatch('[0-9a-f]{8}',ident):raise ValueError(f'Unsupported historical project ID {old!r}')
            identity.reserve_project_id(owners,ident,('final',old))
            mapping[old]=ident
    # Month identities are derived from the published window and project name.
    for row in before.records.values():
        if row['kind']=='project' and row['level']=='month':
            ident=row['id']
            identity.reserve_project_id(owners,ident,('month',row['origin_id'],row['title']))
            old=f"month:{row['origin_id']}:project:{digest(row['title'])[:20]}"
            mapping[old]=ident
    stage=Path(tempfile.mkdtemp(prefix='.'+destination.name+'-staging-',dir=destination.parent))
    receipt=dict(status='prepared',source_workspace=str(source),output_workspace=str(destination),
        source_snapshot_id=before.snapshot_id,model_calls=0,resumable_private_jobs=False,
        recovery_copy=str(source),project_id_mapping=mapping,source_sha256=hashes,changed_files=[])
    try:
        for name in files:
            target=stage/name;target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copy2(source/name,target)
        for name in files:
            derived=(name.endswith('/replay.json') or re.fullmatch(r'replay-\d{4}-\d{2}-\d{2}_\d{4}-\d{2}-\d{2}\.json',name))
            if not derived:continue
            original=read_object(source/name)
            value=rewrite_project_refs(weekly.get(name,original),mapping)
            if value!=original:
                atomic_json(stage/name,value);receipt['changed_files'].append(name)
        if final is not None:
            updated=rewrite_project_refs(final,mapping)
            if updated!=final:
                revision='rev-'+uuid.uuid4().hex
                updated['revision']=revision
                manifest['project_evolution']={**manifest['project_evolution'],'current_revision':revision}
                atomic_json(stage/'replay-final.json',updated)
                atomic_json(stage/'manifest.json',manifest)
                receipt['changed_files']+=['replay-final.json','manifest.json']
        after=load_replay_snapshot(stage)
        if before.nodes!=after.nodes or _semantic_view(before,mapping)!=_semantic_view(after,{}):
            raise ValueError('Project ID migration changed source evidence or semantic content')
        project_rows=[r for r in after.records.values() if r['kind']=='project']
        if any(not re.fullmatch('[0-9a-f]{8}',r['id']) for r in project_rows):
            raise ValueError('Published project ID was not shortened')
        if any(_sha(source/name)!=checksum for name,checksum in hashes.items()):
            raise ValueError('Published source changed during migration; not publishing')
        receipt.update(status='complete',snapshot_id=after.snapshot_id,
            source_files_unchanged=True,semantic_content_unchanged=True,node_count=len(after.nodes),
            projects_by_level=dict(Counter(r['level'] for r in project_rows)),
            memory_count=sum(r['kind']=='memory' for r in after.records.values()),edge_count=len(after.edges))
        atomic_json(stage/'project-id-migration.json',receipt)
        if destination.exists():raise ValueError('Migration destination appeared during preflight')
        os.rename(stage,destination)
        return receipt
    except BaseException as error:
        receipt.update(status='failed',error_type=type(error).__name__,error=str(error),staging_dir=str(stage))
        atomic_json(stage/'project-id-migration.json',receipt)
        raise


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace',required=True)
    parser.add_argument('--output-dir',required=True)
    args=parser.parse_args(argv)
    report=migrate_published_project_ids(args.workspace,args.output_dir)
    print(json.dumps({k:v for k,v in report.items() if k not in {'project_id_mapping','source_sha256'}},ensure_ascii=False))
    return 0


if __name__=='__main__':raise SystemExit(main())
