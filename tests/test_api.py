import os
from dataclasses import replace

import pytest
import yaml
from fastapi.testclient import TestClient

from container_spawner.config import load_settings
from container_spawner.main import build_app
from container_spawner.runs import (
    RunManager,
    SpawnerError,
    _agent_env,
    _ensure_claude_skips_permissions,
    _thread_count,
)

from tests.fake_docker import FakeDocker

TOKEN = "sekret-token-value"


def _write_config(tmp_path, writable=True):
    root = tmp_path / "root"
    (root / "export" / "notes").mkdir(parents=True)
    (root / "export" / "notes" / "rule.md").write_text("notes\n")
    token = tmp_path / "token"
    token.write_text(TOKEN + "\n")
    state = tmp_path / "state"
    state.mkdir()
    config = {
        "proxy_image": "container-spawner-proxy:latest",
        "token_env": "CLAUDE_CODE_OAUTH_TOKEN",
        "egress_hosts": ["api.anthropic.com"],
        "max_cpus": 4,
        "default_cpus": 2,
        "max_memory_mb": 16384,
        "default_memory_mb": 8192,
        "max_pids": 512,
        "default_pids": 256,
        "max_timeout_seconds": 86400,
        "default_timeout_seconds": 21600,
        "max_concurrent": 2,
        "profiles": {
            "cpu": {
                "image": "algoinst_claude:cpu",
                "seed_image": "algoinst_claude:latest",
                "user": "1000:1000",
                "home": "/home/claude",
                "dockerfile": "container/CC_env/Dockerfile",
                "context_env": "ALGOINST_BUILD_CONTEXT",
            }
        },
        "mount_roots": {
            "repo": {"host_path": str(root), "writable": writable},
        },
    }
    path = tmp_path / "algoinst.yml"
    path.write_text(yaml.safe_dump(config))
    os.environ["CC_PROJECT"] = "algoinst"
    os.environ["SPAWNER_CONFIG"] = str(path)
    os.environ["CLAUDE_TOKEN_FILE"] = str(token)
    os.environ["SPAWNER_STATE_DIR"] = str(state)
    os.environ["SPAWNER_STATE_HOST_DIR"] = str(state)
    os.environ["SPAWNER_PROXY_IMAGE"] = "container-spawner-proxy:latest"
    os.environ.pop("ALGOINST_BUILD_CONTEXT", None)
    return root, state


@pytest.fixture
def client(tmp_path):
    root, state = _write_config(tmp_path)
    docker = FakeDocker()
    manager = RunManager(load_settings(), docker, supervise=False)
    manager.start()
    app = build_app()
    app.state.manager = manager
    with TestClient(app) as test_client:
        yield test_client, docker, manager, root, state
    manager.stop()


def _create(test_client, **overrides):
    body = {
        "profile": "cpu",
        "command": ["claude", "-p", "Design your rule."],
        "workdir": "/opt/algorithmic-institutions",
        "mounts": [
            {
                "root": "repo",
                "path": "export",
                "target": "/opt/algorithmic-institutions",
                "read_only": True,
            },
            {
                "root": "repo",
                "path": "export/notes",
                "target": "/opt/algorithmic-institutions/notes",
                "read_only": False,
            },
        ],
    }
    body.update(overrides)
    return test_client.post("/runs", json=body)


