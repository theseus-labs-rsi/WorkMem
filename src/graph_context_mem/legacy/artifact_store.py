"""Atomic derived storage, isolated by run and immutable after publication.

JSONL accepts dictionaries or dataclass instances. Reading without ``record_type``
returns ordinary JSON dictionaries (tuples become lists, enums become values).
Passing a dataclass type reconstructs its typed tuples and enum fields. No type
names are persisted and no arbitrary object constructors are loaded from disk.
"""
from __future__ import annotations

import json
import fcntl
import os
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, TypeVar, get_args, get_origin, get_type_hints

from graph_context_mem.legacy.derived_models import BuildManifest

T = TypeVar("T")


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not value or value in {".", ".."} or "/" in value or "\\" in value:
        raise ValueError("Run and build identifiers must be single path components")
    return value


def _json_default(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    if isinstance(value, Enum):
        return value.value
    raise TypeError(f"Not JSON serializable: {type(value).__name__}")


def _restore(value: Any, annotation: Any) -> Any:
    if value is None:
        return None
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is tuple:
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(_restore(item, args[0]) for item in value)
        return tuple(_restore(item, kind) for item, kind in zip(value, args, strict=True))
    if origin is list:
        return [_restore(item, args[0]) for item in value]
    if origin is dict:
        return {key: _restore(item, args[1]) for key, item in value.items()}
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return annotation(value)
    if isinstance(annotation, type) and is_dataclass(annotation):
        hints = get_type_hints(annotation)
        return annotation(**{key: _restore(item, hints[key]) for key, item in value.items()})
    return value


class DerivedArtifactStore:
    def __init__(self, root: Path, run_id: str) -> None:
        self.run_id = _identifier(run_id)
        parent = Path(root).resolve()
        self.root = parent / self.run_id
        if self.root.is_symlink():
            raise ValueError("Run directory cannot be a symlink")
        self.builds = self.root / "builds"
        self.current = self.root / "current.json"

    def _build(self, build: Path, *, writable: bool = False) -> Path:
        build = Path(build).absolute()
        if self.root.is_symlink() or self.builds.is_symlink() or build.is_symlink():
            raise ValueError("Build ownership cannot use symlinks")
        if build.parent != self.builds or not build.is_dir():
            raise ValueError("Build must belong to this store")
        if (build / "manifest.json").is_symlink():
            raise ValueError("Manifest cannot use symlinks")
        if writable and (build / "manifest.json").exists():
            raise ValueError("Published builds are immutable")
        return build

    def _path(self, build: Path, relative: str, *, artifact: bool = True) -> Path:
        relative_path = Path(relative)
        if not relative or relative_path.is_absolute() or ".." in relative_path.parts or relative_path == Path("."):
            raise ValueError("Artifact path must stay inside the selected build")
        if artifact and relative_path == Path("manifest.json"):
            raise ValueError("manifest.json is reserved for publication")
        destination = build / relative_path
        for component in [destination, *destination.parents]:
            if component == build:
                break
            if component.is_symlink():
                raise ValueError("Artifact paths cannot use symlinks")
        if not destination.resolve().is_relative_to(build.resolve()):
            raise ValueError("Artifact path escapes build")
        return destination

    def begin_build(self, build_id: str) -> Path:
        destination = self.builds / _identifier(build_id)
        if self.root.is_symlink() or self.builds.is_symlink():
            raise ValueError("Build ownership cannot use symlinks")
        destination.mkdir(parents=True, exist_ok=False)
        return destination

    @contextmanager
    def _build_lock(self, build: Path):
        """Coordinate final replacement and publication across store processes.

        Lock files live outside immutable builds. Never hold this lock while
        consuming user generators, which may themselves publish this build.
        """
        self._build(build)
        locks = self.root / ".locks"
        if locks.is_symlink():
            raise ValueError("Lock directory cannot use symlinks")
        locks.mkdir(exist_ok=True)
        descriptor = os.open(locks / build.name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def _atomic_write(self, destination: Path, write: Any, *, build: Path | None = None) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent, delete=False) as handle:
                temporary = Path(handle.name)
                write(handle)
                handle.flush()
                os.fsync(handle.fileno())
            if build is None:
                os.replace(temporary, destination)
            else:
                with self._build_lock(build):
                    self._build(build, writable=True)
                    self._path(build, str(destination.relative_to(build)))
                    os.replace(temporary, destination)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _write_json_atomic(self, destination: Path, value: Any) -> None:
        self._atomic_write(destination, lambda handle: json.dump(value, handle, ensure_ascii=False, sort_keys=True, default=_json_default, allow_nan=False))

    def write_jsonl(self, build: Path, relative: str, rows: Iterable[Any]) -> Path:
        destination = self._path(self._build(build, writable=True), relative)
        def write(handle: Any) -> None:
            for row in rows:
                if not isinstance(row, dict) and not (is_dataclass(row) and not isinstance(row, type)):
                    raise TypeError("JSONL rows must be dictionaries or dataclass instances")
                handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True, default=_json_default, allow_nan=False) + "\n")
        self._atomic_write(destination, write, build=Path(build).absolute())
        return destination

    def read_jsonl(self, build: Path, relative: str, record_type: type[T] | None = None) -> list[T] | list[dict[str, Any]]:
        if record_type is not None and not is_dataclass(record_type):
            raise TypeError("record_type must be a dataclass type")
        destination = self._path(self._build(build), relative)
        with destination.open(encoding="utf-8") as handle:
            rows = [json.loads(line) for line in handle if line.strip()]
        return [_restore(row, record_type) for row in rows] if record_type is not None else rows

    def publish(self, build: Path, manifest: BuildManifest) -> None:
        build = self._build(build)
        with self._build_lock(build):
            self._build(build, writable=True)
            if build != self.builds / _identifier(manifest.build_id) or manifest.run_id != self.run_id or manifest.status != "complete":
                raise ValueError("Only the completed matching build can be published")
            for relative in manifest.files.values():
                if not self._path(build, relative).is_file():
                    raise ValueError(f"Manifest artifact does not exist: {relative}")
            self._write_json_atomic(build / "manifest.json", manifest)
            self._write_json_atomic(self.current, {"build_id": manifest.build_id, "manifest": str(build / "manifest.json")})

    def load_manifest(self, build_id: str) -> BuildManifest:
        build = self._build(self.builds / _identifier(build_id))
        path = self._path(build, "manifest.json", artifact=False)
        with path.open(encoding="utf-8") as handle:
            manifest = _restore(json.load(handle), BuildManifest)
        if manifest.build_id != build_id or manifest.run_id != self.run_id or manifest.status != "complete":
            raise ValueError("Manifest does not match this completed build")
        return manifest

    def load_current_manifest(self) -> BuildManifest | None:
        if self.current.is_symlink():
            raise ValueError("Current pointer cannot use symlinks")
        if not self.current.exists():
            return None
        with self.current.open(encoding="utf-8") as handle:
            pointer = json.load(handle)
        build_id = _identifier(pointer["build_id"])
        if Path(pointer["manifest"]) != self.builds / build_id / "manifest.json":
            raise ValueError("Current pointer escapes the selected build")
        return self.load_manifest(build_id)


# Public callable names participate in existing checkpoint and pickle identities.
from graph_context_mem._compat import preserve_public_identity as _preserve_public_identity
_preserve_public_identity(globals(), 'graph_context_mem.artifact_store')
del _preserve_public_identity
