import hashlib
import hmac
import json
import time
from dataclasses import replace

from fastapi.testclient import TestClient

from guardian.doctor import BuildDoctor, Status
from guardian.killswitch import KillSwitch
from guardian.llm import ScriptedClient
from guardian.server import create_app

from .test_doctor import FINISH, FIX_PAGINATION, step


def signed(secret, payload):
    body = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return body, sig


def test_dashboard_lists_runs_and_streams_events(settings, demo_repo):
    result = BuildDoctor(settings, ScriptedClient([step(FIX_PAGINATION), step(FINISH)])).run(str(demo_repo(4)))
    client = TestClient(create_app(settings))
    assert "<title>Guardian</title>" in client.get("/").text
    runs = client.get("/api/runs").json()
    assert runs[0]["run_id"] == result.run_id and runs[0]["status"] == "fixed"
    events = client.get(f"/api/runs/{result.run_id}/events", params={"after": 2}).json()
    assert events[0]["seq"] == 3
    assert client.get(f"/api/runs/{result.run_id}/verify").json()["ok"] is True
    with client.stream("GET", f"/api/runs/{result.run_id}/stream") as response:
        body = "".join(response.iter_text())
    assert "run.finished" in body and "event: end" in body


def test_run_ids_are_validated(settings):
    client = TestClient(create_app(settings))
    assert client.get("/api/runs/..%2F..%2Fetc/events").status_code in (400, 404)
    assert client.get("/api/runs/nope/events").status_code == 404


def test_kill_and_resume_endpoints(settings):
    client = TestClient(create_app(settings))
    assert client.post("/api/kill").json()["killed"] == "all"
    assert KillSwitch.global_active(settings.home)
    assert client.get("/api/status").json()["killed"] is True
    assert client.post("/api/resume").json()["cleared"] is True
    assert not KillSwitch.global_active(settings.home)


def test_webhook_requires_secret_and_valid_signature(settings):
    assert TestClient(create_app(settings)).post("/webhook/github", content=b"{}").status_code == 503
    s = replace(settings, webhook_secret="hook-secret")
    client = TestClient(create_app(s, doctor_factory=lambda source: None))
    body, _ = signed("hook-secret", {})
    assert client.post("/webhook/github", content=body, headers={"x-hub-signature-256": "sha256=bad"}).status_code == 401


def test_webhook_triggers_one_run_per_commit(settings, demo_repo):
    repo = demo_repo(4)
    s = replace(settings, webhook_secret="hook-secret")
    doctors = []

    def factory(source):
        doctors.append(source)
        return BuildDoctor(s, ScriptedClient([step(FIX_PAGINATION), step(FINISH)]))

    client = TestClient(create_app(s, doctor_factory=factory))
    payload = {"action": "completed",
               "workflow_run": {"conclusion": "failure", "head_branch": "main", "head_sha": "abc"},
               "repository": {"clone_url": str(repo), "full_name": "o/r"}}
    body, sig = signed("hook-secret", payload)
    headers = {"x-hub-signature-256": sig, "x-github-event": "workflow_run"}
    first = client.post("/webhook/github", content=body, headers=headers).json()
    second = client.post("/webhook/github", content=body, headers=headers).json()
    assert first["accepted"] is True and second == {"accepted": False, "reason": "duplicate"}

    run_dir = s.runs_dir / first["run_id"]
    deadline = time.monotonic() + 30
    while not (run_dir / "result.json").exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    assert json.loads((run_dir / "result.json").read_text())["status"] == Status.FIXED.value
    assert doctors == [str(repo)]


def test_webhook_respects_kill_switch(settings):
    s = replace(settings, webhook_secret="hook-secret")
    KillSwitch.trigger(s.home)
    client = TestClient(create_app(s, doctor_factory=lambda source: None))
    payload = {"action": "completed",
               "workflow_run": {"conclusion": "failure", "head_branch": "main", "head_sha": "abc"},
               "repository": {"clone_url": "https://github.com/o/r.git", "full_name": "o/r"}}
    body, sig = signed("hook-secret", payload)
    response = client.post("/webhook/github", content=body,
                           headers={"x-hub-signature-256": sig, "x-github-event": "workflow_run"}).json()
    assert response == {"accepted": False, "reason": "kill switch is active"}
