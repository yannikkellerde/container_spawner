"""Project allowlist. CC_PROJECT is fixed at process start."""

import os
import re
from dataclasses import dataclass

import yaml

from .proxy_config import ProxyConfigError, validate_hosts

_IMAGE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.:/@-]{0,200}$")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class MountRoot:
    name: str
    host_path: str
    writable: bool


@dataclass(frozen=True)
class Profile:
    name: str
    image: str
    user: str
    home: str
    dockerfile: str | None
    context_env: str | None
    seed_image: str | None


@dataclass(frozen=True)
class Settings:
    project: str
    proxy_image: str
    proxy_context: str | None
    egress_hosts: tuple[str, ...]
    token_env: str
    token_file: str
    state_dir: str
    state_host_dir: str
    max_cpus: float
    default_cpus: float
    max_memory_mb: int
    default_memory_mb: int
    max_pids: int
    default_pids: int
    max_timeout_seconds: int
    default_timeout_seconds: int
    max_concurrent: int
    max_mounts: int
    max_command_args: int
    max_arg_length: int
    profiles: dict[str, Profile]
    mount_roots: dict[str, MountRoot]


def get_host() -> str:
    return os.environ.get("SPAWNER_HOST", "0.0.0.0")


def get_port() -> int:
    return int(os.environ.get("SPAWNER_PORT", "8877"))


def config_path(project: str) -> str:
    override = os.environ.get("SPAWNER_CONFIG")
    if override:
        return override
    directory = os.environ.get("SPAWNER_CONFIG_DIR")
    if not directory:
        directory = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config"
        )
    return os.path.join(directory, f"{project}.yml")


def load_settings() -> Settings:
    project = os.environ.get("CC_PROJECT", "")
    if not project or not project.replace("_", "").isalnum() or not project.islower():
        raise ConfigError(
            "CC_PROJECT must be set to a lowercase project name before startup; "
            f"got {project!r}"
        )
    path = config_path(project)
    try:
        with open(path, encoding="utf-8") as handle:
            raw = yaml.safe_load(handle)
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must be a mapping")
    return _settings(project, raw, path)


def _settings(project: str, raw: dict, path: str) -> Settings:
    try:
        hosts = validate_hosts(list(raw.get("egress_hosts") or []))
    except ProxyConfigError as exc:
        raise ConfigError(str(exc)) from exc
    token_file = os.environ.get("CLAUDE_TOKEN_FILE", "")
    if not token_file:
        raise ConfigError("CLAUDE_TOKEN_FILE must point at the mounted token file")
    if not os.path.isfile(token_file):
        raise ConfigError(f"CLAUDE_TOKEN_FILE does not exist: {token_file}")
    state_dir = os.environ.get("SPAWNER_STATE_DIR", "/var/spawner")
    state_host_dir = os.environ.get("SPAWNER_STATE_HOST_DIR", state_dir)
    profiles = _profiles(raw.get("profiles"), path)
    if not profiles:
        raise ConfigError(f"{path} has no profiles")
    settings = Settings(
        project=project,
        proxy_image=_image(
            os.environ.get("SPAWNER_PROXY_IMAGE") or raw.get("proxy_image")
        ),
        proxy_context=os.environ.get("SPAWNER_PROXY_CONTEXT") or None,
        egress_hosts=hosts,
        token_env=_token_env(raw.get("token_env") or "CLAUDE_CODE_OAUTH_TOKEN"),
        token_file=token_file,
        state_dir=state_dir,
        state_host_dir=state_host_dir,
        max_cpus=_number(raw, "max_cpus", float, path),
        default_cpus=_number(raw, "default_cpus", float, path),
        max_memory_mb=_number(raw, "max_memory_mb", int, path),
        default_memory_mb=_number(raw, "default_memory_mb", int, path),
        max_pids=_number(raw, "max_pids", int, path),
        default_pids=_number(raw, "default_pids", int, path),
        max_timeout_seconds=_number(raw, "max_timeout_seconds", int, path),
        default_timeout_seconds=_number(raw, "default_timeout_seconds", int, path),
        max_concurrent=_number(raw, "max_concurrent", int, path),
        max_mounts=int(raw.get("max_mounts") or 32),
        max_command_args=int(raw.get("max_command_args") or 64),
        max_arg_length=int(raw.get("max_arg_length") or 32000),
        profiles=profiles,
        mount_roots=_roots(raw.get("mount_roots") or {}),
    )
    _check_limits(settings, path)
    return settings


