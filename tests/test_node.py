"""Both jobs on the JavaScript demo project."""

import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from guardian.advisories import FileAdvisories
from guardian.audit import read_events
from guardian.demo_node import build_node_demo
from guardian.doctor import BuildDoctor, DependencyDoctor, Status
from guardian.llm import ScriptedClient

from .conftest import docker_available, make_settings, native_npm_available

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def node_image_available() -> bool:
    return docker_available() and subprocess.run(
        ["docker", "image", "inspect", "node:20-slim"], capture_output=True).returncode == 0


SANDBOXES = [
    pytest.param("local", marks=pytest.mark.skipif(not native_npm_available(), reason="needs native node and npm")),
    pytest.param("docker", marks=pytest.mark.skipif(not node_image_available(), reason="needs Docker and node:20-slim")),
]


@pytest.mark.parametrize("sandbox", SANDBOXES)
def test_fix_a_javascript_bug(tmp_path, sandbox):
    repo, packages, _ = build_node_demo(tmp_path / "cart", bug=1)
    settings = replace(make_settings(tmp_path / "home", sandbox=sandbox), local_packages=packages)
    llm = ScriptedClient.from_file(EXAMPLES / "offline-node-fix-bug-1.json")
    result = BuildDoctor(settings, llm).run(str(repo))
    assert result.status is Status.FIXED, result.summary
    assert "+  return Math.round(amount * (1 - percent / 100) * 100) / 100;" in Path(result.patch_path).read_text()


@pytest.mark.parametrize("sandbox", SANDBOXES)
def test_upgrade_a_vulnerable_npm_package(tmp_path, sandbox):
    repo, packages, advisories = build_node_demo(tmp_path / "cart")
    settings = replace(make_settings(tmp_path / "home", sandbox=sandbox), local_packages=packages)
    llm = ScriptedClient.from_file(EXAMPLES / "offline-node-deps.json")
    result = DependencyDoctor(settings, llm, FileAdvisories(advisories)).run(str(repo))
    assert result.status is Status.FIXED, result.summary
    patch = Path(result.patch_path).read_text()
    assert '+    "tinytoken": "2.0.0"' in patch and "tinytoken.encode(" in patch
    events = list(read_events(settings.runs_dir / result.run_id / "events.jsonl"))
    found = next(e for e in events if e["type"] == "advisories.found")
    assert found["data"]["checked"] == ["npm:tinytoken@1.0.0"]
    assert found["data"]["vulnerable"][0]["advisories"][0]["id"] == "GUARDIAN-DEMO-0003"


def test_model_cannot_edit_javascript_tests_or_package_json(tmp_path):
    repo, packages, _ = build_node_demo(tmp_path / "cart", bug=1)
    settings = replace(make_settings(tmp_path / "home"), local_packages=packages)
    attempts = [
        {"name": "replace_in_file", "arguments": {"path": "test/cart.test.js", "old_text": "60", "new_text": "20"}},
        {"name": "replace_in_file", "arguments": {"path": "package.json", "old_text": "node --test", "new_text": "true"}},
    ]
    llm = ScriptedClient([{"tool_calls": attempts}, {"tool_calls": [{"name": "give_up", "arguments": {"reason": "x"}}]}])
    if not native_npm_available():
        pytest.skip("needs native node and npm")
    result = BuildDoctor(settings, llm).run(str(repo))
    denied = [e["data"]["rule"] for e in read_events(settings.runs_dir / result.run_id / "events.jsonl")
              if e["type"] == "policy.denied"]
    assert denied == ["write.protected_path", "write.protected_path"]
