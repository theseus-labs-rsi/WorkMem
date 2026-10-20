"""Private immutable revisions with one checked, atomic publication pointer."""
from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import re
import tempfile
import uuid

from graph_context_mem.build.month.runner import _read_json, _write, _json


def digest(value):
    return hashlib.sha256(_json(value).encode('utf-8')).hexdigest()


def safe_path(path):
    path = Path(path).absolute()
    for part in (path, *path.parents):
        if part.is_symlink():
            raise ValueError(f'Unsafe symlink path: {part}')
    return path


def private_dir(path):
    path = safe_path(path)
    missing = []
    cursor = path
    while not cursor.exists():
        missing.append(cursor)
        cursor = cursor.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)
    path.chmod(0o700)
    return path


@contextmanager
def writer_lock(root):
    root = private_dir(root)
    lock = safe_path(root / '.writer.lock')
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Project evolution writer lock is held') from None
        yield root
    finally:
        os.close(descriptor)


def empty_state():
    return dict(schema_version=1, summary='', projects=[], memory={k: [] for k in
        ('fact', 'procedure', 'preference', 'experience')}, project_relations=[], nodes={},
        catalogs=dict(projects=[], memory=[]), processed_window_ids=[], source_fingerprints={},
        batches=[], config=None)


def _revision(root):
    root = safe_path(root)
    pointer = root / 'CURRENT.json'
    if not pointer.exists() and not pointer.is_symlink():
        return None, None
    current = _read_json(pointer)
    if not isinstance(current, dict) or set(current) != {'revision', 'manifest_sha256'}:
        raise ValueError('Invalid CURRENT schema')
    ident = current['revision']
    if not isinstance(ident, str) or not re.fullmatch(r'rev-[0-9a-f]{32}', ident):
        raise ValueError('Unsafe revision ID')
    folder = safe_path(root / 'revisions' / ident)
    manifest_path = folder / 'manifest.json'
    manifest = _read_json(manifest_path)
    if hashlib.sha256(manifest_path.read_bytes()).hexdigest() != current['manifest_sha256']:
        raise ValueError('Revision manifest checksum mismatch')
    if not isinstance(manifest, dict) or set(manifest) != {'schema_version', 'artifacts'} or manifest['schema_version'] != 1:
        raise ValueError('Unknown revision manifest schema')
    artifacts = manifest['artifacts']
    if not isinstance(artifacts, dict) or not {'state.json', 'nodes.json'} <= artifacts.keys():
        raise ValueError('Missing revision artifacts')
    for name, checksum in artifacts.items():
        if not re.fullmatch(r'(?:state|nodes)\.json|projects/[0-9a-f]{64}\.json', name):
            raise ValueError('Unsafe revision artifact path')
        path = safe_path(folder / name)
        _read_json(path)
        if hashlib.sha256(path.read_bytes()).hexdigest() != checksum:
            raise ValueError(f'Revision artifact checksum mismatch: {name}')
    return folder, current


def load_current_state(output_dir):
    folder, _ = _revision(output_dir)
    if folder is None:
        return empty_state()
    state = _read_json(folder / 'state.json')
    if not isinstance(state, dict) or set(state) != set(empty_state()) or state['schema_version'] != 1:
        raise ValueError('Unknown persisted state schema')
    if state['nodes'] != _read_json(folder / 'nodes.json'):
        raise ValueError('Node catalog disagrees with state')
    for project in state['projects']:
        name = hashlib.sha256(project['id'].encode('utf-8')).hexdigest()
        if project != _read_json(safe_path(folder / 'projects' / f'{name}.json')):
            raise ValueError('Persisted project view disagrees with state')
    return state


def load_project_views(output_dir, *, include_merged=False):
    return [p for p in load_current_state(output_dir)['projects'] if include_merged or p['status'] != 'merged']


def current_revision(root):
    _, pointer = _revision(root)
    return pointer['revision'] if pointer else None


def commit(root, state):
    revisions = private_dir(root / 'revisions')
    ident = 'rev-' + uuid.uuid4().hex
    folder = private_dir(revisions / ident)
    private_dir(folder / 'projects')
    artifacts = {'state.json': state, 'nodes.json': state['nodes']}
    for project in state['projects']:
        name = hashlib.sha256(project['id'].encode('utf-8')).hexdigest()
        artifacts[f'projects/{name}.json'] = project
    hashes = {}
    for name, value in artifacts.items():
        _write(folder / name, value)
        with (folder / name).open('rb') as handle:
            os.fsync(handle.fileno())
        hashes[name] = hashlib.sha256((folder / name).read_bytes()).hexdigest()
    _write(folder / 'manifest.json', dict(schema_version=1, artifacts=hashes))
    # Ensure every artifact and directory reaches disk before advertising this revision.
    for path in (folder / 'manifest.json', folder / 'projects', folder, revisions):
        fd = os.open(path, os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)
    descriptor, temporary = tempfile.mkstemp(prefix='.current-', dir=root)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
            handle.write(_json(dict(revision=ident,
                manifest_sha256=hashlib.sha256((folder / 'manifest.json').read_bytes()).hexdigest())))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, root / 'CURRENT.json')
        fd = os.open(root, os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return ident


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.project_evolution_store')
del _preserve_public_identity
