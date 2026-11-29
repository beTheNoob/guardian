from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from guardian.config import Budget, LLMSettings, Settings
from guardian.demo import build_demo_repo


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch):
    """Tests commit to scratch repositories; give git a name and email so they also pass on a machine
    (or a fresh CI runner) where none is configured."""
    for key, value in (("GIT_AUTHOR_NAME", "Guardian Tests"), ("GIT_AUTHOR_EMAIL", "tests@guardian.invalid"),
                       ("GIT_COMMITTER_NAME", "Guardian Tests"), ("GIT_COMMITTER_EMAIL", "tests@guardian.invalid")):
        monkeypatch.setenv(key, value)


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        return False
    return subprocess.run(["docker", "image", "inspect", "guardian-sandbox:py312"], capture_output=True).returncode == 0


requires_docker = pytest.mark.skipif(not docker_available(), reason="needs Docker and the guardian-sandbox image")


def native_npm_available() -> bool:
    """True when node and npm run natively. Under WSL, PATH often ends in Windows' npm, which cannot
    install into Linux paths, so a node that reports win32 does not count."""
    if shutil.which("npm") is None or shutil.which("node") is None:
        return False
    try:
        out = subprocess.run(["node", "-p", "process.platform"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.returncode == 0 and out.stdout.strip() in {"linux", "darwin"}


def make_settings(home: Path, sandbox: str = "local", revert: bool = False, **budget) -> Settings:
    """revert=False keeps the last automatic rung off, so a test can look at what a failed model run leaves."""
    return Settings(
        home=home,
        llm=LLMSettings(base_url="http://localhost:1/v1", api_key=None, model="test",
                        price_in_per_mtok=1.0, price_out_per_mtok=2.0),
        budget=Budget(**{"max_steps": 12, "max_wall_s": 120, "test_timeout_s": 60, **budget}),
        sandbox=sandbox,
        revert_fallback=revert,
    )


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path / "home")


@pytest.fixture
def demo_repo(tmp_path: Path):
    def make(bug: int = 4, trap: bool = False) -> Path:
        return build_demo_repo(tmp_path / f"repo-{bug}-{int(trap)}", bug, trap=trap)

    return make
