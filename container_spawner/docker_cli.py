"""Subprocess wrapper around the docker CLI."""

import subprocess
from dataclasses import dataclass


@dataclass(frozen=True)
class DockerResult:
    returncode: int
    stdout: str
    stderr: str


class DockerCLI:
    def __call__(self, args: list[str], timeout: float | None = 120) -> DockerResult:
        try:
            completed = subprocess.run(
                ["docker", *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout or ""
            stderr = exc.stderr or ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", "replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", "replace")
            return DockerResult(124, stdout, stderr or "docker command timed out")
        return DockerResult(completed.returncode, completed.stdout, completed.stderr)