def test_create_is_async_and_keeps_docker_flags_inside_the_allowlist(client):
    test_client, docker, _manager, root, state = client
    response = _create(test_client)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "running"
    assert TOKEN not in response.text
    assert body["command"] == [
        "claude",
        "--dangerously-skip-permissions",
        "-p",
        "Design your rule.",
    ]

    agent_name = f"spawner-algoinst-{body['id']}"
    agent = [
        call
        for call in docker.calls
        if call[0] == "run" and agent_name in call
    ]
    assert len(agent) == 1
    args = agent[0]
    image_at = args.index("algoinst_claude:cpu")
    assert args[image_at + 1 :] == [
        "claude",
        "--dangerously-skip-permissions",
        "-p",
        "Design your rule.",
    ]
    assert "--privileged" not in args
    assert "host" not in args
    network = args[args.index("--network") + 1]
    assert network.endswith(f"{body['id']}-net")
    assert "--cpus" in args and "--memory" in args and "--pids-limit" in args
    assert "--cap-drop" in args and "ALL" in args
    env = [arg for arg in args if arg.startswith("CLAUDE_CODE_OAUTH_TOKEN=")]
    assert env == [f"CLAUDE_CODE_OAUTH_TOKEN={TOKEN}"]
    assert "OMP_NUM_THREADS=2" in args
    assert "MKL_NUM_THREADS=2" in args
    assert any(arg == "HTTPS_PROXY=http://egress:8888" for arg in args)
    assert not any("SLACK" in arg for arg in args)
    home = f"{state}/runs/{body['id']}/home:/home/claude:rw"
    assert home in args
    export = (
        f"{os.path.realpath(root / 'export')}:/opt/algorithmic-institutions:ro"
    )
    notes = (
        f"{os.path.realpath(root / 'export' / 'notes')}:"
        "/opt/algorithmic-institutions/notes:rw"
    )
    assert args.index(export) < args.index(notes)

    proxy = [call for call in docker.calls if call[0] == "run" and call[-1].endswith("proxy:latest")]
    assert proxy and proxy[0][proxy[0].index("--network") + 1] == "spawner-algoinst-egress"
    assert proxy[0][proxy[0].index("--pull") + 1] == "never"
    internal = [
        call for call in docker.calls
        if call[:2] == ["network", "create"] and call[-1].endswith("-net")
    ]
    assert "--internal" in internal[0]
    filt = (state / "runs" / body["id"] / "proxy" / "filter").read_text()
    assert r"api\.anthropic\.com" in filt
    assert ".*" not in filt


def test_missing_proxy_image_is_rebuilt_before_the_run(client, tmp_path):
    test_client, docker, manager, _root, _state = client
    docker.images.discard("container-spawner-proxy:latest")
    manager.settings = replace(
        manager.settings, proxy_context=str(tmp_path)
    )
    before = len(docker.calls)
    response = _create(test_client)
    assert response.status_code == 200, response.text
    new = docker.calls[before:]
    build = next(call for call in new if call[0] == "build")
    proxy = next(
        call for call in new
        if call[0] == "run" and call[-1].endswith("proxy:latest")
    )
    assert new.index(build) < new.index(proxy)
    assert build[build.index("-t") + 1] == "container-spawner-proxy:latest"
    assert "container-spawner-proxy:latest" in docker.images


def test_rejects_paths_outside_the_allowlist(client):
    test_client, docker, _manager, _root, _state = client
    before = len(docker.calls)
    escaped = _create(
        test_client,
        mounts=[{"root": "repo", "path": "../outside", "target": "/opt/out"}],
    )
    assert escaped.status_code == 400
    unknown = _create(
        test_client,
        mounts=[{"root": "other", "path": "", "target": "/opt/out"}],
    )
    assert unknown.status_code == 400
    home = _create(
        test_client,
        mounts=[{"root": "repo", "path": "export", "target": "/home/claude"}],
    )
    assert home.status_code == 400
    extra = test_client.post(
        "/runs",
        json={"profile": "cpu", "command": ["true"], "image": "alpine:latest"},
    )
    assert extra.status_code == 422
    assert all(call[0] != "run" for call in docker.calls[before:])


def test_read_only_root_cannot_be_mounted_writable(tmp_path):
    _write_config(tmp_path, writable=False)
    docker = FakeDocker()
    manager = RunManager(load_settings(), docker, supervise=False)
    manager.start()
    app = build_app()
    app.state.manager = manager
    with TestClient(app) as test_client:
        response = _create(test_client)
    assert response.status_code == 400
    assert "read-only" in response.json()["detail"]


def test_limits_and_concurrency(client):
    test_client, _docker, _manager, _root, _state = client
    too_big = _create(test_client, cpus=99)
    assert too_big.status_code == 400
    first = _create(test_client)
    second = _create(test_client)
    third = _create(test_client)
    assert first.status_code == 200
    assert second.status_code == 200
    assert third.status_code == 409


