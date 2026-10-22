"""Exact node handles and bounded original-body traversal, never guessed IDs."""
from hashlib import sha256


def resolve_node(service, *, node_id=None, ref=None, as_of=None):
    from graph_context_mem.retrieval.service import _date
    _date(as_of,'as_of')
    if ref is not None:
        record=service._record(ref)
        if record['kind']!='node':raise ValueError('ref must identify a source node')
        if node_id is not None and node_id!=record['id']:raise ValueError('node_id and ref disagree')
        node_id=record['id']
    if node_id not in service._nodes:raise ValueError('Unknown node ID; copy node_id or the complete ref from an actual node card')
    if not service._eligible(service._nodes[node_id],dict(as_of=as_of)):
        raise ValueError('Node is not available at as_of')
    return node_id


def list_node_sections(service, *, node_id=None, ref=None, query='', limit=50, cursor=None, max_chars=8000, as_of=None):
    from graph_context_mem.retrieval.service import _body_sections,_json,_int,_tokens
    node_id=resolve_node(service,node_id=node_id,ref=ref,as_of=as_of)
    _int(limit,'limit',maximum=50);_int(max_chars,'max_chars')
    if not isinstance(query,str):raise ValueError('query must be a string')
    sections=_body_sections(service.snapshot.nodes[node_id])
    terms=set(_tokens(query))
    if query.strip():
        sections=[s for s in sections if query.casefold() in s['text'].casefold() or terms.intersection(_tokens(s['text']))]
    binding=sha256(_json(['sections',node_id,query,limit,max_chars,as_of]).encode()).hexdigest()
    pos=service._position(cursor,binding,len(sections));out=service._envelope()
    out.update(node_id=node_id,total_matches=len(sections),sections_are_original=True)
    while pos<len(sections) and len(out['items'])<limit:
        section=sections[pos]
        item=dict(id=section['id'],chars=len(section['text']),preview=section['text'][:160],
            read={'tool':'read_node_content','arguments':dict(node_id=node_id,section_id=section['id'],as_of=as_of)})
        nxt=service._cursor(binding,pos+1) if pos+1<len(sections) else None
        trial={**out,'items':out['items']+[item],'next_cursor':nxt,'truncated':bool(nxt)}
        if len(_json(trial))>max_chars:
            if not out['items']:
                out.update(status='budget_too_small',required_min_chars=len(_json(trial)))
            break
        out=trial;pos+=1
    out.update(next_cursor=service._cursor(binding,pos) if pos<len(sections) else None,truncated=pos<len(sections))
    if len(_json(out))>max_chars and not out['items']:
        return dict(status='budget_too_small',snapshot_id=service.snapshot.snapshot_id,items=[],required_min_chars=len(_json(out)))
    return out


def read_node_contents(service, *, node_ids, cursor=None, max_chars=24000, as_of=None):
    from graph_context_mem.retrieval.service import _json,_int
    _int(max_chars,'max_chars')
    if not isinstance(node_ids,list) or not 1<=len(node_ids)<=20 or any(not isinstance(n,str) for n in node_ids):
        raise ValueError('node_ids must contain 1 to 20 canonical node IDs')
    # Validate the entire batch before reading; never silently discard a bad ID.
    for ident in node_ids:resolve_node(service,node_id=ident,as_of=as_of)
    if len(set(node_ids))!=len(node_ids):raise ValueError('Duplicate node IDs in batch')
    binding=sha256(_json(['original_batch',node_ids,max_chars,as_of]).encode()).hexdigest()
    base=1000000001
    position=service._position(cursor,binding,len(node_ids)*base)
    index,offset=divmod(position,base)
    out=service._envelope()
    out.update(read_mode='batch_original',next_cursor=service._cursor(binding,position),truncated=True)
    while index<len(node_ids):
        available=max_chars-len(_json(out))-64
        if available<1:
            if not out['items']:out.update(status='budget_too_small',required_min_chars=len(_json(out))+1)
            break
        page=service.read_node_content(node_id=node_ids[index],offset=offset,
            max_chars=min(50000,available),as_of=as_of)
        if page.get('status')=='budget_too_small':
            if not out['items']:out.update(status='budget_too_small',required_min_chars=max_chars-available+page['required_min_chars'])
            break
        following=page['next_offset']
        next_index,next_offset=(index+1,0) if following is None else (index,following)
        nxt=service._cursor(binding,next_index*base+next_offset) if next_index<len(node_ids) else None
        trial={**out,'items':out['items']+[page],'next_cursor':nxt,'truncated':bool(nxt)}
        if len(_json(trial))>max_chars:
            if not out['items']:out.update(status='budget_too_small',required_min_chars=len(_json(trial)))
            break
        out=trial;index,offset=next_index,next_offset
    if len(_json(out))>max_chars and not out['items']:
        return dict(status='budget_too_small',snapshot_id=service.snapshot.snapshot_id,items=[],required_min_chars=len(_json(out)))
    return out
