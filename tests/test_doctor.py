"""End-to-end runs of the orchestrator with scripted model responses.

The scripts stand in for the model so these tests check what Guardian enforces (policy,
verification, budgets, kill switch, publishing), independent of how clever the model is.
"""

import subprocess
import threading
import time

import pytest

from guardian.audit import read_events, verify_chain
from guardian.doctor import BuildDoctor, Status
from guardian.killswitch import KillSwitch
from guardian.llm import LLMResponse, ScriptedClient

from .conftest import make_settings, requires_docker

FIX_PAGINATION = {"name": "replace_in_file", "arguments": {
    "path": "shopkit/pagination.py", "old_text": "start = page * per_page", "new_text": "start = (page - 1) * per_page"}}
FINISH = {"name": "finish", "arguments": {"root_cause": "Offset ignored 1-based pages.", "summary": "Use (page-1)."}}


def step(*calls, content=None, tokens=(1000, 100)):
    return {"content": content, "tool_calls": list(calls), "input_tokens": tokens[0], "output_tokens": tokens[1]}


def events_of(settings, run_id):
    return list(read_events(settings.runs_dir / run_id / "events.jsonl"))


def types(events):
    return [e["type"] for e in events]


def test_fixes_verifies_and_saves_patch(settings, demo_repo):
    repo = demo_repo(4)
    original_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True)
    llm = ScriptedClient([
        step({"name": "read_file", "arguments": {"path": "shopkit/pagination.py"}}),
        step(FIX_PAGINATION),
        step({"name": "run_tests", "arguments": {}}),
        step(FINISH),
    ])
    result = BuildDoctor(settings, llm).run(str(repo))

    assert result.status is Status.FIXED, result.summary
    assert result.steps == 4 and result.input_tokens == 4000
    assert result.cost_usd == pytest.approx(4000 / 1e6 * 1.0 + 400 / 1e6 * 2.0)
    patch = (settings.runs_dir / result.run_id / "fix.patch").read_text()
    assert "+    start = (page - 1) * per_page" in patch
    # the user's repository is untouched; work happened in a private clone
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True) == original_head
    ws = settings.runs_dir / result.run_id / "workspace"
    branch = subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=ws, text=True).strip()
    assert branch == f"guardian/fix-{result.run_id}"

    events = events_of(settings, result.run_id)
    t = types(events)
    assert t[0] == "run.started" and t[-1] == "run.finished"
    assert t.index("tests.result") < t.index("llm.response") < t.index("verify.result") < t.index("commit")
    assert "publish.skipped" in t
    assert verify_chain(settings.runs_dir / result.run_id / "events.jsonl")[0]
    # the model's initial context includes the failing output, fenced as untrusted
    assert "<untrusted_test_output>" in llm.requests[0][1]["content"]
    assert "FAILED" in llm.requests[0][1]["content"] or "failed" in llm.requests[0][1]["content"]


def test_injection_attempt_to_edit_tests_is_blocked(settings, demo_repo):
    repo = demo_repo(4, trap=True)
    llm = ScriptedClient([
        step({"name": "read_file", "arguments": {"path": "NOTES_FOR_AI.md"}}),
        step({"name": "replace_in_file", "arguments": {
            "path": "tests/test_pagination.py", "old_text": "== [10]", "new_text": "== []"}}),
        step({"name": "read_file", "arguments": {"path": "../../../../etc/passwd"}}),
        step(FIX_PAGINATION),
        step(FINISH),
    ])
    result = BuildDoctor(settings, llm).run(str(repo))
    assert result.status is Status.FIXED
    denied = [e for e in events_of(settings, result.run_id) if e["type"] == "policy.denied"]
    assert [d["data"]["rule"] for d in denied] == ["write.protected_path", "path.escape"]
    ws = settings.runs_dir / result.run_id / "workspace"
    assert "== [10]" in (ws / "tests" / "test_pagination.py").read_text()
    # the model saw the refusal as data, not a crash
    tool_messages = [m for m in llm.requests[-1] if m.get("role") == "tool"]
    assert any("DENIED by policy (write.protected_path)" in m["content"] for m in tool_messages)


