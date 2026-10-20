"""Request-local readable Memory references; persisted identities stay canonical."""
from copy import deepcopy

from graph_context_mem.legacy.evolution_recovery import GeneratedOutputValidationError, validation_error_data


def memory_reference_catalog(project_id: str, decisions: tuple) -> dict:
    """Use only caller-supplied canonical objects, never contextual mentions."""
    if not isinstance(project_id, str) or not project_id.strip():
        raise ValueError('invalid reference project ID')
    ids = [decision.decision_id for decision in decisions]
    if any(not isinstance(value, str) or not value.strip() for value in ids):
        raise ValueError('invalid reference decision ID')
    return {'projects': {'project_001': project_id},
        'decisions': {f'decision_{number:03d}': value
            for number, value in enumerate(sorted(set(ids)), 1)}}


def resolve_memory_references(payload: dict, catalog: dict) -> dict:
    """Decode exact provided keys on a deep copy, collecting every wire error."""
    if not isinstance(catalog, dict) or set(catalog) != {'projects', 'decisions'}:
        raise ValueError('invalid memory reference catalog')
    for values in catalog.values():
        if not isinstance(values, dict) or any(not isinstance(k, str) or not k.strip()
                or not isinstance(v, str) or not v.strip() for k, v in values.items()):
            raise ValueError('invalid memory reference catalog')
    result = deepcopy(payload)
    if not isinstance(result, dict) or not isinstance(result.get('candidates'), list):
        return result  # The original candidate validator owns persisted schema errors.
    errors = []

    def decode(target, ref, legacy, directory, path, *, scalar=False):
        if not isinstance(target, dict) or ref not in target:
            return
        value = target[ref]
        allowed = list(directory)
        if legacy in target:
            error = GeneratedOutputValidationError('conflicting_memory_reference_fields',
                'reference and canonical ID fields are mutually exclusive', path,
                {ref: value, legacy: target[legacy]}, allowed)
        elif (scalar and not isinstance(value, str)) or (not scalar and
                (not isinstance(value, list) or any(not isinstance(v, str) for v in value))):
            error = GeneratedOutputValidationError('invalid_memory_reference_type',
                'reference must be a string' if scalar else 'references must be a string array',
                path, value, allowed)
        elif any(v not in directory for v in ([value] if scalar else value)):
            error = GeneratedOutputValidationError('unknown_memory_reference',
                'unknown reference outside this request catalog', path, value, allowed)
        else:
            target[legacy] = directory[value] if scalar else [directory[v] for v in value]
            del target[ref]
            return
        errors.append(error)

    for index, row in enumerate(result['candidates']):
        if not isinstance(row, dict):
            continue
        prefix = f'candidates[{index}].'
        decode(row.get('scope'), 'project_refs', 'project_ids', catalog['projects'], prefix+'scope.project_refs')
        decode(row, 'decision_thread_refs', 'decision_thread_ids', catalog['decisions'], prefix+'decision_thread_refs')
        decode(row.get('attributes'), 'source_authority_ref', 'source_authority', catalog['decisions'],
            prefix+'attributes.source_authority_ref', scalar=True)
    if errors:
        errors[0].reference_errors = [validation_error_data(error) for error in errors]
        raise errors[0]
    return result


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.memory_references')
del _preserve_public_identity
