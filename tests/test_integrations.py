import hashlib
import hmac
import json

import httpx
import pytest

from guardian.config import DEFAULT_PROTECTED_PATHS
from guardian.integrations import (
    GitHubPublisher, SlackNotifier, failed_workflow_run, github_repo_from_url, verify_github_signature,
)
from guardian.policy import Policy, PolicyViolation


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_signature_verification():
    body = b'{"a":1}'
    assert verify_github_signature("s3cret", body, sign("s3cret", body))
    assert not verify_github_signature("s3cret", body, sign("other", body))
    assert not verify_github_signature("s3cret", body, None)
    assert not verify_github_signature("", body, sign("", body))


def payload(conclusion="failure", branch="main", action="completed"):
    return {
        "action": action,
        "workflow_run": {"conclusion": conclusion, "head_branch": branch, "head_sha": "abc123"},
        "repository": {"clone_url": "https://github.com/o/r.git", "full_name": "o/r"},
    }


def test_only_failed_runs_on_human_branches_are_picked_up():
    job = failed_workflow_run("workflow_run", payload())
    assert job == {"clone_url": "https://github.com/o/r.git", "full_name": "o/r", "branch": "main",
                   "head_sha": "abc123", "dedupe_key": "o/r@abc123"}
    assert failed_workflow_run("workflow_run", payload(conclusion="success")) is None
    assert failed_workflow_run("workflow_run", payload(action="requested")) is None
    assert failed_workflow_run("push", payload()) is None
    assert failed_workflow_run("workflow_run", payload(branch="guardian/fix-1")) is None


@pytest.mark.parametrize("url,expected", [
    ("https://github.com/owner/repo.git", "owner/repo"),
    ("git@github.com:owner/repo.git", "owner/repo"),
    ("https://github.com/owner/repo", "owner/repo"),
    ("/local/path", None),
])
def test_repo_from_url(url, expected):
    assert github_repo_from_url(url) == expected


class FakeWorkspace:
    def __init__(self):
        self.pushed = []

    def push(self, branch, remote, token):
        self.pushed.append(branch)


def test_publisher_opens_pr_and_refuses_protected_branches(tmp_path):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(201, json={"html_url": "https://github.com/o/r/pull/7"})

    pub = GitHubPublisher("tok-123456", "o/r", transport=httpx.MockTransport(handler))
    policy = Policy(tmp_path, DEFAULT_PROTECTED_PATHS)
    ws = FakeWorkspace()
    url = pub.publish(ws, policy, "guardian/fix-1", "main", "title", "body")
    assert url.endswith("/pull/7") and ws.pushed == ["guardian/fix-1"]
    assert requests[0] == {"title": "title", "head": "guardian/fix-1", "base": "main", "body": "body"}
    with pytest.raises(PolicyViolation):
        pub.publish(ws, policy, "main", "main", "t", "b")
    assert ws.pushed == ["guardian/fix-1"]


def test_slack_failures_never_raise():
    def boom(request):
        raise httpx.ConnectError("down")

    assert SlackNotifier("https://hooks.example/x", transport=httpx.MockTransport(boom)).send("hi") is False
    ok = SlackNotifier("https://hooks.example/x", transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    assert ok.send("hi") is True
