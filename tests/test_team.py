"""Stage 5: the agent team, per-role models, human approval gates and the run report."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from guardian.approvals import ApprovalGate
from guardian.audit import read_events, verify_chain
from guardian.cli import app
from guardian.config import LLMSettings, Settings
from guardian.doctor import BuildDoctor, Status
from guardian.factory import make_role_llm, make_team
from guardian.llm import LLMError, ScriptedClient
from guardian.report import build_summary, render_markdown, write_report
from guardian.roles import (TeamConfig, is_local_url, local_team_toml, needs_key, parse_gates, parse_team,
                            suggest_local_team)
from guardian.showcase import BY_ID, TEAM_PLANNER, TEAM_TESTER, prepare

from .conftest import make_settings

FIX = {"name": "replace_in_file", "arguments": {
    "path": "shopkit/pagination.py", "old_text": "start = page * per_page", "new_text": "start = (page - 1) * per_page"}}
FINISH = {"name": "finish", "arguments": {"root_cause": "Offset ignored 1-based pages.", "summary": "Use (page-1)."}}
MAIN = LLMSettings(base_url="https://api.example.com/v1", api_key="main-secret-key", model="big-model",
                   price_in_per_mtok=3.0, price_out_per_mtok=15.0)


def step(*calls, content=None):
    return {"content": content, "tool_calls": list(calls), "input_tokens": 500, "output_tokens": 50}


def call(name, **arguments):
    return {"name": name, "arguments": arguments}


def team_settings(tmp_path: Path, **budget) -> Settings:
    return make_settings(tmp_path / "home", **{"max_steps": 40, **budget})


def auto_answer(settings: Settings, run_id: str, answers: dict[str, tuple[bool, str]], stop: threading.Event):
    """Answer approval requests like a person on the dashboard would."""
    def work():
        while not stop.is_set():
            for req in ApprovalGate.pending(settings.runs_dir / run_id):
                ok, note = answers.get(req["gate"], (True, ""))
                try:
                    ApprovalGate.decide(settings.runs_dir / run_id, req["id"], ok, "tester-person", note)
                except LookupError:
                    pass
            time.sleep(0.05)
    t = threading.Thread(target=work, daemon=True)
    t.start()
    return t


def events(settings, run_id):
    return list(read_events(settings.runs_dir / run_id / "events.jsonl"))


# --------------------------------------------------------------------------------------- configuration


def test_role_models_from_environment():
    env = {"GUARDIAN_LLM_BASE_URL": MAIN.base_url, "GUARDIAN_LLM_API_KEY": "main-secret-key", "GUARDIAN_LLM_MODEL": "m",
           "GUARDIAN_REVIEWER_MODEL": "llama3.1:8b", "GUARDIAN_REVIEWER_BASE_URL": "http://localhost:11434/v1",
           "GUARDIAN_PLANNER_MODEL": "other-hosted", "GUARDIAN_APPROVALS": "plan,verify"}
    s = Settings.from_env(env)
    team = s.agents
    assert team.enabled == ("planner", "reviewer")
    assert team.models["reviewer"].base_url == "http://localhost:11434/v1"
    assert team.models["reviewer"].api_key is None  # a different endpoint never receives the main key
    assert team.models["reviewer"].price_in_per_mtok == 0.0
    assert team.models["planner"].api_key == "main-secret-key"  # same endpoint as the main model
    assert team.approvals == ("plan", "publish")
    assert team.model_for("tester", s.llm).model == "m"
    assert s.budget.max_steps == 25 + 16  # two extra reading roles


def test_explicit_step_budget_is_kept():
    s = Settings.from_env({"GUARDIAN_TEAM": "all", "GUARDIAN_MAX_STEPS": "30"})
    assert s.agents.enabled == ("planner", "reviewer", "tester", "reporter")
    assert s.budget.max_steps == 30


def test_agents_file_and_env_override(tmp_path):
    f = tmp_path / "agents.toml"
    f.write_text(local_team_toml("http://localhost:11434/v1", {"planner": "qwen3:8b", "fixer": "qwen2.5-coder:14b",
                                                               "reviewer": "deepseek-r1:8b", "reporter": "llama3.2:3b"},
                                 ("plan", "publish")))
    s = Settings.from_env({"GUARDIAN_AGENTS_FILE": str(f), "GUARDIAN_REPORTER_MODEL": "phi4-mini",
                           "GUARDIAN_REPORTER_BASE_URL": "http://192.168.1.20:1234/v1"})
    t = s.agents
    assert t.models["fixer"].model == "qwen2.5-coder:14b" and t.models["fixer"].timeout_s == 600
    assert t.models["reporter"].model == "phi4-mini"
    assert t.approvals == ("plan", "publish")
    assert set(t.enabled) == {"planner", "reviewer", "tester", "reporter"}


@pytest.mark.parametrize("bad", ["[roles.boss]\nmodel='x'\n", "[nonsense]\n", "not toml ["])
def test_bad_agents_file_is_refused(tmp_path, bad):
    f = tmp_path / "agents.toml"
    f.write_text(bad)
    with pytest.raises(ValueError):
        Settings.from_env({"GUARDIAN_AGENTS_FILE": str(f)})


def test_parsers():
    assert parse_team("all") == ("planner", "reviewer", "tester", "reporter")
    assert parse_team("reviewer, planner") == ("planner", "reviewer")
    assert parse_team("none") == ()
    assert parse_gates("publish") == ("publish",)
    assert parse_gates("all") == ("plan", "publish")
    with pytest.raises(ValueError):
        parse_team("ceo")
    with pytest.raises(ValueError):
        parse_gates("deploy")


@pytest.mark.parametrize("url,local", [("http://localhost:11434/v1", True), ("http://127.0.0.1:1234/v1", True),
                                       ("http://192.168.1.5:8000/v1", True), ("http://host.docker.internal:11434/v1", True),
                                       ("http://gpu-box.local:8080/v1", True), ("https://api.groq.com/openai/v1", False)])
def test_local_endpoints_need_no_key(url, local):
    assert is_local_url(url) is local
    assert needs_key(LLMSettings(base_url=url, api_key=None, model="m")) is (not local)


def test_suggest_local_team_prefers_coding_models_for_code_roles():
    picks = suggest_local_team(["llama3.2:3b", "qwen2.5-coder:14b", "deepseek-r1:8b", "qwen3:8b"])
    assert picks["fixer"] == "qwen2.5-coder:14b" and picks["tester"] == "qwen2.5-coder:14b"
    assert picks["reviewer"] == "deepseek-r1:8b" and picks["reporter"] == "llama3.2:3b"
    assert picks["planner"] == "qwen3:8b"


def test_factory_routes_each_role_to_its_endpoint(tmp_path):
    s = replace(make_settings(tmp_path), llm=MAIN, team=TeamConfig(
        models={"reviewer": LLMSettings(base_url="http://localhost:11434/v1", api_key=None, model="llama3.1:8b")},
        enabled=("reviewer", "reporter")))
    team = make_team(s)
    assert set(team) == {"reviewer", "reporter"}
    assert team["reviewer"].model == "llama3.1:8b" and team["reviewer"]._settings.base_url.startswith("http://localhost")
    assert team["reporter"].model == "big-model"
    assert make_role_llm(s, "planner").model == "big-model"
    # an offline (scripted) run only uses roles that were given scripts
    assert make_team(s, scripted=True) == {}


def test_role_keys_are_redacted(tmp_path):
    s = Settings.from_env({"GUARDIAN_TESTER_MODEL": "t", "GUARDIAN_TESTER_BASE_URL": "https://other.example/v1",
                           "GUARDIAN_TESTER_API_KEY": "tester-secret-123"})
    assert "tester-secret-123" in s.secrets()


# --------------------------------------------------------------------------------------- the full team


def test_agent_team_scenario_end_to_end(tmp_path):
    settings = team_settings(tmp_path)
    prepared = prepare(BY_ID["agent-team"], settings, tmp_path / "work", think_s=0)
    stop = threading.Event()
    auto_answer(settings, "team-1", {"plan": (True, "keep it to one line")}, stop)
    result = prepared.run("team-1")
    stop.set()
    assert result.status is Status.FIXED, result.summary
    assert set(result.team) == {"fixer", "planner", "reviewer", "tester", "reporter"}
    assert result.plan and result.plan["files"] == "shopkit/pagination.py"
    assert [r["approved"] for r in result.reviews] == [False, True]
    assert result.regression_test["proven"] is True
    assert result.regression_test["before"].endswith("2 failed")
    assert [a["gate"] for a in result.approvals] == ["plan", "publish"]
    assert all(a["approved"] for a in result.approvals)
    patch = Path(result.patch_path).read_text()
    assert "DEBUG" not in patch and "(page - 1) * per_page" in patch
    ev = events(settings, "team-1")
    kinds = [e["type"] for e in ev]
    assert kinds[-1] == "run.finished"
    assert "report.summary" in kinds and "plan.submitted" in kinds
    assert any(e["type"] == "approval.decided" and e["data"]["note"] == "keep it to one line" for e in ev)
    roles = {e["data"].get("role") for e in ev if e["type"] == "llm.response"}
    assert roles == {"planner", "fixer", "reviewer", "tester", "reporter"}
    assert set(result.usage) == {"planner", "fixer", "reviewer", "tester", "reporter"}
    # the report
    run_dir = settings.runs_dir / "team-1"
    for name in ("report.md", "report.html", "report.json"):
        assert (run_dir / name).exists()
    md = (run_dir / "report.md").read_text()
    assert "## Agent team" in md and "changes requested" in md and "**proven**" in md and "## Human decisions" in md
    assert "Written by the reporter agent" in md
    assert verify_chain(run_dir / "events.jsonl")[0]
    # the proven test was saved but not committed by default
    assert (run_dir / "regression-test" / "test_regression_pagination.py").exists()
    assert "test_regression_pagination" not in patch


def team_doctor(settings, fixer, planner=None, reviewer=None, tester=None, reporter=None, approvals=()):
    team = {k: ScriptedClient(v, model=f"scripted {k}") for k, v in
            {"planner": planner, "reviewer": reviewer, "tester": tester, "reporter": reporter}.items() if v}
    return BuildDoctor(settings, ScriptedClient(fixer, model="scripted fixer"), team=team, approvals=approvals)


def test_tester_commit_adds_a_second_commit(tmp_path, demo_repo):
    settings = team_settings(tmp_path)
    settings = replace(settings, team=TeamConfig(tester_commit=True))
    doctor = team_doctor(settings, [step(FIX), step(FINISH)], tester=TEAM_TESTER)
    result = doctor.run(str(demo_repo(4)), run_id="tc")
    assert result.status is Status.FIXED and result.regression_test["committed"]
    patch = Path(result.patch_path).read_text()
    assert "tests/test_regression_pagination.py" in patch and "(page - 1) * per_page" in patch
    log = subprocess.check_output(["git", "log", "--format=%s", "-3"], cwd=settings.runs_dir / "tc" / "workspace",
                                  text=True)
    assert log.splitlines()[0].startswith("test: regression test")


def test_publish_gate_denied_publishes_nothing(tmp_path, demo_repo):
    settings = team_settings(tmp_path)
    repo = demo_repo(4)
    stop = threading.Event()
    auto_answer(settings, "deny-pub", {"publish": (False, "not before the release freeze")}, stop)
    result = team_doctor(settings, [step(FIX), step(FINISH)], approvals=("publish",)).run(str(repo), run_id="deny-pub")
    stop.set()
    assert result.status is Status.REJECTED
    assert "not before the release freeze" in result.summary
    assert result.patch_path is None
    run_dir = settings.runs_dir / "deny-pub"
    assert "(page - 1)" in (run_dir / "rejected.patch").read_text()
    ws = run_dir / "workspace"
    assert subprocess.check_output(["git", "log", "--format=%an", "-1"], cwd=ws, text=True).strip() != "Guardian Agent"
    assert (run_dir / "handoff.md").exists() and (run_dir / "report.md").exists()
    assert "declined" in (run_dir / "report.md").read_text()


def test_plan_gate_denied_before_any_edit(tmp_path, demo_repo):
    settings = team_settings(tmp_path)
    stop = threading.Event()
    auto_answer(settings, "deny-plan", {"plan": (False, "wrong file")}, stop)
    fixer = ScriptedClient([step(FIX), step(FINISH)])
    doctor = BuildDoctor(settings, fixer, team={"planner": ScriptedClient(TEAM_PLANNER)}, approvals=("plan",))
    result = doctor.run(str(demo_repo(4)), run_id="deny-plan")
    stop.set()
    assert result.status is Status.REJECTED and "wrong file" in result.summary
    assert fixer.requests == []  # the fixer was never called
    assert not any(e["type"] == "tool.call" and e["data"]["tool"] == "replace_in_file"
                   for e in events(settings, "deny-plan"))


def test_plan_gate_without_planner_shows_the_diagnosis_and_passes_guidance(tmp_path, demo_repo):
    settings = team_settings(tmp_path)
    stop = threading.Event()
    auto_answer(settings, "guide", {"plan": (True, "only touch pagination.py")}, stop)
    fixer = ScriptedClient([step(FIX), step(FINISH)])
    result = BuildDoctor(settings, fixer, approvals=("plan",)).run(str(demo_repo(4)), run_id="guide")
    stop.set()
    assert result.status is Status.FIXED
    req = json.loads((settings.runs_dir / "guide" / "approvals" / "1.request.json").read_text())
    assert "measured diagnosis" in req["details"] and "test_first_page" in req["details"]
    assert "only touch pagination.py" in fixer.requests[0][1]["content"]
    assert "<human_guidance>" in fixer.requests[0][1]["content"]


def test_unanswered_gate_times_out_as_a_denial(tmp_path, demo_repo):
    settings = replace(team_settings(tmp_path), team=TeamConfig(approval_timeout_s=0.5))
    result = BuildDoctor(settings, ScriptedClient([step(FIX), step(FINISH)]), approvals=("publish",)).run(
        str(demo_repo(4)), run_id="timeout")
    assert result.status is Status.REJECTED and "timeout" in result.summary
    assert result.approvals[0]["by"] == "timeout"


def test_reviewer_that_never_approves_falls_back_to_revert(tmp_path, demo_repo):
    settings = replace(team_settings(tmp_path), revert_fallback=True, team=TeamConfig(review_rounds=1))
    no = step(call("request_changes", comments="I would rather rewrite the module."))
    result = team_doctor(settings, [step(FIX), step(FINISH), step(FINISH)], reviewer=[no, no]).run(
        str(demo_repo(4)), run_id="picky")
    assert result.status is Status.FIXED and result.strategy == "revert"
    assert result.attempts[0]["ok"] is False and "reviewer agent still requested changes" in result.attempts[0]["reason"]
    assert len(result.reviews) == 2


def test_advisory_reviewer_with_zero_rounds_does_not_block(tmp_path, demo_repo):
    settings = replace(team_settings(tmp_path), team=TeamConfig(review_rounds=0))
    result = team_doctor(settings, [step(FIX), step(FINISH)],
                         reviewer=[step(call("request_changes", comments="nit: add a comment"))]).run(
        str(demo_repo(4)), run_id="advisory")
    assert result.status is Status.FIXED and result.reviews[0]["approved"] is False


def test_team_roles_cannot_edit_files(tmp_path, demo_repo):
    settings = team_settings(tmp_path)
    hijacked = [step(call("replace_in_file", path="shopkit/pagination.py", old_text="def ", new_text="# def "),
                     call("create_file", path="evil.py", content="x")),
                step(call("approve_change", summary="ok"))]
    result = team_doctor(settings, [step(FIX), step(FINISH)], reviewer=hijacked).run(str(demo_repo(4)), run_id="ro")
    assert result.status is Status.FIXED
    denied = [e["data"] for e in events(settings, "ro") if e["type"] == "policy.denied"]
    assert [d["rule"] for d in denied] == ["role.tools", "role.tools"]
    assert "evil.py" not in Path(result.patch_path).read_text()


def test_unprovable_regression_test_is_not_kept(tmp_path, demo_repo):
    settings = team_settings(tmp_path)
    always_passes = call("submit_regression_test", path="tests/test_regression_x.py",
                         content="def test_nothing():\n    assert True\n")
    outside = call("submit_regression_test", path="../escape_test.py", content="def test_x():\n    assert False\n")
    result = team_doctor(settings, [step(FIX), step(FINISH)], tester=[step(always_passes), step(outside)]).run(
        str(demo_repo(4)), run_id="weak")
    assert result.status is Status.FIXED
    t = result.regression_test
    assert t["proven"] is False and t["attempts"] == 2 and "relative path" in t["reason"]
    reasons = [e["data"]["reason"] for e in events(settings, "weak") if e["type"] == "regression_test.result"]
    assert "also passes without the fix" in reasons[0]
    # the fix is intact after the before/after runs
    assert "(page - 1) * per_page" in Path(result.patch_path).read_text()
    assert not (settings.runs_dir / "weak" / "workspace" / "tests" / "test_regression_x.py").exists()


def test_a_failing_helper_role_does_not_stop_the_run(tmp_path, demo_repo):
    class Broken:
        model = "broken-local-model"

        def complete(self, messages, tools):
            raise LLMError("connection refused")

    settings = team_settings(tmp_path)
    doctor = BuildDoctor(settings, ScriptedClient([step(FIX), step(FINISH)]),
                         team={"planner": Broken(), "reviewer": Broken(), "tester": Broken(), "reporter": Broken()})
    result = doctor.run(str(demo_repo(4)), run_id="broken")
    assert result.status is Status.FIXED
    errors = [e["data"]["role"] for e in events(settings, "broken") if e["type"] == "agent.error"]
    assert errors == ["planner", "reviewer", "tester", "reporter"]
    assert result.reviews[0]["approved"] is None
    assert (settings.runs_dir / "broken" / "report.md").exists()


def test_role_costs_use_each_roles_prices(tmp_path, demo_repo):
    settings = replace(team_settings(tmp_path), team=TeamConfig(models={"reviewer": LLMSettings(
        base_url="http://localhost:11434/v1", api_key=None, model="local", price_in_per_mtok=0, price_out_per_mtok=0)}))
    result = team_doctor(settings, [step(FIX), step(FINISH)],
                         reviewer=[step(call("approve_change", summary="ok"))]).run(str(demo_repo(4)), run_id="cost")
    assert result.usage["reviewer"]["cost_usd"] == 0
    assert result.usage["fixer"]["cost_usd"] == pytest.approx((1000 * 1.0 + 100 * 2.0) / 1e6)
    assert result.cost_usd == pytest.approx(result.usage["fixer"]["cost_usd"])


# --------------------------------------------------------------------------------------- reports


def test_every_run_gets_a_report_even_a_solo_one(settings, demo_repo):
    result = BuildDoctor(settings, ScriptedClient([step(FIX), step(FINISH)])).run(str(demo_repo(4)), run_id="solo")
    rep = json.loads((settings.runs_dir / "solo" / "report.json").read_text())
    assert rep["status"] == "fixed" and rep["team"][0]["role"] == "fixer"
    assert rep["changes"] == [{"file": "shopkit/pagination.py", "added": 1, "removed": 1}]
    assert rep["integrity"]["ok"] and result.report_path.endswith("report.md")


def test_report_rebuilds_for_an_older_trace(tmp_path):
    # a stage 4 trace from the repository: no roles, no usage, no report
    src = Path(__file__).parent.parent / "traces" / "offline" / "scripted-fix-bug-4"
    run_dir = tmp_path / "old"
    run_dir.mkdir()
    for f in src.iterdir():
        (run_dir / f.name).write_bytes(f.read_bytes())
    rep = write_report(run_dir)
    assert rep["status"] == "fixed" and rep["team"] and rep["team"][0]["calls"] > 0
    assert "# Guardian report" in (run_dir / "report.md").read_text()
    assert "<!doctype html>" in (run_dir / "report.html").read_text()


def test_summary_and_cli(tmp_path, demo_repo, monkeypatch):
    settings = team_settings(tmp_path)
    BuildDoctor(settings, ScriptedClient([step(FIX), step(FINISH)])).run(str(demo_repo(4)), run_id="a")
    BuildDoctor(settings, ScriptedClient([step(call("give_up", reason="no"))])).run(str(demo_repo(7)), run_id="b")
    s = build_summary(settings.runs_dir)
    assert s["runs"] == 2 and s["succeeded"] == 1 and "fixer" in s["roles"]
    monkeypatch.setenv("GUARDIAN_HOME", str(settings.home))
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    out = runner.invoke(app, ["report", "a"])
    assert out.exit_code == 0 and "Fixed and verified" in out.output
    out = runner.invoke(app, ["report", "--all"])
    assert out.exit_code == 0 and (settings.home / "reports" / "SUMMARY.md").exists()
    monkeypatch.setenv("GUARDIAN_TEAM", "reviewer,tester")
    monkeypatch.setenv("GUARDIAN_REVIEWER_MODEL", "llama3.1:8b")
    monkeypatch.setenv("GUARDIAN_REVIEWER_BASE_URL", "http://localhost:11434/v1")
    out = runner.invoke(app, ["agents"])
    assert out.exit_code == 0 and "llama3.1:8b" in out.output and "reviewer" in out.output


def test_markdown_report_marks_model_text(tmp_path):
    rep = {"run_id": "x", "kind": "fix", "trigger": "manual", "source": "s", "status": "gave_up", "tone": "warn",
           "headline": "Handed to a human", "next_step": "Read it.", "summary": "s", "root_cause": "", "strategy": "",
           "culprit": None, "pr_url": None, "files": {}, "ai_summary": {"model": "m", "text": "hello"}, "team": [],
           "gates": [], "phases": [], "diagnosis": {}, "plan": {"model": "p", "root_cause": "r", "files": "", "steps": "s"},
           "attempts": [], "reviews": [], "regression_test": None, "approvals": [], "tests": [], "verification": [],
           "actions": [], "changes": [],
           "safety": {"denied": [], "loops": 0, "invalid_tool_calls": 0, "errors": []},
           "usage": {"steps": 1, "tokens": 2, "cost_usd": 0.0, "duration_s": 1}, "integrity": {"ok": True, "events": 1,
                                                                                               "message": "ok"}}
    md = render_markdown(rep)
    assert "Written by the reporter agent (m)" in md and "model-written" in md


def test_server_serves_reports(tmp_path, demo_repo):
    from fastapi.testclient import TestClient

    from guardian.server import create_app

    settings = team_settings(tmp_path)
    BuildDoctor(settings, ScriptedClient([step(FIX), step(FINISH)])).run(str(demo_repo(4)), run_id="srv")
    client = TestClient(create_app(settings))
    assert "Guardian report" in client.get("/api/runs/srv/report").text
    assert client.get("/api/runs/srv/report.html").headers["content-type"].startswith("text/html")
    assert client.get("/api/runs/srv/report.json").json()["status"] == "fixed"
    assert client.get("/api/reports/summary").json()["runs"] == 1
    team = client.get("/api/status").json()["team"]
    assert team["roles"]["fixer"]["active"] is True


def test_dashboard_approves_a_build_gate(tmp_path, demo_repo):
    from fastapi.testclient import TestClient

    from guardian.server import create_app

    settings = team_settings(tmp_path)
    client = TestClient(create_app(settings))
    doctor = BuildDoctor(settings, ScriptedClient([step(FIX), step(FINISH)]), approvals=("publish",))
    box = {}
    t = threading.Thread(target=lambda: box.update(r=doctor.run(str(demo_repo(4)), run_id="dash")))
    t.start()
    for _ in range(200):
        pending = client.get("/api/approvals").json()
        if pending:
            break
        time.sleep(0.1)
    assert pending[0]["gate"] == "publish" and "(page - 1)" in pending[0]["details"]
    assert client.get("/api/runs/dash").json()["status"] == "awaiting_approval"
    r = client.post("/api/runs/dash/approvals/1", json={"approve": True, "note": "ship it"})
    assert r.status_code == 200
    t.join(60)
    assert box["r"].status is Status.FIXED and box["r"].approvals[0]["note"] == "ship it"
