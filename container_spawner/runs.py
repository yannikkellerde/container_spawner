"""Create one container per run, on its own internal network.

The agent container is not attached to the caller's network. Its only
egress is a tinyproxy beside it, allowlisted to the project's hosts.
A fresh home directory is kept after the container is removed.
"""

import json
import math
import os
import secrets
import threading
import time
from dataclasses import dataclass, field

from .config import Settings
from .docker_cli import DockerCLI
from .mounts import (
    MountError,
    ResolvedMount,
    conflicts_with_home,
    mount_sort_key,
    resolve_mount,
)
from .proxy_config import render
from .token import TokenError, load_token, redact

ACTIVE = ("starting", "running")
TERMINAL = ("succeeded", "failed", "cancelled", "expired", "error")
PROXY_URL = "http://egress:8888"


class SpawnerError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass
class Run:
    id: str
    profile: str
    command: list[str]
    workdir: str | None
    mounts: list[dict]
    cpus: float
    memory_mb: int
    pids_limit: int
    timeout_seconds: int
    home_host_path: str
    agent_container: str
    proxy_container: str
    network: str
    status: str = "starting"
    exit_code: int | None = None
    error: str | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    deadline: float = 0
    cleaned: bool = False

    def view(self) -> dict:
        return {
            "id": self.id,
            "profile": self.profile,
            "status": self.status,
            "command": self.command,
            "workdir": self.workdir,
            "mounts": self.mounts,
            "cpus": self.cpus,
            "memory_mb": self.memory_mb,
            "pids_limit": self.pids_limit,
            "timeout_seconds": self.timeout_seconds,
            "exit_code": self.exit_code,
            "error": self.error,
            "started_at": _iso(self.started_at),
            "deadline_at": _iso(self.deadline) if self.deadline else None,
            "finished_at": _iso(self.finished_at) if self.finished_at else None,
            "home_host_path": self.home_host_path,
        }