def test_cancel_logs_and_timeout(client):
    test_client, docker, manager, _root, state = client
    created = _create(test_client).json()
    docker.log_stdout = f"report mentions {TOKEN}\n"
    logs = test_client.get(f"/runs/{created['id']}/logs")
    assert logs.status_code == 200
    assert TOKEN not in logs.text
    assert "[redacted]" in logs.json()["stdout"]

    cancelled = test_client.post(f"/runs/{created['id']}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert TOKEN not in cancelled.text
    assert (state / "runs" / created["id"] / "home").is_dir()

    other = _create(test_client).json()
    manager.get(other["id"]).deadline = 1
    manager.poll_once()
    assert test_client.get(f"/runs/{other['id']}").json()["status"] == "expired"


def test_rebuild_uses_the_configured_dockerfile(client, tmp_path):
    test_client, docker, _manager, _root, _state = client
    missing = test_client.post("/profiles/cpu/rebuild")
    assert missing.status_code == 400
    context = tmp_path / "src"
    dockerfile = context / "container" / "CC_env"
    dockerfile.mkdir(parents=True)
    (dockerfile / "Dockerfile").write_text("FROM scratch\n")
    os.environ["ALGOINST_BUILD_CONTEXT"] = str(context)
    built = test_client.post("/profiles/cpu/rebuild")
    assert built.status_code == 200, built.text
    call = next(call for call in docker.calls if call[0] == "build")
    assert call[call.index("-f") + 1] == str(dockerfile / "Dockerfile")
    assert call[call.index("-t") + 1] == "algoinst_claude:cpu"
    assert call[-1] == str(context)


def test_shipped_algoinst_config_loads(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("setup-token\n")
    config = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "config", "algoinst.yml"
    )
    monkeypatch.setenv("CC_PROJECT", "algoinst")
    monkeypatch.setenv("SPAWNER_CONFIG", config)
    monkeypatch.setenv("CLAUDE_TOKEN_FILE", str(token))
    monkeypatch.setenv("SPAWNER_ROOT_PF_EXPORTS", "/tmp/pf-exports")
    settings = load_settings()
    assert settings.profiles["cpu"].image == "algoinst_claude:cpu"
    assert settings.profiles["cpu"].seed_image == "algoinst_claude:latest"
    assert settings.mount_roots["pf_exports"].host_path == "/tmp/pf-exports"
    assert settings.mount_roots["pf_exports"].writable is True
    assert settings.egress_hosts == ("api.anthropic.com",)
    assert settings.token_env == "CLAUDE_CODE_OAUTH_TOKEN"


def test_thread_count_follows_the_quota():
    assert _thread_count(2) == 2
    assert _thread_count(0.25) == 1
    assert _thread_count(2.2) == 3
    env = _agent_env("CLAUDE_CODE_OAUTH_TOKEN", "t", 2)
    assert env["OMP_NUM_THREADS"] == "2"
    assert env["MKL_NUM_THREADS"] == "2"


def test_profile_image_is_seeded_once(client):
    _test_client, docker, manager, _root, _state = client
    tags = [call for call in docker.calls if call[0] == "tag"]
    assert tags == [["tag", "algoinst_claude:latest", "algoinst_claude:cpu"]]
    assert "algoinst_claude:cpu" in docker.images
    manager._ensure_profile_images()
    again = [call for call in docker.calls if call[0] == "tag"]
    assert again == tags


def test_missing_seed_image_fails_startup(tmp_path):
    _write_config(tmp_path)
    docker = FakeDocker()
    docker.images.discard("algoinst_claude:latest")
    manager = RunManager(load_settings(), docker, supervise=False)
    with pytest.raises(SpawnerError, match="could not seed"):
        manager.start()


def test_claude_always_skips_permissions():
    flag = "--dangerously-skip-permissions"
    assert _ensure_claude_skips_permissions(["claude", "-p", "hi"]) == [
        "claude",
        flag,
        "-p",
        "hi",
    ]
    assert _ensure_claude_skips_permissions(["/usr/local/bin/claude", flag, "-p", "hi"]) == [
        "/usr/local/bin/claude",
        flag,
        "-p",
        "hi",
    ]
    assert _ensure_claude_skips_permissions(["python", "-c", "print(1)"]) == [
        "python",
        "-c",
        "print(1)",
    ]


def test_health(client):
    test_client, _docker, _manager, _root, _state = client
    assert test_client.get("/health").json() == {"ok": True, "project": "algoinst"}
