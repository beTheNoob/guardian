"""End-to-end runs of the dependency flow against the offline demo feed."""

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from guardian.advisories import FileAdvisories
from guardian.audit import read_events, verify_chain
from guardian.demo import DEMO_ADVISORY, TINYTOKEN_V1, build_dependency_demo, build_wheel
from guardian.doctor import DependencyDoctor, Status
from guardian.llm import ScriptedClient, UnavailableClient

from .conftest import make_settings, requires_docker

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


@pytest.fixture
def deps_demo(tmp_path):
    repo, wheels, advisories = build_dependency_demo(tmp_path / "shop")
    return repo, wheels, advisories


def doctor(tmp_path, wheels, advisories, llm, sandbox="local"):
    settings = replace(make_settings(tmp_path / "home", sandbox=sandbox), local_packages=wheels)
    return settings, DependencyDoctor(settings, llm, FileAdvisories(advisories))


def types(settings, run_id):
    return [e["type"] for e in read_events(settings.runs_dir / run_id / "events.jsonl")]


def test_upgrade_that_breaks_the_build_is_repaired_and_verified(tmp_path, deps_demo):
    repo, wheels, advisories = deps_demo
    llm = ScriptedClient.from_file(EXAMPLES / "offline-deps-tinytoken.json")
    settings, doc = doctor(tmp_path, wheels, advisories, llm)
    result = doc.run(str(repo))
    assert result.status is Status.FIXED, result.summary
    assert "GUARDIAN-DEMO-0001" in result.root_cause
    patch = Path(result.patch_path).read_text()
    assert "-tinytoken==1.0.0" in patch and "+tinytoken==2.0.0" in patch
    assert "tinytoken.encode(" in patch
    ws = settings.runs_dir / result.run_id / "workspace"
    log = subprocess.check_output(["git", "log", "--format=%s"], cwd=ws, text=True).splitlines()
    assert log[0].startswith("fix: adapt code to tinytoken 1.0.0 → 2.0.0")
    assert log[1] == "deps: upgrade vulnerable dependencies"
    t = types(settings, result.run_id)
    assert t.index("advisories.found") < t.index("deps.upgraded") < t.index("llm.response") < t.index("verify.result")
    assert verify_chain(settings.runs_dir / result.run_id / "events.jsonl")[0]
    # the model was told what was upgraded and why
    assert "GUARDIAN-DEMO-0001" in llm.requests[0][1]["content"]
    # and shown the installed API of the new version, which its tools cannot read
    assert "<untrusted_package_api>" in llm.requests[0][1]["content"]
    assert "encode(" in llm.requests[0][1]["content"]


def test_model_cannot_revert_the_upgrade(tmp_path, deps_demo):
    repo, wheels, advisories = deps_demo
    revert = {"name": "replace_in_file", "arguments": {
        "path": "requirements.txt", "old_text": "tinytoken==2.0.0", "new_text": "tinytoken==1.0.0"}}
    llm = ScriptedClient([{"tool_calls": [revert]}, {"tool_calls": [{"name": "give_up", "arguments": {"reason": "x"}}]}])
    settings, doc = doctor(tmp_path, wheels, advisories, llm)
    result = doc.run(str(repo))
    assert result.status is Status.GAVE_UP
    denied = [e for e in read_events(settings.runs_dir / result.run_id / "events.jsonl") if e["type"] == "policy.denied"]
    assert denied[0]["data"]["rule"] == "write.protected_path"


def test_compatible_upgrade_needs_no_model(tmp_path):
    repo, wheels, _ = build_dependency_demo(tmp_path / "shop")
    build_wheel(wheels, "tinytoken", "1.0.1", TINYTOKEN_V1.replace('"1.0.0"', '"1.0.1"'))
    advisory = json.loads(json.dumps(DEMO_ADVISORY))
    advisory["affected"][0]["ranges"][0]["events"][1] = {"fixed": "1.0.1"}
    feed = tmp_path / "feed.json"
    feed.write_text(json.dumps([advisory]))
    settings, doc = doctor(tmp_path, wheels, feed, UnavailableClient())
    result = doc.run(str(repo))
    assert result.status is Status.FIXED and result.steps == 0
    assert "without code changes" in result.summary
    assert "+tinytoken==1.0.1" in Path(result.patch_path).read_text()


def test_no_advisories_means_no_changes(tmp_path, deps_demo):
    repo, wheels, _ = deps_demo
    feed = tmp_path / "empty.json"
    feed.write_text("[]")
    settings, doc = doctor(tmp_path, wheels, feed, UnavailableClient())
    result = doc.run(str(repo))
    assert result.status is Status.NO_VULNERABILITIES and "Checked 1 pinned" in result.summary


def test_red_baseline_is_refused(tmp_path, deps_demo):
    repo, wheels, advisories = deps_demo
    (repo / "shopkit" / "pagination.py").write_text("def paginate(*a):\n    return []\n\ndef page_count(*a):\n    return 0\n")
    subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@b", "commit", "-qam", "break"], cwd=repo, check=True)
    settings, doc = doctor(tmp_path, wheels, advisories, UnavailableClient())
    result = doc.run(str(repo))
    assert result.status is Status.GAVE_UP and "fails before any upgrade" in result.summary
    assert "deps.upgraded" not in types(settings, result.run_id)


def test_missing_model_is_a_clean_error_when_repair_is_needed(tmp_path, deps_demo):
    repo, wheels, advisories = deps_demo
    settings, doc = doctor(tmp_path, wheels, advisories, UnavailableClient())
    result = doc.run(str(repo))
    assert result.status is Status.ERROR and "GUARDIAN_LLM_API_KEY" in result.summary


def test_failed_install_is_reported(tmp_path, deps_demo):
    repo, _, advisories = deps_demo
    empty = tmp_path / "no-wheels"
    empty.mkdir()
    settings, doc = doctor(tmp_path, empty, advisories, UnavailableClient())
    result = doc.run(str(repo))
    assert result.status is Status.ERROR and "installing requirements.txt failed" in result.summary


@requires_docker
def test_dependency_flow_in_docker(tmp_path, deps_demo):
    repo, wheels, advisories = deps_demo
    llm = ScriptedClient.from_file(EXAMPLES / "offline-deps-tinytoken.json")
    settings, doc = doctor(tmp_path, wheels, advisories, llm, sandbox="docker")
    result = doc.run(str(repo))
    assert result.status is Status.FIXED, result.summary
    installs = [e for e in read_events(settings.runs_dir / result.run_id / "events.jsonl") if e["type"] == "deps.install"]
    assert [i["data"]["phase"] for i in installs] == ["install", "upgrade"] and all(i["data"]["offline"] for i in installs)
