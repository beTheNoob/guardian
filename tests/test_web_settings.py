"""Stage 7: dashboard sign-in and the settings page (and its CLI twin, `guardian config`)."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from guardian.auth import COOKIE, Auth, AuthError
from guardian.cli import app as cli
from guardian.config import Settings
from guardian.server import create_app
from guardian.webconfig import check, describe, read_file, save, validate, write_file

SETUP = "guardian"
NEW = "correct horse battery"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Settings saves write into os.environ; give every test its own copy."""
    monkeypatch.setattr(os, "environ", {k: v for k, v in os.environ.items() if not k.startswith("GUARDIAN_")})
    yield


def signed_in(client: TestClient, password: str = SETUP) -> TestClient:
    r = client.post("/api/auth/login", json={"password": password})
    assert r.status_code == 200, r.text
    return client


def app_with_login(settings: Settings, tmp_path: Path, **kw) -> TestClient:
    return TestClient(create_app(settings, auth=Auth(settings.home), env_file=tmp_path / ".env", **kw),
                      follow_redirects=False)


# --------------------------------------------------------------------------------------- sign-in


def test_setup_password_then_own_password(settings, tmp_path):
    client = app_with_login(settings, tmp_path)
    assert client.get("/").status_code == 303 and client.get("/").headers["location"] == "/login"
    assert client.get("/api/status").status_code == 401
    assert client.get("/login").status_code == 200
    assert client.get("/api/auth/state").json() == {"enabled": True, "signed_in": False, "must_change": True,
                                                      "user": "admin", "setup_is_default": True}
    assert client.post("/api/auth/login", json={"password": "nope"}).status_code == 401
    signed_in(client)
    # with the setup password, nothing but choosing a new one is allowed
    assert client.get("/api/status").status_code == 403
    assert client.get("/api/config").status_code == 403
    r = client.post("/api/auth/password", json={"current": SETUP, "new": "short"})
    assert r.status_code == 400 and "10 characters" in r.json()["detail"]
    assert client.post("/api/auth/password", json={"current": SETUP, "new": SETUP + "-x" * 0}).status_code == 400
    old_cookie = client.cookies.get(COOKIE)
    assert client.post("/api/auth/password", json={"current": SETUP, "new": NEW}).status_code == 200
    assert client.get("/api/status").status_code == 200 and client.get("/").status_code == 200
    # the old session (and every other browser) is signed out
    other = app_with_login(settings, tmp_path)
    other.cookies.set(COOKIE, old_cookie)
    assert other.get("/api/status").status_code == 401
    assert other.post("/api/auth/login", json={"password": SETUP}).status_code == 401
    signed_in(other, NEW)
    assert other.get("/api/status").status_code == 200


def test_webhooks_and_kill_switch_do_not_need_a_session(settings, tmp_path):
    client = app_with_login(settings, tmp_path)
    assert client.post("/webhook/github", content=b"{}").status_code == 503  # its own check, not 401
    assert client.post("/api/kill").json()["killed"] == "all"
    assert client.post("/api/resume").status_code == 401  # undoing a stop needs a person


def test_setup_password_only_from_this_machine_and_lockout(settings):
    auth = Auth(settings.home)
    with pytest.raises(AuthError, match="this machine"):
        auth.login(SETUP, "10.0.0.7")
    auth.set_password(NEW)
    assert auth.valid(auth.login(NEW, "10.0.0.7"))
    for _ in range(5):
        with pytest.raises(AuthError, match="wrong password"):
            auth.login("bad guess 123", "10.0.0.8")
    with pytest.raises(AuthError, match="too many"):
        auth.login(NEW, "10.0.0.8")
    assert auth.valid(auth.login(NEW, "10.0.0.9"))  # other clients are not locked out
    assert (settings.home / "auth.json").stat().st_mode & 0o777 == 0o600
    assert NEW not in (settings.home / "auth.json").read_text()
    auth.reset()
    assert auth.account().must_change


def test_forged_or_expired_cookie_is_refused(settings):
    auth = Auth(settings.home)
    good = auth.session()
    assert auth.valid(good)
    body, sig = good.rsplit(".", 1)
    assert not auth.valid(body + "." + "0" * len(sig))
    assert not auth.valid("1." + good.split(".", 1)[1])  # an edited expiry breaks the signature
    assert not auth.valid(None) and not auth.valid("garbage")