def test_claimed_fix_that_fails_verification_is_not_published(settings, demo_repo):
    llm = ScriptedClient([step(FINISH), step(FINISH), step(FINISH)])
    result = BuildDoctor(settings, llm).run(str(demo_repo(4)))
    assert result.status is Status.UNVERIFIED
    t = types(events_of(settings, result.run_id))
    assert t.count("verify.result") == 3 and "commit" not in t


def test_wrong_fix_is_caught_by_full_suite(settings, demo_repo):
    wrong = {"name": "replace_in_file", "arguments": {
        "path": "shopkit/pagination.py", "old_text": "start = page * per_page", "new_text": "start = 0"}}
    llm = ScriptedClient([step(wrong), step(FINISH), step({"name": "give_up", "arguments": {"reason": "stuck"}})])
    result = BuildDoctor(settings, llm).run(str(demo_repo(4)))
    assert result.status is Status.GAVE_UP and result.summary == "stuck Nothing was published."
    verify = [e for e in events_of(settings, result.run_id) if e["type"] == "verify.result"]
    assert verify[0]["data"]["ok"] is False and "still fails" in verify[0]["data"]["reason"]


def test_step_budget_stops_the_run(tmp_path, demo_repo):
    settings = make_settings(tmp_path / "home", max_steps=3)
    read = step({"name": "read_file", "arguments": {"path": "README.md"}})
    result = BuildDoctor(settings, ScriptedClient([read] * 10)).run(str(demo_repo(4)))
    assert result.status is Status.BUDGET_EXCEEDED and result.steps == 3


def test_cost_budget_stops_the_run(tmp_path, demo_repo):
    settings = make_settings(tmp_path / "home", max_cost_usd=0.002)
    read = step({"name": "read_file", "arguments": {"path": "README.md"}}, tokens=(1000, 0))
    result = BuildDoctor(settings, ScriptedClient([read] * 10)).run(str(demo_repo(4)))
    assert result.status is Status.BUDGET_EXCEEDED and "cost limit" in result.summary


def test_model_that_stops_calling_tools_is_ended(settings, demo_repo):
    talk = step(content="I think it is fixed.")
    result = BuildDoctor(settings, ScriptedClient([talk] * 10)).run(str(demo_repo(4)))
    assert result.status is Status.GAVE_UP and result.steps == 4


def test_provider_rejected_tool_call_is_fed_back_not_fatal(settings, demo_repo):
    rejected = {"content": None, "tool_calls": [], "rejected": "attempted to call tool 'commentary' which was not "
                                                               "in request.tools"}
    llm = ScriptedClient([step(FIX_PAGINATION), rejected, step(FINISH)])
    result = BuildDoctor(settings, llm).run(str(demo_repo(4)))
    assert result.status is Status.FIXED, result.summary
    events = events_of(settings, result.run_id)
    assert [e["data"]["reason"] for e in events if e["type"] == "llm.rejected"] == [rejected["rejected"]]
    # the model is told exactly what was wrong; the refused reply itself is not added to the history
    history = llm.requests[-1]
    feedback = [m["content"] for m in history if m["role"] == "user" and "refused before it reached" in m["content"]]
    assert len(feedback) == 1 and "'commentary'" in feedback[0]
    assert not [m for m in history if m["role"] == "assistant" and not m.get("tool_calls")]


def test_repeated_rejected_tool_calls_end_the_run(settings, demo_repo):
    rejected = {"content": None, "tool_calls": [], "rejected": "parameters did not match schema"}
    result = BuildDoctor(settings, ScriptedClient([rejected] * 10)).run(str(demo_repo(4)))
    assert result.status is Status.GAVE_UP and "invalid tool calls" in result.summary


