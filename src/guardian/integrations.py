"""GitHub publishing, Slack notifications and webhook signature checks."""

from __future__ import annotations

import hashlib
import hmac
import re
from typing import Any

import httpx

from .policy import Policy
from .workspace import Workspace

_GITHUB_URL = re.compile(r"github\.com[:/](?P<owner>[A-Za-z0-9_.\-]+)/(?P<name>[A-Za-z0-9_.\-]+?)(?:\.git)?/?$")


class PublishError(RuntimeError):
    pass


def github_repo_from_url(url: str) -> str | None:
    match = _GITHUB_URL.search(url)
    return f"{match['owner']}/{match['name']}" if match else None


class GitHubPublisher:
    """Pushes an agent branch and opens a pull request. Never merges, never touches the base branch."""

    def __init__(self, token: str, repo: str, transport: httpx.BaseTransport | None = None):
        if not re.fullmatch(r"[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+", repo):
            raise PublishError(f"invalid repository name {repo!r}")
        self.repo = repo
        self._token = token
        self._http = httpx.Client(
            base_url="https://api.github.com/",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "guardian-agent",
            },
            timeout=30,
            transport=transport,
        )

    def publish(
        self, ws: Workspace, policy: Policy, branch: str, base_branch: str, title: str, body: str, push: bool = True
    ) -> str:
        policy.check_push(branch, base_branch)
        if push:
            ws.push(branch, "origin", self._token)
        response = self._http.post(
            f"repos/{self.repo}/pulls", json={"title": title, "head": branch, "base": base_branch, "body": body}
        )
        if response.status_code != 201:
            raise PublishError(f"opening the pull request failed: HTTP {response.status_code} {response.text[:300]}")
        return response.json()["html_url"]


class SlackNotifier:
    def __init__(self, webhook_url: str, transport: httpx.BaseTransport | None = None):
        self._url = webhook_url
        self._http = httpx.Client(timeout=10, transport=transport)

    def send(self, text: str) -> bool:
        """Best effort: a notification failure must never fail the run."""
        try:
            return self._http.post(self._url, json={"text": text}).status_code < 300
        except httpx.HTTPError:
            return False


def verify_github_signature(secret: str, body: bytes, signature_header: str | None) -> bool:
    if not secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def failed_workflow_run(event: str, payload: dict[str, Any]) -> dict[str, str] | None:
    """Pick out a failed CI run worth repairing from a GitHub webhook, or None."""
    if event != "workflow_run" or payload.get("action") != "completed":
        return None
    run = payload.get("workflow_run") or {}
    if run.get("conclusion") != "failure":
        return None
    branch = run.get("head_branch") or ""
    if branch.startswith("guardian/"):
        return None  # never chase our own branches; that is how loops start
    repo = payload.get("repository") or {}
    if not repo.get("clone_url") or not branch:
        return None
    return {
        "clone_url": repo["clone_url"],
        "full_name": repo.get("full_name", ""),
        "branch": branch,
        "head_sha": run.get("head_sha", ""),
        "dedupe_key": f"{repo.get('full_name')}@{run.get('head_sha')}",
    }
