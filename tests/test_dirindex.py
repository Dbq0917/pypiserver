"""Tests for the dependency-free, mtime-driven directory index."""

import os
import time
import typing as t
from pathlib import Path

from pypiserver.backend import IndexedFileBackend, listdir
from pypiserver.core import PkgFile
from pypiserver.dirindex import DirectoryIndex


def _advancing_mtimes() -> t.Iterator[int]:
    """Yield strictly increasing, far-future mtime values."""
    value = time.time_ns() + 10_000_000_000
    while True:
        value += 1_000_000
        yield value


_next_mtime = _advancing_mtimes()


def make_pkg(root: Path, name: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    return path


def bump_mtime(path: Path) -> None:
    # Write a strictly larger mtime on every call. Reusing ``stat`` plus a
    # fixed offset can land back on a previously recorded value (for example
    # right after a delete on a coarse-granularity filesystem), which would
    # defeat change detection.
    os.utime(path, ns=(path.stat().st_atime_ns, next(_next_mtime)))


def test_serves_cached_packages_without_rescanning(tmp_path):
    make_pkg(tmp_path, "mypkg-1.0.tar.gz")
    index = DirectoryIndex(tmp_path, listdir)
    assert index.package_count() == 1

    calls = 0
    original_listdir = listdir

    def counting_listdir(root: Path) -> t.Iterator[PkgFile]:
        nonlocal calls
        calls += 1
        return original_listdir(root)

    index._listdir = counting_listdir
    for _ in range(5):
        assert index.package_count() == 1
        assert index.get_projects() == {"mypkg"}
        assert index.exists("mypkg-1.0.tar.gz")
    assert calls == 0


def test_external_removal_is_detected(tmp_path):
    package = make_pkg(tmp_path, "mypkg-1.0.tar.gz")
    index = DirectoryIndex(tmp_path, listdir)
    assert index.exists("mypkg-1.0.tar.gz")

    package.unlink()
    bump_mtime(tmp_path)

    assert not index.exists("mypkg-1.0.tar.gz")
    assert index.get_all_packages() == []
    assert index.get_projects() == set()


def test_change_in_nested_subdirectory_is_detected(tmp_path):
    make_pkg(tmp_path, "mypkg-1.0.tar.gz")
    index = DirectoryIndex(tmp_path, listdir)
    assert index.package_count() == 1

    nested = tmp_path / "sub" / "dir"
    make_pkg(nested, "nested-1.0.tar.gz")
    # Creating the directories changes the parent directory entries; on a
    # real filesystem the kernel updates these mtimes automatically.
    bump_mtime(tmp_path)
    bump_mtime(tmp_path / "sub")
    bump_mtime(nested)

    assert index.exists("nested-1.0.tar.gz")
    assert index.package_count() == 2
    assert index.get_projects() == {"mypkg", "nested"}


def test_project_mapping_groups_releases_without_overwriting(tmp_path):
    make_pkg(tmp_path, "mypkg-1.0-cp311-none-any.whl")
    make_pkg(tmp_path, "mypkg-2.0-cp311-none-any.whl")
    index = DirectoryIndex(tmp_path, listdir)

    packages = index.find_project_packages("mypkg")
    assert {pkg.version for pkg in packages} == {"1.0", "2.0"}


def test_failed_rescan_keeps_previous_snapshot(tmp_path, monkeypatch):
    make_pkg(tmp_path, "mypkg-1.0.tar.gz")
    index = DirectoryIndex(tmp_path, listdir)
    assert index.package_count() == 1

    def boom(_root: Path) -> t.Iterator[PkgFile]:
        raise OSError("scan failed")
        yield  # pragma: no cover - makes this a generator

    index._listdir = boom
    bump_mtime(tmp_path)

    # The broken scan must not replace the good snapshot with a partial one.
    assert index.package_count() == 1
    assert index.exists("mypkg-1.0.tar.gz")


def test_missing_root_starts_empty_and_recovers(tmp_path):
    root = tmp_path / "not-there-yet"
    index = DirectoryIndex(root, listdir)

    assert index.get_all_packages() == []
    assert index.package_count() == 0

    root.mkdir()
    make_pkg(root, "mypkg-1.0.tar.gz")

    assert index.exists("mypkg-1.0.tar.gz")


class _Config:
    def __init__(self, roots: t.List[Path], hash_algo: str = "sha256"):
        self.roots = roots
        self.hash_algo = hash_algo


def test_backend_merges_multiple_roots_without_overwriting(tmp_path):
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    make_pkg(root_a, "shared-1.0.tar.gz")
    make_pkg(root_b, "shared-2.0.tar.gz")
    make_pkg(root_b, "only-b-1.0.tar.gz")

    backend = IndexedFileBackend(_Config([root_a, root_b]))

    versions = {pkg.version for pkg in backend.find_project_packages("shared")}
    assert versions == {"1.0", "2.0"}
    assert backend.package_count() == 3
    assert backend.get_projects() == {"shared", "only-b"}
    assert backend.exists("shared-1.0.tar.gz")
    assert backend.exists("only-b-1.0.tar.gz")


def test_backend_exists_does_not_walk_unchanged_roots(tmp_path, monkeypatch):
    make_pkg(tmp_path, "mypkg-1.0.tar.gz")
    backend = IndexedFileBackend(_Config([tmp_path]))
    assert backend.exists("mypkg-1.0.tar.gz")

    def fail_on_scan(_root: Path) -> t.Iterator[PkgFile]:
        raise AssertionError("roots must not be re-scanned while unchanged")
        yield  # pragma: no cover

    for index in backend._indexes.values():
        index._listdir = fail_on_scan

    assert backend.exists("mypkg-1.0.tar.gz")
    assert not backend.exists("absent-9.9.tar.gz")


def test_backend_invalidates_after_upload_and_removal(tmp_path):
    from io import BytesIO

    backend = IndexedFileBackend(_Config([tmp_path]))
    assert backend.package_count() == 0

    backend.add_package("uploaded-1.0-cp311-none-any.whl", BytesIO(b"data"))
    assert backend.exists("uploaded-1.0-cp311-none-any.whl")

    package = next(iter(backend.get_all_packages()))
    backend.remove_package(package)
    assert not backend.exists("uploaded-1.0-cp311-none-any.whl")
