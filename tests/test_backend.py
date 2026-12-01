from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from pypiserver.backend import SimpleFileBackend, listdir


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


valid_paths = ["direct-in-root.zip", "some/nested/pkg.zip"]


@pytest.mark.parametrize("path_name", valid_paths)
def test_listdir_generates_pkgfile_for_valid_package(tmp_path, path_name):
    path = Path(path_name)
    create_path(tmp_path, path)
    assert len(list(listdir(tmp_path))) == 1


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


def test_add_package_replaces_same_named_file_in_other_roots(tmp_path):
    """Re-uploading a package must replace same-named files across all
    roots, so no root is left serving a stale duplicate.
    """
    root_a = tmp_path / "root-a"
    root_b = tmp_path / "root-b"
    root_a.mkdir()
    root_b.mkdir()
    stale = root_b / "mypkg-1.0.tar.gz"
    stale.write_bytes(b"stale content")

    config = SimpleNamespace(hash_algo=None, roots=[root_a, root_b])
    backend = SimpleFileBackend(config)
    backend.add_package("mypkg-1.0.tar.gz", BytesIO(b"new content"))

    # The upload lands in the first root...
    uploaded = root_a / "mypkg-1.0.tar.gz"
    assert uploaded.read_bytes() == b"new content"
    # ...the same-named file in the other root is gone...
    assert not stale.exists()
    # ...and exactly one copy remains across all roots.
    packages = list(backend.get_all_packages())
    assert [pkg.fn for pkg in packages] == [str(uploaded.resolve())]