class RunManager:
    def __init__(self, settings: Settings, docker, supervise: bool = True):
        self.settings = settings
        self.docker = docker
        self.supervise = supervise
        self.runs: dict[str, Run] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._secret = ""

    def start(self) -> None:
        os.makedirs(self.settings.state_dir, exist_ok=True)
        self._load_saved()
        self._ensure_proxy_image()
        self._ensure_profile_images()
        self._ensure_egress_network()
        for run in list(self.runs.values()):
            self._resume_starting(run)
        self._reconcile_all()
        if self.supervise:
            self._thread = threading.Thread(
                target=self._loop, name="spawner-supervisor", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def create(
        self,
        profile_name: str,
        command: list[str],
        mounts: list[dict],
        workdir: str | None,
        cpus: float | None,
        memory_mb: int | None,
        pids_limit: int | None,
        timeout_seconds: int | None,
    ) -> Run:
        settings = self.settings
        profile = settings.profiles.get(profile_name)
        if profile is None:
            known = ", ".join(sorted(settings.profiles))
            raise SpawnerError(f"unknown profile {profile_name!r}; profiles: {known}")
        command = _command(command, settings)
        workdir = _workdir(workdir)
        limits = _limits(settings, cpus, memory_mb, pids_limit, timeout_seconds)
        if len(mounts) > settings.max_mounts:
            raise SpawnerError(f"at most {settings.max_mounts} mounts")
        resolved = _resolve_all(settings, mounts, profile.home)
        token = self._read_token()
        with self._lock:
            active = sum(1 for run in self.runs.values() if run.status in ACTIVE)
            if active >= settings.max_concurrent:
                raise SpawnerError(
                    f"at most {settings.max_concurrent} runs at once", 409
                )
            run = self._new_run(profile_name, command, workdir, mounts, limits)
            run.deadline = time.time() + run.timeout_seconds
            self.runs[run.id] = run
        self._save(run)
        try:
            self._provision(run, profile, resolved, token)
        except Exception as exc:
            message = self._scrub(str(exc))
            with self._lock:
                run.status = "error"
                run.error = message
                run.finished_at = time.time()
            self._cleanup(run)
            with self._lock:
                run.cleaned = True
            self._save(run)
            status = exc.status if isinstance(exc, SpawnerError) else 500
            raise SpawnerError(message, status) from exc
        with self._lock:
            run.status = "running"
        self._save(run)
        return run

    def get(self, run_id: str) -> Run:
        with self._lock:
            run = self.runs.get(run_id)
        if run is None:
            raise SpawnerError(f"no run {run_id}", 404)
        return run

    def list_runs(self) -> list[Run]:
        with self._lock:
            runs = list(self.runs.values())
        return sorted(runs, key=lambda run: run.started_at, reverse=True)

    def logs(self, run_id: str, tail: int) -> dict:
        run = self.get(run_id)
        tail = max(1, min(int(tail), 5000))
        if run.cleaned or run.status in TERMINAL:
            stdout, stderr = _read_saved_logs(self._run_dir(run.id), tail)
        else:
            result = self.docker(
                ["logs", "--tail", str(tail), run.agent_container]
            )
            if result.returncode != 0:
                stdout, stderr = _read_saved_logs(self._run_dir(run.id), tail)
            else:
                stdout, stderr = result.stdout, result.stderr
        return {
            "id": run.id,
            "stdout": self._scrub(stdout),
            "stderr": self._scrub(stderr),
        }

    def cancel(self, run_id: str) -> Run:
        run = self.get(run_id)
        with self._lock:
            if run.status not in ACTIVE:
                raise SpawnerError(f"run {run_id} is {run.status}", 409)
            run.status = "cancelled"
        self._save(run)
        self.docker(["kill", run.agent_container])
        for _ in range(10):
            self.poll_once()
            if self.get(run_id).cleaned:
                break
            time.sleep(0.2)
        return self.get(run_id)

    def rebuild(self, profile_name: str) -> dict:
        profile = self.settings.profiles.get(profile_name)
        if profile is None:
            raise SpawnerError(f"unknown profile {profile_name!r}", 404)
        if not profile.dockerfile or not profile.context_env:
            raise SpawnerError(f"profile {profile_name!r} has no dockerfile", 400)
        context = os.environ.get(profile.context_env, "")
        if not context:
            raise SpawnerError(
                f"{profile.context_env} is not set; cannot rebuild {profile_name}",
                400,
            )
        dockerfile = os.path.join(context, profile.dockerfile)
        if not os.path.isfile(dockerfile):
            raise SpawnerError(f"dockerfile not found: {profile.dockerfile}", 400)
        result = self.docker(
            ["build", "-f", dockerfile, "-t", profile.image, context],
            timeout=3600,
        )
        if result.returncode != 0:
            detail = self._scrub(result.stderr or result.stdout).strip()
            raise SpawnerError(detail or "docker build failed", 500)
        return {"profile": profile_name, "image": profile.image}

    def poll_once(self) -> None:
        with self._lock:
            pending = [run for run in self.runs.values() if not run.cleaned]
        for run in pending:
            self._reconcile(run)

    def _reconcile(self, run: Run) -> None:
        with self._lock:
            if run.cleaned or run.status == "starting":
                return
            if run.status == "running" and time.time() >= run.deadline:
                run.status = "expired"
                self._save(run)
                should_kill = True
            else:
                should_kill = False
        if should_kill:
            self.docker(["kill", run.agent_container])
        state = self._inspect(run.agent_container)
        if state is None:
            with self._lock:
                if run.status == "running":
                    return
                if not run.cleaned and run.status in TERMINAL:
                    run.cleaned = True
                    self._save(run)
            return
        status, code = state
        if status in ("exited", "dead"):
            self._finish(run, code)

    def _finish(self, run: Run, code: int) -> None:
        with self._lock:
            if run.cleaned:
                return
            if run.status == "running":
                run.status = "succeeded" if code == 0 else "failed"
            run.exit_code = code
            run.finished_at = time.time()
        self._capture_logs(run)
        self._cleanup(run)
        with self._lock:
            run.cleaned = True
        self._save(run)

    def _provision(self, run: Run, profile, mounts: list[ResolvedMount], token: str) -> None:
        run_dir = self._run_dir(run.id)
        home = os.path.join(run_dir, "home")
        proxy_dir = os.path.join(run_dir, "proxy")
        os.makedirs(home, exist_ok=True)
        os.makedirs(proxy_dir, exist_ok=True)
        _give(home, profile.user)
        conf, filt = render(self.settings.egress_hosts)
        _write(os.path.join(proxy_dir, "tinyproxy.conf"), conf)
        _write(os.path.join(proxy_dir, "filter"), filt)
        host_run = os.path.join(self.settings.state_host_dir, "runs", run.id)
        self._create_network(run.network)
        try:
            self._start_proxy(run, os.path.join(host_run, "proxy"))
            self._wait_for_proxy(run.proxy_container)
            self._start_agent(
                run, profile, mounts, token, os.path.join(host_run, "home")
            )
        except Exception:
            self._cleanup(run)
            raise

    def _start_proxy(self, run: Run, host_proxy_dir: str) -> None:
        # The image is local-only. Check again here: it can be removed
        # after startup, and docker run would then try to pull it.
        self._ensure_proxy_image()
        result = self.docker(
            [
                "run",
                "-d",
                "--pull",
                "never",
                "--name",
                run.proxy_container,
                "--network",
                self._egress_name(),
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--label",
                "spawner.managed=1",
                "--label",
                f"spawner.project={self.settings.project}",
                "--label",
                f"spawner.run_id={run.id}",
                "--label",
                "spawner.role=proxy",
                "-v",
                f"{host_proxy_dir}/tinyproxy.conf:/etc/tinyproxy/tinyproxy.conf:ro",
                "-v",
                f"{host_proxy_dir}/filter:/etc/tinyproxy/filter:ro",
                self.settings.proxy_image,
            ]
        )
        if result.returncode != 0:
            raise SpawnerError(
                f"egress proxy failed to start: {result.stderr.strip()}", 500
            )
        connected = self.docker(
            [
                "network",
                "connect",
                "--alias",
                "egress",
                run.network,
                run.proxy_container,
            ]
        )
        if connected.returncode != 0:
            raise SpawnerError(
                f"could not attach the egress proxy: {connected.stderr.strip()}",
                500,
            )

    def _start_agent(self, run, profile, mounts, token, host_home: str) -> None:
        args = [
            "run",
            "-d",
            "--name",
            run.agent_container,
            "--network",
            run.network,
            "--user",
            profile.user,
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--cpus",
            str(run.cpus),
            "--memory",
            f"{run.memory_mb}m",
            "--pids-limit",
            str(run.pids_limit),
            "--init",
            "--label",
            "spawner.managed=1",
            "--label",
            f"spawner.project={self.settings.project}",
            "--label",
            f"spawner.run_id={run.id}",
            "--label",
            "spawner.role=agent",
            "--label",
            f"spawner.deadline={int(run.deadline or 0)}",
            "-v",
            f"{host_home}:{profile.home}:rw",
        ]
        for mount in sorted(mounts, key=mount_sort_key):
            mode = "ro" if mount.read_only else "rw"
            args += ["-v", f"{mount.host_path}:{mount.target}:{mode}"]
        for key, value in _agent_env(
            self.settings.token_env, token, run.cpus
        ).items():
            args += ["-e", f"{key}={value}"]
        if run.workdir:
            args += ["-w", run.workdir]
        args.append(profile.image)
        args.extend(run.command)
        result = self.docker(args)
        if result.returncode != 0:
            raise SpawnerError(
                f"container failed to start: {result.stderr.strip()}", 500
            )

    def _wait_for_proxy(self, name: str) -> None:
        last = ""
        for _ in range(50):
            result = self.docker(
                ["exec", name, "nc", "-z", "127.0.0.1", "8888"]
            )
            if result.returncode == 0:
                return
            last = result.stderr.strip()
            time.sleep(0.1)
        raise SpawnerError(f"egress proxy did not listen: {last}", 500)

    def _create_network(self, name: str) -> None:
        result = self.docker(
            [
                "network",
                "create",
                "--internal",
                "--label",
                "spawner.managed=1",
                "--label",
                f"spawner.project={self.settings.project}",
                "--label",
                f"spawner.run_id={name}",
                name,
            ]
        )
        if result.returncode != 0:
            raise SpawnerError(
                f"could not create the run network: {result.stderr.strip()}", 500
            )

    def _ensure_egress_network(self) -> None:
        name = self._egress_name()
        inspect = self.docker(["network", "inspect", name])
        if inspect.returncode == 0:
            return
        created = self.docker(
            [
                "network",
                "create",
                "--label",
                "spawner.managed=1",
                "--label",
                f"spawner.project={self.settings.project}",
                "--label",
                "spawner.role=egress",
                name,
            ]
        )
        if created.returncode != 0:
            raise SpawnerError(
                f"could not create the egress network: {created.stderr.strip()}",
                500,
            )

    def _ensure_profile_images(self) -> None:
        """Copy seed_image onto the profile tag when that tag is absent.

        Rebuild then moves only the profile tag. The seed (the compose
        service image) stays where it is.
        """
        for profile in self.settings.profiles.values():
            if not profile.seed_image:
                continue
            present = self.docker(["image", "inspect", profile.image])
            if present.returncode == 0:
                continue
            tagged = self.docker(["tag", profile.seed_image, profile.image])
            if tagged.returncode != 0:
                detail = (tagged.stderr or tagged.stdout).strip()
                raise SpawnerError(
                    f"could not seed {profile.image} from {profile.seed_image}: {detail}",
                    500,
                )

    def _ensure_proxy_image(self) -> None:
        inspect = self.docker(["image", "inspect", self.settings.proxy_image])
        if inspect.returncode == 0:
            return
        context = self.settings.proxy_context
        if not context:
            raise SpawnerError(
                "proxy image is missing and SPAWNER_PROXY_CONTEXT is unset", 500
            )
        built = self.docker(
            ["build", "-t", self.settings.proxy_image, context], timeout=600
        )
        if built.returncode != 0:
            detail = (built.stderr or built.stdout).strip()
            raise SpawnerError(f"could not build the egress proxy: {detail}", 500)

    def _cleanup(self, run: Run) -> None:
        self.docker(["rm", "-f", run.agent_container])
        self.docker(["rm", "-f", run.proxy_container])
        self.docker(["network", "rm", run.network])

    def _capture_logs(self, run: Run) -> None:
        result = self.docker(["logs", run.agent_container])
        directory = self._run_dir(run.id)
        os.makedirs(directory, exist_ok=True)
        _write(os.path.join(directory, "stdout.log"), self._scrub(result.stdout))
        _write(os.path.join(directory, "stderr.log"), self._scrub(result.stderr))

    def _inspect(self, name: str) -> tuple[str, int] | None:
        result = self.docker(
            ["inspect", "--format", "{{.State.Status}} {{.State.ExitCode}}", name]
        )
        if result.returncode != 0:
            return None
        parts = result.stdout.split()
        if len(parts) != 2:
            return None
        try:
            return parts[0], int(parts[1])
        except ValueError:
            return None

    def _new_run(self, profile, command, workdir, mounts, limits) -> Run:
        for _ in range(5):
            run_id = secrets.token_hex(6)
            if run_id not in self.runs and not os.path.exists(self._run_dir(run_id)):
                break
        else:
            raise SpawnerError("could not allocate a run id", 500)
        prefix = f"spawner-{self.settings.project}-{run_id}"
        cpus, memory_mb, pids, timeout_seconds = limits
        return Run(
            id=run_id,
            profile=profile,
            command=command,
            workdir=workdir,
            mounts=mounts,
            cpus=cpus,
            memory_mb=memory_mb,
            pids_limit=pids,
            timeout_seconds=timeout_seconds,
            home_host_path=os.path.join(
                self.settings.state_host_dir, "runs", run_id, "home"
            ),
            agent_container=prefix,
            proxy_container=f"{prefix}-proxy",
            network=f"{prefix}-net",
        )

    def _read_token(self) -> str:
        try:
            token = load_token(self.settings.token_file)
        except TokenError as exc:
            raise SpawnerError(str(exc), 500) from exc
        self._secret = token
        return token

    def _scrub(self, text: str) -> str:
        return redact(text or "", self._secret)

    def _run_dir(self, run_id: str) -> str:
        return os.path.join(self.settings.state_dir, "runs", run_id)

    def _egress_name(self) -> str:
        return f"spawner-{self.settings.project}-egress"

    def _save(self, run: Run) -> None:
        directory = self._run_dir(run.id)
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, "state.json")
        temporary = path + ".tmp"
        payload = run.view()
        payload.update(
            {
                "deadline": run.deadline,
                "cleaned": run.cleaned,
                "agent_container": run.agent_container,
                "proxy_container": run.proxy_container,
                "network": run.network,
                "started_at_unix": run.started_at,
                "finished_at_unix": run.finished_at,
            }
        )
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
        os.replace(temporary, path)

    def _load_saved(self) -> None:
        root = os.path.join(self.settings.state_dir, "runs")
        if not os.path.isdir(root):
            return
        for name in os.listdir(root):
            path = os.path.join(root, name, "state.json")
            if not os.path.isfile(path):
                continue
            try:
                with open(path, encoding="utf-8") as handle:
                    raw = json.load(handle)
                run = _run_from_state(raw)
            except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
                continue
            self.runs[run.id] = run

    def _resume_starting(self, run: Run) -> None:
        if run.status != "starting":
            return
        state = self._inspect(run.agent_container)
        if state is None:
            run.status = "error"
            run.error = "spawner restarted before the container was running"
            run.finished_at = time.time()
            self._cleanup(run)
            run.cleaned = True
        else:
            run.status = "running"
            if not run.deadline:
                run.deadline = run.started_at + run.timeout_seconds
        self._save(run)

    def _reconcile_all(self) -> None:
        self.poll_once()

    def _loop(self) -> None:
        while not self._stop.wait(1):
            try:
                self.poll_once()
            except Exception:
                # A docker blip should not kill the supervisor.
                continue


