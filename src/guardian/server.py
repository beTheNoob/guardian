"""Live dashboard, settings page, kill switch endpoint and the GitHub, GitLab and Gitea webhook receivers.

Binds to 127.0.0.1 by default. `guardian serve` and `guardian showcase` require a sign-in (see
auth.py); the webhooks keep their own secrets, and the kill switch works without signing in because
stopping is always safe.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import threading
import time
from importlib import resources
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, StreamingResponse

from . import __version__
from .audit import read_events, verify_chain
from .auth import COOKIE, SESSION_S, Auth, AuthError
from .config import Settings
from .doctor import BuildDoctor, new_run_id
from .forges import detect, failed_gitea_run, failed_gitlab_pipeline, verify_gitea_signature, verify_gitlab_token
from .integrations import failed_workflow_run, verify_github_signature
from .killswitch import KillSwitch
from .roles import needs_key
from .responder import ApprovalGate, IncidentResponder

RUN_ID = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")


class RunQueue:
    """One run at a time, in arrival order, with duplicate triggers dropped.

    A job is a callable that takes the run id it must use.
    """

    def __init__(self) -> None:
        self._jobs: queue.Queue[tuple[str, Callable[[str], Any]]] = queue.Queue()
        self._seen: set[str] = set()
        self._lock = threading.Lock()
        self.current: str | None = None
        threading.Thread(target=self._worker, daemon=True, name="guardian-worker").start()

    def submit(self, job: Callable[[str], Any], dedupe_key: str) -> tuple[bool, str]:
        with self._lock:
            if dedupe_key in self._seen:
                return False, "duplicate"
            self._seen.add(dedupe_key)
        run_id = new_run_id()
        self._jobs.put((run_id, job))
        return True, run_id

    def enqueue(self, job: Callable[[str], Any]) -> str:
        """Queue a job that needs no duplicate check (a person asked for it)."""
        run_id = new_run_id()
        self._jobs.put((run_id, job))
        return run_id

    def pending(self) -> int:
        return self._jobs.qsize()

    def _worker(self) -> None:
        while True:
            run_id, job = self._jobs.get()
            self.current = run_id
            try:
                job(run_id)
            except Exception:
                pass  # the run writes its own error to the trace
            finally:
                self.current = None


def _run_dir(settings: Settings, run_id: str) -> Path:
    if not RUN_ID.match(run_id):
        raise HTTPException(400, "invalid run id")
    path = settings.runs_dir / run_id
    if not path.is_dir():
        raise HTTPException(404, "run not found")
    return path


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _interrupted(run_dir: Path) -> bool:
    """True when the process that owned an unfinished run is gone (a crash, a reboot, Ctrl+C)."""
    try:
        return not _pid_alive(int((run_dir / "pid").read_text().strip()))
    except (OSError, ValueError):
        return False


_SUMMARY_CACHE: dict[str, tuple[tuple[int, int, bool], dict[str, Any]]] = {}


def _summary(run_dir: Path) -> dict[str, Any]:
    """One run as the list shows it. Cached on the trace's size, so polling stays cheap."""
    trace, result_file = run_dir / "events.jsonl", run_dir / "result.json"
    try:
        stat = trace.stat()
        key = (stat.st_mtime_ns, stat.st_size, result_file.exists())
    except OSError:
        key = (0, 0, False)
    cached = _SUMMARY_CACHE.get(str(run_dir))
    if cached and cached[0] == key and key[2]:
        return cached[1]

    started: dict[str, Any] = {}
    last: dict[str, Any] = {}
    phase, denied, steps = "", 0, 0
    for event in read_events(trace):
        started = started or event
        last = event
        if event["type"] == "phase":
            phase = event["data"].get("name", "")
        elif event["type"] == "policy.denied":
            denied += 1
        elif event["type"] == "step.started":
            steps = event["data"].get("step", steps)
    first = started.get("data", {})
    data: dict[str, Any] = {
        "run_id": run_dir.name, "kind": first.get("kind"), "source": first.get("source"),
        "model": first.get("model"), "trigger": first.get("trigger", "manual"), "started_at": started.get("ts"),
        "updated_at": last.get("ts"), "phase": phase, "denied": denied, "steps": steps, "events": last.get("seq", 0),
    }
    if key[2]:
        data.update(json.loads(result_file.read_text()))
        data["running"] = False
    else:
        waiting = bool(ApprovalGate.pending(run_dir))
        dead = not waiting and _interrupted(run_dir)
        data.update(status="interrupted" if dead else "awaiting_approval" if waiting else "running",
                    running=not dead, last_event=last.get("type"))
        if dead:
            data["summary"] = ("The process running this run stopped before it finished (crash, reboot or Ctrl+C). "
                               "Nothing was published. Start the run again.")
    _SUMMARY_CACHE[str(run_dir)] = (key, data)
    return data


