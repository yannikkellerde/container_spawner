import os

import pytest

from container_spawner.config import MountRoot
from container_spawner.mounts import MountError, conflicts_with_home, resolve_mount


def test_subpath_stays_inside_the_root(tmp_path):
    root = tmp_path / "root"
    nested = root / "jobs" / "one"
    nested.mkdir(parents=True)
    (nested / "rule.yml").write_text("rule: 1\n")
    roots = {"repo": MountRoot("repo", str(root), writable=True)}

    resolved = resolve_mount(
        roots, "repo", "jobs/one", "/opt/algorithmic-institutions/jobs/one", False
    )

    assert resolved.host_path == str(nested.resolve())
    assert resolved.read_only is False
    assert resolved.target == "/opt/algorithmic-institutions/jobs/one"


def test_parent_escape_and_symlink_are_rejected(tmp_path):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "link").symlink_to(outside)
    roots = {"repo": MountRoot("repo", str(root), writable=True)}

    with pytest.raises(MountError, match="inside the mount root"):
        resolve_mount(roots, "repo", "jobs/../../outside", "/opt/out", True)
    with pytest.raises(MountError, match="escapes"):
        resolve_mount(roots, "repo", "link", "/opt/out", True)


def test_read_only_root_rejects_a_write_mount(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    roots = {"repo": MountRoot("repo", str(root), writable=False)}

    with pytest.raises(MountError, match="read-only"):
        resolve_mount(roots, "repo", "", "/opt/repo", False)
    resolved = resolve_mount(roots, "repo", "", "/opt/repo", True)
    assert resolved.host_path == str(root.resolve())


def test_unknown_root_names_the_allowlist():
    with pytest.raises(MountError, match="none"):
        resolve_mount({}, "repo", "", "/opt/repo", True)


def test_home_overlap():
    assert conflicts_with_home("/home/claude", "/home/claude")
    assert conflicts_with_home("/home", "/home/claude")
    assert conflicts_with_home("/home/claude/projects", "/home/claude")
    assert conflicts_with_home("/", "/home/claude")
    assert not conflicts_with_home("/opt/algorithmic-institutions", "/home/claude")


def test_missing_path(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    roots = {"repo": MountRoot("repo", str(root), writable=True)}
    with pytest.raises(MountError, match="does not exist"):
        resolve_mount(roots, "repo", "missing", "/opt/missing", True)
    assert not os.path.exists(root / "missing")