def _resolve_all(settings: Settings, mounts: list[dict], home: str) -> list[ResolvedMount]:
    resolved = []
    seen = set()
    for mount in mounts:
        try:
            item = resolve_mount(
                settings.mount_roots,
                str(mount["root"]),
                str(mount.get("path") or ""),
                str(mount["target"]),
                bool(mount.get("read_only", True)),
            )
        except MountError as exc:
            raise SpawnerError(str(exc)) from exc
        except (KeyError, TypeError) as exc:
            raise SpawnerError("mount needs root and target") from exc
        if item.target in seen:
            raise SpawnerError(f"two mounts share the target {item.target}")
        if conflicts_with_home(item.target, home):
            raise SpawnerError(f"mount target {item.target} overlaps the run home")
        seen.add(item.target)
        resolved.append(item)
    return resolved


def _command(command: list[str], settings: Settings) -> list[str]:
    if not isinstance(command, list) or not command:
        raise SpawnerError("command must be a non-empty list of arguments")
    cleaned = []
    for arg in command:
        if not isinstance(arg, str):
            raise SpawnerError("command arguments must be strings")
        if "\x00" in arg:
            raise SpawnerError("command arguments must not contain NUL")
        if len(arg) > settings.max_arg_length:
            raise SpawnerError("command argument is too long")
        cleaned.append(arg)
    cleaned = _ensure_claude_skips_permissions(cleaned)
    if len(cleaned) > settings.max_command_args:
        raise SpawnerError(
            f"command has more than {settings.max_command_args} arguments"
        )
    return cleaned