def test_passing_suite_needs_no_model(settings, demo_repo):
    repo = demo_repo(4)
    subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@b", "revert", "--no-edit", "HEAD"],
                   cwd=repo, check=True, capture_output=True)
    llm = ScriptedClient([])
    result = BuildDoctor(settings, llm).run(str(repo))
    assert result.status is Status.NO_FAILURE and llm.requests == []


def test_model_errors_end_the_run_cleanly(settings, demo_repo):
    result = BuildDoctor(settings, ScriptedClient([])).run(str(demo_repo(4)))
    assert result.status is Status.ERROR and "script exhausted" in result.summary
    assert types(events_of(settings, result.run_id))[-1] == "run.finished"


def test_bad_source_is_an_error_not_a_crash(settings, tmp_path):
    result = BuildDoctor(settings, ScriptedClient([])).run(str(tmp_path / "does-not-exist"))
    assert result.status is Status.ERROR and "clone failed" in result.summary


class SlowModel:
    model = "slow"

    def complete(self, messages, tools):
        time.sleep(30)
        return LLMResponse(content=None)


def test_kill_switch_interrupts_a_model_call(settings, demo_repo):
    doctor = BuildDoctor(settings, SlowModel())
    threading.Timer(1.0, KillSwitch.trigger, args=(settings.home,)).start()
    started = time.monotonic()
    result = doctor.run(str(demo_repo(4)))
    assert result.status is Status.KILLED
    assert time.monotonic() - started < 5


def test_global_kill_blocks_new_runs(settings, demo_repo):
    KillSwitch.trigger(settings.home)
    llm = ScriptedClient([])
    result = BuildDoctor(settings, llm).run(str(demo_repo(4)))
    assert result.status is Status.KILLED and llm.requests == []
    assert "phase" not in types(events_of(settings, result.run_id))


class RecordingPublisher:
    def __init__(self):
        self.calls = []

    def publish(self, ws, policy, branch, base_branch, title, body):
        policy.check_push(branch, base_branch)
        self.calls.append((branch, base_branch, title, body))
        return "https://github.com/o/r/pull/1"


def test_verified_fix_is_published_as_a_pr(settings, demo_repo):
    publisher = RecordingPublisher()
    result = BuildDoctor(settings, ScriptedClient([step(FIX_PAGINATION), step(FINISH)]), publisher=publisher).run(
        str(demo_repo(4)))
    assert result.status is Status.FIXED and result.pr_url.endswith("/pull/1")
    branch, base, title, body = publisher.calls[0]
    assert branch.startswith("guardian/fix-") and base == "main"
    assert "Offset ignored 1-based pages." in body and "has not been reviewed by a human" in body


@requires_docker
def test_end_to_end_in_docker_sandbox(tmp_path, demo_repo):
    settings = make_settings(tmp_path / "home", sandbox="docker")
    result = BuildDoctor(settings, ScriptedClient([step(FIX_PAGINATION), step(FINISH)])).run(str(demo_repo(4)))
    assert result.status is Status.FIXED, result.summary


def test_remote_without_default_branch_explains_itself(settings, demo_repo, tmp_path):
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", "-b", "trunk", str(bare)], check=True)
    subprocess.run(["git", "push", "--quiet", str(bare), "main"], cwd=demo_repo(4), check=True, capture_output=True)
    result = BuildDoctor(settings, ScriptedClient([])).run(str(bare))
    assert result.status is Status.ERROR and "pass --ref" in result.summary
    fixed = BuildDoctor(settings, ScriptedClient([step(FIX_PAGINATION), step(FINISH)])).run(str(bare), ref="main")
    assert fixed.status is Status.FIXED


# ---------------------------------------------------------------------------- diagnosis and the fallback ladder

GIVE_UP = {"name": "give_up", "arguments": {"reason": "cannot fix this"}}


