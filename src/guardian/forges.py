"""Git hosting beyond GitHub: GitLab (merge requests) and Gitea / Forgejo / Codeberg (pull requests).

Guardian can clone any git URL. To publish a fix it has to talk to the host's API, so this module
works out which forge a clone URL belongs to, which token may be sent to it, and how to open the
merge or pull request there. A token is only ever sent to the host it was configured for: a
repository on another host is cloned without credentials.

    GitHub   GUARDIAN_GITHUB_TOKEN                     github.com (or GUARDIAN_GITHUB_URL for Enterprise)
    GitLab   GUARDIAN_GITLAB_TOKEN, GUARDIAN_GITLAB_URL  gitlab.com by default, or your own instance
    Gitea    GUARDIAN_GITEA_TOKEN,  GUARDIAN_GITEA_URL   your instance (Forgejo and Codeberg speak the same API)
"""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import quote, urlparse

import httpx

from .integrations import PublishError
from .policy import Policy
from .workspace import Workspace

KINDS = ("github", "gitlab", "gitea")
_PATH = re.compile(r"^(?!.*(^|/)\.{1,2}(/|$))[A-Za-z0-9_.\-]+(/[A-Za-z0-9_.\-]+)+$")  # no . or .. segments


@dataclass(frozen=True)
class ForgeAccount:
    kind: str
    web_url: str  # e.g. https://gitlab.example.com
    token: str | None = None
    username: str = ""  # the user name sent with the token over git HTTPS
    webhook_secret: str | None = None

    @property
    def host(self) -> str:
        return (urlparse(self.web_url).hostname or "").lower()

    @property
    def api_url(self) -> str:
        base = self.web_url.rstrip("/")
        if self.kind == "github":
            return "https://api.github.com" if self.host == "github.com" else base + "/api/v3"
        if self.kind == "gitlab":
            return base + "/api/v4"
        return base + "/api/v1"


@dataclass(frozen=True)
class ForgeConfig:
    accounts: tuple[ForgeAccount, ...] = ()

    def get(self, kind: str) -> ForgeAccount | None:
        return next((a for a in self.accounts if a.kind == kind), None)

    def secrets(self) -> list[str]:
        return [s for a in self.accounts for s in (a.token, a.webhook_secret) if s]


def load_forges(env: Mapping[str, str], github_token: str | None, webhook_secret: str | None) -> ForgeConfig:
    accounts = [ForgeAccount("github", (env.get("GUARDIAN_GITHUB_URL") or "https://github.com").rstrip("/"),
                             github_token, "x-access-token", webhook_secret)]
    if env.get("GUARDIAN_GITLAB_TOKEN") or env.get("GUARDIAN_GITLAB_URL"):
        accounts.append(ForgeAccount("gitlab", (env.get("GUARDIAN_GITLAB_URL") or "https://gitlab.com").rstrip("/"),
                                     env.get("GUARDIAN_GITLAB_TOKEN") or None, "oauth2",
                                     env.get("GUARDIAN_GITLAB_WEBHOOK_SECRET") or None))
    if env.get("GUARDIAN_GITEA_URL"):
        accounts.append(ForgeAccount("gitea", env["GUARDIAN_GITEA_URL"].rstrip("/"),
                                     env.get("GUARDIAN_GITEA_TOKEN") or None,
                                     env.get("GUARDIAN_GITEA_USERNAME") or "guardian",
                                     env.get("GUARDIAN_GITEA_WEBHOOK_SECRET") or None))
    elif env.get("GUARDIAN_GITEA_TOKEN"):
        raise ValueError("GUARDIAN_GITEA_TOKEN needs GUARDIAN_GITEA_URL (your Gitea, Forgejo or Codeberg address)")
    return ForgeConfig(tuple(accounts))


def _host_and_path(url: str) -> tuple[str, str] | None:
    """('gitlab.com', 'group/sub/project') from an https or ssh clone URL. None for local paths."""
    url = url.strip()
    m = re.match(r"^(?:ssh://)?[\w.\-]+@(?P<host>[\w.\-]+)[:/](?:\d+/)?(?P<path>.+)$", url)
    if m and "://" not in url.replace("ssh://", ""):
        host, path = m["host"], m["path"]
    else:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https", "ssh", "git") or not parsed.hostname:
            return None
        host, path = parsed.hostname, parsed.path
    path = path.strip("/").removesuffix(".git").strip("/")
    return (host.lower(), path) if _PATH.match(path) else None


@dataclass(frozen=True)
class RemoteRepo:
    account: ForgeAccount
    path: str  # owner/name, or group/subgroup/name on GitLab

    @property
    def kind(self) -> str:
        return self.account.kind


def detect(url: str, forges: ForgeConfig) -> RemoteRepo | None:
    """Which configured forge a clone URL belongs to. Only an exact host match counts."""
    hp = _host_and_path(url)
    if not hp:
        return None
    host, path = hp
    for account in forges.accounts:
        if account.host == host:
            return RemoteRepo(account, path)
    return None


