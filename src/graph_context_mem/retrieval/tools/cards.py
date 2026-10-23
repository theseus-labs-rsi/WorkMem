"""Compact, directly navigable previews; no original-source content is read."""
from copy import deepcopy


def source_refs(api, record, scope):
    if record['kind'] == 'node':
        return []
    nodes = record.get('evidence_node_ids') or record.get('node_ids') or []
    refs = [api.service._nodes[n]['ref'] for n in nodes if n in api.service._nodes]
    refs += [ref for ref in record.get('source_refs', [])
             if ref in api.service.snapshot.records and api.service.snapshot.records[ref]['kind'] == 'node']
    return [ref for ref in dict.fromkeys(refs)
            if api._anchor_visible(api.service._record(ref), scope)]


def record_card(api, record, scope):
    native = api.service._card(record, filters={'as_of': scope.get('as_of')})
    keys = ('ref', 'kind', 'level', 'status', 'memory_kind', 'scope', 'summary',
            'summary_truncated', 'time_range', 'node_id')
    card = {k: deepcopy(native[k]) for k in keys if k in native}
    if native.get('title') and native['title'] != native.get('summary'):
        card['title'] = native['title']
    # A short project ID or original node ID is useful; generated memory IDs
    # repeat the already exact canonical ref without adding navigation value.
    if record['kind'] in {'node', 'project'}:
        card['id'] = record['id']
    if record['kind'] != 'node':
        refs = source_refs(api, record, scope)
        card.update(source_refs=refs[:2], source_count=len(refs), sources_truncated=len(refs) > 2)
    return card