def test_no_login_mode_keeps_old_behaviour(settings):
    client = TestClient(create_app(settings))
    assert client.get("/api/status").status_code == 200
    assert client.get("/api/auth/state").json()["enabled"] is False


# --------------------------------------------------------------------------------------- settings


def test_settings_page_saves_to_env_and_applies_live(settings, tmp_path):
    env = tmp_path / ".env"
    env.write_text("# my notes\nGUARDIAN_LLM_MODEL=old-model\nOTHER_TOOL=keep\n")
    client = app_with_login(settings, tmp_path)
    signed_in(client)
    client.post("/api/auth/password", json={"current": SETUP, "new": NEW})
    r = client.put("/api/config", json={"values": {
        "GUARDIAN_LLM_MODEL": "llama-3.3-70b-versatile", "GUARDIAN_LLM_BASE_URL": "https://api.groq.com/openai/v1",
        "GUARDIAN_LLM_API_KEY": "gsk_supersecret_value_1234", "GUARDIAN_TEAM": "reviewer,tester",
        "GUARDIAN_SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T/B/xyz"}})
    assert r.status_code == 200, r.text
    text = env.read_text()
    assert "# my notes" in text and "OTHER_TOOL=keep" in text and "GUARDIAN_LLM_MODEL=llama-3.3-70b-versatile" in text
    assert text.count("GUARDIAN_LLM_MODEL") == 1
    assert env.stat().st_mode & 0o777 == 0o600
    # applied to the running server without a restart
    assert settings.llm.model == "llama-3.3-70b-versatile" and settings.llm.api_key == "gsk_supersecret_value_1234"
    assert settings.agents.active("reviewer") and settings.notify_config.channels() == ["slack"]
    status = client.get("/api/status").json()
    assert status["model"] == "llama-3.3-70b-versatile" and status["notify"] == ["slack"]
    # secrets never go back to the browser
    page = client.get("/api/config").text
    assert "gsk_supersecret_value_1234" not in page and "xyz" not in page.replace("xyz\"", "")
    key = next(f for f in client.get("/api/config").json()["fields"] if f["key"] == "GUARDIAN_LLM_API_KEY")
    assert key == {**key, "set": True, "hint": "••••••1234"} and "value" not in key
    # removing a value
    assert client.put("/api/config", json={"values": {"GUARDIAN_SLACK_WEBHOOK_URL": None}}).status_code == 200
    assert "GUARDIAN_SLACK_WEBHOOK_URL" not in read_file(env) or not read_file(env)["GUARDIAN_SLACK_WEBHOOK_URL"]
    assert settings.notify_config.channels() == []
    assert settings.home.exists()  # GUARDIAN_HOME never moves under a running server


@pytest.mark.parametrize("values,problem", [
    ({"GUARDIAN_MAX_STEPS": "lots"}, "GUARDIAN_MAX_STEPS"),
    ({"GUARDIAN_NOT_A_SETTING": "1"}, "cannot be set here"),
    ({"GUARDIAN_LLM_MODEL": "a\nGUARDIAN_SANDBOX=local"}, "one line"),
    ({"GUARDIAN_TEAM": "planner,astrologer"}, "astrologer"),
])
def test_bad_values_are_refused_and_nothing_is_written(settings, tmp_path, values, problem):
    env = tmp_path / ".env"
    env.write_text("GUARDIAN_LLM_MODEL=kept\n")
    client = TestClient(create_app(settings, env_file=env))
    r = client.put("/api/config", json={"values": values})
    assert r.status_code == 400 and problem in r.json()["detail"]
    assert env.read_text() == "GUARDIAN_LLM_MODEL=kept\n"


def test_write_file_quotes_and_keeps_order(tmp_path):
    env = tmp_path / ".env"
    env.write_text("A=1\nexport GUARDIAN_LLM_MODEL=x\n# c\n")
    write_file(env, {"GUARDIAN_LLM_MODEL": "y", "GUARDIAN_JIRA_PROJECT": "OPS", "GUARDIAN_NOTION_TOKEN": 'a b"$c'})
    assert read_file(env) == {"GUARDIAN_LLM_MODEL": "y", "GUARDIAN_JIRA_PROJECT": "OPS", "GUARDIAN_NOTION_TOKEN": 'a b"$c'}
    assert env.read_text().startswith("A=1\nGUARDIAN_LLM_MODEL=y\n# c\n")