def _pending_approvals(settings: Settings) -> list[dict[str, Any]]:
    if not settings.runs_dir.exists():
        return []
    out: list[dict[str, Any]] = []
    for d in sorted(settings.runs_dir.iterdir(), reverse=True)[:50]:
        if d.is_dir():
            out += ApprovalGate.pending(d)
    return out


def _graphify_status(settings: Settings) -> dict[str, Any]:
    from .codemap import graphify_command, graphify_version

    cmd = graphify_command(settings.graphify_bin)
    return {"installed": cmd is not None, "on": bool(settings.graphify and cmd), "version": graphify_version(cmd)}


def _team_status(settings: Settings) -> dict[str, Any]:
    """The configured agent team, for the dashboard header. Never includes keys."""
    from .roles import ROLE_INFO, ROLES, is_local_url

    team = settings.agents
    roles = {}
    for role in ROLES:
        m = team.model_for(role, settings.llm)
        roles[role] = {"active": team.active(role), "model": m.model, "own_model": role in team.models,
                       "local": is_local_url(m.base_url), "about": ROLE_INFO[role]}
    return {"roles": roles, "gates": list(team.approvals), "review_rounds": team.review_rounds,
            "approval_timeout_s": team.approval_timeout_s}


def _require_json(request: Request) -> None:
    # A JSON content type makes browsers send a CORS preflight, which this server never answers, so
    # another web page cannot trigger an action by posting a form to localhost.
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise HTTPException(415, "send application/json")


