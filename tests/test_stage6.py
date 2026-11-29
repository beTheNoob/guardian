"""Stage 6: GitLab and Gitea, the notifications hub (chat, webhook, Jira, Notion), and the live view."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from guardian import live
from guardian.audit import read_events
from guardian.config import LLMSettings, Settings
from guardian.doctor import BuildDoctor, Status, complete_with_kill
from guardian.forges import (ForgePublisher, PublishError, clone_credentials, detect, failed_gitea_run,
                             failed_gitlab_pipeline, load_forges, make_publisher, verify_gitea_signature,
                             verify_gitlab_token)
from guardian.killswitch import KillSwitch
from guardian.llm import OpenAICompatClient, ScriptedClient, read_stream
from guardian.notify import (JiraConfig, Notifier, NotifyConfig, NotionConfig, announce_finished, load_notify)
from guardian.server import create_app

from .conftest import make_settings

FIX = {"name": "replace_in_file", "arguments": {
    "path": "shopkit/pagination.py", "old_text": "start = page * per_page", "new_text": "start = (page - 1) * per_page"}}
FINISH = {"name": "finish", "arguments": {"root_cause": "Offset ignored 1-based pages.", "summary": "Use (page-1)."}}
ENV = {"GUARDIAN_GITLAB_TOKEN": "glpat-secret-token-1234", "GUARDIAN_GITLAB_URL": "https://gitlab.example.com/",
       "GUARDIAN_GITLAB_WEBHOOK_SECRET": "gl-hook-secret",
       "GUARDIAN_GITEA_URL": "https://codeberg.org", "GUARDIAN_GITEA_TOKEN": "gitea-secret-token-99",
       "GUARDIAN_GITEA_WEBHOOK_SECRET": "gt-hook-secret"}


def step(*calls, content=None):
    return {"content": content, "tool_calls": list(calls), "input_tokens": 100, "output_tokens": 10}


def forge_config():
    return load_forges(ENV, "ghp_githubsecret000000000000000000000", "gh-hook")


# --------------------------------------------------------------------------------------- forges


def test_load_forges_and_api_urls():
    f = forge_config()
    assert [a.kind for a in f.accounts] == ["github", "gitlab", "gitea"]
    assert f.get("github").api_url == "https://api.github.com"
    assert f.get("gitlab").api_url == "https://gitlab.example.com/api/v4"
    assert f.get("gitea").api_url == "https://codeberg.org/api/v1"
    assert f.get("gitlab").username == "oauth2" and f.get("gitea").username == "guardian"
    enterprise = load_forges({"GUARDIAN_GITHUB_URL": "https://ghe.corp.net"}, "t", None).get("github")
    assert enterprise.api_url == "https://ghe.corp.net/api/v3"
    assert "glpat-secret-token-1234" in f.secrets() and "gt-hook-secret" in f.secrets()
    with pytest.raises(ValueError, match="GUARDIAN_GITEA_URL"):
        load_forges({"GUARDIAN_GITEA_TOKEN": "x"}, None, None)


@pytest.mark.parametrize("url,kind,path", [
    ("https://gitlab.example.com/group/sub/proj.git", "gitlab", "group/sub/proj"),
    ("git@gitlab.example.com:group/proj.git", "gitlab", "group/proj"),
    ("ssh://git@codeberg.org/owner/repo.git", "gitea", "owner/repo"),
    ("https://github.com/o/r", "github", "o/r"),
])
def test_detect(url, kind, path):
    repo = detect(url, forge_config())
    assert repo is not None and repo.kind == kind and repo.path == path


@pytest.mark.parametrize("url", ["/tmp/repo", "https://gitlab.example.com.evil.net/o/r.git",
                                 "https://evil.net/gitlab.example.com/o/r", "https://gitlab.example.com/../x"])
def test_detect_refuses_lookalikes_and_local_paths(url):
    assert detect(url, forge_config()) is None


def test_tokens_only_go_to_their_own_host():
    f = forge_config()
    assert clone_credentials("https://gitlab.example.com/g/p.git", f) == ("oauth2", "glpat-secret-token-1234")
    assert clone_credentials("https://codeberg.org/o/r.git", f) == ("guardian", "gitea-secret-token-99")
    assert clone_credentials("https://bitbucket.org/o/r.git", f) is None
    assert clone_credentials("git@gitlab.example.com:g/p.git", f) is None  # ssh uses the user's own keys


class FakeWs:
    def __init__(self):
        self.pushed = []

    def push(self, branch, remote, token, user="x-access-token"):
        self.pushed.append((branch, remote, token, user))


class FakePolicy:
    def check_push(self, branch, base):
        assert branch.startswith("guardian/") and branch != base


def recorder(status=201, body=None):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=body or {})

    return seen, httpx.MockTransport(handler)


def test_gitlab_merge_request():
    seen, transport = recorder(body={"web_url": "https://gitlab.example.com/group/sub/proj/-/merge_requests/7"})
    pub = ForgePublisher(detect("https://gitlab.example.com/group/sub/proj.git", forge_config()), transport)
    ws = FakeWs()
    url = pub.publish(ws, FakePolicy(), "guardian/fix-1", "main", "Fix it", "body")
    assert url.endswith("/merge_requests/7") and pub.label == "merge request"
    r = seen[0]
    assert r.url.raw_path == b"/api/v4/projects/group%2Fsub%2Fproj/merge_requests"
    assert r.headers["PRIVATE-TOKEN"] == "glpat-secret-token-1234"
    sent = json.loads(r.content)
    assert sent["source_branch"] == "guardian/fix-1" and sent["target_branch"] == "main"
    assert ws.pushed == [("guardian/fix-1", "origin", "glpat-secret-token-1234", "oauth2")]


def test_gitea_pull_request_and_failure():
    seen, transport = recorder(body={"html_url": "https://codeberg.org/o/r/pulls/3"})
    pub = ForgePublisher(detect("https://codeberg.org/o/r.git", forge_config()), transport)
    assert pub.publish(FakeWs(), FakePolicy(), "guardian/fix-2", "main", "t", "b") == "https://codeberg.org/o/r/pulls/3"
    assert seen[0].url.path == "/api/v1/repos/o/r/pulls"
    assert seen[0].headers["Authorization"] == "token gitea-secret-token-99"
    _, bad = recorder(status=422, body={"message": "branch exists"})
    pub = ForgePublisher(detect("https://codeberg.org/o/r.git", forge_config()), bad)
    with pytest.raises(PublishError, match="HTTP 422"):
        pub.publish(FakeWs(), FakePolicy(), "guardian/fix-2", "main", "t", "b")


def test_make_publisher_needs_a_token():
    f = load_forges({"GUARDIAN_GITLAB_URL": "https://gitlab.example.com"}, None, None)
    assert make_publisher(f, "https://gitlab.example.com/g/p.git") is None
    assert make_publisher(forge_config(), "https://other.org/g/p.git") is None
    assert make_publisher(forge_config(), "/tmp/mirror", github_repo="o/r").repo.kind == "github"


def test_forge_webhook_parsers():
    assert verify_gitlab_token("s3", "s3") and not verify_gitlab_token("s3", "nope") and not verify_gitlab_token(None, "x")
    body = b'{"a":1}'
    sig = hmac.new(b"k", body, hashlib.sha256).hexdigest()
    assert verify_gitea_signature("k", body, sig) and verify_gitea_signature("k", body, "sha256=" + sig)
    assert not verify_gitea_signature("k", body + b" ", sig)
    pipe = {"object_kind": "pipeline", "object_attributes": {"status": "failed", "ref": "main", "sha": "abc"},
            "project": {"git_http_url": "https://gitlab.example.com/g/p.git", "path_with_namespace": "g/p"}}
    assert failed_gitlab_pipeline(pipe)["dedupe_key"] == "g/p@abc"
    assert failed_gitlab_pipeline({**pipe, "object_attributes": {"status": "success"}}) is None
    own = {**pipe, "object_attributes": {"status": "failed", "ref": "guardian/fix-1", "sha": "abc"}}
    assert failed_gitlab_pipeline(own) is None  # never chase our own branches
    repo = {"clone_url": "https://codeberg.org/o/r.git", "full_name": "o/r"}
    run = {"action": "completed", "repository": repo,
           "workflow_run": {"conclusion": "failure", "head_branch": "dev", "head_sha": "f00"}}
    assert failed_gitea_run("workflow_run", run)["branch"] == "dev"
    status = {"state": "error", "sha": "b4d", "branches": [{"name": "main"}], "repository": repo}
    assert failed_gitea_run("status", status)["head_sha"] == "b4d"
    assert failed_gitea_run("status", {**status, "state": "success"}) is None


def forge_settings(settings: Settings) -> Settings:
    return replace(settings, forges=forge_config())


def test_gitlab_and_gitea_webhooks(settings, monkeypatch):
    s = forge_settings(settings)
    submitted = []
    client = TestClient(create_app(s, doctor_factory=lambda source: SimpleNamespace(run=lambda *a, **k: None)))
    app_runs = []

    import guardian.server as server

    real_submit = server.RunQueue.submit

    def fake_submit(self, work, key):
        submitted.append(key)
        return True, "run-" + str(len(submitted))
    monkeypatch.setattr(server.RunQueue, "submit", fake_submit)

    pipe = {"object_kind": "pipeline", "object_attributes": {"status": "failed", "ref": "main", "sha": "abc"},
            "project": {"git_http_url": "https://gitlab.example.com/g/p.git", "path_with_namespace": "g/p"}}
    assert client.post("/webhook/gitlab", json=pipe, headers={"x-gitlab-token": "wrong"}).status_code == 401
    ok = client.post("/webhook/gitlab", json=pipe, headers={"x-gitlab-token": "gl-hook-secret"}).json()
    assert ok == {"accepted": True, "run_id": "run-1"}
    # a delivery that names a repository on another host is refused, even with the right secret
    elsewhere = {**pipe, "project": {"git_http_url": "https://evil.net/g/p.git", "path_with_namespace": "g/p"}}
    refused = client.post("/webhook/gitlab", json=elsewhere, headers={"x-gitlab-token": "gl-hook-secret"}).json()
    assert refused["accepted"] is False and "gitlab host" in refused["reason"]

    body = json.dumps({"action": "completed", "repository": {"clone_url": "https://codeberg.org/o/r.git",
                                                             "full_name": "o/r"},
                       "workflow_run": {"conclusion": "failure", "head_branch": "dev", "head_sha": "f00"}}).encode()
    sig = hmac.new(b"gt-hook-secret", body, hashlib.sha256).hexdigest()
    assert client.post("/webhook/gitea", content=body, headers={"x-gitea-signature": "00",
                                                                "x-gitea-event": "workflow_run"}).status_code == 401
    ok = client.post("/webhook/gitea", content=body, headers={"x-gitea-signature": sig,
                                                              "x-gitea-event": "workflow_run"}).json()
    assert ok["accepted"] is True and submitted == ["g/p@abc", "o/r@f00"]
    status = client.get("/api/status").json()
    assert {f["kind"] for f in status["forges"]} == {"github", "gitlab", "gitea"}
    assert all(f["webhook"] for f in status["forges"] if f["kind"] != "github")


def test_forge_webhooks_disabled_without_secret(settings):
    client = TestClient(create_app(settings, doctor_factory=lambda source: None))
    assert client.post("/webhook/gitlab", json={}).status_code == 503
    assert client.post("/webhook/gitea", content=b"{}").status_code == 503


# --------------------------------------------------------------------------------------- notifications


def hub(config: NotifyConfig, status=200, reply=None):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        host = request.url.host
        if host == "jira.example.com":
            return httpx.Response(201, json={"key": "OPS-42"})
        if host == "api.notion.com":
            return httpx.Response(200, json={"url": "https://www.notion.so/page-1"})
        return httpx.Response(status, json=reply or {})

    return seen, Notifier(config, ["sk-supersecretvalue"], httpx.MockTransport(handler))


RESULT = {"run_id": "r1", "kind": "fix", "status": "fixed", "summary": "Fixed it. key sk-supersecretvalue",
          "root_cause": "off by one", "steps": 4, "cost_usd": 0.01,
          "pr_url": "https://gitlab.example.com/g/p/-/merge_requests/7"}


def test_load_notify():
    c = load_notify({"GUARDIAN_SLACK_WEBHOOK_URL": "https://hooks.slack.com/x",
                     "GUARDIAN_TEAMS_WEBHOOK_URL": "https://example.webhook.office.com/y",
                     "GUARDIAN_DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1/z",
                     "GUARDIAN_JIRA_URL": "https://jira.example.com", "GUARDIAN_JIRA_EMAIL": "a@b.c",
                     "GUARDIAN_JIRA_API_TOKEN": "jira-tok", "GUARDIAN_JIRA_PROJECT": "OPS",
                     "GUARDIAN_NOTIFY_EVENTS": "failed,approval", "GUARDIAN_TICKETS_ON": "handoff,fixed"})
    assert c.channels() == ["slack", "teams", "discord", "jira"]
    assert c.events == ("failed", "approval") and c.tickets_on == ("handoff", "fixed")
    assert "jira-tok" in c.secrets()
    with pytest.raises(ValueError):
        load_notify({"GUARDIAN_NOTIFY_EVENTS": "sometimes"})


def test_every_chat_channel_gets_its_own_shape():
    config = NotifyConfig(slack="https://hooks.slack.com/x", teams="https://example.webhook.office.com/y",
                          discord="https://discord.com/api/webhooks/1/z", webhook="https://hooks.example.com/g",
                          webhook_secret="whsec-123456")
    seen, n = hub(config)
    out = n.run_finished(RESULT, "https://gitlab.example.com/g/p.git")
    assert out == {"slack": True, "teams": True, "discord": True, "webhook": True}
    by_host = {r.url.host: r for r in seen}
    slack = json.loads(by_host["hooks.slack.com"].content)
    assert slack["blocks"][0]["type"] == "header" and "p: fixed" in slack["blocks"][0]["text"]["text"].lower()
    teams = json.loads(by_host["example.webhook.office.com"].content)
    assert teams["attachments"][0]["content"]["type"] == "AdaptiveCard"
    discord = json.loads(by_host["discord.com"].content)
    assert discord["allowed_mentions"] == {"parse": []} and discord["embeds"][0]["title"]
    hook = by_host["hooks.example.com"]
    expected = "sha256=" + hmac.new(b"whsec-123456", hook.content, hashlib.sha256).hexdigest()
    assert hook.headers["X-Guardian-Signature"] == expected and hook.headers["X-Guardian-Event"] == "run.finished"
    assert json.loads(hook.content)["pr_url"].endswith("/7")
    for r in seen:  # secrets never leave
        assert b"sk-supersecretvalue" not in r.content


def test_tickets_open_on_handoff_only_by_default():
    config = NotifyConfig(jira=JiraConfig(url="https://jira.example.com", project="OPS", token="jira-tok", email="a@b.c"),
                          notion=NotionConfig("secret_notion", "db123"))
    seen, n = hub(config)
    assert n.run_finished(RESULT) == {}  # fixed: chat events are off here, and tickets are for hand-offs
    out = n.run_finished({**RESULT, "status": "gave_up"}, "/repo")
    assert out == {"jira": "https://jira.example.com/browse/OPS-42", "notion": "https://www.notion.so/page-1"}
    jira = next(r for r in seen if r.url.host == "jira.example.com")
    assert jira.url.path == "/rest/api/2/issue"
    assert jira.headers["Authorization"] == "Basic " + base64.b64encode(b"a@b.c:jira-tok").decode()
    assert json.loads(jira.content)["fields"]["project"] == {"key": "OPS"}
    notion = next(r for r in seen if r.url.host == "api.notion.com")
    assert notion.headers["Notion-Version"] and json.loads(notion.content)["parent"] == {"database_id": "db123"}


def test_event_filter_and_approval():
    seen, n = hub(NotifyConfig(slack="https://hooks.slack.com/x", events=("failed",)))
    assert n.run_finished(RESULT) == {}
    assert n.run_finished({**RESULT, "status": "gave_up"})["slack"] is True
    assert n.approval_requested("r1", "Publish", "why") == {}
    seen, n = hub(NotifyConfig(slack="https://hooks.slack.com/x"))
    assert n.approval_requested("r1", "Publish the verified change", "why", "publish")["slack"] is True
    assert "guardian approve r1" in seen[-1].content.decode()


def test_a_failing_channel_never_costs_the_run(tmp_path):
    from guardian.audit import AuditLog

    audit = AuditLog(tmp_path / "events.jsonl", "r1")

    class Broken:
        def run_finished(self, *a):
            raise RuntimeError("boom")

    assert announce_finished(Broken(), audit, RESULT, "", "x") == {}

    class Legacy:  # the stage 4 SlackNotifier only had send()
        def send(self, text):
            self.text = text
            return True

    legacy = Legacy()
    assert announce_finished(legacy, audit, RESULT, "", "plain text") == {} and legacy.text == "plain text"
    kinds = [e["type"] for e in read_events(tmp_path / "events.jsonl")]
    assert kinds == ["notify.error", "notify.sent"]


def test_run_notifies_before_it_finishes(settings, demo_repo):
    seen, n = hub(NotifyConfig(slack="https://hooks.slack.com/x", jira=JiraConfig(
        url="https://jira.example.com", project="OPS", token="pat-token"), tickets_on=("fixed",)))
    doctor = BuildDoctor(settings, ScriptedClient([step(FIX), step(FINISH)]), notifier=n)
    result = doctor.run(str(demo_repo(4)), run_id="nt")
    assert result.status is Status.FIXED and result.tickets == {"jira": "https://jira.example.com/browse/OPS-42"}
    ev = list(read_events(settings.runs_dir / "nt" / "events.jsonl"))
    kinds = [e["type"] for e in ev]
    assert kinds.index("notify.sent") < kinds.index("run.finished") == len(kinds) - 1
    assert next(r for r in seen if r.url.host == "jira.example.com").headers["Authorization"] == "Bearer pat-token"
    assert json.loads((settings.runs_dir / "nt" / "result.json").read_text())["tickets"]["jira"].endswith("OPS-42")


# --------------------------------------------------------------------------------------- live view


def sse(*chunks) -> bytes:
    return b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks) + b"data: [DONE]\n\n"


STREAM = sse(
    {"choices": [{"delta": {"content": "Reading the "}}]},
    {"choices": [{"delta": {"content": "failing test."}}]},
    {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "read_file", "arguments": "{\"pa"}}]}}]},
    {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "th\": \"a.py\"}"}}]}}]},
    {"choices": [], "usage": {"prompt_tokens": 50, "completion_tokens": 7}},
)


def test_read_stream_rebuilds_the_reply():
    body = read_stream(STREAM.decode().splitlines())
    msg = body["choices"][0]["message"]
    assert msg["content"] == "Reading the failing test."
    assert msg["tool_calls"][0]["function"] == {"name": "read_file", "arguments": "{\"path\": \"a.py\"}"}
    assert body["usage"]["completion_tokens"] == 7


def client_with(handler, stream="auto"):
    s = LLMSettings(base_url="http://localhost:11434/v1", api_key=None, model="m", max_retries=0)
    return OpenAICompatClient(s, transport=httpx.MockTransport(handler), stream=stream)


def test_streaming_feeds_the_live_view(tmp_path):
    payloads = []

    def handler(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, content=STREAM, headers={"content-type": "text/event-stream"})

    llm = client_with(handler)
    feed = live.LiveFeed(tmp_path, interval_s=0)
    token = live.attach(feed)
    try:
        response = complete_with_kill(llm, [{"role": "user", "content": "hi"}], [], KillSwitch(tmp_path, "r"), "fixer")
    finally:
        live.detach(token)
    assert payloads[0]["stream"] is True
    assert response.content == "Reading the failing test." and response.tool_calls[0].arguments == {"path": "a.py"}
    assert response.input_tokens == 50
    state = live.read(tmp_path)
    assert state["text"] == "Reading the failing test." and state["tools"] == ["read_file"]
    assert state["role"] == "fixer" and state["state"] == "acting" and state["streaming"] is True


def test_no_live_view_means_no_streaming(tmp_path):
    payloads = []

    def handler(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    assert client_with(handler).complete([], []).content == "ok"
    assert "stream" not in payloads[0]


def test_server_that_refuses_streaming_falls_back_once(tmp_path):
    payloads = []

    def handler(request):
        body = json.loads(request.content)
        payloads.append(body)
        if body.get("stream"):
            return httpx.Response(400, json={"error": {"message": "stream_options not supported"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "plain"}}]})

    llm = client_with(handler)
    token = live.attach(live.LiveFeed(tmp_path, interval_s=0))
    try:
        assert llm.complete([], []).content == "plain"
        assert llm.complete([], []).content == "plain"
    finally:
        live.detach(token)
    assert [bool(p.get("stream")) for p in payloads] == [True, False, False]
    off = client_with(handler, stream="off")
    token = live.attach(live.LiveFeed(tmp_path, interval_s=0))
    try:
        off.complete([], [])
    finally:
        live.detach(token)
    assert not payloads[-1].get("stream")


def test_live_feed_redacts(tmp_path):
    feed = live.LiveFeed(tmp_path, live.redactor(["sk-supersecretvalue"]), interval_s=0)
    feed.begin("fixer", "m")
    feed.delta("the key is sk-supersecretvalue and ghp_abcdefghijklmnopqrstuvwxyz0123456789")
    text = live.read(tmp_path)["text"]
    assert "sk-supersecretvalue" not in text and "ghp_" not in text


def test_run_records_live_diff_and_live_file(settings, demo_repo):
    doctor = BuildDoctor(settings, ScriptedClient([step(FIX, content="Fixing the offset."), step(FINISH)]))
    doctor.run(str(demo_repo(4)), run_id="lv")
    run_dir = settings.runs_dir / "lv"
    diffs = [e["data"] for e in read_events(run_dir / "events.jsonl") if e["type"] == "workspace.diff"]
    assert len(diffs) == 1 and diffs[0]["files"] == ["shopkit/pagination.py"]
    assert "+    start = (page - 1) * per_page" in diffs[0]["diff"] or "(page - 1)" in diffs[0]["diff"]
    state = live.read(run_dir)
    assert state["state"] == "finished" and state["call"] >= 2
    client = TestClient(create_app(settings))
    assert client.get("/api/runs/lv/live").json()["state"] == "finished"


def test_paced_client_types_into_the_live_view(tmp_path):
    from guardian.showcase import PacedClient

    feed = live.LiveFeed(tmp_path, interval_s=0)
    token = live.attach(feed)
    try:
        feed.begin("fixer", "scripted")
        PacedClient([step(FINISH, content="one two three")], think_s=0.05).complete([], [])
    finally:
        live.detach(token)
    state = live.read(tmp_path)
    assert state["text"] == "one two three" and state["tools"] == ["finish"]
