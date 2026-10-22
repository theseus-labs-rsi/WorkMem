"""Shared optional-on-read, required-on-generation project summary contract."""
import re
from graph_context_mem.storage.project_ids import project_id_fields, validate_project_ids


def project_summary_fields(payload):
    """Preserve presence: do not upgrade legacy sources by inventing a field."""
    fields=({'project_summaries': payload['project_summaries']}
            if 'project_summaries' in payload else {})
    return {**fields,**project_id_fields(payload)}


def validate_project_summaries(payload, *, required=False):
    validate_project_ids(payload)
    if 'project_summaries' not in payload:
        if required:
            raise ValueError('project_summaries is required for new model output')
        return
    summaries, projects = payload['project_summaries'], payload.get('projects')
    if not isinstance(summaries, dict) or not isinstance(projects, dict):
        raise ValueError('project_summaries must be a project-name to text mapping')
    if set(summaries) != set(projects):
        raise ValueError('project_summaries must cover projects exactly: '
            f'missing={sorted(set(projects)-set(summaries))!r}; '
            f'unknown={sorted(set(summaries)-set(projects))!r}')
    for name, text in summaries.items():
        field = f'project_summaries[{name!r}]'
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f'{field}: expected nonempty summary text')
        if text.strip().casefold() == name.strip().casefold():
            raise ValueError(f'{field}: summary must not be only the project name')
        citations = re.findall(r'\[([^\[\]\n]+)\]', text)
        if not citations:
            raise ValueError(f'{field}: requires original member-node citations [node_id]')
        unknown = [node for node in citations if node not in projects[name]]
        if unknown:
            raise ValueError(f'{field}: citation is not a project member: {unknown!r}')


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.project_summaries')
del _preserve_public_identity
