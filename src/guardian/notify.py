"""Notifications: chat channels, a signed webhook, and tickets for the humans who take over.

    Slack     GUARDIAN_SLACK_WEBHOOK_URL       incoming webhook, message with buttons
    Teams     GUARDIAN_TEAMS_WEBHOOK_URL       a Workflows "post to a channel when a webhook request is received" URL (Adaptive Card)
    Discord   GUARDIAN_DISCORD_WEBHOOK_URL     channel webhook, embed
    Webhook   GUARDIAN_NOTIFY_WEBHOOK_URL      JSON event, signed with GUARDIAN_NOTIFY_WEBHOOK_SECRET (X-Guardian-Signature)
    Jira      GUARDIAN_JIRA_URL, _EMAIL, _API_TOKEN, _PROJECT   an issue when a run is handed to a human
    Notion    GUARDIAN_NOTION_TOKEN, GUARDIAN_NOTION_DATABASE_ID a page in a database, same trigger

GUARDIAN_NOTIFY_EVENTS picks what reaches the chat channels: finished, failed, fixed, approval
(default: finished,approval). GUARDIAN_TICKETS_ON picks when tickets are opened: handoff (default),
fixed, all or none. Every send is best effort with a short timeout: a channel that is down never
changes a run's outcome. Text is redacted with the same rules as the trace before it leaves.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

import httpx

from .audit import _TOKEN_PATTERNS

SUCCESS = {"fixed", "no_failure", "no_vulnerabilities", "resolved", "not_reproduced"}
EVENTS = ("finished", "failed", "fixed", "approval")
TICKET_TRIGGERS = ("handoff", "fixed")
LABEL = {
    "fixed": "fixed and verified", "no_failure": "nothing to fix", "no_vulnerabilities": "no vulnerable dependencies",
    "resolved": "incident resolved", "not_reproduced": "alert did not reproduce", "flaky": "flaky test, handed to a human",
    "gave_up": "handed to a human", "unverified": "no verified fix, handed to a human",
    "escalated": "escalated to a human", "budget_exceeded": "stopped at the budget",
    "rejected": "declined by a human", "killed": "stopped by the kill switch", "error": "stopped on an error",
}
KIND = {"fix": "build repair", "deps": "dependency upgrade", "incident": "incident"}
COLOR = {"good": 0x2EB67D, "warn": 0xE8A33D, "bad": 0xE01E5A, "info": 0x4A8CFF}


@dataclass(frozen=True)
class JiraConfig:
    url: str
    project: str
    token: str
    email: str | None = None  # Jira Cloud: email + API token. Data Center: leave empty for a personal access token.
    issue_type: str = "Bug"


@dataclass(frozen=True)
class NotionConfig:
    token: str
    database_id: str
    title_property: str = "Name"


@dataclass(frozen=True)
class NotifyConfig:
    slack: str | None = None
    teams: str | None = None
    discord: str | None = None
    webhook: str | None = None
    webhook_secret: str | None = None
    jira: JiraConfig | None = None
    notion: NotionConfig | None = None
    events: tuple[str, ...] = ("finished", "approval")
    tickets_on: tuple[str, ...] = ("handoff",)
    dashboard_url: str = "http://127.0.0.1:8765"

    def channels(self) -> list[str]:
        names = [n for n in ("slack", "teams", "discord", "webhook") if getattr(self, n)]
        return names + [n for n in ("jira", "notion") if getattr(self, n)]

    def secrets(self) -> list[str]:
        out = [self.slack, self.teams, self.discord, self.webhook, self.webhook_secret]
        out += [self.jira.token] if self.jira else []
        out += [self.notion.token] if self.notion else []
        return [s for s in out if s]


def _words(raw: str | None, allowed: Iterable[str], name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return default
    words = [w.strip().lower() for w in raw.split(",") if w.strip()]
    if words == ["none"]:
        return ()
    if words == ["all"]:
        return tuple(allowed)
    bad = [w for w in words if w not in allowed]
    if bad:
        raise ValueError(f"{name}: unknown value(s) {bad}; choose from {', '.join(allowed)}, all or none")
    return tuple(words)


def load_notify(env: Mapping[str, str]) -> NotifyConfig:
    jira = None
    if env.get("GUARDIAN_JIRA_URL"):
        missing = [k for k in ("GUARDIAN_JIRA_API_TOKEN", "GUARDIAN_JIRA_PROJECT") if not env.get(k)]
        if missing:
            raise ValueError(f"GUARDIAN_JIRA_URL is set but {', '.join(missing)} is not")
        jira = JiraConfig(env["GUARDIAN_JIRA_URL"].rstrip("/"), env["GUARDIAN_JIRA_PROJECT"],
                          env["GUARDIAN_JIRA_API_TOKEN"], env.get("GUARDIAN_JIRA_EMAIL") or None,
                          env.get("GUARDIAN_JIRA_ISSUE_TYPE") or "Bug")
    notion = None
    if env.get("GUARDIAN_NOTION_TOKEN"):
        if not env.get("GUARDIAN_NOTION_DATABASE_ID"):
            raise ValueError("GUARDIAN_NOTION_TOKEN is set but GUARDIAN_NOTION_DATABASE_ID is not")
        notion = NotionConfig(env["GUARDIAN_NOTION_TOKEN"], env["GUARDIAN_NOTION_DATABASE_ID"],
                              env.get("GUARDIAN_NOTION_TITLE_PROPERTY") or "Name")
    return NotifyConfig(
        slack=env.get("GUARDIAN_SLACK_WEBHOOK_URL") or None,
        teams=env.get("GUARDIAN_TEAMS_WEBHOOK_URL") or None,
        discord=env.get("GUARDIAN_DISCORD_WEBHOOK_URL") or None,
        webhook=env.get("GUARDIAN_NOTIFY_WEBHOOK_URL") or None,
        webhook_secret=env.get("GUARDIAN_NOTIFY_WEBHOOK_SECRET") or None,
        jira=jira, notion=notion,
        events=_words(env.get("GUARDIAN_NOTIFY_EVENTS"), EVENTS, "GUARDIAN_NOTIFY_EVENTS", ("finished", "approval")),
        tickets_on=_words(env.get("GUARDIAN_TICKETS_ON"), TICKET_TRIGGERS, "GUARDIAN_TICKETS_ON", ("handoff",)),
        dashboard_url=(env.get("GUARDIAN_DASHBOARD_URL") or "http://127.0.0.1:8765").rstrip("/"),
    )


@dataclass
class Note:
    """One notification, before it is shaped for a channel."""

    kind: str  # run.finished, approval.requested, message
    title: str
    text: str
    tone: str = "info"
    url: str = ""
    links: list[tuple[str, str]] = field(default_factory=list)
    facts: list[tuple[str, str]] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)


class Notifier:
    def __init__(self, config: NotifyConfig, secrets: Iterable[str] = (), transport: httpx.BaseTransport | None = None):
        self.config = config
        self._secrets = sorted({s for s in secrets if s and len(s) >= 6}, key=len, reverse=True)
        self._http = httpx.Client(timeout=10, transport=transport)

    # ------------------------------------------------------------------ public

    def send(self, text: str) -> bool:
        """Plain text to the chat channels (the stage 4 interface)."""
        note = Note("message", "Guardian", text)
        return any(self._chat(note).values())

    def run_finished(self, result: dict[str, Any], source: str = "") -> dict[str, Any]:
        status = result.get("status", "")
        good = status in SUCCESS
        handed_off = not good and status not in ("killed",)
        base = self.config.dashboard_url
        rid = result.get("run_id", "")
        repo = (source.rstrip("/").split("/")[-1].removesuffix(".git") if source else "") or "run"
        note = Note(
            "run.finished",
            f"Guardian {KIND.get(result.get('kind', ''), 'run')} on {repo}: {LABEL.get(status, status)}",
            result.get("summary", ""), "good" if good else ("bad" if status in ("killed", "error") else "warn"),
            f"{base}/#run/{rid}",
            links=[("Open the run", f"{base}/#run/{rid}"), ("Report", f"{base}/api/runs/{rid}/report.html")]
            + ([("Pull request", result["pr_url"])] if result.get("pr_url") else []),
            facts=[(k, v) for k, v in (("Status", status), ("Root cause", result.get("root_cause", "")),
                                         ("Strategy", result.get("strategy", "")), ("Run", rid),
                                         ("Steps / cost", f"{result.get('steps', 0)} / ${result.get('cost_usd', 0):.4f}"))
                   if v],
            data={"event": "run.finished", **{k: result.get(k) for k in (
                "run_id", "kind", "status", "summary", "root_cause", "strategy", "pr_url", "culprit", "trigger",
                "steps", "cost_usd", "duration_s")}, "source": source},
        )
        wanted = "finished" in self.config.events or ("fixed" if good else "failed") in self.config.events
        out: dict[str, Any] = self._chat(note) if wanted else {}
        tickets = self.config.tickets_on
        if (handed_off and "handoff" in tickets) or (good and status == "fixed" and "fixed" in tickets):
            if self.config.jira:
                out["jira"] = self._jira(note)
            if self.config.notion:
                out["notion"] = self._notion(note)
        return out

    def approval_requested(self, run_id: str, action: str, reason: str, gate: str = "", source: str = "") -> dict[str, Any]:
        if "approval" not in self.config.events:
            return {}
        base = self.config.dashboard_url
        note = Note("approval.requested", f"Guardian needs your approval: {action}", reason, "warn",
                    f"{base}/#run/{run_id}", links=[("Approve or deny", f"{base}/#run/{run_id}")],
                    facts=[("Run", run_id), ("Gate", gate or "action"), ("CLI", f"guardian approve {run_id}")],
                    data={"event": "approval.requested", "run_id": run_id, "action": action, "reason": reason,
                          "gate": gate, "source": source})
        return self._chat(note)

    # ------------------------------------------------------------------ shaping and sending

    def _redact(self, value: Any) -> Any:
        if isinstance(value, str):
            for s in self._secrets:
                value = value.replace(s, "***")
            for p in _TOKEN_PATTERNS:
                value = p.sub("***", value)
            return value
        if isinstance(value, dict):
            return {k: self._redact(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._redact(v) for v in value]
        return value

    def _post(self, url: str, payload: Any, headers: dict[str, str] | None = None) -> httpx.Response | None:
        try:
            return self._http.post(url, content=json.dumps(self._redact(payload)).encode(),
                                   headers={"Content-Type": "application/json", **(headers or {})})
        except httpx.HTTPError:
            return None

    def _chat(self, note: Note) -> dict[str, Any]:
        out: dict[str, Any] = {}
        c = self.config
        if c.slack:
            out["slack"] = _ok(self._post(c.slack, slack_payload(note)))
        if c.teams:
            out["teams"] = _ok(self._post(c.teams, teams_payload(note)))
        if c.discord:
            out["discord"] = _ok(self._post(c.discord, discord_payload(note)))
        if c.webhook:
            body = json.dumps(self._redact(note.data or {"event": note.kind, "text": note.text})).encode()
            headers = {"Content-Type": "application/json", "X-Guardian-Event": note.kind}
            if c.webhook_secret:
                headers["X-Guardian-Signature"] = "sha256=" + hmac.new(c.webhook_secret.encode(), body,
                                                                       hashlib.sha256).hexdigest()
            try:
                out["webhook"] = self._http.post(c.webhook, content=body, headers=headers).status_code < 300
            except httpx.HTTPError:
                out["webhook"] = False
        return out

    def _jira(self, note: Note) -> str | None:
        j = self.config.jira
        assert j is not None
        auth = (f"Basic {base64.b64encode(f'{j.email}:{j.token}'.encode()).decode()}" if j.email
                else f"Bearer {j.token}")
        facts = "\n".join(f"* *{k}:* {v}" for k, v in note.facts)
        links = "\n".join(f"* [{label}|{url}]" for label, url in note.links)
        fields = {"project": {"key": j.project}, "summary": note.title[:250], "issuetype": {"name": j.issue_type},
                  "labels": ["guardian"], "description": f"{note.text}\n\n{facts}\n\n{links}"[:30000]}
        r = self._post(f"{j.url}/rest/api/2/issue", {"fields": fields}, {"Authorization": auth, "Accept": "application/json"})
        if r is None or r.status_code >= 300:
            return None
        try:
            return f"{j.url}/browse/{r.json()['key']}"
        except (ValueError, KeyError):
            return None

    def _notion(self, note: Note) -> str | None:
        n = self.config.notion
        assert n is not None

        def para(text: str) -> dict[str, Any]:
            return {"object": "block", "type": "paragraph",
                    "paragraph": {"rich_text": [{"type": "text", "text": {"content": text[:1900]}}]}}

        children = [para(note.text or "(no summary)")] + [para(f"{k}: {v}") for k, v in note.facts]
        children += [{"object": "block", "type": "bookmark", "bookmark": {"url": url}} for _, url in note.links
                     if url.startswith("http")]
        body = {"parent": {"database_id": n.database_id},
                "properties": {n.title_property: {"title": [{"text": {"content": note.title[:200]}}]}},
                "children": children}
        r = self._post("https://api.notion.com/v1/pages", body,
                       {"Authorization": f"Bearer {n.token}", "Notion-Version": "2022-06-28"})
        if r is None or r.status_code >= 300:
            return None
        try:
            return r.json().get("url")
        except ValueError:
            return None


def _ok(r: httpx.Response | None) -> bool:
    return r is not None and r.status_code < 300


def slack_payload(note: Note) -> dict[str, Any]:
    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": note.title[:150]}},
        {"type": "section", "text": {"type": "mrkdwn", "text": (note.text or " ")[:2900]}},
    ]
    if note.facts:
        blocks.append({"type": "section", "fields": [{"type": "mrkdwn", "text": f"*{k}*\n{v}"[:1900]}
                                                    for k, v in note.facts[:10]]})
    if note.links:
        blocks.append({"type": "actions", "elements": [
            {"type": "button", "text": {"type": "plain_text", "text": label}, "url": url} for label, url in note.links
            if url.startswith("http")][:5]})
    return {"text": f"{note.title}\n{note.text}"[:3000], "blocks": blocks}


def teams_payload(note: Note) -> dict[str, Any]:
    color = {"good": "Good", "warn": "Warning", "bad": "Attention"}.get(note.tone, "Accent")
    card = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard", "version": "1.4",
        "body": [{"type": "TextBlock", "text": note.title, "weight": "Bolder", "size": "Medium", "wrap": True,
                  "color": color},
                 {"type": "TextBlock", "text": note.text or " ", "wrap": True},
                 {"type": "FactSet", "facts": [{"title": k, "value": v} for k, v in note.facts]}],
        "actions": [{"type": "Action.OpenUrl", "title": label, "url": url} for label, url in note.links
                    if url.startswith("http")],
    }
    return {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive",
                                                "contentUrl": None, "content": card}]}


def discord_payload(note: Note) -> dict[str, Any]:
    embed: dict[str, Any] = {"title": note.title[:250], "description": (note.text or "")[:4000],
                             "color": COLOR.get(note.tone, COLOR["info"]),
                             "fields": [{"name": k, "value": str(v)[:1000], "inline": len(str(v)) < 40}
                                        for k, v in note.facts[:20]]}
    if note.url.startswith("http"):
        embed["url"] = note.url
    links = " · ".join(f"[{label}]({url})" for label, url in note.links if url.startswith("http"))
    return {"username": "Guardian", "content": links[:1900] or None, "embeds": [embed],
            "allowed_mentions": {"parse": []}}


def announce_finished(notifier: Any, audit: Any, result: dict[str, Any], source: str, legacy_text: str) -> dict[str, str]:
    """Tell the configured channels a run finished, record what went where, and return any tickets opened.

    Called before run.finished so the delivery is part of the audit trail. A notifier never costs a result:
    every failure is recorded and swallowed. A plain stage 4 SlackNotifier (only .send) still works."""
    if notifier is None:
        return {}
    try:
        if hasattr(notifier, "run_finished"):
            out = notifier.run_finished(result, source)
        else:
            out = {"slack": bool(notifier.send(legacy_text))}
    except Exception as exc:  # noqa: BLE001
        audit.emit("notify.error", error=f"{exc.__class__.__name__}: {exc}")
        return {}
    if out:
        audit.emit("notify.sent", event="run.finished", channels={k: bool(v) for k, v in out.items()},
                   tickets={k: v for k, v in out.items() if isinstance(v, str)})
    return {k: v for k, v in out.items() if isinstance(v, str)}


def announce_approval(notifier: Any, audit: Any, run_id: str, action: str, reason: str, gate: str, source: str,
                      legacy_text: str) -> None:
    if notifier is None:
        return
    try:
        if hasattr(notifier, "approval_requested"):
            out = notifier.approval_requested(run_id, action, reason, gate, source)
        else:
            out = {"slack": bool(notifier.send(legacy_text))}
    except Exception as exc:  # noqa: BLE001
        audit.emit("notify.error", error=f"{exc.__class__.__name__}: {exc}")
        return
    if out:
        audit.emit("notify.sent", event="approval.requested", channels={k: bool(v) for k, v in out.items()})
