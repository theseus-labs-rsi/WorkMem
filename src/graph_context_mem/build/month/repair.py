"""Read-only, conservative repairs for monthly candidates before strict validation.

This is deliberately not a validator. Unknown IDs and malformed schema values are
left for the caller's full validator, while ambiguous duplicate JSON fields fail
closed here. No sources are inferred from a statement alone.
"""
from __future__ import annotations

import copy
import json
import math
import os
from pathlib import Path
import stat


_MEMORY_TYPES = {'fact', 'procedure', 'preference', 'experience'}
_CHANGES = {'new', 'retain', 'revise', 'merge'}


class _Pairs:
    """Keep every object field until its containing memory entry is available."""

    def __init__(self, pairs):
        self.pairs = pairs


def _equal(left, right):
    """Typed equality: Python's True == 1 must not collapse JSON fields."""
    if type(left) is not type(right):
        return False
    if isinstance(left, _Pairs):
        left_groups, right_groups = {}, {}
        for key, value in left.pairs:
            left_groups.setdefault(key, []).append(value)
        for key, value in right.pairs:
            right_groups.setdefault(key, []).append(value)
        return _equal(left_groups, right_groups)
    if isinstance(left, list):
        return len(left) == len(right) and all(_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_equal(left[k], right[k]) for k in left)
    return left == right


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f'Nonfinite JSON number: {value}')
    return number


def _nonfinite(value):
    raise ValueError(f'Nonfinite JSON number: {value}')


def _read_regular(path):
    """Open every component without following links, including the final file.

    Directory descriptors close the check/open race for ancestor links. NONBLOCK
    prevents a malicious FIFO from hanging before fstat rejects it.
    """
    path = Path(path).absolute()
    if '..' in path.parts:
        raise ValueError('Candidate path must not contain parent traversal')
    descriptor = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        parts = path.parts[1:]
        if not parts:
            raise ValueError('Expected regular JSON file')
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                            dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        child = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=descriptor)
        with os.fdopen(child, 'r', encoding='utf-8') as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ValueError('Expected regular JSON file')
            return handle.read()
    finally:
        os.close(descriptor)


def _catalog_statements(catalog):
    statements, ambiguous = {}, set()
    for row in catalog:
        if not isinstance(row, dict) or not isinstance(row.get('ref'), str):
            continue
        ref, memory = row['ref'], row.get('memory')
        if ref in statements or ref in ambiguous:
            statements.pop(ref, None)
            ambiguous.add(ref)
        elif isinstance(memory, dict) and isinstance(memory.get('statement'), str):
            statements[ref] = memory['statement']
    return statements


def _match(statement, refs, statements):
    if (not isinstance(statement, str) or not isinstance(refs, list) or not refs
            or any(not isinstance(ref, str) or ref not in statements
                   or statements[ref] != statement for ref in refs)):
        return None
    return dict(exact=True, statement=statement, source_memory_refs=list(refs))


def _json_path(parts):
    path = '$'
    for part in parts:
        if isinstance(part, int):
            path += f'[{part}]'
        elif part.isidentifier():
            path += '.' + part
        else:
            path += '[' + json.dumps(part, ensure_ascii=False) + ']'
    return path


def read_repair_candidate(path, memory_catalog):
    """Return ``(payload, audit_events)`` without modifying files or catalog.

    Every event contains a JSON path, action, before/after values and exact source
    match details (or None when no source match is involved). Integers and floats
    remain distinct for duplicate equality. Strict output validation is mandatory
    after this reader; a successful read is not approval for publication.
    """
    raw = json.loads(_read_regular(path), object_pairs_hook=_Pairs,
                     parse_constant=_nonfinite, parse_float=_finite_float)
    if not isinstance(raw, _Pairs):
        raise ValueError('Monthly candidate must be a JSON object')
    statements = _catalog_statements(memory_catalog)
    events = []

    def audit(parts, action, before, after, match=None):
        events.append(dict(path=_json_path(parts), action=action,
                           before=copy.deepcopy(before), after=copy.deepcopy(after),
                           source_match=copy.deepcopy(match)))

    def resolve(value, parts):
        if isinstance(value, list):
            return [resolve(item, parts + (index,)) for index, item in enumerate(value)]
        if not isinstance(value, _Pairs):
            return value
        groups, raw_groups = {}, {}
        for key, item in value.pairs:
            raw_groups.setdefault(key, []).append(item)
            groups.setdefault(key, []).append(resolve(item, parts + (key,)))
        # Compare original fields: child repairs must not disguise a conflicting
        # duplicate parent key as an identical key.
        conflicts = {key for key, items in raw_groups.items()
                     if any(not _equal(items[0], item) for item in items[1:])}
        is_memory = (len(parts) == 3 and parts[0] == 'memory'
                     and parts[1] in _MEMORY_TYPES and isinstance(parts[2], int))
        if conflicts and (not is_memory or conflicts - {'source_memory_refs', 'change'}):
            raise ValueError(f'Duplicate JSON key has conflicting values at {_json_path(parts)}: '
                             + ', '.join(sorted(conflicts)))

        chosen_refs, source_match = None, None
        if conflicts:
            statement = groups.get('statement', [None])[0]
            refs_values, changes = groups.get('source_memory_refs', []), groups.get('change', [])
            valid = bool(refs_values and changes)
            for refs in refs_values:
                if _equal(refs, []):
                    continue
                match = _match(statement, refs, statements)
                if match is None or (chosen_refs is not None and not _equal(chosen_refs, refs)):
                    valid = False
                elif chosen_refs is None:
                    chosen_refs, source_match = refs, match
            if (not valid or source_match is None
                    or any(not isinstance(change, str) or change not in _CHANGES for change in changes)):
                raise ValueError(f'Duplicate JSON key cannot be safely resolved at {_json_path(parts)}')

        result = {}
        for key, items in groups.items():
            if key in conflicts:
                after = chosen_refs if key == 'source_memory_refs' else 'retain'
                result[key] = after
                audit(parts + (key,), 'resolve_exact_source_duplicate_key', items, after, source_match)
            else:
                result[key] = items[0]
                if len(items) > 1:
                    audit(parts + (key,), 'collapse_identical_duplicate_key', items, items[0])

        if is_memory:
            match = _match(result.get('statement'), result.get('source_memory_refs'), statements)
            change = result.get('change')
            if match and isinstance(change, str) and change in {'new', 'revise', 'merge'}:
                result['change'] = 'retain'
                audit(parts + ('change',), 'normalize_exact_source_to_retain', change, 'retain', match)
        if parts == ('projects',):
            for name, members in result.items():
                if not isinstance(members, list):
                    continue
                seen, after = set(), []
                for member in members:
                    # Preserve malformed members verbatim for the full validator.
                    if isinstance(member, str) and member:
                        if member in seen:
                            continue
                        seen.add(member)
                    after.append(member)
                if len(after) != len(members):
                    result[name] = after
                    audit(parts + (name,), 'deduplicate_project_node_ids', members, after)
        return result

    payload = resolve(raw, ())
    return payload, events


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.monthly_replay_repair')
del _preserve_public_identity
