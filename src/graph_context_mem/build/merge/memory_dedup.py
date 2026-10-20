"""Exact active Memory normalization, with lossless superseded identities.

``attributes._controller_memory_dedup`` is reserved for controller redirects.
Any active record already containing that key is excluded, never overwritten.
All other metadata, including absent versus explicit scope/attributes, must match.
"""
import copy
import json


MARKER = '_controller_memory_dedup'


def _counts(memory):
    rows = [row for rows in memory.values() for row in rows]
    return dict(total=len(rows), **{status: sum(row['status'] == status for row in rows)
        for status in ('active', 'uncertain', 'superseded')})


def deduplicate_memory_payload(payload, prior_memory):
    """Return a detached proposal and audit; validation belongs to the helper below."""
    normalized = copy.deepcopy(payload)
    report = dict(schema_version=1, marker_namespace='attributes.' + MARKER,
        before=_counts(payload['memory']), merged_groups=[], duplicate_groups=[], conflicts=[])
    for kind, rows in normalized['memory'].items():
        prior_order = {row['id']: index for index, row in enumerate(prior_memory.get(kind, []))}
        groups = {}
        for row in rows:
            if row['status'] == 'active':
                groups.setdefault(row['statement'].strip(), []).append(row)
        for statement, group in groups.items():
            if len(group) < 2:
                continue
            report['duplicate_groups'].append(dict(type=kind, statement=statement,
                ids=[row['id'] for row in group]))
            partitions = {}
            for row in group:
                attributes = row.get('attributes')
                if not isinstance(attributes, dict) and 'attributes' in row:
                    report['conflicts'].append(dict(type=kind, ids=[row['id']], reason='non-object attributes'))
                    continue
                if isinstance(attributes, dict) and MARKER in attributes:
                    report['conflicts'].append(dict(type=kind, ids=[row['id']], reason='reserved marker present'))
                    continue
                metadata = {key: value for key, value in row.items() if key not in
                    {'id', 'statement', 'status', 'evidence_node_ids', 'source_memory_refs'}}
                key = json.dumps(metadata, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
                partitions.setdefault(key, []).append(row)
            if len(partitions) > 1:
                report['conflicts'].append(dict(type=kind, ids=[row['id'] for row in group],
                    reason='scope/attributes metadata differ', partitions=[
                        [row['id'] for row in partition] for partition in partitions.values()]))
            for partition in partitions.values():
                if len(partition) < 2:
                    continue
                ordered = sorted(partition, key=lambda row: (
                    row['id'] not in prior_order, prior_order.get(row['id'], 0), row['id']))
                canonical = ordered[0]
                for field in ('evidence_node_ids', 'source_memory_refs'):
                    canonical[field] = list(dict.fromkeys(ref for row in ordered for ref in row[field]))
                for row in ordered[1:]:
                    row['status'] = 'superseded'
                    row.setdefault('attributes', {})[MARKER] = dict(canonical_id=canonical['id'],
                        reason='exact active statement and metadata duplicate', version=1)
                report['merged_groups'].append(dict(type=kind, canonical_id=canonical['id'],
                    superseded_ids=[row['id'] for row in ordered[1:]],
                    reason='statement.strip() and exact metadata match'))
    report['after'] = _counts(normalized['memory'])
    return normalized, report


def validate_and_deduplicate(prior, payload, catalog):
    """Validate the raw proposal first, then normalize and validate again."""
    from graph_context_mem.build.merge.state import transition
    transition(prior, payload, catalog)
    normalized, report = deduplicate_memory_payload(payload, prior['memory'])
    return transition(prior, normalized, catalog), normalized, report


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.memory_dedup')
del _preserve_public_identity
