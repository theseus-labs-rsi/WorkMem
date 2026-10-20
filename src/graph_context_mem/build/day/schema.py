"""Source-bound daily node indexes; original evidence stays in nodes.jsonl."""
from copy import deepcopy


def project_daily_nodes(nodes):
    """Only derived summaries and exact evidence IDs belong in persisted views."""
    result = []
    for node in nodes:
        aliases = [node[key] for key in ('topsummary', 'top_summary') if key in node]
        if len(aliases) == 2 and aliases[0] != aliases[1]:
            raise ValueError('Ambiguous node topsummary aliases')
        result.append({'node_id': node['node_id'],
                       'summary': deepcopy(node.get('summary') if node.get('summary') is not None else []),
                       'top_summary': (aliases[0] if aliases else '') or '',
                       **({'summary_status':node['summary_status']} if 'summary_status' in node else {})})
    return result


def validate_daily_result(value, day, nodes, *, allow_legacy=True):
    """Authenticate either exact compact indexes or exact legacy full inputs.

    Never project an untrusted output before comparing it: that would hide extra
    fields, modified original bodies, or foreign nodes in a legacy result.
    """
    from graph_context_mem.build.day.runner import _validate

    expected = project_daily_nodes(nodes)
    if (not isinstance(value, dict) or set(value) != {'id', 'nodes', 'summary', 'memory'}
            or value['id'] != day
            or not (value['nodes'] == expected or allow_legacy and value['nodes'] == nodes)):
        raise ValueError(f'Daily Replay must retain exact compact node index and date: {day}')
    from graph_context_mem.common.content_status import contentless_ids, reject_contentless_evidence
    payload = {key: value[key] for key in ('summary', 'memory')}
    reject_contentless_evidence(payload, nodes)
    _validate(payload, {n['node_id'] for n in nodes} - contentless_ids(nodes))


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.daily_replay_schema')
del _preserve_public_identity
