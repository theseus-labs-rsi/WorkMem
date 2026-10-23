"""Presentation-only grouping; never infer equivalence from vector similarity."""
from copy import deepcopy

from graph_context_mem.retrieval.service import _json


def _key(api, record, scope):
    if record['kind'] != 'memory':
        return None
    payload = record.get('payload') or {}
    statement = payload.get('statement', record.get('summary', ''))
    statement = ' '.join(str(statement).split())
    sources = api._source_refs(record, scope)
    evidence = sorted(set(record.get('evidence_node_ids') or record.get('node_ids') or []))
    if not statement or not sources or not evidence:
        return None
    # Unknown semantic attributes are significant too (e.g. validity, confidence
    # or polarity). Only known construction/provenance fields are ignored.
    extra = {k: v for k, v in payload.items() if k not in {
        'id', 'statement', 'scope', 'status', 'evidence_node_ids', 'source_memory_refs'}}
    validity = {k: v for k, v in record.items() if
                k.startswith(('valid_', 'effective_')) or k in {'validity', 'time_interval'}}
    return _json([statement, record.get('memory_kind'), record.get('status'),
                  record.get('scope'), evidence, sorted(sources), extra, validity])


def group_memory_results(api, stream, scope):
    groups, output = {}, []
    for channel, card in stream:
        record = api.service._record(card['ref'])
        key = _key(api, record, scope)
        if key is None:
            output.append((channel, card))
            continue
        if key not in groups:
            entry = [channel, deepcopy(card), []]
            groups[key] = entry
            output.append(entry)
        entry = groups[key]
        representative = entry[1]
        entry[2].append({k: deepcopy(card[k]) for k in ('ref', 'level', 'time_range') if k in card})
        if channel == 'keyword':
            entry[0] = 'keyword'
        representative['matched_by'] = [name for name in ('keyword', 'vector') if
            name in representative.get('matched_by', []) or name in card.get('matched_by', [])]
        for name in ('keyword', 'vector'):
            rank = name + '_rank'
            if rank in card and (rank not in representative or card[rank] < representative[rank]):
                for field in (rank, name + '_score', 'matched_terms' if name == 'keyword' else 'matches'):
                    if field in card:
                        representative[field] = deepcopy(card[field])
                if name == 'vector':
                    representative.update(match_count=card['match_count'], matches_truncated=card['matches_truncated'])
    result = []
    for entry in output:
        channel, card = entry[:2]
        if len(entry) == 3 and len(entry[2]) > 1:
            card.update(group_count=len(entry[2]), variants=entry[2][:3], variants_truncated=len(entry[2]) > 3)
        result.append((channel, card))
    return result