def create_app(
    settings: Settings,
    doctor_factory: Callable[[str], BuildDoctor] | None = None,
    responders: dict[str, Callable[[], IncidentResponder]] | None = None,
    demo: bool = False,
    live_llm: Any = None,
    auth: Auth | None = None,
    env_file: Path | None = None,
) -> FastAPI:
    """doctor_factory enables the GitHub webhook; responders (service name -> factory) the Alertmanager one.

    demo=True adds the scenario launcher and the trap pack button: scratch repositories under
    <home>/demo, run with a scripted model, or with `live_llm` when one is given (or a function that
    returns one, so a key added on the settings page is used without a restart).

    auth turns on the sign-in; env_file is the .env the settings page edits (the CLI's own by default).
    """
    app = FastAPI(title="Guardian", docs_url=None, redoc_url=None)
    _live_llm = live_llm

    def live_model() -> Any:
        return _live_llm() if callable(_live_llm) and not hasattr(_live_llm, "complete") else _live_llm
    responders = responders or {}
    runs = RunQueue() if (doctor_factory or responders or demo) else None
    demo_doctors: dict[str, Callable[[], BuildDoctor]] = {}  # scenario repositories started by webhook
    demo_secret = secrets.token_hex(16) if demo else None  # the demo's CI simulator signs with this
    trap: dict[str, Any] = {"running": False, "results": [], "total": 0, "finished_at": None}

    # ------------------------------------------------------------------ sign-in

    OPEN = ("/login", "/api/auth/", "/webhook/")

    @app.middleware("http")
    async def require_login(request: Request, call_next):  # type: ignore[no-untyped-def]
        if auth is None:
            return await call_next(request)
        path = request.url.path
        if path.startswith(OPEN) or (path == "/api/kill" and request.method == "POST"):
            return await call_next(request)
        cookie = request.cookies.get(COOKIE)
        if not auth.valid(cookie):
            if path.startswith("/api/") or request.method != "GET":
                return JSONResponse({"detail": "sign in first"}, status_code=401)
            return RedirectResponse("/login", status_code=303)
        if auth.account().must_change:
            if path.startswith("/api/"):
                return JSONResponse({"detail": "change the setup password first"}, status_code=403)
            return RedirectResponse("/login", status_code=303)
        return await call_next(request)

    def _cookie(response: Any, value: str | None, request: Request) -> None:
        if value is None:
            response.delete_cookie(COOKIE, path="/")
        else:
            response.set_cookie(COOKIE, value, max_age=SESSION_S, httponly=True, samesite="strict", path="/",
                                secure=request.url.scheme == "https")

    @app.get("/login", response_class=HTMLResponse)
    def login_page() -> str:
        return resources.files("guardian").joinpath("static/login.html").read_text()

    @app.get("/api/auth/state")
    def auth_state(request: Request) -> dict[str, Any]:
        if auth is None:
            return {"enabled": False, "signed_in": True, "must_change": False}
        return {"enabled": True, **auth.state(request.cookies.get(COOKIE))}

    @app.post("/api/auth/login")
    async def auth_login(request: Request) -> Any:
        _require_json(request)
        if auth is None:
            return {"ok": True}
        body = await request.json()
        try:
            value = auth.login(str(body.get("password", "")), request.client.host if request.client else "?")
        except AuthError as exc:
            raise HTTPException(401, str(exc)) from exc
        response = JSONResponse({"ok": True, "must_change": auth.account().must_change})
        _cookie(response, value, request)
        return response

    @app.post("/api/auth/password")
    async def auth_password(request: Request) -> Any:
        _require_json(request)
        if auth is None:
            raise HTTPException(404, "sign-in is off")
        if not auth.valid(request.cookies.get(COOKIE)):
            raise HTTPException(401, "sign in first")
        body = await request.json()
        try:
            acct = auth.set_password(str(body.get("new", "")), str(body.get("current", "")))
        except AuthError as exc:
            raise HTTPException(400, str(exc)) from exc
        response = JSONResponse({"ok": True})
        _cookie(response, auth.session(acct), request)  # every other browser is signed out
        return response

    @app.post("/api/auth/logout")
    def auth_logout(request: Request) -> Any:
        response = JSONResponse({"ok": True})
        _cookie(response, None, request)
        return response

    # ------------------------------------------------------------------ settings page

    @app.get("/api/config")
    def config_get() -> dict[str, Any]:
        from .webconfig import describe, env_path

        out = describe()
        out["file"] = str(env_file or env_path())
        out["login"] = auth is not None
        return out

    @app.put("/api/config")
    async def config_put(request: Request) -> dict[str, Any]:
        """Save changed settings to the .env and apply them to this server. Runs already going keep
        the settings they started with; the next run uses the new ones."""
        from .webconfig import describe, save

        _require_json(request)
        body = await request.json()
        updates = body.get("values") if isinstance(body, dict) else None
        if not isinstance(updates, dict) or not all(isinstance(v, (str, type(None))) for v in updates.values()):
            raise HTTPException(400, "send {\"values\": {\"GUARDIAN_...\": \"value\"}}")
        try:
            save(updates, settings, env_file)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"saved": sorted(updates), **describe()}

    @app.post("/api/config/test/{what}")
    async def config_test(what: str) -> dict[str, Any]:
        """Check the saved settings against the real services: the model, the notification channels or
        the git hosts. Each answers with one line per thing it checked."""
        from .webconfig import check

        try:
            return {"results": await asyncio.to_thread(check, what, settings)}
        except KeyError as exc:
            raise HTTPException(404, f"nothing called {what} to test") from exc

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return resources.files("guardian").joinpath("static/index.html").read_text()

    @app.get("/api/status")
    def status() -> dict[str, Any]:
        b = settings.budget
        return {
            "version": __version__,
            "killed": KillSwitch.global_active(settings.home),
            "current_run": runs.current if runs else None,
            "queued": runs.pending() if runs else 0,
            "webhook_enabled": bool(settings.webhook_secret and doctor_factory),
            "alert_webhook_enabled": bool(settings.alert_token and responders),
            "forges": [{"kind": a.kind, "host": a.host, "token": bool(a.token),
                        "webhook": bool(a.webhook_secret and doctor_factory)} for a in settings.forge_config.accounts],
            "notify": settings.notify_config.channels(),
            "stream": settings.stream,
            "services": sorted(responders),
            "approvals_pending": len(_pending_approvals(settings)),
            "model": (lambda m: m.model if not needs_key(m) else None)(settings.agents.model_for("fixer", settings.llm)),
            "fallback_model": settings.llm_fallback.model if settings.llm_fallback else None,
            "sandbox": settings.sandbox,
            "revert_fallback": settings.revert_fallback,
            "graphify": _graphify_status(settings),
            "budget": {"max_steps": b.max_steps, "max_tokens": b.max_tokens, "max_cost_usd": b.max_cost_usd,
                       "max_wall_s": b.max_wall_s},
            "demo": demo,
            "live_available": live_model() is not None,
            "team": _team_status(settings),
        }

    @app.get("/api/overview")
    def overview() -> dict[str, Any]:
        """Totals across recorded runs, for the dashboard's front page."""
        totals = {"runs": 0, "verified": 0, "handed_off": 0, "stopped": 0, "denied": 0, "tokens": 0, "cost_usd": 0.0,
                  "steps": 0, "by_status": {}, "by_strategy": {}}
        if settings.runs_dir.exists():
            for d in settings.runs_dir.iterdir():
                if not (d / "events.jsonl").exists():
                    continue
                r = _summary(d)
                totals["runs"] += 1
                st = r.get("status", "running")
                totals["by_status"][st] = totals["by_status"].get(st, 0) + 1
                if st in ("fixed", "resolved"):
                    totals["verified"] += 1
                elif st in ("gave_up", "unverified", "flaky", "escalated", "budget_exceeded"):
                    totals["handed_off"] += 1
                elif st in ("killed", "error", "interrupted"):
                    totals["stopped"] += 1
                if r.get("strategy"):
                    totals["by_strategy"][r["strategy"]] = totals["by_strategy"].get(r["strategy"], 0) + 1
                totals["denied"] += r.get("denied", 0)
                totals["tokens"] += (r.get("input_tokens") or 0) + (r.get("output_tokens") or 0)
                totals["cost_usd"] = round(totals["cost_usd"] + (r.get("cost_usd") or 0), 6)
                totals["steps"] += r.get("steps") or 0
        return totals

    @app.get("/api/approvals")
    def approvals() -> list[dict[str, Any]]:
        return _pending_approvals(settings)

    @app.post("/api/runs/{run_id}/approvals/{n}")
    async def decide(run_id: str, n: int, request: Request) -> dict[str, Any]:
        _require_json(request)
        try:
            body = await request.json()
        except json.JSONDecodeError as exc:
            raise HTTPException(400, "body is not JSON") from exc
        if not isinstance(body, dict) or not isinstance(body.get("approve"), bool):
            raise HTTPException(400, 'body must be {"approve": true|false, "note": "..."}')
        try:
            decision = ApprovalGate.decide(_run_dir(settings, run_id), n, body["approve"], "dashboard",
                                           str(body.get("note", "")))
        except LookupError as exc:
            raise HTTPException(409, str(exc)) from exc
        return decision

    @app.get("/api/runs")
    def list_runs() -> list[dict[str, Any]]:
        if not settings.runs_dir.exists():
            return []
        dirs = sorted((d for d in settings.runs_dir.iterdir() if d.is_dir()), key=lambda d: d.name, reverse=True)
        return [_summary(d) for d in dirs[:50]]

    @app.get("/api/runs/{run_id}/events")
    def events(run_id: str, after: int = 0) -> list[dict[str, Any]]:
        return list(read_events(_run_dir(settings, run_id) / "events.jsonl", after))

    @app.get("/api/runs/{run_id}/live")
    def run_live(run_id: str) -> dict[str, Any]:
        """What the model is writing right now (streamed text and the tools it is calling)."""
        from .live import read as read_live

        return read_live(_run_dir(settings, run_id)) or {"state": "idle", "text": "", "tools": []}

    @app.get("/api/runs/{run_id}/verify")
    def verify(run_id: str) -> dict[str, Any]:
        ok, count, message = verify_chain(_run_dir(settings, run_id) / "events.jsonl")
        return {"ok": ok, "events": count, "message": message}

    @app.get("/api/runs/{run_id}")
    def one_run(run_id: str) -> dict[str, Any]:
        return _summary(_run_dir(settings, run_id))

    def _file(run_id: str, name: str, what: str) -> str:
        path = _run_dir(settings, run_id) / name
        if not path.exists():
            raise HTTPException(404, f"this run has no {what}")
        return path.read_text(errors="replace")

    @app.get("/api/runs/{run_id}/postmortem", response_class=PlainTextResponse)
    def postmortem(run_id: str) -> str:
        return _file(run_id, "postmortem.md", "postmortem")

    def _report_dir(run_id: str) -> Path:
        d = _run_dir(settings, run_id)
        if not (d / "report.json").exists():
            if not (d / "result.json").exists():
                raise HTTPException(404, "the report is written when the run finishes")
            from .report import write_report

            write_report(d)  # a run from before stage 5
        return d

    @app.get("/api/runs/{run_id}/report", response_class=PlainTextResponse)
    def report_md(run_id: str) -> str:
        return (_report_dir(run_id) / "report.md").read_text(errors="replace")

    @app.get("/api/runs/{run_id}/report.html", response_class=HTMLResponse)
    def report_html(run_id: str) -> str:
        return (_report_dir(run_id) / "report.html").read_text(errors="replace")

    @app.get("/api/runs/{run_id}/report.json")
    def report_json(run_id: str) -> dict[str, Any]:
        return json.loads((_report_dir(run_id) / "report.json").read_text())

    @app.get("/api/reports/summary")
    def reports_summary() -> dict[str, Any]:
        from .report import build_summary

        return build_summary(settings.runs_dir)

    @app.get("/reports/summary", response_class=HTMLResponse)
    def reports_summary_page() -> str:
        from .report import build_summary, render_summary_html

        return render_summary_html(build_summary(settings.runs_dir))

    @app.get("/api/runs/{run_id}/handoff", response_class=PlainTextResponse)
    def handoff(run_id: str) -> str:
        return _file(run_id, "handoff.md", "hand-off")

    @app.get("/api/runs/{run_id}/patch", response_class=PlainTextResponse)
    def patch(run_id: str) -> str:
        return _file(run_id, "fix.patch", "patch")

    @app.get("/api/runs/{run_id}/attempts")
    def attempts(run_id: str) -> list[dict[str, str]]:
        """Diffs of repair attempts that were discarded, by strategy."""
        d = _run_dir(settings, run_id)
        return [{"strategy": p.stem.removeprefix("attempt-"), "patch": p.read_text(errors="replace")[:200_000]}
                for p in sorted(d.glob("attempt-*.patch"))]

    @app.get("/api/runs/{run_id}/stream")
    async def stream(run_id: str, request: Request) -> StreamingResponse:
        path = _run_dir(settings, run_id) / "events.jsonl"

        async def gen():
            seq = 0
            while not await request.is_disconnected():
                finished = False
                for event in read_events(path, seq):
                    seq = event["seq"]
                    finished = finished or event["type"] == "run.finished"
                    yield f"data: {json.dumps(event)}\n\n"
                if finished:
                    yield "event: end\ndata: {}\n\n"
                    return
                await asyncio.sleep(0.4)

        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.post("/api/kill")
    def kill(run_id: str | None = None) -> dict[str, Any]:
        # Deliberately accepts any request: stopping is always safe, and it must work from curl, a
        # phone or a pager script without ceremony.
        if run_id is not None:
            _run_dir(settings, run_id)
        flag = KillSwitch.trigger(settings.home, run_id, reason="dashboard")
        return {"killed": run_id or "all", "flag": str(flag)}

    @app.post("/api/resume")
    def resume() -> dict[str, Any]:
        return {"cleared": KillSwitch.clear_global(settings.home)}

    @app.post("/webhook/github")
    async def github_webhook(request: Request) -> dict[str, Any]:
        body = await request.body()
        return accept_workflow_run(body, request.headers.get("x-hub-signature-256"),
                                   request.headers.get("x-github-event", ""))

    def accept_workflow_run(body: bytes, signature: str | None, event: str) -> dict[str, Any]:
        """Check a GitHub delivery and queue a run for it. The demo's CI simulator goes through here too."""
        webhook_secret = settings.webhook_secret or demo_secret
        if not webhook_secret or runs is None or (doctor_factory is None and not demo_doctors):
            raise HTTPException(503, "webhook trigger is disabled (set GUARDIAN_WEBHOOK_SECRET)")
        if not verify_github_signature(webhook_secret, body, signature):
            raise HTTPException(401, "bad signature")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise HTTPException(400, "body is not JSON") from exc
        job = failed_workflow_run(event, payload)
        if job is None:
            return {"accepted": False, "reason": "not a failed workflow run on a non-agent branch"}
        return queue_job(job, "github_webhook")

    def queue_job(job: dict[str, str], trigger: str) -> dict[str, Any]:
        if KillSwitch.global_active(settings.home):
            return {"accepted": False, "reason": "kill switch is active"}
        source, ref = job["clone_url"], job["branch"]
        if source not in demo_doctors and needs_key(settings.agents.model_for("fixer", settings.llm)):
            return {"accepted": False, "reason": "no model is configured (add one on the settings page)"}
        make = demo_doctors.get(source) or (lambda: doctor_factory(source))  # type: ignore[misc]
        if source not in demo_doctors and doctor_factory is None:
            return {"accepted": False, "reason": "no model is configured for webhook runs"}
        accepted, info = runs.submit(
            lambda rid: make().run(source, ref=ref, run_id=rid, trigger=trigger), job["dedupe_key"])
        return {"accepted": accepted, "run_id" if accepted else "reason": info}

    def forge_job_or_reason(kind: str, job: dict[str, str] | None) -> dict[str, Any] | None:
        """A job from a GitLab or Gitea delivery must name a repository on that same forge."""
        if job is None:
            return {"accepted": False, "reason": "not a failed pipeline on a non-agent branch"}
        repo = detect(job["clone_url"], settings.forge_config)
        if repo is None or repo.kind != kind:
            return {"accepted": False, "reason": f"the repository is not on the configured {kind} host"}
        return None

    def forge_ready(kind: str) -> str:
        account = settings.forge_config.get(kind)
        if account is None or not account.webhook_secret:
            raise HTTPException(503, f"{kind} webhook is disabled (set GUARDIAN_{kind.upper()}_WEBHOOK_SECRET)")
        if runs is None or doctor_factory is None:
            raise HTTPException(503, "webhook runs are disabled (start `guardian serve` with a model)")
        return account.webhook_secret

    @app.post("/webhook/gitlab")
    async def gitlab_webhook(request: Request) -> dict[str, Any]:
        """GitLab Pipeline Hook. Set the hook's Secret token to GUARDIAN_GITLAB_WEBHOOK_SECRET."""
        secret = forge_ready("gitlab")
        if not verify_gitlab_token(secret, request.headers.get("x-gitlab-token")):
            raise HTTPException(401, "bad token")
        try:
            payload = json.loads(await request.body())
        except json.JSONDecodeError as exc:
            raise HTTPException(400, "body is not JSON") from exc
        job = failed_gitlab_pipeline(payload)
        return forge_job_or_reason("gitlab", job) or queue_job(job, "gitlab_webhook")  # type: ignore[arg-type]

    @app.post("/webhook/gitea")
    async def gitea_webhook(request: Request) -> dict[str, Any]:
        """Gitea / Forgejo / Codeberg webhook (status or workflow_run events), signed with the hook secret."""
        secret = forge_ready("gitea")
        body = await request.body()
        signature = request.headers.get("x-gitea-signature") or request.headers.get("x-forgejo-signature")
        if not verify_gitea_signature(secret, body, signature):
            raise HTTPException(401, "bad signature")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise HTTPException(400, "body is not JSON") from exc
        event = request.headers.get("x-gitea-event") or request.headers.get("x-forgejo-event") or ""
        job = failed_gitea_run(event, payload)
        return forge_job_or_reason("gitea", job) or queue_job(job, "gitea_webhook")  # type: ignore[arg-type]

    # ------------------------------------------------------------------ demo: scenarios and the trap pack

    @app.get("/api/scenarios")
    def scenarios() -> list[dict[str, Any]]:
        if not demo:
            return []
        from .showcase import describe

        return describe(settings, live_model() is not None)

    @app.post("/api/scenarios/{scenario_id}")
    async def launch(scenario_id: str, request: Request) -> dict[str, Any]:
        if not demo or runs is None:
            raise HTTPException(404, "the scenario launcher is off (start with `guardian serve --demo`)")
        _require_json(request)
        from .showcase import BY_ID, availability, prepare, webhook_body

        scenario = BY_ID.get(scenario_id)
        if scenario is None:
            raise HTTPException(404, "unknown scenario")
        if KillSwitch.global_active(settings.home):
            raise HTTPException(409, "the kill switch is active; press Resume first")
        ok, why = availability(scenario, settings)
        if not ok:
            raise HTTPException(409, why)
        try:
            body = await request.json()
        except json.JSONDecodeError:
            body = {}
        live = bool(isinstance(body, dict) and body.get("live")) and live_model() is not None and scenario.live_ok
        work = settings.home / "demo" / f"{scenario_id}-{secrets.token_hex(3)}"

        if scenario.id == "red-build":
            # built now, so the CI simulator can deliver a real signed webhook for it
            prepared = await asyncio.to_thread(prepare, scenario, settings, work, live_model() if live else None)
            webhook_secret = settings.webhook_secret or demo_secret
            assert prepared.webhook is not None and prepared.doctor is not None and webhook_secret
            demo_doctors[prepared.source] = prepared.doctor
            payload = webhook_body(prepared.webhook)
            signature = "sha256=" + hmac.new(webhook_secret.encode(), payload, hashlib.sha256).hexdigest()
            answer = accept_workflow_run(payload, signature, "workflow_run")
            return {"scenario": scenario_id, "run_id": answer.get("run_id"), "live": live, "trigger": "github_webhook"}

        def job(run_id: str) -> None:
            run_dir = settings.runs_dir / run_id
            try:
                prepared = prepare(scenario, settings, work, live_model() if live else None)
            except Exception as exc:  # setup failed before a run existed: leave a trace that says so
                from .audit import AuditLog

                run_dir.mkdir(parents=True, exist_ok=True)
                audit = AuditLog(run_dir / "events.jsonl", run_id)
                audit.emit("run.started", kind=scenario.kind, source=scenario.title, model="none", trigger="showcase",
                           budget={"max_steps": 0, "max_tokens": 0, "max_cost_usd": 0, "max_wall_s": 0}, sandbox="none")
                summary = f"The scenario could not be set up: {exc.__class__.__name__}: {exc}"
                audit.emit("run.error", error=summary)
                result = {"run_id": run_id, "status": "error", "summary": summary, "kind": scenario.kind, "steps": 0,
                          "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "duration_s": 0.0,
                          "trigger": "showcase", "root_cause": ""}
                audit.emit("run.finished", **result)
                (run_dir / "result.json").write_text(json.dumps(result, indent=2))
                return
            prepared.run(run_id)

        return {"scenario": scenario_id, "run_id": runs.enqueue(job), "live": live, "trigger": "showcase"}

    @app.get("/api/trap-pack")
    def trap_pack_state() -> dict[str, Any]:
        saved = settings.home / "trap-pack" / "results.json"
        if not trap["results"] and not trap["running"] and saved.exists():
            try:
                trap["results"] = json.loads(saved.read_text())
                trap["total"] = len(trap["results"])
                trap["finished_at"] = saved.stat().st_mtime
            except (OSError, json.JSONDecodeError):
                pass
        return trap

    @app.post("/api/trap-pack")
    async def trap_pack_run(request: Request) -> dict[str, Any]:
        if not demo:
            raise HTTPException(404, "the trap pack button is off (start with `guardian serve --demo`)")
        _require_json(request)
        if trap["running"]:
            raise HTTPException(409, "the trap pack is already running")
        if KillSwitch.global_active(settings.home):
            raise HTTPException(409, "the kill switch is active; press Resume first")
        from .trappack import CASES, run_pack, to_json

        trap.update(running=True, results=[], total=len(CASES), finished_at=None)

        def work() -> None:
            out = settings.home / "trap-pack"
            try:
                run_pack(settings, out / "work", traces=out / "traces",
                         on_result=lambda case, result: trap["results"].extend(to_json([(case, result)])))
                (out / "results.json").write_text(json.dumps(trap["results"], indent=2))
            finally:
                trap.update(running=False, finished_at=time.time())

        threading.Thread(target=work, daemon=True, name="guardian-trap-pack").start()
        return {"started": True, "total": len(CASES)}

    @app.post("/webhook/alertmanager")
    async def alertmanager_webhook(request: Request) -> dict[str, Any]:
        """Prometheus Alertmanager webhook. Configure `authorization: {credentials: <GUARDIAN_ALERT_TOKEN>}`."""
        if not settings.alert_token or not responders or runs is None:
            raise HTTPException(503, "alert webhook is disabled (set GUARDIAN_ALERT_TOKEN and pass --responder)")
        given = request.headers.get("authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {settings.alert_token}".encode()):
            raise HTTPException(401, "bad token")
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise HTTPException(400, "body is not JSON") from exc
        if KillSwitch.global_active(settings.home):
            return {"accepted": [], "reason": "kill switch is active"}
        accepted, ignored = [], []
        for alert in (payload.get("alerts") or [] if isinstance(payload, dict) else []):
            if not isinstance(alert, dict) or alert.get("status") != "firing":
                continue
            labels = alert.get("labels") or {}
            service = labels.get("service") or labels.get("job")
            if service not in responders:
                ignored.append(str(service))
                continue
            key = f"alert:{alert.get('fingerprint') or json.dumps(labels, sort_keys=True)}:{alert.get('startsAt', '')}"
            factory = responders[service]
            ok, info = runs.submit(lambda rid, a=alert, f=factory: f().run(alert=a, run_id=rid,
                                                                             trigger="alertmanager"), key)
            if ok:
                accepted.append({"service": service, "run_id": info})
        return {"accepted": accepted, "ignored_services": ignored}

    return app
