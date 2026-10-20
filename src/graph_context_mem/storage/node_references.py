"""Small Replay envelopes; raw evidence is resolved only from an explicit catalog."""
from collections.abc import Mapping
import copy
import hashlib
import json
import re


def node_digest(node):
    """Bind all enriched node fields, independent of JSON object key ordering."""
    try:
        text = json.dumps(node, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
        return hashlib.sha256(text.encode('utf-8')).hexdigest()
    except (TypeError, ValueError, UnicodeError) as error:
        raise ValueError('Node must be finite UTF-8 JSON') from error


def node_catalog(rows):
    """Index actual nodes, allowing identical overlap but rejecting conflicting bodies."""
    pairs = rows.items() if isinstance(rows, Mapping) else ((None, n) for n in rows)
    result = {}
    for key, node in pairs:
        if not isinstance(node, dict) or not isinstance(node.get('node_id'), str) or not node['node_id'].strip():
            raise ValueError('Node catalog requires node objects with nonempty node_id')
        ident = node['node_id']
        if key is not None and key != ident:
            raise ValueError('Node catalog key disagrees with node_id')
        digest = node_digest(node)
        if ident in result and node_digest(result[ident]) != digest:
            raise ValueError(f'Conflicting raw node in catalog: {ident!r}')
        result[ident] = copy.deepcopy(node)
    return result


def _references(value):
    ids, digests = value.get('node_ids'), value.get('node_digests')
    if (not isinstance(ids, list) or any(not isinstance(n, str) or not n.strip() for n in ids)
            or len(ids) != len(set(ids))):
        raise ValueError('Replay node_ids must be an ordered array of unique nonempty IDs')
    if not isinstance(digests, dict) or set(digests) != set(ids):
        raise ValueError('Replay node_digests must cover node_ids exactly')
    if any(not isinstance(d, str) or not re.fullmatch(r'[0-9a-f]{64}', d) for d in digests.values()):
        raise ValueError('Replay node digest must be lowercase SHA-256')
    return ids, digests


def compact_replay(value):
    """Copy derived fields and ordered content-verified references, never raw nodes."""
    if not isinstance(value, dict):
        raise ValueError('Replay must be an object')
    if 'nodes' not in value:
        _references(value)
        return copy.deepcopy(value)
    if 'node_ids' in value or 'node_digests' in value:
        raise ValueError('Replay cannot mix inline and reference node schemas')
    rows = value['nodes']
    if not isinstance(rows, list):
        raise ValueError('Inline Replay nodes must be an array')
    indexed = node_catalog(rows)
    if len(indexed) != len(rows):
        raise ValueError('Replay cannot contain duplicate node IDs')
    result = copy.deepcopy({key: v for key, v in value.items() if key != 'nodes'})
    result['node_ids'] = [n['node_id'] for n in rows]
    result['node_digests'] = {ident: node_digest(node) for ident, node in indexed.items()}
    return result


def materialize_replay(value, node_catalog=None):
    """Legacy inputs stay readable; compact inputs require exact supplied evidence."""
    if not isinstance(value, dict):
        raise ValueError('Replay must be an object')
    if 'nodes' in value:
        compact_replay(value)  # Reject ambiguous/malformed legacy envelopes as well.
        return copy.deepcopy(value)
    ids, digests = _references(value)
    if ids and node_catalog is None:
        raise ValueError('Reference Replay requires an explicit node catalog')
    if node_catalog is not None and not isinstance(node_catalog, Mapping):
        raise ValueError('Explicit node catalog must be an ID-to-node mapping')
    nodes = []
    for ident in ids:
        node = node_catalog.get(ident)
        if not isinstance(node, dict) or node.get('node_id') != ident:
            raise ValueError(f'Replay references missing source node: {ident!r}')
        if node_digest(node) != digests[ident]:
            raise ValueError(f'Replay source content digest mismatch: {ident!r}')
        nodes.append(copy.deepcopy(node))
    result = copy.deepcopy({k: v for k, v in value.items() if k not in {'node_ids', 'node_digests'}})
    result['nodes'] = nodes
    return result


def compact_state(value):
    """Agent/public view; native immutable revision storage remains compatible."""
    result = copy.deepcopy(value)
    for project in result.get('projects', []):
        project.pop('nodes', None)
    if isinstance(result.get('nodes'), Mapping):
        result['nodes'] = list(result['nodes'].values())
    return compact_replay(result)


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.replay_node_references')
del _preserve_public_identity
