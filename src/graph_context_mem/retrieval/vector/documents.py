"""Content-addressed passages and explicit, versioned navigation memberships."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json

from graph_context_mem.common.node_text import NODE_TEXT_LAYOUT, NODE_TEXT_SECTION, intersect_source_spans, node_text_view

STAGES = ('node', 'day', 'week', 'month', 'merge', 'final')
KINDS = ('node_chunk', 'node_summary', 'node_top_summary', 'day_summary',
         'week_summary', 'month_summary', 'final_summary', 'project', 'memory')


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class VectorConfig:
    chunk_chars: int = 3000
    overlap_chars: int = 0
    node_text_layout: str = NODE_TEXT_LAYOUT
    document_schema: str = 'all-derived-v3'

    def __post_init__(self):
        if (type(self.chunk_chars) is not int or self.chunk_chars < 1 or
                type(self.overlap_chars) is not int or not 0 <= self.overlap_chars < self.chunk_chars):
            raise ValueError('chunk_chars must be positive and overlap_chars in [0, chunk_chars)')
        if self.node_text_layout != NODE_TEXT_LAYOUT:
            raise ValueError('Unsupported node text layout')
        if self.document_schema != 'all-derived-v3':
            raise ValueError('Unsupported vector document schema')


def chunks(text, config):
    for start in range(0, len(text), config.chunk_chars - config.overlap_chars):
        end = min(len(text), start + config.chunk_chars)
        yield start, end, text[start:end]
        if end == len(text):
            break


def text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return '\n'.join(text(v) for v in value)
    if isinstance(value, dict):
        return '\n'.join(f'{k}: {text(v)}' for k, v in value.items())
    return '' if value is None else str(value)


def body_sections(node):
    # One parser for both chunk offsets and read_node_content's section API.
    from graph_context_mem.retrieval.service import _body_sections
    return _body_sections(node)


def vector_documents(snapshot, *, config=VectorConfig(), stage='final'):
    if stage not in STAGES:
        raise ValueError('Unknown vector build stage')
    upto = STAGES.index(stage)
    records = snapshot.records
    windows = sorted((r for r in records.values() if r['kind'] == 'window'),
                     key=lambda r: (r['start_date'], r['end_date'], r['id']))
    node_links = defaultdict(list)
    projects = [r for r in records.values() if r['kind'] == 'project' and r.get('status') != 'merged']
    final_projects = [r for r in projects if r['level'] == 'final']
    projects = final_projects or projects
    for r in [*windows, *projects]:
        for n in r.get('node_ids', []):
            node_links[n].append(r)

    def link(r, basis):
        return {k: r.get(k) for k in ('ref', 'id', 'level', 'kind', 'title', 'available_from')} | {'basis': basis}

    def passages(record, kind, section_id, content, *, node=None, source_spans=None):
        if not content.strip():
            return
        nodes = record.get('node_ids', [])
        refs = {}
        for n in nodes:
            for r in node_links[n]:
                basis = 'project_evidence' if r['kind'] == 'project' else 'window_contains_source'
                refs[r['ref']] = link(r, basis)
        if node is not None:
            months = [r for r in windows if r['level'] == 'month' and node in r.get('node_ids', [])]
            owner = months[0]['ref'] if months else None
            refs = {k:v for k,v in refs.items() if v['level'] != 'month' or v['kind']!='window' or k == owner}
        if kind in {'project','memory'}:
            # Scope belongs to this memory/project, not every sibling sharing a window.
            if kind=='project':
                refs={k:v for k,v in refs.items() if v['kind']!='project'}
            else:
                scope=record.get('scope') or {}
                scoped=scope.get('project_ids',[]) if isinstance(scope,dict) else []
                scoped={scoped} if isinstance(scoped,str) else set(scoped)
                if scoped:refs={k:v for k,v in refs.items() if v['kind']!='project' or v['id'] in scoped}
            refs[record['ref']] = link(record, 'source_record')
        version = digest([kind, record['id'], section_id, content])
        for start, end, part in chunks(content, config):
            ident = digest([snapshot.dataset, record['ref'], record['level'], kind,
                            record['id'], section_id, version, start, end])
            raw = kind == 'node_chunk'
            read = {'tool':'read_node_content', 'arguments':{
                'node_id':node, 'format':'text', 'section_id':section_id, 'offset':start}}
            if not raw:
                read = {'tool':'get_record', 'arguments':{'ref':record['ref'], 'view':'detail'}}
            document = dict(document_id=ident, kind=kind, level=record['level'], source_id=record['id'],
                source_ref=record['ref'], source_version=version, node_id=node,
                node_ids=list(nodes), evidence_node_ids=record.get('evidence_node_ids', []),
                section_id=section_id, start_offset=start, end_offset=end, text=part,
                title=record.get('title',''), start_date=record['start_date'], end_date=record['end_date'],
                available_from=record.get('available_from',record['end_date']),
                status=record.get('status','active' if record['kind'] == 'memory' else 'published'), memory_kind=record.get('memory_kind'),
                links=sorted(refs.values(),key=lambda l:(l['level'],l['kind'],l['id'])), read=read)
            if raw:
                document.update(text_layout=NODE_TEXT_LAYOUT,
                    source_spans=intersect_source_spans(source_spans or [],start,end))
            yield document

    for record in sorted(records.values(), key=lambda r:(r['level'],r['kind'],r['id'])):
        if record['kind'] == 'node':
            ident = record['id']; node = snapshot.nodes[ident]
            content, source_spans = node_text_view(node)
            yield from passages(record,'node_chunk',NODE_TEXT_SECTION,content,node=ident,source_spans=source_spans)
            if upto >= 1:
                for i, value in enumerate(node.get('summary', [])):
                    yield from passages(record,'node_summary',f'/summary/{i}',text(value),node=ident)
                yield from passages(record,'node_top_summary','/top_summary',
                    text(node.get('top_summary',node.get('topsummary',''))),node=ident)
        elif record['kind'] in {'window', 'summary'} and record['level'] in {'day','week','month','final'}:
            threshold = {'day':2,'week':3,'month':4,'final':5}[record['level']]
            if upto >= threshold:
                yield from passages(record,record['level']+'_summary','/summary',record.get('summary',''))
        elif record['kind'] in {'project', 'memory'} and upto >= {
                'day': 2, 'week': 3, 'month': 4, 'final': 5}.get(record['level'], 5):
            content = record.get('summary','')
            if record['kind'] == 'project':
                content = record.get('title','') + '\n' + content
            elif record.get('scope'):
                content += '\nApplicability: ' + text(record['scope'])
            yield from passages(record,record['kind'],'/summary',content)


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.hierarchical_documents')
del _preserve_public_identity