def test_describe_covers_every_role_and_masks_secrets():
    d = describe({"GUARDIAN_GITLAB_TOKEN": "glpat-abcdefgh1234", "GUARDIAN_LLM_MODEL": "m"})
    keys = {f["key"] for f in d["fields"]}
    for role in ("FIXER", "PLANNER", "REVIEWER", "TESTER", "REPORTER"):
        assert f"GUARDIAN_{role}_MODEL" in keys and f"GUARDIAN_{role}_API_KEY" in keys
    tok = next(f for f in d["fields"] if f["key"] == "GUARDIAN_GITLAB_TOKEN")
    assert tok["hint"].endswith("1234") and "glpat" not in str(d)
    assert validate({"GUARDIAN_LLM_MODEL": None}, {"GUARDIAN_LLM_MODEL": "m"}) == {}


def test_test_buttons(settings):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "test"}]})
        if request.url.host == "gitlab.example.com":
            return httpx.Response(200, json={"username": "guardian-bot"})
        if request.url.host == "codeberg.org":
            return httpx.Response(401, json={})
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handler)
    from guardian.forges import load_forges
    from guardian.notify import NotifyConfig

    s = replace(settings, forges=load_forges({"GUARDIAN_GITLAB_URL": "https://gitlab.example.com",
                                              "GUARDIAN_GITLAB_TOKEN": "glpat-x", "GUARDIAN_GITEA_URL": "https://codeberg.org",
                                              "GUARDIAN_GITEA_TOKEN": "bad"}, None, None),
                notify=NotifyConfig(slack="https://hooks.slack.com/x"))
    model = check("model", s, transport)
    assert model[0]["ok"] and "available" in model[0]["detail"]
    git = {r["name"]: r for r in check("git", s, transport)}
    assert git["gitlab (gitlab.example.com)"]["ok"] and "guardian-bot" in git["gitlab (gitlab.example.com)"]["detail"]
    assert not git["gitea (codeberg.org)"]["ok"]
    assert check("notify", s, transport) == [{"name": "slack", "ok": True, "detail": "message accepted"}]
    with pytest.raises(KeyError):
        check("coffee", s)


# --------------------------------------------------------------------------------------- CLI twin


def test_cli_config_set_show_unset(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(f"GUARDIAN_HOME={tmp_path / 'home'}\n")
    runner = CliRunner()
    r = runner.invoke(cli, ["config", "set", "LLM_MODEL=qwen2.5-coder:14b", "GUARDIAN_LLM_API_KEY=sk-cli-secret-9876"])
    assert r.exit_code == 0, r.output
    assert read_file(tmp_path / ".env")["GUARDIAN_LLM_MODEL"] == "qwen2.5-coder:14b"
    shown = runner.invoke(cli, ["config", "show", "model"]).output
    assert "qwen2.5-coder:14b" in shown and "9876" in shown and "sk-cli-secret" not in shown
    bad = runner.invoke(cli, ["config", "set", "MAX_STEPS=many"])
    assert bad.exit_code == 1 and "Not saved" in bad.output
    assert runner.invoke(cli, ["config", "unset", "LLM_API_KEY"]).exit_code == 0
    assert not read_file(tmp_path / ".env").get("GUARDIAN_LLM_API_KEY")


def test_cli_password(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(f"GUARDIAN_HOME={tmp_path / 'home'}\n")
    runner = CliRunner()
    r = runner.invoke(cli, ["password"], input=f"{NEW}\n{NEW}\n")
    assert r.exit_code == 0, r.output
    auth = Auth(tmp_path / "home")
    assert not auth.account().must_change and auth.check_password(NEW)
    assert runner.invoke(cli, ["password"], input="short\nshort\n").exit_code == 1
    assert runner.invoke(cli, ["password", "--reset"]).exit_code == 0 and auth.account().must_change
