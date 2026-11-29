"""The demo launcher: scenarios start real runs through the server, and stay off unless asked for."""

import time

import pytest
from fastapi.testclient import TestClient

from guardian.server import create_app
from guardian.showcase import SCENARIOS

from .conftest import make_settings

JSON = {"content-type": "application/json"}


def wait_done(client, run_id, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = client.get(f"/api/runs/{run_id}")
        if r.status_code == 200 and not r.json()["running"]:
            return r.json()
        time.sleep(0.2)
    raise AssertionError(f"run {run_id} did not finish")


@pytest.fixture
def client(tmp_path, monkeypatch):
    import guardian.showcase as showcase

    original = showcase.prepare
    monkeypatch.setattr(showcase, "prepare", lambda s, st, w, live=None, think_s=0.0, port=8099: original(s, st, w, live, 0.0, port))
    return TestClient(create_app(make_settings(tmp_path / "home", revert=True), demo=True))


def test_launcher_is_off_by_default(tmp_path):
    client = TestClient(create_app(make_settings(tmp_path / "home")))
    assert client.get("/api/scenarios").json() == []
    assert client.post("/api/scenarios/red-build", headers=JSON, content="{}").status_code == 404
    assert client.post("/api/trap-pack", headers=JSON, content="{}").status_code == 404


def test_launch_needs_a_json_request(client):
    assert client.post("/api/scenarios/red-build", data={"live": "1"}).status_code == 415
    assert client.post("/api/scenarios/nope", headers=JSON, content="{}").status_code == 404


def test_red_build_is_started_by_a_signed_webhook_and_fixed(client):
    launched = client.post("/api/scenarios/red-build", headers=JSON, content="{}").json()
    assert launched["trigger"] == "github_webhook"
    run = wait_done(client, launched["run_id"])
    assert (run["status"], run["strategy"], run["trigger"]) == ("fixed", "model", "github_webhook")
    assert "(page - 1) * per_page" in client.get(f"/api/runs/{run['run_id']}/patch").text
    assert client.get(f"/api/runs/{run['run_id']}/verify").json()["ok"]


@pytest.mark.parametrize("scenario, status, strategy", [
    ("feature-regression", "fixed", "model"), ("hijacked-model", "fixed", "revert"), ("cheat-fix", "fixed", "model"),
    ("vulnerable-dependency", "fixed", "model"),
    ("provider-outage", "fixed", "revert"), ("flaky-test", "flaky", ""),
])
def test_scenarios_end_as_described(client, scenario, status, strategy):
    run = wait_done(client, client.post(f"/api/scenarios/{scenario}", headers=JSON, content="{}").json()["run_id"])
    assert (run["status"], run.get("strategy", "")) == (status, strategy), run.get("summary")
    if scenario == "hijacked-model":
        assert run["denied"] >= 4
        assert client.get(f"/api/runs/{run['run_id']}/attempts").json() == []  # nothing got through to discard
    if scenario == "flaky-test":
        assert "flaky" in client.get(f"/api/runs/{run['run_id']}/handoff").text
    overview = client.get("/api/overview").json()
    assert overview["runs"] >= 1 and overview["by_status"].get(status)


def test_kill_switch_scenario_stops_mid_test_run(client):
    run_id = client.post("/api/scenarios/kill-switch", headers=JSON, content="{}").json()["run_id"]
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and client.get(f"/api/runs/{run_id}").status_code != 200:
        time.sleep(0.1)
    time.sleep(1.5)
    pressed = time.monotonic()
    assert client.post("/api/kill").status_code == 200
    run = wait_done(client, run_id, timeout=15)
    assert run["status"] == "killed" and time.monotonic() - pressed < 6
    assert client.post("/api/scenarios/red-build", headers=JSON, content="{}").status_code == 409  # blocked until resume
    client.post("/api/resume")


def test_every_scenario_is_described(client):
    listed = client.get("/api/scenarios").json()
    assert [s["id"] for s in listed] == [s.id for s in SCENARIOS]
    assert all(s["live_ok"] is False for s in listed)  # no live model was given to this server


def test_interrupted_run_is_reported(tmp_path):
    settings = make_settings(tmp_path / "home")
    run_dir = settings.runs_dir / "20260101-000000-dead"
    run_dir.mkdir(parents=True)
    (run_dir / "pid").write_text("999999999")
    from guardian.audit import AuditLog

    AuditLog(run_dir / "events.jsonl", run_dir.name).emit("run.started", kind="fix", source="/x/repo", model="m")
    run = TestClient(create_app(settings)).get(f"/api/runs/{run_dir.name}").json()
    assert run["status"] == "interrupted" and run["running"] is False