def clone_credentials(url: str, forges: ForgeConfig) -> tuple[str, str] | None:
    """(username, token) for cloning and pushing this URL, or None. Never another host's token."""
    repo = detect(url, forges)
    if repo and repo.account.token and url.startswith(("https://", "http://")):
        return repo.account.username, repo.account.token
    return None


# --------------------------------------------------------------------------------------- publishing


class ForgePublisher:
    """Pushes the agent branch and opens a merge or pull request. Never merges, never touches the base."""

    def __init__(self, repo: RemoteRepo, transport: httpx.BaseTransport | None = None):
        a = repo.account
        if not a.token:
            raise PublishError(f"no token configured for {a.kind} ({a.web_url})")
        if not _PATH.match(repo.path):
            raise PublishError(f"invalid repository path {repo.path!r}")
        self.repo = repo
        headers = {"User-Agent": "guardian-agent", "Accept": "application/json"}
        if a.kind == "github":
            headers.update({"Authorization": f"Bearer {a.token}", "Accept": "application/vnd.github+json",
                            "X-GitHub-Api-Version": "2022-11-28"})
        elif a.kind == "gitlab":
            headers["PRIVATE-TOKEN"] = a.token
        else:
            headers["Authorization"] = f"token {a.token}"
        self._http = httpx.Client(base_url=a.api_url + "/", headers=headers, timeout=30, transport=transport)

    @property
    def label(self) -> str:
        return "merge request" if self.repo.kind == "gitlab" else "pull request"

    def publish(self, ws: Workspace, policy: Policy, branch: str, base_branch: str, title: str, body: str,
                push: bool = True) -> str:
        policy.check_push(branch, base_branch)
        a = self.repo.account
        if push:
            ws.push(branch, "origin", a.token, user=a.username)
        if a.kind == "gitlab":
            response = self._http.post(f"projects/{quote(self.repo.path, safe='')}/merge_requests", json={
                "source_branch": branch, "target_branch": base_branch, "title": title, "description": body,
                "remove_source_branch": True})
            key = "web_url"
        else:
            response = self._http.post(f"repos/{self.repo.path}/pulls",
                                       json={"title": title, "head": branch, "base": base_branch, "body": body})
            key = "html_url"
        if response.status_code != 201:
            raise PublishError(f"opening the {self.label} failed: HTTP {response.status_code} {response.text[:300]}")
        return response.json()[key]


def make_publisher(forges: ForgeConfig, source: str, github_repo: str | None = None) -> ForgePublisher | None:
    repo = detect(source, forges)
    if repo is None and github_repo:  # a local mirror of a GitHub repository, named explicitly
        gh = forges.get("github")
        repo = RemoteRepo(gh, github_repo) if gh else None
    if repo is None or not repo.account.token:
        return None
    return ForgePublisher(repo)


# --------------------------------------------------------------------------------------- webhooks


def verify_gitlab_token(secret: str | None, header: str | None) -> bool:
    return bool(secret and header) and hmac.compare_digest(secret.encode(), header.encode())  # type: ignore[union-attr]


def verify_gitea_signature(secret: str | None, body: bytes, header: str | None) -> bool:
    if not secret or not header:
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.strip().removeprefix("sha256="))


def _job(clone_url: str, full_name: str, branch: str, sha: str) -> dict[str, str] | None:
    if not clone_url or not branch or branch.startswith("guardian/"):
        return None  # never chase our own branches; that is how loops start
    return {"clone_url": clone_url, "full_name": full_name, "branch": branch, "head_sha": sha,
            "dedupe_key": f"{full_name}@{sha}"}


def failed_gitlab_pipeline(payload: dict[str, Any]) -> dict[str, str] | None:
    """A failed pipeline from a GitLab "Pipeline Hook" delivery, or None."""
    if payload.get("object_kind") != "pipeline":
        return None
    attrs = payload.get("object_attributes") or {}
    if attrs.get("status") != "failed" or attrs.get("tag"):
        return None
    project = payload.get("project") or {}
    return _job(project.get("git_http_url") or "", project.get("path_with_namespace") or "",
                attrs.get("ref") or "", attrs.get("sha") or "")


def failed_gitea_run(event: str, payload: dict[str, Any]) -> dict[str, str] | None:
    """A failed CI result from Gitea or Forgejo: a commit "status" event, or an Actions "workflow_run"."""
    repo = payload.get("repository") or {}
    if event == "workflow_run":
        run = payload.get("workflow_run") or {}
        if payload.get("action") != "completed" or run.get("conclusion") != "failure":
            return None
        return _job(repo.get("clone_url") or "", repo.get("full_name") or "", run.get("head_branch") or "",
                    run.get("head_sha") or "")
    if event == "status":
        if payload.get("state") not in ("failure", "error"):
            return None
        branches = [b.get("name") for b in payload.get("branches") or [] if isinstance(b, dict)]
        return _job(repo.get("clone_url") or "", repo.get("full_name") or "", (branches or [""])[0] or "",
                    payload.get("sha") or "")
    return None