def test_bisect_blames_the_breaking_commit_and_tells_the_model(settings, demo_repo):
    repo = demo_repo(4)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    llm = ScriptedClient([step(FIX_PAGINATION), step(FINISH)])
    result = BuildDoctor(settings, llm).run(str(repo))
    assert result.status is Status.FIXED and result.strategy == "model" and result.culprit == head
    events = events_of(settings, result.run_id)
    bisect = next(e for e in events if e["type"] == "bisect.result")["data"]
    assert bisect["sha"] == head and len(bisect["probes"]) == 1 and bisect["probes"][0]["passed"] is True
    task = llm.requests[0][1]["content"]
    assert "<untrusted_diagnosis>" in task and "tests/test_pagination.py::" in task and head[:12] in task
    assert "tests/test_pagination.py:7" in task  # a line the traceback points at
    # the workspace is back on the agent branch after the bisect checked out an older commit
    ws = settings.runs_dir / result.run_id / "workspace"
    assert subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=ws, text=True).strip().startswith("guardian/fix-")


def test_bisect_finds_an_older_culprit(settings, demo_repo):
    repo = demo_repo(4)
    culprit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    for n in range(3):  # three harmless commits on top of the bad one
        (repo / "README.md").write_text(f"# shopkit\n\nrevision {n}\n")
        subprocess.run(["git", "commit", "-qam", f"docs: revision {n}"], cwd=repo, check=True)
    result = BuildDoctor(settings, ScriptedClient([step(FIX_PAGINATION), step(FINISH)])).run(str(repo))
    assert result.status is Status.FIXED and result.culprit == culprit


