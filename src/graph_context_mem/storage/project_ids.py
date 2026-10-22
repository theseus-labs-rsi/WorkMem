"""Controller-owned short project identities; provenance hashes stay lossless."""
import hashlib
import json
import re


def short_project_id(parts):
    encoded=json.dumps(parts,ensure_ascii=False,separators=(',',':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()[:8]


def reserve_project_id(owners, ident, origin):
    """Detect collisions before dictionaries can silently replace an owner."""
    if ident in owners and owners[ident]!=origin:
        raise ValueError(f'Project ID collision {ident!r}: {owners[ident]!r} versus {origin!r}')
    owners[ident]=origin
    return ident


def project_ids_for(window_id, projects):
    owners={};result={}
    for name in projects:
        result[name]=reserve_project_id(owners,short_project_id([window_id,name]),(window_id,name))
    return result


def validate_project_ids(payload):
    if 'project_ids' not in payload:return
    mapping=payload['project_ids'];projects=payload.get('projects')
    if not isinstance(mapping,dict) or not isinstance(projects,dict) or set(mapping)!=set(projects):
        raise ValueError('project_ids must map exactly every project name to its short identity')
    owners={}
    for name,ident in mapping.items():
        if not isinstance(ident,str) or not re.fullmatch('[0-9a-f]{8}',ident):
            raise ValueError(f'project_ids[{name!r}] must be exactly eight lowercase hexadecimal characters')
        reserve_project_id(owners,ident,name)


def project_id_fields(payload):
    validate_project_ids(payload)
    return {'project_ids':payload['project_ids']} if 'project_ids' in payload else {}