def _check_limits(settings: Settings, path: str) -> None:
    pairs = (
        ("default_cpus", settings.default_cpus, settings.max_cpus),
        ("default_memory_mb", settings.default_memory_mb, settings.max_memory_mb),
        ("default_pids", settings.default_pids, settings.max_pids),
        (
            "default_timeout_seconds",
            settings.default_timeout_seconds,
            settings.max_timeout_seconds,
        ),
    )
    for name, default, ceiling in pairs:
        if default > ceiling:
            raise ConfigError(f"{path}: {name} is above its maximum")


def _profiles(raw, path: str) -> dict[str, Profile]:
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} profiles must be a mapping")
    profiles = {}
    for name, body in raw.items():
        if not isinstance(body, dict):
            raise ConfigError(f"profile {name!r} must be a mapping")
        dockerfile = body.get("dockerfile")
        context_env = body.get("context_env")
        seed_image = body.get("seed_image")
        profiles[name] = Profile(
            name=str(name),
            image=_image(body.get("image")),
            user=_user(body.get("user") or "1000:1000"),
            home=_home(body.get("home") or "/home/claude"),
            dockerfile=str(dockerfile) if dockerfile else None,
            context_env=str(context_env) if context_env else None,
            seed_image=_image(seed_image) if seed_image else None,
        )
    return profiles


def _roots(raw) -> dict[str, MountRoot]:
    if not isinstance(raw, dict):
        raise ConfigError("mount_roots must be a mapping")
    roots = {}
    for name, body in raw.items():
        if not isinstance(body, dict):
            raise ConfigError(f"mount root {name!r} must be a mapping")
        if "host_path" in body:
            host_path = body["host_path"]
        elif "host_path_env" in body:
            env_name = str(body["host_path_env"])
            host_path = os.environ.get(env_name, "")
            if not host_path:
                raise ConfigError(
                    f"mount root {name!r} needs {env_name} in the environment"
                )
        else:
            raise ConfigError(f"mount root {name!r} needs host_path or host_path_env")
        if not isinstance(host_path, str) or not host_path.startswith("/"):
            raise ConfigError(f"mount root {name!r} host path must be absolute")
        roots[str(name)] = MountRoot(
            name=str(name),
            host_path=host_path,
            writable=bool(body.get("writable", False)),
        )
    return roots


def _image(value) -> str:
    if not isinstance(value, str) or not _IMAGE.fullmatch(value) or ".." in value:
        raise ConfigError(f"invalid image name: {value!r}")
    return value


def _user(value: str) -> str:
    parts = value.split(":")
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        raise ConfigError(f"profile user must be uid:gid, got {value!r}")
    return value


def _home(value: str) -> str:
    if not isinstance(value, str) or not value.startswith("/") or ".." in value.split("/"):
        raise ConfigError(f"profile home must be an absolute path, got {value!r}")
    return value.rstrip("/") or "/"


def _token_env(value: str) -> str:
    if not isinstance(value, str) or not value.isidentifier():
        raise ConfigError(f"token_env is not an environment name: {value!r}")
    return value


def _number(raw: dict, key: str, kind, path: str):
    if key not in raw:
        raise ConfigError(f"{path} is missing {key}")
    value = raw[key]
    if kind is int and (not isinstance(value, int) or isinstance(value, bool)):
        raise ConfigError(f"{key} must be an integer")
    if kind is float and (
        isinstance(value, bool) or not isinstance(value, (int, float))
    ):
        raise ConfigError(f"{key} must be a number")
    number = kind(value)
    if number <= 0:
        raise ConfigError(f"{key} must be positive")
    return number
