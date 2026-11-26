"""Resolve a caller-supplied subpath of an allowlisted host root."""

import os
import posixpath
from dataclasses import dataclass

from .config import MountRoot


class MountError(Exception):
    pass


@dataclass(frozen=True)
class ResolvedMount:
    root: str
    path: str
    host_path: str
    target: str
    read_only: bool


def resolve_mount(
    roots: dict[str, MountRoot],
    root_name: str,
    path: str,
    target: str,
    read_only: bool,
) -> ResolvedMount:
    root = roots.get(root_name)
    if root is None:
        known = ", ".join(sorted(roots)) or "(none)"
        raise MountError(f"unknown mount root {root_name!r}; allowed: {known}")
    if not read_only and not root.writable:
        raise MountError(f"mount root {root_name!r} is read-only")
    relative = _relative(path)
    container_target = _target(target)
    host_path = _under_root(root.host_path, relative)
    return ResolvedMount(root_name, relative, host_path, container_target, read_only)


def _relative(path: str) -> str:
    if path is None:
        raise MountError("mount path is missing")
    if path == "" or path == ".":
        return ""
    if "\x00" in path or path.startswith("/") or "\\" in path:
        raise MountError("mount path must be a relative subpath")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise MountError("mount path must stay inside the mount root")
    return "/".join(parts)


def _target(target: str) -> str:
    if not isinstance(target, str) or not target.startswith("/") or "\x00" in target:
        raise MountError("mount target must be an absolute container path")
    if "\\" in target or any(part == ".." for part in target.split("/")):
        raise MountError("mount target must not contain ..")
    normal = posixpath.normpath(target)
    if normal != target.rstrip("/"):
        raise MountError("mount target is not a normal absolute path")
    if ":" in normal:
        raise MountError("mount target must not contain ':'")
    return normal


def _under_root(root_host: str, relative: str) -> str:
    root_real = os.path.realpath(root_host)
    if not os.path.isdir(root_real):
        raise MountError(f"mount root does not exist: {root_host}")
    host_path = root_real if relative == "" else os.path.join(root_real, relative)
    # realpath resolves ".." and symlinks. The result has to stay under the root.
    host_real = os.path.realpath(host_path)
    if host_real != root_real and not host_real.startswith(root_real + os.sep):
        raise MountError("mount path escapes the mount root")
    if not os.path.exists(host_real):
        raise MountError(f"mount path does not exist: {relative or '.'}")
    if ":" in host_real:
        raise MountError("mount source path must not contain ':'")
    return host_real


def conflicts_with_home(target: str, home: str) -> bool:
    """True when this target would hide the run's private home, or sit inside it."""
    if target == "/":
        return True
    return _inside(target, home) or _inside(home, target)


def _inside(path: str, parent: str) -> bool:
    parent = parent.rstrip("/") or "/"
    path = path.rstrip("/") or "/"
    if parent == "/":
        return path != "/"
    return path == parent or path.startswith(parent + "/")


def mount_sort_key(mount: ResolvedMount) -> tuple[int, str]:
    depth = len([part for part in mount.target.split("/") if part])
    return (depth, mount.target)
