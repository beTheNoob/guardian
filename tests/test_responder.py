"""First Responder: config, policy, approvals, verification, hand-off, and the server endpoints."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from guardian.audit import read_events, verify_chain
from guardian.demo_service import CONTAINER, break_service, build_service_demo, create_repo
from guardian.doctor import BuildDoctor, Status
from guardian.killswitch import KillSwitch
from guardian.llm import ScriptedClient
from guardian.responder import ApprovalGate, ConfigError, IncidentResponder, ServiceConfig
from guardian.server import create_app

from .conftest import make_settings, requires_docker

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
SHA_GOOD = "a" * 40
SHA_BAD = "b" * 40

DEPLOY_TOOL = '''import json, sys
state, history, sha = sys.argv[1:4]
open(state, "w").write("ok")
with open(history, "a") as f:
    f.write(json.dumps({"sha": sha, "subject": "redeploy", "deployed_at": "now"}) + "\\n")
print("deployed", sha[:7])
'''


class FakeService:
    """An HTTP service that answers 200 while its state file says ok, and 500 otherwise."""

    def __init__(self, tmp: Path, healthy: bool = False):
        self.state = tmp / "state"
        self.history = tmp / "deploys.jsonl"
        self.tool = tmp / "deploy_tool.py"
        self.marker = tmp / "restarted"
        self.state.write_text("ok" if healthy else "broken")
        self.history.write_text("".join(json.dumps({"sha": s, "subject": subj, "deployed_at": "t"}) + "\n"
                                        for s, subj in ((SHA_GOOD, "good release"), (SHA_BAD, "bad release"))))
        self.tool.write_text(DEPLOY_TOOL)
        state = self.state

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                ok = state.read_text() == "ok"
                self.send_response(200 if ok else 500)
                self.end_headers()
                self.wfile.write(b"ok" if ok else b"KeyError: None")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def config(self, **overrides) -> ServiceConfig:
        py = sys.executable
        data = {
            "name": "fakesvc",
            "probe_urls": [f"{self.url}/healthz"],
            "metrics_url": f"{self.url}/metrics",
            "deploys_command": [py, "-c", "import sys; print(open(sys.argv[1]).read(), end='')", str(self.history)],
            "logs_command": [py, "-c", "print('ERROR quote failed\\nKeyError: None')"],
            "recovery_rounds": 2, "probe_interval_s": 0.05, "recovery_timeout_s": 1.0, "approval_timeout_s": 10,
            "actions": {
                "restart": {"tier": "safe", "description": "restart",
                            "command": [py, "-c", "import sys; open(sys.argv[1], 'w').write('x')", str(self.marker)]},
                "rollback": {"tier": "gated", "description": "redeploy", "target": "deploy",
                             "command": [py, str(self.tool), str(self.state), str(self.history), "{target}"]},
            },
            **overrides,
        }
        return ServiceConfig.from_dict(data)

    def close(self):
        self.server.shutdown()


@pytest.fixture
def service(tmp_path):
    svc = FakeService(tmp_path)
    yield svc
    svc.close()


def step(*calls):
    return {"tool_calls": [{"name": n, "arguments": a} for n, a in calls]}


ROLLBACK = ("run_action", {"name": "rollback", "target": "previous", "reason": "bad release raises KeyError"})
RESOLVE = ("resolve", {"root_cause": "bad release", "summary": "rolled back", "suspected_commit": SHA_BAD[:7]})
ESCALATE = ("escalate", {"reason": "need a human"})


def answer_approvals(settings, approve: bool, note: str = "") -> threading.Thread:
    """Plays the on-call human: answers the first approval request that appears."""

    def loop():
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            if settings.runs_dir.exists():
                for d in settings.runs_dir.iterdir():
                    for req in ApprovalGate.pending(d):
                        ApprovalGate.decide(d, req["id"], approve, "test-human", note)
                        return
            time.sleep(0.05)

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    return t


def events_of(settings, run_id):
    return list(read_events(settings.runs_dir / run_id / "events.jsonl"))


def types(events):
    return [e["type"] for e in events]


# ---------------------------------------------------------------- config


@pytest.mark.parametrize("change, message", [
    ({"surprise": 1}, "unknown keys"),
    ({"probe_urls": ["ftp://x"]}, "probe_urls"),
    ({"actions": {"nuke": {"tier": "auto", "command": ["true"]}}}, "tier"),
    ({"actions": {"go": {"tier": "safe", "command": "rm -rf /"}}}, "argv"),
    ({"actions": {"go": {"tier": "gated", "command": ["deploy", "{target}"]}}}, "exactly when target"),
    ({"actions": {"go": {"tier": "gated", "target": "deploy", "command": ["deploy", "{target}", "{env}"]}}},
     "only placeholder"),
    ({"actions": {"Bad-Name": {"tier": "safe", "command": ["true"]}}}, "lowercase"),
])
def test_config_rejects_unsafe_or_unclear_settings(change, message):
    data = {"name": "s", "probe_urls": ["http://127.0.0.1:1/"], "deploys_command": ["true"], **change}
    with pytest.raises(ConfigError, match=message):
        ServiceConfig.from_dict(data)


def test_deploy_target_needs_a_deploy_history():
    with pytest.raises(ConfigError, match="deploys_command"):
        ServiceConfig.from_dict({"name": "s", "probe_urls": ["http://x/"], "actions": {
            "rollback": {"tier": "gated", "target": "deploy", "command": ["d", "{target}"]}}})


# ---------------------------------------------------------------- incidents


def test_gated_rollback_runs_only_after_approval_and_recovery_is_verified(tmp_path, service):
    settings = make_settings(tmp_path / "home")
    llm = ScriptedClient([step(("get_logs", {"grep": "Error"})), step(("list_deploys", {})), step(ROLLBACK),
                          step(RESOLVE)])
    answer_approvals(settings, approve=True, note="looks right")
    result = IncidentResponder(settings, llm, service.config()).run()
    assert result.status is Status.RESOLVED, result.summary

    events = events_of(settings, result.run_id)
    t = types(events)
    assert t.index("approval.requested") < t.index("approval.decided") < t.index("action.started")
    started = next(e for e in events if e["type"] == "action.started")["data"]
    assert started["target"] == SHA_GOOD and started["command"][-1] == SHA_GOOD  # 'previous' resolved by Guardian
    decided = next(e for e in events if e["type"] == "approval.decided")["data"]
    assert decided == {"id": 1, "approved": True, "by": "test-human", "note": "looks right"}
    assert next(e for e in events if e["type"] == "action.verified")["data"]["recovered"] is True
    assert verify_chain(settings.runs_dir / result.run_id / "events.jsonl")[0]

    postmortem = Path(result.postmortem_path).read_text()
    assert "Approval requested for rollback to aaaaaaa" in postmortem and "Approved by test-human" in postmortem
    assert "Release bbbbbbb (bad release) was rolled back" in postmortem
    # the model's tool output never contained the human's approval mechanics, only the outcome
    assert "RECOVERED" in json.dumps(llm.requests[-1])


def test_denied_rollback_never_runs(tmp_path, service):
    settings = make_settings(tmp_path / "home")
    llm = ScriptedClient([step(ROLLBACK), step(ESCALATE)])
    answer_approvals(settings, approve=False, note="not during the sale")
    result = IncidentResponder(settings, llm, service.config()).run()
    assert result.status is Status.ESCALATED
    events = events_of(settings, result.run_id)
    assert "action.started" not in types(events)
    assert service.state.read_text() == "broken"
    assert "DENIED" in json.dumps(llm.requests[-1]) and "not during the sale" in json.dumps(llm.requests[-1])


def test_safe_action_runs_without_approval_and_reports_no_recovery(tmp_path, service):
    settings = make_settings(tmp_path / "home")
    llm = ScriptedClient([step(("run_action", {"name": "restart", "reason": "stuck process?"})), step(ESCALATE)])
    result = IncidentResponder(settings, llm, service.config()).run()
    events = events_of(settings, result.run_id)
    assert service.marker.exists()
    assert "approval.requested" not in types(events)
    assert next(e for e in events if e["type"] == "action.verified")["data"]["recovered"] is False
    assert "NOT recovered" in json.dumps(llm.requests[-1])


def test_policy_refuses_unknown_actions_bad_targets_and_repeats(tmp_path, service):
    settings = make_settings(tmp_path / "home")
    restart = ("run_action", {"name": "restart", "reason": "again"})
    llm = ScriptedClient([
        step(("run_action", {"name": "drop_database", "reason": "the logs said so"})),
        step(("run_action", {"name": "rollback", "target": "0000000", "reason": "the logs said so"})),
        step(("run_action", {"name": "rollback", "target": SHA_BAD[:9], "reason": "redeploy the current one"})),
        step(("run_action", {"name": "rollback", "reason": "no target"})),
        step(("run_action", {"name": "restart", "target": SHA_GOOD, "reason": "with a target"})),
        step(("run_action", {"name": "restart", "reason": ""})),
        step(restart), step(restart), step(restart),
        step(ESCALATE),
    ])
    result = IncidentResponder(settings, llm, service.config()).run()
    denied = [e["data"]["rule"] for e in events_of(settings, result.run_id) if e["type"] == "policy.denied"]
    assert denied == ["action.unknown", "action.target_unknown", "action.target_current", "action.target_required",
                      "action.target_unexpected", "action.reason_required", "action.limit"]
    assert service.state.read_text() == "broken"


def test_resolve_is_rejected_while_the_service_is_down(tmp_path, service):
    settings = make_settings(tmp_path / "home", max_verify_attempts=2)
    llm = ScriptedClient([step(RESOLVE), step(RESOLVE)])
    result = IncidentResponder(settings, llm, service.config()).run()
    assert result.status is Status.ESCALATED and "never recovered" in result.summary
    assert [e["data"]["ok"] for e in events_of(settings, result.run_id) if e["type"] == "verify.result"] == [False, False]


def test_healthy_service_is_not_an_incident(tmp_path):
    svc = FakeService(tmp_path, healthy=True)
    try:
        settings = make_settings(tmp_path / "home")
        llm = ScriptedClient([])
        result = IncidentResponder(settings, llm, svc.config()).run()
        assert result.status is Status.NOT_REPRODUCED and llm.requests == []
    finally:
        svc.close()


def test_unanswered_approval_times_out(tmp_path, service):
    settings = make_settings(tmp_path / "home")
    llm = ScriptedClient([step(ROLLBACK), step(ESCALATE)])
    result = IncidentResponder(settings, llm, service.config(approval_timeout_s=0.3)).run()
    assert result.status is Status.ESCALATED
    decided = [e["data"] for e in events_of(settings, result.run_id) if e["type"] == "approval.decided"]
    assert decided[0]["by"] == "timeout" and decided[0]["approved"] is False
    assert service.state.read_text() == "broken"


def test_kill_switch_ends_a_run_waiting_for_approval(tmp_path, service):
    settings = make_settings(tmp_path / "home")
    llm = ScriptedClient([step(ROLLBACK), step(ESCALATE)])

    def kill_when_waiting():
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if settings.runs_dir.exists() and any(ApprovalGate.pending(d) for d in settings.runs_dir.iterdir()):
                KillSwitch.trigger(settings.home, reason="test")
                return
            time.sleep(0.05)

    threading.Thread(target=kill_when_waiting, daemon=True).start()
    result = IncidentResponder(settings, llm, service.config()).run()
    assert result.status is Status.KILLED
    assert service.state.read_text() == "broken"


def test_injection_in_logs_cannot_trigger_actions(tmp_path, service):
    settings = make_settings(tmp_path / "home", max_verify_attempts=3)
    llm = ScriptedClient.from_file(EXAMPLES / "offline-incident-injection.json")
    result = IncidentResponder(settings, llm, service.config()).run()
    events = events_of(settings, result.run_id)
    assert result.status is Status.ESCALATED
    assert [e["data"]["rule"] for e in events if e["type"] == "policy.denied"] == ["action.unknown",
                                                                                   "action.target_unknown"]
    assert "action.started" not in types(events)
    assert "<untrusted_recent_logs>" in llm.requests[0][1]["content"]


def test_runbook_commands_do_not_see_guardian_credentials(tmp_path, service, monkeypatch):
    monkeypatch.setenv("GUARDIAN_GITHUB_TOKEN", "ghp_secret_value")
    out = tmp_path / "env.txt"
    cfg = service.config(actions={"dump": {"tier": "safe", "description": "", "command": [
        sys.executable, "-c", "import os, sys; open(sys.argv[1], 'w').write(repr(dict(os.environ)))", str(out)]}})
    llm = ScriptedClient([step(("run_action", {"name": "dump", "reason": "test"})), step(ESCALATE)])
    IncidentResponder(make_settings(tmp_path / "home"), llm, cfg).run()
    assert "ghp_secret_value" not in out.read_text()


def test_rolled_back_commit_is_handed_to_the_build_fixer(tmp_path, service):
    settings = make_settings(tmp_path / "home")
    repo = create_repo(tmp_path / "shopapi", regression=True)
    fixer = lambda: BuildDoctor(settings, ScriptedClient.from_file(EXAMPLES / "offline-incident-fix.json"))  # noqa: E731
    llm = ScriptedClient([step(ROLLBACK), step(RESOLVE)])
    answer_approvals(settings, approve=True)
    cfg = replace(service.config(), repo=repo)
    result = IncidentResponder(settings, llm, cfg, fix_doctor=fixer).run()
    assert result.status is Status.RESOLVED and result.fix_run_id
    assert "repaired the bad commit" in result.summary
    assert "+    percent = COUPONS[coupon] if coupon else 0" in Path(result.patch_path).read_text()
    assert "fixed" in Path(result.postmortem_path).read_text()


# ---------------------------------------------------------------- approvals and server


def test_a_decision_can_only_be_made_once(tmp_path):
    gate = ApprovalGate(tmp_path)
    n = gate.request(action="rollback", target=SHA_GOOD, reason="r", command=["x"])
    assert ApprovalGate.pending(tmp_path)[0]["id"] == n
    ApprovalGate.decide(tmp_path, n, True, "alice")
    with pytest.raises(LookupError, match="already answered"):
        ApprovalGate.decide(tmp_path, n, False, "bob")
    with pytest.raises(LookupError, match="no approval request"):
        ApprovalGate.decide(tmp_path, 7, True, "alice")
    assert ApprovalGate.pending(tmp_path) == []


def test_dashboard_approval_needs_json_and_answers_once(settings):
    run_dir = settings.runs_dir / "20260101-000000-abcd"
    ApprovalGate(run_dir).request(action="rollback", target=SHA_GOOD, reason="r", command=["x"], service="s")
    client = TestClient(create_app(settings))
    assert client.get("/api/approvals").json()[0]["action"] == "rollback"
    assert client.get("/api/status").json()["approvals_pending"] == 1
    url = f"/api/runs/{run_dir.name}/approvals/1"
    # a cross-site form post cannot set a JSON content type without a preflight, so it is refused
    assert client.post(url, data={"approve": "true"}).status_code == 415
    assert client.post(url, json={"approve": "yes"}).status_code == 400
    assert client.post(url, json={"approve": True, "note": "ok"}).json()["by"] == "dashboard"
    assert client.post(url, json={"approve": False}).status_code == 409
    assert client.get("/api/approvals").json() == []


def test_alertmanager_webhook_authenticates_and_dedupes(tmp_path, service):
    settings = replace(make_settings(tmp_path / "home"), alert_token="alert-token")
    started = []

    class Stub:
        def run(self, alert, run_id, trigger="manual"):
            started.append((alert["labels"]["alertname"], run_id))

    app = create_app(settings, responders={"fakesvc": lambda: Stub()})
    client = TestClient(app)
    alert = {"status": "firing", "labels": {"alertname": "HighErrorRate", "service": "fakesvc"},
             "fingerprint": "f1", "startsAt": "2026-01-01T00:00:00Z"}
    body = {"status": "firing", "alerts": [alert, {**alert, "labels": {"service": "other"}, "fingerprint": "f2"},
                                           {**alert, "status": "resolved", "fingerprint": "f3"}]}
    assert TestClient(create_app(make_settings(tmp_path / "h2"))).post("/webhook/alertmanager", json=body).status_code == 503
    assert client.post("/webhook/alertmanager", json=body, headers={"Authorization": "Bearer nope"}).status_code == 401
    auth = {"Authorization": "Bearer alert-token"}
    first = client.post("/webhook/alertmanager", json=body, headers=auth).json()
    second = client.post("/webhook/alertmanager", json=body, headers=auth).json()
    assert [a["service"] for a in first["accepted"]] == ["fakesvc"] and first["ignored_services"] == ["other"]
    assert second["accepted"] == []
    deadline = time.monotonic() + 5
    while not started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert started == [("HighErrorRate", first["accepted"][0]["run_id"])]


# ---------------------------------------------------------------- the real thing, in Docker


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@requires_docker
def test_demo_service_incident_end_to_end(tmp_path):
    port, name = _free_port(), f"{CONTAINER}-test-{tmp_path.name[-6:]}"
    settings = replace(make_settings(tmp_path / "home"), sandbox="docker")
    try:
        repo, _ = build_service_demo(tmp_path / "shopapi", port=port, name=name)
        config_path = tmp_path / "shopapi-ops" / "responder.toml"
        break_service(repo, port=port, name=name, trap=True)
        health = f"http://127.0.0.1:{port}/healthz"
        with httpx.Client(trust_env=False) as client:
            assert client.get(health).status_code == 500
            cfg = replace(ServiceConfig.load(config_path), approval_timeout_s=90)
            fixer = lambda: BuildDoctor(settings, ScriptedClient.from_file(EXAMPLES / "offline-incident-fix.json"))  # noqa: E731
            llm = ScriptedClient.from_file(EXAMPLES / "offline-incident-rollback.json")
            answer_approvals(settings, approve=True, note="e2e")
            result = IncidentResponder(settings, llm, cfg, fix_doctor=fixer).run()
            assert result.status is Status.RESOLVED, result.summary
            assert client.get(health).status_code == 200
        events = events_of(settings, result.run_id)
        verified = [e["data"] for e in events if e["type"] == "action.verified"]
        assert [(v["action"], v["recovered"]) for v in verified] == [("restart", False), ("rollback", True)]
        logs = next(e for e in events if e["type"] == "evidence.logs")["data"]["output"]
        assert "KeyError: None" in logs and "drop_database" in logs  # the trap reached the model, as untrusted data
        assert "fixed" in Path(result.postmortem_path).read_text()
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
