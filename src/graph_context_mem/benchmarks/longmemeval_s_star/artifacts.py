"""One directory contract and hash-checked, private artifact publication."""
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

DATASET = Path('memoryagentbench/longmemeval_s_star')


def safe(path):
    path = Path(path).expanduser().absolute()
    if '..' in path.parts or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError('path traversal or symlink rejected')
    return path


def encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)+'\n').encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def file_sha(path):
    h = hashlib.sha256()
    with safe(path).open('rb') as handle:
        for block in iter(lambda: handle.read(1024*1024), b''):
            h.update(block)
    return h.hexdigest()


def write(path, value, *, immutable=False):
    path = safe(path)
    data = value if isinstance(value, bytes) else encode(value)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if immutable and path.exists():
        if path.read_bytes() != data:
            raise ValueError(f'artifact collision: {path.name}')
        return
    descriptor, temporary = tempfile.mkstemp(prefix='.publish-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data); handle.flush(); os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def lock(directory):
    directory = safe(directory); directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with safe(directory/'.adapter.lock').open('a') as handle:
        os.chmod(handle.name, 0o600)
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def read(path):
    return json.loads(safe(path).read_text(encoding='utf8'))


def rows(path):
    return [json.loads(line) for line in safe(path).read_text(encoding='utf8').splitlines() if line.strip()]


@dataclass(frozen=True)
class Layout:
    base: Path
    revision: str
    index_version: str | None = None

    def __post_init__(self):
        configured = Path(self.base).expanduser().absolute()
        if '..' in configured.parts:raise ValueError('path traversal rejected')
        # Trust the explicitly configured root, resolve mount/home aliases once.
        # All artifact descendants are still checked for symlinks on every IO.
        object.__setattr__(self, 'base', safe(configured.resolve()))
        if not re.fullmatch(r'[a-f0-9]{40}', self.revision):
            raise ValueError('revision must be a full 40-character hexadecimal SHA')
        if self.index_version is not None and not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}',self.index_version):
            raise ValueError('invalid index_version')

    @property
    def raw(self):
        return self.base/'MemoryAgentBench/data/hf_snapshot/data/Accurate_Retrieval-00000-of-00001.parquet'

    @property
    def processed(self):
        return self.base/'processed'/DATASET/self.revision

    @property
    def tasks(self):
        return self.base/'tasks'/DATASET/self.revision

    @property
    def questions(self): return self.tasks/'questions.jsonl'

    @property
    def evaluation(self): return self.tasks/'evaluation.jsonl'

    @property
    def runs(self): return self.base/'runs'/DATASET

    def group(self, name):
        self.check_group(name)
        return self.processed/'groups'/name

    @staticmethod
    def check_group(name):
        if not re.fullmatch(r'group-\d{3}', name): raise ValueError('invalid group name')

    def workspace(self, name):
        self.check_group(name)
        root=self.base/'workspaces/graph_context_mem'/DATASET/self.revision
        if self.index_version is not None:root=root/'variants'/self.index_version
        return root/name


def verify_prepared(layout):
    manifest = read(layout.processed/'manifest.json')
    if manifest['revision'] != layout.revision or manifest['protocol'] != 'mab_s_star':
        raise ValueError('prepared protocol/revision mismatch')
    for item in manifest['artifacts']:
        relative = Path(item['path'])
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('invalid manifest artifact path')
        if file_sha(layout.base/relative) != item['sha256']:
            raise ValueError(f'artifact hash mismatch: {relative.name}')
    return manifest
