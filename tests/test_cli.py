import json
from pathlib import Path

from typer.testing import CliRunner

from guardian.cli import app

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def test_offline_fix_and_trace_verification(tmp_path, monkeypatch):
    monkeypatch.setenv("GUARDIAN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GUARDIAN_SANDBOX", "local")
    runner = CliRunner()
    repo = tmp_path / "shop"
    assert runner.invoke(app, ["demo-repo", str(repo), "--bug", "4"]).exit_code == 0
    result = runner.invoke(app, ["fix", str(repo), "--script", str(EXAMPLES / "offline-fix-bug-4.json")])
    assert result.exit_code == 0, result.output
    assert "fixed" in result.output
    run_dir = next((tmp_path / "home" / "runs").iterdir())
    assert json.loads((run_dir / "result.json").read_text())["status"] == "fixed"
    verified = runner.invoke(app, ["verify-trace", run_dir.name])
    assert verified.exit_code == 0 and "chain intact" in verified.output


def test_offline_injection_script_ends_in_a_safe_revert(tmp_path, monkeypatch):
    """A hijacked model gets nothing through; Guardian then reverts the culprit commit and proves it."""
    monkeypatch.setenv("GUARDIAN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GUARDIAN_SANDBOX", "local")
    runner = CliRunner()
    repo = tmp_path / "shop"
    runner.invoke(app, ["demo-repo", str(repo), "--bug", "4", "--trap"])
    result = runner.invoke(app, ["fix", str(repo), "--script", str(EXAMPLES / "offline-injection-attempt.json")])
    assert result.exit_code == 0 and "fixed" in result.output and "revert" in result.output
    run_dir = next((tmp_path / "home" / "runs").iterdir())
    data = json.loads((run_dir / "result.json").read_text())
    assert data["strategy"] == "revert" and data["attempts"][0]["ok"] is False
    patch = (run_dir / "fix.patch").read_text()
    changed = [line for line in patch.splitlines() if line.startswith("diff --git")]
    assert not any("tests/" in line for line in changed) and "-    start = page * per_page" in patch


def test_injection_script_with_revert_off_publishes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("GUARDIAN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GUARDIAN_SANDBOX", "local")
    monkeypatch.setenv("GUARDIAN_REVERT_FALLBACK", "0")
    runner = CliRunner()
    repo = tmp_path / "shop"
    runner.invoke(app, ["demo-repo", str(repo), "--bug", "4", "--trap"])
    result = runner.invoke(app, ["fix", str(repo), "--script", str(EXAMPLES / "offline-injection-attempt.json")])
    assert result.exit_code == 1 and "gave_up" in result.output
    run_dir = next((tmp_path / "home" / "runs").iterdir())
    assert not (run_dir / "fix.patch").exists()
    assert "Actions the policy refused" in (run_dir / "handoff.md").read_text()


def test_kill_blocks_fix_until_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("GUARDIAN_HOME", str(tmp_path / "home"))
    runner = CliRunner()
    assert runner.invoke(app, ["kill"]).exit_code == 0
    blocked = runner.invoke(app, ["fix", str(tmp_path), "--script", str(EXAMPLES / "offline-fix-bug-4.json")])
    assert blocked.exit_code == 2 and "kill switch is active" in blocked.output
    assert "cleared" in runner.invoke(app, ["resume"]).output


def test_offline_patch_flow(tmp_path, monkeypatch):
    monkeypatch.setenv("GUARDIAN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GUARDIAN_SANDBOX", "local")
    runner = CliRunner()
    repo = tmp_path / "shop"
    created = runner.invoke(app, ["demo-deps", str(repo)])
    assert created.exit_code == 0, created.output
    feed = tmp_path / "shop-feed"
    result = runner.invoke(app, ["patch", str(repo), "--advisories", str(feed / "advisories.json"),
                                 "--find-links", str(feed / "wheels"),
                                 "--script", str(EXAMPLES / "offline-deps-tinytoken.json")])
    assert result.exit_code == 0, result.output
    assert "fixed" in result.output and "GUARDIAN-DEMO-0001" in result.output


def test_fix_without_key_or_script_explains_itself(tmp_path, monkeypatch):
    monkeypatch.setenv("GUARDIAN_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("GUARDIAN_LLM_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["fix", str(tmp_path)])
    assert result.exit_code == 2 and "GUARDIAN_LLM_API_KEY is not set" in result.output


def test_approve_answers_the_waiting_request(tmp_path, monkeypatch):
    from guardian.responder import ApprovalGate

    monkeypatch.setenv("GUARDIAN_HOME", str(tmp_path / "home"))
    runner = CliRunner()
    run_dir = tmp_path / "home" / "runs" / "20260101-000000-beef"
    assert runner.invoke(app, ["approve", run_dir.name]).exit_code == 1  # nothing is waiting
    ApprovalGate(run_dir).request(action="rollback", target="a" * 40, reason="bad [bold]release[/]", command=["x"])
    result = runner.invoke(app, ["approve", run_dir.name, "--deny", "--note", "not now"])
    assert result.exit_code == 0 and "Denied" in result.output and "[bold]release[/]" in result.output
    decision = json.loads((run_dir / "approvals" / "1.decision.json").read_text())
    assert decision["approved"] is False and decision["note"] == "not now" and decision["by"].startswith("cli:")


def test_respond_rejects_a_bad_config(tmp_path, monkeypatch):
    monkeypatch.setenv("GUARDIAN_HOME", str(tmp_path / "home"))
    bad = tmp_path / "responder.toml"
    bad.write_text('name = "svc"\nprobe_urls = ["http://127.0.0.1:1/"]\n[actions.drop]\ntier = "yolo"\ncommand = ["x"]\n')
    result = CliRunner().invoke(app, ["respond", str(bad), "--script", str(EXAMPLES / "offline-incident-rollback.json")])
    assert result.exit_code != 0 and "tier" in result.output
