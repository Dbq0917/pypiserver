"""In-process directory index for package backends.

This module provides :class:`DirectoryIndex`, a dependency-free alternative to
the watchdog based :class:`~pypiserver.cache.CacheManager`. A package root is
only re-scanned when the modification time of the root or one of its visible
sub-directories has changed, so steady-state queries only issue cheap
``stat`` calls instead of walking the whole package tree.

The index keeps two mappings:

* ``packages``: every visible package keyed by file name;
* ``projects``: PEP 503 normalized project names mapped to their packages.

File names are unique within a single root, while the project mapping holds
lists so that multiple releases of the same project never overwrite each
other. Scans build a fresh snapshot before it is published, which means an
error while scanning leaves the previously published snapshot untouched and
callers never observe a half-built index.
"""

from __future__ import annotations

import logging
import os
import threading
import typing as t
from pathlib import Path

from .core import PkgFile
from .pkg_helpers import is_listed_path, normalize_pkgname

if t.TYPE_CHECKING:
    from .backend import PkgFileGenerator


log = logging.getLogger(__name__)


class _Snapshot(t.NamedTuple):
    """Immutable view of a root directory at a point in time."""

    dir_mtimes: t.Mapping[str, int]
    packages: t.Dict[str, PkgFile]
    projects: t.Dict[str, t.List[PkgFile]]

    @classmethod
    def empty(cls) -> "_Snapshot":
        return cls({}, {}, {})


def _visible_directories(root: Path) -> t.Iterator[Path]:
    """Yield the root and every visible (non dot-file) directory below it."""
    yield root
    for dirpath, dirnames, _ in os.walk(root):
        dirnames[:] = (
            dirname for dirname in dirnames if is_listed_path(Path(dirname))
        )
        for dirname in dirnames:
            yield Path(dirpath) / dirname


def _scan_dir_mtimes(root: Path) -> t.Dict[str, int]:
    """Walk the root once and record the mtime of each visible directory.

    The root itself is part of the signature, so files added or removed
    directly in the root are detected on the next query.
    """
    return {
        str(directory): directory.stat().st_mtime_ns
        for directory in _visible_directories(root)
    }


class DirectoryIndex:
    """Thread-safe, mtime-driven index of a single package root."""

    def __init__(
        self,
        root: t.Union[str, os.PathLike[str]],
        listdir_fn: "PkgFileGenerator",
    ) -> None:
        self.root = Path(root).resolve()
        self._listdir = listdir_fn
        self._lock = threading.Lock()
        self._snapshot = _Snapshot.empty()

    def _refresh(self) -> _Snapshot:
        """Scan the root and publish a complete snapshot atomically."""
        packages: t.Dict[str, PkgFile] = {}
        projects: t.Dict[str, t.List[PkgFile]] = {}
        for package in self._listdir(self.root):
            if package.fn is None:
                continue
            filename = Path(package.fn).name
            packages[filename] = package
            projects.setdefault(package.pkgname_norm, []).append(package)

        snapshot = _Snapshot(
            dir_mtimes=_scan_dir_mtimes(self.root),
            packages=packages,
            projects=projects,
        )
        self._snapshot = snapshot
        return snapshot

    def _signature_is_current(self) -> bool:
        """Check recorded directories via ``stat`` without scanning contents.

        A missing directory or a changed mtime means the tree was modified
        externally and a full re-scan is required.
        """
        for directory, recorded_mtime in self._snapshot.dir_mtimes.items():
            try:
                current_mtime = Path(directory).stat().st_mtime_ns
            except FileNotFoundError:
                return False
            if current_mtime != recorded_mtime:
                return False
        return True

    def _ensure_current(self) -> _Snapshot:
        """Return an up-to-date snapshot, scanning only when the tree changed.

        Steady-state checks are pure ``stat`` calls: the expensive
        ``scandir``/``walk`` only runs when a directory mtime actually moved.
        A missing root yields an empty snapshot and is picked up once the
        directory appears.
        """
        with self._lock:
            if not self._snapshot.dir_mtimes:
                needs_refresh = self.root.exists()
            else:
                needs_refresh = not self._signature_is_current()
            if needs_refresh:
                log.debug("Change detected in %s; re-indexing", self.root)
                try:
                    self._refresh()
                except OSError:
                    # Keep the last good snapshot instead of exposing a
                    # partially built index to callers.
                    log.exception(
                        "Failed to re-index %s; keeping previous index",
                        self.root,
                    )
            return self._snapshot

    def get_all_packages(self) -> t.List[PkgFile]:
        return list(self._ensure_current().packages.values())

    def find_project_packages(self, project: str) -> t.List[PkgFile]:
        snapshot = self._ensure_current()
        return list(snapshot.projects.get(normalize_pkgname(project), ()))

    def exists(self, filename: str) -> bool:
        return filename in self._ensure_current().packages

    def package_count(self) -> int:
        return len(self._ensure_current().packages)

    def get_projects(self) -> t.AbstractSet[str]:
        return set(self._ensure_current().projects)

    def invalidate(self) -> None:
        """Force the next query to re-scan the root."""
        with self._lock:
            self._snapshot = _Snapshot.empty()
