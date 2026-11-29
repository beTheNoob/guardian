"""Runs repository commands in an isolated container.

Default container settings: no network, no Linux capabilities, no privilege escalation, capped
memory, CPU and process count, and only the workspace copy mounted. The kill switch is polled
while a command runs, so a stop request ends the container mid-command.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .killswitch import KillSwitch

MAX_OUTPUT_CHARS = 20_000


@dataclass(frozen=True)
class CommandResult:
    exit_code: int
    output: str
    duration_s: float
    timed_out: bool = False
    killed: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.killed


def truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    head = limit // 4
    tail = limit - head
    return f"{text[:head]}\n... [{len(text) - limit} characters omitted] ...\n{text[-tail:]}"


DEPS_DIR = ".guardian-deps"  # dependencies installed for the repository, inside the workspace


class Sandbox(Protocol):
    wheels_path: str | None  # where a local wheelhouse is visible to commands, if one is configured

    def run(self, command: str, timeout_s: int, network: bool = False) -> CommandResult: ...


def _collect(proc: subprocess.Popen, sink: list[str]) -> None:
    assert proc.stdout is not None
    for chunk in iter(lambda: proc.stdout.read(4096), ""):
        sink.append(chunk)


def _supervise(proc: subprocess.Popen, kill: KillSwitch, timeout_s: int, stop) -> tuple[bool, bool]:
    """Wait for proc, stopping it on timeout or kill request. Returns (timed_out, killed)."""
    start = time.monotonic()
    while proc.poll() is None:
        if kill.requested():
            stop()
            return False, True
        if time.monotonic() - start > timeout_s:
            stop()
            return True, False
        time.sleep(0.1)
    return False, False


class DockerSandbox:
    def __init__(
        self,
        workspace: Path,
        image: str,
        kill: KillSwitch,
        run_id: str,
        memory: str = "1g",
        cpus: str = "1.0",
        wheelhouse: Path | None = None,
    ):
        if shutil.which("docker") is None:
            raise RuntimeError("docker is not installed or not on PATH")
        self.workspace = workspace.resolve()
        self.image = image
        self.kill = kill
        self.run_id = run_id
        self.memory = memory
        self.cpus = cpus
        self.wheelhouse = wheelhouse.resolve() if wheelhouse else None
        self.wheels_path = "/wheels" if wheelhouse else None

    def _argv(self, name: str, command: str, network: bool) -> list[str]:
        argv = [
            "docker", "run", "--rm", "--name", name,
            *([] if network else ["--network", "none"]),
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--memory", self.memory, "--cpus", self.cpus, "--pids-limit", "256",
            "-e", "HOME=/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", f"PYTHONPATH=/work/{DEPS_DIR}",
            "-v", f"{self.workspace}:/work", "-w", "/work",
        ]
        if self.wheelhouse:
            argv += ["-v", f"{self.wheelhouse}:/wheels:ro"]
        if hasattr(os, "getuid"):
            argv += ["--user", f"{os.getuid()}:{os.getgid()}"]
        return argv + [self.image, "sh", "-c", command]

    def run(self, command: str, timeout_s: int, network: bool = False) -> CommandResult:
        name = f"guardian-{self.run_id}-{uuid.uuid4().hex[:8]}"
        started = time.monotonic()
        proc = subprocess.Popen(
            self._argv(name, command, network), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace"
        )
        chunks: list[str] = []
        reader = threading.Thread(target=_collect, args=(proc, chunks), daemon=True)
        reader.start()

        def stop() -> None:
            subprocess.run(["docker", "kill", name], capture_output=True, timeout=30)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

        timed_out, killed = _supervise(proc, self.kill, timeout_s, stop)
        reader.join(timeout=5)
        return CommandResult(
            exit_code=proc.returncode if proc.returncode is not None else -1,
            output=truncate("".join(chunks)),
            duration_s=round(time.monotonic() - started, 2),
            timed_out=timed_out,
            killed=killed,
        )


class LocalSandbox:
    """Runs commands directly on the host. No isolation: only for trusted repositories without Docker."""

    def __init__(self, workspace: Path, kill: KillSwitch, wheelhouse: Path | None = None):
        self.workspace = workspace.resolve()
        self.kill = kill
        self.wheels_path = str(wheelhouse.resolve()) if wheelhouse else None

    def run(self, command: str, timeout_s: int, network: bool = False) -> CommandResult:
        started = time.monotonic()
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(self.workspace / DEPS_DIR)}
        for key in list(env):
            if key.startswith("GUARDIAN_") or key in ("GITHUB_TOKEN", "GH_TOKEN"):
                del env[key]  # repository code never sees our credentials
        proc = subprocess.Popen(
            command, shell=True, cwd=self.workspace, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", start_new_session=True,
        )
        chunks: list[str] = []
        reader = threading.Thread(target=_collect, args=(proc, chunks), daemon=True)
        reader.start()

        def stop() -> None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=10)

        timed_out, killed = _supervise(proc, self.kill, timeout_s, stop)
        reader.join(timeout=5)
        return CommandResult(
            exit_code=proc.returncode if proc.returncode is not None else -1,
            output=truncate("".join(chunks)),
            duration_s=round(time.monotonic() - started, 2),
            timed_out=timed_out,
            killed=killed,
        )