def _ensure_claude_skips_permissions(command: list[str]) -> list[str]:
    """Locked runs must not stop on Claude's permission prompts."""
    executable = command[0].rsplit("/", 1)[-1]
    flag = "--dangerously-skip-permissions"
    if executable != "claude" or flag in command:
        return command
    return [command[0], flag, *command[1:]]


def _workdir(workdir: str | None) -> str | None:
    if workdir is None:
        return None
    if (
        not isinstance(workdir, str)
        or not workdir.startswith("/")
        or "\x00" in workdir
        or any(part == ".." for part in workdir.split("/"))
    ):
        raise SpawnerError("workdir must be an absolute path")
    normal = os.path.normpath(workdir)
    if normal != workdir.rstrip("/"):
        raise SpawnerError("workdir must be a normal absolute path")
    return normal


def _limits(settings: Settings, cpus, memory_mb, pids_limit, timeout_seconds):
    cpus = settings.default_cpus if cpus is None else cpus
    memory_mb = settings.default_memory_mb if memory_mb is None else memory_mb
    pids_limit = settings.default_pids if pids_limit is None else pids_limit
    timeout_seconds = (
        settings.default_timeout_seconds if timeout_seconds is None else timeout_seconds
    )
    if isinstance(cpus, bool) or not isinstance(cpus, (int, float)) or not (0 < cpus <= settings.max_cpus):
        raise SpawnerError(f"cpus must be between 0 and {settings.max_cpus}")
    if (
        isinstance(memory_mb, bool)
        or not isinstance(memory_mb, int)
        or not (128 <= memory_mb <= settings.max_memory_mb)
    ):
        raise SpawnerError(
            f"memory_mb must be between 128 and {settings.max_memory_mb}"
        )
    if (
        isinstance(pids_limit, bool)
        or not isinstance(pids_limit, int)
        or not (16 <= pids_limit <= settings.max_pids)
    ):
        raise SpawnerError(f"pids_limit must be between 16 and {settings.max_pids}")
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int)
        or not (1 <= timeout_seconds <= settings.max_timeout_seconds)
    ):
        raise SpawnerError(
            f"timeout_seconds must be between 1 and {settings.max_timeout_seconds}"
        )
    return float(cpus), int(memory_mb), int(pids_limit), int(timeout_seconds)


