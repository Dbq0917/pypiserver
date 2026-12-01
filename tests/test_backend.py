import os
import time
from pathlib import Path

import pytest

from pypiserver.backend import listdir
from pypiserver.dirindex import DirectoryIndex


def _advancing_mtimes():
    """Yield strictly increasing, far-future mtime values."""
    value = time.time_ns() + 10_000_000_000
    while True:
        value += 1_000_000
        yield value


_next_mtime = _advancing_mtimes()


def create_path(root: Path, path: Path):
    if path.is_absolute():
        raise ValueError(
            "Only test using relative paths"
            " to prevent leaking outside test environment"
        )
    fullpath = root / path
    if not fullpath.parent.exists():
        fullpath.parent.mkdir(parents=True)
    fullpath.touch()


def touch_outside_process(root: Path, path: str) -> None:
    """Drop a file into ``root`` and move the directory mtime forward.

    Real out-of-process transfers never land in the same nanosecond as the
    previous directory change; the explicit ``utime`` keeps the test
    deterministic on filesystems with coarse mtime granularity.
    """
    create_path(root, Path(path))
    os.utime(root, ns=(root.stat().st_atime_ns, next(_next_mtime)))


valid_paths = ["direct-in-root.zip", "some/nested/pkg.zip"]


@pytest.mark.parametrize("path_name", valid_paths)
def test_listdir_generates_pkgfile_for_valid_package(tmp_path, path_name):
    path = Path(path_name)
    create_path(tmp_path, path)
    assert len(list(listdir(tmp_path))) == 1

    # An externally dropped-in package must be visible on the next indexed
    # query: the first query builds the index and the directory mtime
    # signature triggers a re-scan after the out-of-band change.
    index = DirectoryIndex(tmp_path, listdir)
    assert len(index.get_all_packages()) == 1

    touch_outside_process(tmp_path, "external-1.0-py3-none-any.whl")

    packages = index.get_all_packages()
    assert len(packages) == 2
    filenames = {Path(pkg.fn).name for pkg in packages}
    assert "external-1.0-py3-none-any.whl" in filenames
    assert index.exists("external-1.0-py3-none-any.whl")


invalid_paths = [
    ".hidden-pkg.zip",
    ".hidden/dir/pkg.zip",
    "in/between/.hidden/pkg.zip",
    "invalid-wheel.whl",
]


@pytest.mark.parametrize("path_name", invalid_paths)
def test_listdir_doesnt_generate_pkgfile_for_invalid_file(tmp_path, path_name):
    path = Path(path_name)
    create_path(tmp_path, path)
    assert not list(listdir(tmp_path))