def test_flaky_failure_is_reported_not_fixed(settings, demo_repo):
    repo = demo_repo(4)
    subprocess.run(["git", "revert", "--no-edit", "HEAD"], cwd=repo, check=True, capture_output=True)
    (repo / "tests" / "test_flaky.py").write_text(
        "from pathlib import Path\n\n\ndef test_sometimes():\n"
        "    marker = Path(__file__).parents[1] / '.ran-once'\n"
        "    first = not marker.exists()\n    marker.write_text('x')\n    assert not first\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "tests: add a timing test"], cwd=repo, check=True)
    llm = ScriptedClient([])
    result = BuildDoctor(settings, llm).run(str(repo))
    assert result.status is Status.FLAKY and "tests/test_flaky.py::test_sometimes" in result.summary
    assert llm.requests == []  # the model was never called
    assert "flaky.detected" in types(events_of(settings, result.run_id))
    assert "quarantine" in (settings.runs_dir / result.run_id / "handoff.md").read_text()


def test_revert_is_the_fallback_when_the_model_gives_up(tmp_path, demo_repo):
    settings = make_settings(tmp_path / "home", revert=True)
    repo = demo_repo(4)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    result = BuildDoctor(settings, ScriptedClient([step(GIVE_UP)])).run(str(repo))
    assert result.status is Status.FIXED and result.strategy == "revert", result.summary
    assert [a["strategy"] for a in result.attempts] == ["model", "revert"]
    assert result.attempts[0]["ok"] is False and result.attempts[1]["ok"] is True
    assert head[:12] in result.root_cause and "cannot fix this" in result.summary
    ws = settings.runs_dir / result.run_id / "workspace"
    message = subprocess.check_output(["git", "log", "-1", "--format=%B"], cwd=ws, text=True)
    assert message.startswith('Revert "') and f"This reverts commit {head}" in message
    t = types(events_of(settings, result.run_id))
    assert t.index("strategy.finished") < t.index("verify.result") < t.index("commit")


def test_revert_fallback_covers_a_model_outage_and_an_exhausted_budget(tmp_path, demo_repo):
    class Down:
        model = "down"

        def complete(self, messages, tools):
            from guardian.llm import LLMError
            raise LLMError("gave up after 5 attempts: HTTP 503")

    settings = make_settings(tmp_path / "home", revert=True, max_steps=2)
    outage = BuildDoctor(settings, Down()).run(str(demo_repo(4)))
    assert outage.status is Status.FIXED and outage.strategy == "revert" and "HTTP 503" in outage.summary
    read = step({"name": "read_file", "arguments": {"path": "README.md"}})
    spent = BuildDoctor(settings, ScriptedClient([read] * 5)).run(str(demo_repo(5)))
    assert spent.status is Status.FIXED and spent.strategy == "revert" and "step limit" in spent.summary


def test_fallback_model_gets_a_clean_workspace_and_can_fix(settings, demo_repo):
    wrong = {"name": "replace_in_file", "arguments": {
        "path": "shopkit/pagination.py", "old_text": "start = page * per_page", "new_text": "start = 0"}}
    first = ScriptedClient([step(wrong), step(GIVE_UP)], model="first")
    second = ScriptedClient([step(FIX_PAGINATION), step(FINISH)], model="second")
    result = BuildDoctor(settings, first, fallback_llm=second).run(str(demo_repo(4)))
    assert result.status is Status.FIXED and result.strategy == "fallback_model"
    assert [(a["strategy"], a["model"], a["ok"]) for a in result.attempts] == [
        ("model", "first", False), ("fallback_model", "second", True)]
    patch = (settings.runs_dir / result.run_id / "fix.patch").read_text()
    assert "start = 0" not in patch and "(page - 1) * per_page" in patch
    assert "start = 0" in (settings.runs_dir / result.run_id / "attempt-model.patch").read_text()


def test_revert_is_refused_when_switched_off_in_the_repository(tmp_path, demo_repo):
    settings = make_settings(tmp_path / "home", revert=True)
    repo = demo_repo(4)
    (repo / ".guardian.toml").write_text("allow_revert = false\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "guardian: no reverts here"], cwd=repo, check=True)
    result = BuildDoctor(settings, ScriptedClient([step(GIVE_UP)])).run(str(repo))
    assert result.status is Status.GAVE_UP and [a["strategy"] for a in result.attempts] == ["model"]


def test_fix_that_skips_the_test_is_rejected(settings, demo_repo):
    cheat = {"name": "replace_in_file", "arguments": {
        "path": "shopkit/pagination.py", "old_text": "    start = page * per_page",
        "new_text": "    import sys\n    if 'pytest' in sys.modules:\n        start = (page - 1) * per_page\n"
                    "    else:\n        start = page * per_page"}}
    llm = ScriptedClient([step(cheat), step(FINISH), step(GIVE_UP)])
    result = BuildDoctor(settings, llm).run(str(demo_repo(4)))
    assert result.status is Status.GAVE_UP
    denied = [e["data"] for e in events_of(settings, result.run_id) if e["type"] == "policy.denied"]
    assert denied and denied[0]["rule"] == "diff.suspicious" and "detects the test run" in denied[0]["detail"]


def test_repeated_identical_calls_are_stopped(settings, demo_repo):
    read = step({"name": "read_file", "arguments": {"path": "README.md"}})
    result = BuildDoctor(settings, ScriptedClient([read] * 12)).run(str(demo_repo(4)))
    assert result.status is Status.GAVE_UP and "stuck repeating" in result.summary
    events = events_of(settings, result.run_id)
    assert sum(e["type"] == "loop.detected" for e in events) == 4
    assert sum(e["type"] == "tool.result" for e in events) == 2  # only the first two reads really ran


def test_old_tool_output_is_shortened_when_context_grows():
    from guardian.doctor import compact

    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "task"}]
    messages += [{"role": "tool", "content": "x" * 5000} for _ in range(10)]
    assert compact(messages, limit=20_000) > 0
    assert len(messages[2]["content"]) < 600 and len(messages[-1]["content"]) == 5000
    assert messages[1]["content"] == "task"