def _thread_count(cpus: float) -> int:
    """Threads to allow under a CPU quota. The quota is not a CPU count."""
    return max(1, math.ceil(cpus))


def _agent_env(token_env: str, token: str, cpus: float) -> dict[str, str]:
    threads = str(_thread_count(cpus))
    return {
        "HTTP_PROXY": PROXY_URL,
        "HTTPS_PROXY": PROXY_URL,
        "http_proxy": PROXY_URL,
        "https_proxy": PROXY_URL,
        "NO_PROXY": "localhost,127.0.0.1",
        "no_proxy": "localhost,127.0.0.1",
        "NODE_USE_ENV_PROXY": "1",
        "OMP_NUM_THREADS": threads,
        "MKL_NUM_THREADS": threads,
        token_env: token,
    }


def _give(path: str, user: str) -> None:
    uid_text, gid_text = user.split(":")
    uid, gid = int(uid_text), int(gid_text)
    try:
        os.chown(path, uid, gid)
    except PermissionError:
        if os.geteuid() != 0:
            return
        raise
    os.chmod(path, 0o755)


def _write(path: str, text: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def _read_saved_logs(directory: str, tail: int) -> tuple[str, str]:
    return (
        _tail_file(os.path.join(directory, "stdout.log"), tail),
        _tail_file(os.path.join(directory, "stderr.log"), tail),
    )


def _tail_file(path: str, tail: int) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()
    except OSError:
        return ""
    return "".join(lines[-tail:])


def _iso(timestamp: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(timestamp))


def _run_from_state(raw: dict) -> Run:
    run = Run(
        id=str(raw["id"]),
        profile=str(raw["profile"]),
        command=list(raw.get("command") or []),
        workdir=raw.get("workdir"),
        mounts=list(raw.get("mounts") or []),
        cpus=float(raw["cpus"]),
        memory_mb=int(raw["memory_mb"]),
        pids_limit=int(raw["pids_limit"]),
        timeout_seconds=int(raw["timeout_seconds"]),
        home_host_path=str(raw.get("home_host_path") or ""),
        agent_container=str(raw["agent_container"]),
        proxy_container=str(raw["proxy_container"]),
        network=str(raw["network"]),
        status=str(raw["status"]),
        exit_code=raw.get("exit_code"),
        error=raw.get("error"),
        started_at=float(raw.get("started_at_unix") or time.time()),
        finished_at=raw.get("finished_at_unix"),
        deadline=float(raw.get("deadline") or 0),
        cleaned=bool(raw.get("cleaned")),
    )
    return run
