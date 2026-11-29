"""Settings you can change from the dashboard or with `guardian config`, kept in one `.env` file.

The dashboard and the CLI read and write the same file (the `.env` in the folder Guardian runs
from), so either way of configuring works and they never disagree. Secrets are never sent back to
the browser: the page only learns whether one is set and its last four characters.

A change is checked by building the settings from the new values first; a value Guardian would
refuse at start-up is refused here too, and nothing is written.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Mapping

from .config import Settings
from .roles import OPTIONAL_ROLES

_KEY = re.compile(r"^GUARDIAN_[A-Z0-9_]+$")
_LINE = re.compile(r"^\s*(?:export\s+)?(GUARDIAN_[A-Z0-9_]+)\s*=")


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    section: str
    kind: str = "text"  # text, secret, url, number, select, bool, list
    help: str = ""
    options: tuple[str, ...] = ()
    placeholder: str = ""


SECTIONS = [
    ("model", "Main model", "Any OpenAI-compatible endpoint: OpenAI, Groq, OpenRouter, or a local Ollama / LM Studio / vLLM."),
    ("team", "Agent team and human gates", "Which helper agents take part, and where a person must approve."),
    ("roles", "A model for each role", "Leave a role empty to use the main model. A local URL needs no key."),
    ("budget", "Budget and safety", "Hard limits enforced in code for every run."),
    ("codemap", "Code map (Graphify)", "Graphify maps each repository locally (no model, no key). The fixer gets the "
                "callers and broken links of the failing code, and a fix that leaves a caller broken is refused."),
    ("git", "Git hosts", "Tokens are only ever sent to the host they belong to."),
    ("notify", "Notifications and tickets", "Where Guardian tells you a run finished or needs your approval."),
    ("advanced", "Advanced", ""),
]

FIELDS: list[Field] = [
    Field("GUARDIAN_LLM_BASE_URL", "Endpoint URL", "model", "url", placeholder="https://api.openai.com/v1"),
    Field("GUARDIAN_LLM_API_KEY", "API key", "model", "secret", "Not needed for a local endpoint."),
    Field("GUARDIAN_LLM_MODEL", "Model", "model", placeholder="gpt-4o-mini, llama-3.3-70b-versatile, qwen2.5-coder:14b"),
    Field("GUARDIAN_PRICE_IN_PER_MTOK", "Price per million input tokens ($)", "model", "number", "For the cost limit. Empty: a hosted model is charged a safe estimate ($3 in, $15 out) and a local one is free. 0 for a free tier."),
    Field("GUARDIAN_PRICE_OUT_PER_MTOK", "Price per million output tokens ($)", "model", "number"),
    Field("GUARDIAN_FALLBACK_LLM_BASE_URL", "Fallback endpoint", "model", "url", "Tried when the main model fails."),
    Field("GUARDIAN_FALLBACK_LLM_API_KEY", "Fallback API key", "model", "secret"),
    Field("GUARDIAN_FALLBACK_LLM_MODEL", "Fallback model", "model"),
    Field("GUARDIAN_LLM_STREAM", "Live text on the dashboard", "model", "select", options=("auto", "on", "off")),

    Field("GUARDIAN_TEAM", "Helper agents", "team", "list", "planner, reviewer, tester, reporter, or all. Empty: the fixer works alone.",
          options=OPTIONAL_ROLES),
    Field("GUARDIAN_APPROVALS", "Human approval gates", "team", "list", "plan: approve the plan before any edit. "
          "publish: approve the verified change before commit or pull request.", options=("plan", "publish")),
    Field("GUARDIAN_APPROVAL_TIMEOUT_S", "Approval timeout (seconds)", "team", "number", "No answer in time counts as a no."),
    Field("GUARDIAN_REVIEW_ROUNDS", "Review rounds", "team", "number"),
    Field("GUARDIAN_TESTER_COMMIT", "Commit the proven regression test", "team", "bool"),
    Field("GUARDIAN_AGENTS_FILE", "Agents file (agents.toml)", "team", "text", "Optional. Values here override it."),

    *[f for role in ("fixer", *OPTIONAL_ROLES) for f in (
        Field(f"GUARDIAN_{role.upper()}_MODEL", f"{role.capitalize()} model", "roles"),
        Field(f"GUARDIAN_{role.upper()}_BASE_URL", f"{role.capitalize()} endpoint", "roles", "url"),
        Field(f"GUARDIAN_{role.upper()}_API_KEY", f"{role.capitalize()} API key", "roles", "secret"),
    )],

    Field("GUARDIAN_MAX_STEPS", "Max model steps", "budget", "number"),
    Field("GUARDIAN_MAX_TOKENS", "Max tokens", "budget", "number"),
    Field("GUARDIAN_MAX_COST_USD", "Max cost per run ($)", "budget", "number"),
    Field("GUARDIAN_MAX_WALL_S", "Max wall clock (seconds)", "budget", "number"),
    Field("GUARDIAN_TEST_TIMEOUT_S", "Test suite timeout (seconds)", "budget", "number"),
    Field("GUARDIAN_SANDBOX", "Sandbox", "budget", "select", "docker isolates the tests; local runs them on this machine.",
          options=("docker", "local")),
    Field("GUARDIAN_REVERT_FALLBACK", "Offer a revert when no fix is proven", "budget", "bool"),

    Field("GUARDIAN_GRAPHIFY", "Use the Graphify code map", "codemap", "bool",
          "Default on. Off: runs work exactly as before stage 9. Switch it off and run the same scenario again to compare."),
    Field("GUARDIAN_GRAPHIFY_BIN", "Graphify command", "codemap", "text",
          "Empty: `graphify` on PATH, or the copy installed with Guardian.", placeholder="graphify"),

    Field("GUARDIAN_GITHUB_TOKEN", "GitHub token", "git", "secret", "Fine-grained: Contents and Pull requests, read and write."),
    Field("GUARDIAN_GITHUB_URL", "GitHub Enterprise URL", "git", "url", "Empty for github.com."),
    Field("GUARDIAN_GITHUB_REPO", "GitHub repository (owner/name)", "git", "text", "Only for a local mirror; inferred from URLs."),
    Field("GUARDIAN_WEBHOOK_SECRET", "GitHub webhook secret", "git", "secret"),
    Field("GUARDIAN_GITLAB_URL", "GitLab URL", "git", "url", placeholder="https://gitlab.com"),
    Field("GUARDIAN_GITLAB_TOKEN", "GitLab token", "git", "secret", "Project access token with api and write_repository."),
    Field("GUARDIAN_GITLAB_WEBHOOK_SECRET", "GitLab webhook secret", "git", "secret"),
    Field("GUARDIAN_GITEA_URL", "Gitea / Forgejo / Codeberg URL", "git", "url", placeholder="https://codeberg.org"),
    Field("GUARDIAN_GITEA_TOKEN", "Gitea token", "git", "secret"),
    Field("GUARDIAN_GITEA_USERNAME", "Gitea user name", "git"),
    Field("GUARDIAN_GITEA_WEBHOOK_SECRET", "Gitea webhook secret", "git", "secret"),

    Field("GUARDIAN_SLACK_WEBHOOK_URL", "Slack webhook", "notify", "secret", "An incoming webhook URL."),
    Field("GUARDIAN_TEAMS_WEBHOOK_URL", "Microsoft Teams webhook", "notify", "secret"),
    Field("GUARDIAN_DISCORD_WEBHOOK_URL", "Discord webhook", "notify", "secret"),
    Field("GUARDIAN_NOTIFY_WEBHOOK_URL", "Other webhook (signed JSON)", "notify", "url"),
    Field("GUARDIAN_NOTIFY_WEBHOOK_SECRET", "Other webhook signing secret", "notify", "secret"),
    Field("GUARDIAN_NOTIFY_EVENTS", "Send on", "notify", "list", "Empty: finished and approval.",
          options=("finished", "failed", "fixed", "approval")),
    Field("GUARDIAN_JIRA_URL", "Jira URL", "notify", "url", placeholder="https://yourcompany.atlassian.net"),
    Field("GUARDIAN_JIRA_EMAIL", "Jira email", "notify", "text", "Jira Cloud. Leave empty for a Data Center token."),
    Field("GUARDIAN_JIRA_API_TOKEN", "Jira API token", "notify", "secret"),
    Field("GUARDIAN_JIRA_PROJECT", "Jira project key", "notify", placeholder="OPS"),
    Field("GUARDIAN_JIRA_ISSUE_TYPE", "Jira issue type", "notify", placeholder="Bug"),
    Field("GUARDIAN_NOTION_TOKEN", "Notion integration token", "notify", "secret"),
    Field("GUARDIAN_NOTION_DATABASE_ID", "Notion database ID", "notify"),
    Field("GUARDIAN_TICKETS_ON", "Open tickets for", "notify", "list", "Empty: hand-offs only.", options=("handoff", "fixed")),
    Field("GUARDIAN_DASHBOARD_URL", "Dashboard address in messages", "notify", "url", placeholder="http://127.0.0.1:8765"),

    Field("GUARDIAN_ALERT_TOKEN", "Alertmanager token", "advanced", "secret"),
    Field("GUARDIAN_SANDBOX_IMAGE", "Sandbox image", "advanced"),
    Field("GUARDIAN_LLM_TIMEOUT_S", "Model request timeout (seconds)", "advanced", "number"),
    Field("GUARDIAN_LLM_MAX_OUTPUT_TOKENS", "Max output tokens per reply", "advanced", "number"),
    Field("GUARDIAN_OSV_URL", "Advisory API", "advanced", "url"),
]
BY_KEY = {f.key: f for f in FIELDS}


def env_path() -> Path:
    """The `.env` Guardian reads: the nearest one up from the working folder, else a new one here."""
    from dotenv import find_dotenv

    found = find_dotenv(usecwd=True)
    return Path(found) if found else Path.cwd() / ".env"


def read_file(path: Path) -> dict[str, str]:
    from dotenv import dotenv_values

    if not path.exists():
        return {}
    return {k: v or "" for k, v in dotenv_values(path).items() if k.startswith("GUARDIAN_")}


def current(env: Mapping[str, str] | None = None) -> dict[str, str]:
    e = os.environ if env is None else env
    return {k: v for k, v in e.items() if k.startswith("GUARDIAN_")}


def mask(value: str) -> str:
    return "" if not value else ("•" * 6 + value[-4:] if len(value) > 8 else "•" * 6)


def describe(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """What the settings page shows. Secrets only as set / not set and their last four characters."""
    values = current(env)
    out = []
    for f in FIELDS:
        v = values.get(f.key, "")
        item = {"key": f.key, "label": f.label, "section": f.section, "kind": f.kind, "help": f.help,
                "options": list(f.options), "placeholder": f.placeholder}
        if f.kind == "secret":
            item.update(set=bool(v), hint=mask(v))
        else:
            item["value"] = v
        out.append(item)
    return {"sections": [{"id": i, "title": t, "about": a} for i, t, a in SECTIONS], "fields": out,
            "file": str(env_path())}


def validate(updates: Mapping[str, str | None], env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment after `updates` (None or "" removes a key), or ValueError naming the problem."""
    merged = current(env)
    for key, value in updates.items():
        if key not in BY_KEY:
            raise ValueError(f"{key} cannot be set here")
        if value is not None and ("\n" in value or "\r" in value or "\0" in value):
            raise ValueError(f"{key}: one line only")
        if value in (None, ""):
            merged.pop(key, None)
        else:
            merged[key] = value.strip()
    Settings.from_env(merged)  # raises ValueError with the setting's name when a value is wrong
    return merged


