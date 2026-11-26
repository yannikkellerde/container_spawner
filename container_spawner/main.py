"""HTTP API for spawning allowlisted containers.

CC_PROJECT is fixed when the process starts. A request chooses a profile
and, within that project's mount roots, the subpaths to bind. It does not
choose the image, the network, the credential, or docker flags.
"""

from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from .config import ConfigError, load_settings
from .docker_cli import DockerCLI
from .runs import RunManager, SpawnerError


class MountIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    root: str = Field(min_length=1, max_length=64)
    path: str = ""
    target: str = Field(min_length=1, max_length=512)
    read_only: bool = True


class CreateRunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: str = Field(min_length=1, max_length=64)
    command: list[str] = Field(min_length=1)
    workdir: Optional[str] = None
    mounts: list[MountIn] = Field(default_factory=list)
    cpus: Optional[float] = None
    memory_mb: Optional[int] = None
    pids_limit: Optional[int] = None
    timeout_seconds: Optional[int] = None


def _call(func, *args, **kwargs):
    try:
        return func(*args, **kwargs)
    except SpawnerError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@asynccontextmanager
async def lifespan(app: FastAPI):
    existing = getattr(app.state, "manager", None)
    if existing is not None:
        yield
        return
    try:
        settings = load_settings()
    except ConfigError as exc:
        raise RuntimeError(str(exc)) from exc
    manager = RunManager(settings, DockerCLI())
    manager.start()
    app.state.manager = manager
    try:
        yield
    finally:
        manager.stop()


def build_app() -> FastAPI:
    application = FastAPI(title="Container Spawner", lifespan=lifespan)

    @application.get("/health")
    def health():
        manager = getattr(application.state, "manager", None)
        project = manager.settings.project if manager is not None else None
        return {"ok": True, "project": project}

    @application.get("/runs")
    def list_runs():
        return {"runs": [run.view() for run in application.state.manager.list_runs()]}

    @application.post("/runs")
    def create_run(body: CreateRunIn):
        run = _call(
            application.state.manager.create,
            body.profile,
            body.command,
            [mount.model_dump() for mount in body.mounts],
            body.workdir,
            body.cpus,
            body.memory_mb,
            body.pids_limit,
            body.timeout_seconds,
        )
        return run.view()

    @application.get("/runs/{run_id}")
    def get_run(run_id: str):
        return _call(application.state.manager.get, run_id).view()

    @application.get("/runs/{run_id}/logs")
    def get_logs(run_id: str, tail: int = Query(default=200, ge=1, le=5000)):
        return _call(application.state.manager.logs, run_id, tail)

    @application.post("/runs/{run_id}/cancel")
    def cancel_run(run_id: str):
        return _call(application.state.manager.cancel, run_id).view()

    @application.post("/profiles/{profile}/rebuild")
    def rebuild_profile(profile: str):
        return _call(application.state.manager.rebuild, profile)

    return application


app = build_app()