def _quote(value: str) -> str:
    if value and re.fullmatch(r"[A-Za-z0-9_./:@,+\-=~%]+", value):
        return value
    if "'" not in value:
        return "'" + value + "'"  # single quotes: taken literally, no ${...} expansion
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def write_file(path: Path, updates: Mapping[str, str | None]) -> None:
    """Change only the given keys; keep every other line and comment as it was. The file is private (0600)."""
    lines = path.read_text().splitlines() if path.exists() else []
    pending = dict(updates)
    out: list[str] = []
    for line in lines:
        m = _LINE.match(line)
        if m and m.group(1) in pending:
            value = pending.pop(m.group(1))
            out.append(f"{m.group(1)}={_quote(value) if value else ''}")
        else:
            out.append(line)
    new = [f"{k}={_quote(v)}" for k, v in pending.items() if v]
    header = "# set from the Guardian dashboard or `guardian config`"
    if new:
        if header in out:
            out += new  # keep everything Guardian added together, under one header
        else:
            if out and out[-1].strip():
                out.append("")
            out += [header] + new
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("\n".join(out) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def save(updates: Mapping[str, str | None], target: Settings | None = None,
         path: Path | None = None) -> Settings:
    """Check, write to the .env, apply to this process, and (for the dashboard) to the running settings."""
    merged = validate(updates)
    path = path or env_path()
    clean = {k: (v.strip() if v else None) for k, v in updates.items()}
    write_file(path, clean)
    for key, value in clean.items():
        if value:
            os.environ[key] = value
        else:
            os.environ.pop(key, None)
    new = Settings.from_env(merged | {k: v for k, v in os.environ.items() if not k.startswith("GUARDIAN_")})
    if target is not None:
        apply(target, new)
    return new


def apply(target: Settings, new: Settings) -> None:
    """Swap the running settings in place, so every part of the server sees the change at once.
    Where runs are stored (GUARDIAN_HOME) never changes under a running server."""
    for f in fields(Settings):
        if f.name == "home":
            continue
        object.__setattr__(target, f.name, getattr(new, f.name))


# ------------------------------------------------------------------ "Test" buttons


def check(what: str, settings: Settings, transport: Any = None) -> list[dict[str, Any]]:
    """One line per thing checked: {"name", "ok", "detail"}. Never includes a secret."""
    import httpx

    from .llm import check_model
    from .roles import ROLES, needs_key

    out: list[dict[str, Any]] = []
    if what == "model":
        seen = set()
        for role in ROLES:
            if role not in ("fixer", "incident") and not settings.agents.active(role):
                continue
            m = settings.agents.model_for(role, settings.llm)
            if (m.base_url, m.model) in seen:
                continue
            seen.add((m.base_url, m.model))
            if needs_key(m):
                out.append({"name": f"{role}: {m.model}", "ok": False, "detail": "no API key for this hosted endpoint"})
                continue
            ok, detail = check_model(m, transport=transport)
            out.append({"name": f"{role}: {m.model}", "ok": ok, "detail": detail})
        if settings.llm_fallback:
            ok, detail = check_model(settings.llm_fallback, transport=transport)
            out.append({"name": f"fallback: {settings.llm_fallback.model}", "ok": ok, "detail": detail})
        return out
    if what == "notify":
        from .notify import Notifier

        config = settings.notify_config
        if not config.channels():
            return [{"name": "notifications", "ok": False, "detail": "no channel is set"}]
        test = Notifier(config, settings.secrets(), transport=transport)
        sent = test.run_finished({"run_id": "test", "kind": "fix", "status": "fixed", "steps": 0, "cost_usd": 0.0,
                                  "summary": "A test message from the Guardian settings page.",
                                  "root_cause": "none, this is a test"}, "settings-test")
        for channel in config.channels():
            if channel in ("jira", "notion"):
                out.append({"name": channel, "ok": True, "detail": "set; tickets are only opened for real runs "
                                                                     "(`guardian notify-test --tickets` opens a test one)"})
            elif channel in sent:
                out.append({"name": channel, "ok": bool(sent[channel]),
                            "detail": "message accepted" if sent[channel] else "the channel refused the message"})
            else:
                out.append({"name": channel, "ok": True, "detail": "set, but 'Send on' leaves out finished runs"})
        return out
    if what == "git":
        paths = {"github": "user", "gitlab": "user", "gitea": "user"}
        for a in settings.forge_config.accounts:
            if not a.token:
                if a.kind != "github":
                    out.append({"name": f"{a.kind} ({a.host})", "ok": False, "detail": "no token set"})
                continue
            headers = ({"Authorization": f"Bearer {a.token}"} if a.kind == "github" else
                       {"PRIVATE-TOKEN": a.token} if a.kind == "gitlab" else {"Authorization": f"token {a.token}"})
            try:
                with httpx.Client(base_url=a.api_url + "/", headers=headers, timeout=15, transport=transport) as http:
                    r = http.get(paths[a.kind])
            except httpx.HTTPError as exc:
                out.append({"name": f"{a.kind} ({a.host})", "ok": False, "detail": f"could not reach it ({exc.__class__.__name__})"})
                continue
            if r.status_code == 200:
                try:
                    who = r.json().get("login") or r.json().get("username") or "?"
                except ValueError:
                    who = "?"
                out.append({"name": f"{a.kind} ({a.host})", "ok": True, "detail": f"token works, signed in as {who}"})
            else:
                out.append({"name": f"{a.kind} ({a.host})", "ok": False, "detail": f"the token was refused (HTTP {r.status_code})"})
        return out or [{"name": "git hosts", "ok": False, "detail": "no token is set"}]
    raise KeyError(what)
