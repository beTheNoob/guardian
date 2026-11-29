"""First Responder: answers a production alert.

Guardian probes the service itself, gathers logs, metrics and the deploy history, and lets the model
diagnose. The model can only pick from the runbook actions the service owner configured in
responder.toml. Safe actions run at once; gated actions wait for a human to approve them; anything
else does not exist. After every action Guardian probes the service again, and an incident is only
resolved when Guardian's own probes see it healthy for several rounds in a row. When a release was
rolled back, the commit behind it is handed to the build fixer, and a postmortem is written from
the trace.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import tomllib
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from . import prompts
from .approvals import ApprovalGate, Decision  # noqa: F401  (re-exported for older imports)
from .audit import AuditLog, read_events
from .config import Settings
from .doctor import (MAX_NUDGES, BudgetExceeded, BuildDoctor, Meter, RunResult, Status, complete_with_kill,
                     new_run_id)
from .killswitch import Killed, KillSwitch
from .llm import LLMClient, LLMError, is_scripted
from .policy import PolicyViolation, Tier
from .sandbox import CommandResult, _collect, _supervise, truncate
from .tools import STR, ToolSpec, _obj
from .workspace import GitError, Workspace

ACTION_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
SHA = re.compile(r"^[0-9a-f]{7,40}$")
TIERS = ("safe", "gated")
SCRUBBED_ENV = ("GUARDIAN_", "GITHUB_TOKEN", "GH_TOKEN")
MAX_LOG_LINES = 300


class ConfigError(ValueError):
    pass


# --------------------------------------------------------------------------------------- config


@dataclass(frozen=True)
class Action:
    name: str
    tier: str
    description: str
    command: tuple[str, ...]
    target: str | None = None  # "deploy": the action takes a sha from the deploy history
    max_runs: int = 1
    timeout_s: int = 180


@dataclass(frozen=True)
class ServiceConfig:
    """What the service owner commits as responder.toml. Read once, before the agent runs."""

    name: str
    probe_urls: tuple[str, ...]
    actions: dict[str, Action]
    deploys_command: tuple[str, ...] | None = None
    logs_command: tuple[str, ...] | None = None
    metrics_url: str | None = None
    repo: Path | None = None
    error_threshold: float = 0.0
    probe_timeout_s: float = 3.0
    probe_interval_s: float = 2.0
    recovery_rounds: int = 3
    recovery_timeout_s: float = 60.0
    approval_timeout_s: float = 1800.0
    hand_off_fix: bool = True

    KEYS = {"name", "probe_urls", "actions", "deploys_command", "logs_command", "metrics_url", "repo",
            "error_threshold", "probe_timeout_s", "probe_interval_s", "recovery_rounds", "recovery_timeout_s",
            "approval_timeout_s", "hand_off_fix"}
    ACTION_KEYS = {"tier", "description", "command", "target", "max_runs", "timeout_s"}

    @classmethod
    def load(cls, path: Path) -> "ServiceConfig":
        try:
            data = tomllib.loads(path.read_text())
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ConfigError(f"cannot read {path}: {exc}") from exc
        return cls.from_dict(data, base=path.parent)

    @classmethod
    def from_dict(cls, data: dict[str, Any], base: Path = Path(".")) -> "ServiceConfig":
        unknown = set(data) - cls.KEYS
        if unknown:
            raise ConfigError(f"unknown keys: {sorted(unknown)}")
        name = data.get("name")
        if not isinstance(name, str) or not name:
            raise ConfigError("name is required")
        urls = data.get("probe_urls")
        if not isinstance(urls, list) or not urls or not all(
                isinstance(u, str) and u.startswith(("http://", "https://")) for u in urls):
            raise ConfigError("probe_urls must be a non-empty list of http(s) URLs")
        actions = {}
        for action_name, spec in (data.get("actions") or {}).items():
            actions[action_name] = _action(action_name, spec)
        repo = data.get("repo")
        threshold = float(data.get("error_threshold", 0.0))
        if not 0 <= threshold < 1:
            raise ConfigError("error_threshold must be at least 0 and below 1")
        cfg = cls(
            name=name,
            probe_urls=tuple(urls),
            actions=actions,
            deploys_command=_argv(data, "deploys_command"),
            logs_command=_argv(data, "logs_command"),
            metrics_url=data.get("metrics_url"),
            repo=(base / repo).resolve() if repo else None,
            error_threshold=threshold,
            probe_timeout_s=float(data.get("probe_timeout_s", 3.0)),
            probe_interval_s=float(data.get("probe_interval_s", 2.0)),
            recovery_rounds=int(data.get("recovery_rounds", 3)),
            recovery_timeout_s=float(data.get("recovery_timeout_s", 60.0)),
            approval_timeout_s=float(data.get("approval_timeout_s", 1800.0)),
            hand_off_fix=bool(data.get("hand_off_fix", True)),
        )
        if cfg.recovery_rounds < 1:
            raise ConfigError("recovery_rounds must be at least 1")
        if any(a.target == "deploy" for a in actions.values()) and not cfg.deploys_command:
            raise ConfigError("an action with target = \"deploy\" needs deploys_command")
        return cfg


def _argv(data: dict[str, Any], key: str) -> tuple[str, ...] | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{key} must be a non-empty list of strings (argv; no shell)")
    return tuple(value)


def _action(name: str, spec: Any) -> Action:
    if not ACTION_NAME.match(name):
        raise ConfigError(f"action name {name!r} must be lowercase letters, digits and underscores")
    if not isinstance(spec, dict):
        raise ConfigError(f"action {name} must be a table")
    unknown = set(spec) - ServiceConfig.ACTION_KEYS
    if unknown:
        raise ConfigError(f"action {name} has unknown keys: {sorted(unknown)}")
    tier = spec.get("tier")
    if tier not in TIERS:
        raise ConfigError(f"action {name}: tier must be one of {TIERS}")
    command = _argv(spec, "command")
    if command is None:
        raise ConfigError(f"action {name}: command is required")
    target = spec.get("target")
    if target not in (None, "deploy"):
        raise ConfigError(f"action {name}: target must be \"deploy\" or absent")
    uses_target = any("{target}" in part for part in command)
    if uses_target != (target is not None):
        raise ConfigError(f"action {name}: use {{target}} in the command exactly when target is set")
    for part in command:
        if re.search(r"\{(?!target\})", part):
            raise ConfigError(f"action {name}: the only placeholder allowed is {{target}}")
    return Action(name=name, tier=tier, description=str(spec.get("description", "")), command=command,
                  target=target, max_runs=int(spec.get("max_runs", 2 if tier == "safe" else 1)),
                  timeout_s=int(spec.get("timeout_s", 180)))


# --------------------------------------------------------------------------------------- probing


@dataclass
class ProbeRound:
    checks: list[dict[str, Any]]
    error_rate: float
    healthy: bool
    at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def describe(self) -> str:
        lines = [f"error rate {self.error_rate:.0%} ({'healthy' if self.healthy else 'UNHEALTHY'})"]
        for c in self.checks:
            outcome = f"HTTP {c['status']}" if c["status"] is not None else c["error"]
            lines.append(f"  {c['url']} -> {outcome} in {c['ms']}ms")
        return "\n".join(lines)


def _is_loopback(url: str) -> bool:
    host = httpx.URL(url).host
    return host in ("127.0.0.1", "localhost", "::1")


class Prober:
    """Guardian's own view of the service: it does not rely on the model or on the alert being right."""

    def __init__(self, service: ServiceConfig, transport: httpx.BaseTransport | None = None):
        self.service = service
        self.transport = transport

    def _client(self, url: str) -> httpx.Client:
        # Proxies from the environment are for the outside world; a loopback service is never behind one.
        return httpx.Client(timeout=self.service.probe_timeout_s, transport=self.transport,
                            trust_env=not _is_loopback(url))

    def round(self) -> ProbeRound:
        checks = []
        for url in self.service.probe_urls:
            started = time.monotonic()
            status, error = None, ""
            try:
                with self._client(url) as client:
                    status = client.get(url, headers={"User-Agent": "guardian-probe"}).status_code
            except httpx.HTTPError as exc:
                error = f"{exc.__class__.__name__}: {exc}"[:200]
            checks.append({"url": url, "status": status, "ok": status is not None and status < 500,
                           "ms": int((time.monotonic() - started) * 1000), "error": error})
        failed = sum(1 for c in checks if not c["ok"])
        rate = failed / len(checks)
        return ProbeRound(checks, round(rate, 3), rate <= self.service.error_threshold)

    def metrics(self) -> str:
        url = self.service.metrics_url
        if not url:
            return "No metrics_url is configured for this service."
        try:
            with self._client(url) as client:
                response = client.get(url)
            return f"HTTP {response.status_code}\n{truncate(response.text, 6000)}"
        except httpx.HTTPError as exc:
            return f"metrics endpoint unreachable: {exc.__class__.__name__}: {exc}"


# --------------------------------------------------------------------------------------- commands


def run_argv(argv: list[str], timeout_s: int, kill: KillSwitch) -> CommandResult:
    """Run an operator-configured command (argv, no shell), with Guardian's credentials removed."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(SCRUBBED_ENV)}
    started = time.monotonic()
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                errors="replace", env=env)
    except OSError as exc:
        return CommandResult(127, f"could not start {argv[0]}: {exc}", 0.0)
    chunks: list[str] = []
    reader = threading.Thread(target=_collect, args=(proc, chunks), daemon=True)
    reader.start()

    def stop() -> None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    timed_out, killed = _supervise(proc, kill, timeout_s, stop)
    reader.join(timeout=5)
    return CommandResult(proc.returncode if proc.returncode is not None else -1, truncate("".join(chunks)),
                         round(time.monotonic() - started, 2), timed_out, killed)


# --------------------------------------------------------------------------------------- approvals


# ApprovalGate and Decision live in approvals.py, shared with the build doctor's human gates.


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


# --------------------------------------------------------------------------------------- tools


T_TARGET = {"type": "string", "description": "A deployed sha from list_deploys, or 'previous'."}

TOOL_SPECS = [
    ToolSpec("check_service", "Probe the service now and report each check's status and latency.", _obj({}, []),
             Tier.READ),
    ToolSpec("get_logs", f"Recent service logs, optionally filtered by a regular expression. At most "
             f"{MAX_LOG_LINES} lines.", _obj({"grep": STR, "lines": {"type": "integer"}}, []), Tier.READ),
    ToolSpec("get_metrics", "The service's metrics endpoint, as text.", _obj({}, []), Tier.READ),
    ToolSpec("list_deploys", "Deploy history, oldest first; the last entry is running now.", _obj({}, []), Tier.READ),
    ToolSpec("show_commit", "Show a commit of the service's repository with its diff. ref: a sha or HEAD~N.",
             _obj({"ref": STR}, ["ref"]), Tier.READ),
    ToolSpec("run_action", "Run one of the configured runbook actions. Safe actions run now; gated actions wait "
             "for human approval. Guardian probes the service afterwards and reports whether it recovered.",
             _obj({"name": STR, "target": T_TARGET, "reason": STR}, ["name", "reason"]), Tier.EXTERNAL),
    ToolSpec("resolve", "Finish: the service is healthy again. Guardian verifies recovery before accepting.",
             _obj({"root_cause": STR, "summary": STR, "suspected_commit": STR}, ["root_cause", "summary"]),
             Tier.READ),
    ToolSpec("escalate", "Stop and hand the incident to a human, with what you found and what they should do.",
             _obj({"reason": STR}, ["reason"]), Tier.READ),
]


@dataclass
class Incident:
    id: str
    dir: Path
    audit: AuditLog
    kill: KillSwitch
    meter: Meter
    result: RunResult
    gate: ApprovalGate
    history: list[dict[str, Any]] = field(default_factory=list)
    runs: dict[str, int] = field(default_factory=dict)
    rolled_back_from: dict[str, Any] | None = None
    suspected_commit: str = ""


class IncidentResponder:
    kind = "incident"

    def __init__(
        self,
        settings: Settings,
        llm: LLMClient,
        service: ServiceConfig,
        notifier: Any = None,  # notify.Notifier, or a stage 4 SlackNotifier
        fix_doctor: Callable[[], BuildDoctor] | None = None,
        prober: Prober | None = None,
        reporter: LLMClient | None = None,
    ):
        self.settings = settings
        self.llm = llm
        self.service = service
        self.notifier = notifier
        self.fix_doctor = fix_doctor
        self.prober = prober or Prober(service)
        self.reporter = reporter  # the team's reporter agent, for the summary at the top of the report
        m = settings.agents.model_for("reporter", settings.llm)
        self.reporter_prices = ((0.0, 0.0) if is_scripted(reporter) and m.price_source != "configured"
                                else (m.price_in_per_mtok, m.price_out_per_mtok))

    # ------------------------------------------------------------------ lifecycle

    def run(self, alert: dict[str, Any] | None = None, run_id: str | None = None,
            trigger: str = "manual") -> RunResult:
        from .live import watched

        run_id = run_id or new_run_id()
        run_dir = self.settings.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        return watched(run_dir, self.settings.secrets(), lambda: self._run(alert, run_id, trigger))

    def _run(self, alert: dict[str, Any] | None, run_id: str, trigger: str) -> RunResult:
        run_dir = self.settings.runs_dir / run_id
        (run_dir / "pid").write_text(str(os.getpid()))
        b = self.settings.budget
        inc = Incident(
            id=run_id, dir=run_dir,
            audit=AuditLog(run_dir / "events.jsonl", run_id, secrets=self.settings.secrets()),
            kill=KillSwitch(self.settings.home, run_id),
            meter=Meter(b.max_steps, b.max_tokens, b.max_cost_usd, b.max_wall_s,
                        self.settings.llm.price_in_per_mtok, self.settings.llm.price_out_per_mtok),
            result=RunResult(run_id=run_id, status=Status.ERROR, kind=self.kind, trigger=trigger),
            gate=ApprovalGate(run_dir),
        )
        audit, result = inc.audit, inc.result
        alert = alert or {"labels": {"alertname": "manual", "service": self.service.name},
                          "annotations": {"summary": "Incident opened by hand"}}
        result.team = {"incident": self.llm.model, **({"reporter": self.reporter.model} if self.reporter else {})}
        audit.emit("run.started", kind=self.kind, source=self.service.name, model=self.llm.model, budget=asdict(b),
                   pricing=({"source": "scripted", "in_per_mtok": 0.0, "out_per_mtok": 0.0} if is_scripted(self.llm) and self.settings.llm.price_source != "configured" else {"source": self.settings.llm.price_source, "in_per_mtok": self.settings.llm.price_in_per_mtok, "out_per_mtok": self.settings.llm.price_out_per_mtok}),
                   trigger=trigger, team=result.team,
                   sandbox="none: runbook commands run on the host", actions={
                       a.name: {"tier": a.tier, "command": list(a.command)} for a in self.service.actions.values()})
        audit.emit("alert.received", alert=alert)
        if hasattr(self.llm, "on_failover"):
            self.llm.on_failover = lambda why, model: audit.emit("llm.failover", reason=why, model=model)
        try:
            inc.kill.check()
            self._body(inc, alert)
        except Killed:
            result.status = Status.KILLED
            result.summary = "Stopped by the kill switch. No further actions were taken."
            audit.emit("run.killed")
        except BudgetExceeded as exc:
            result.status = Status.ESCALATED
            result.summary = f"Escalated: {exc}. The service may still be unhealthy; a human needs to take over."
            audit.emit("budget.exceeded", reason=str(exc))
        except (LLMError, GitError) as exc:
            result.status = Status.ESCALATED
            result.summary = f"Escalated after an error: {exc}"
            audit.emit("run.error", error=f"{exc.__class__.__name__}: {exc}")
        except Exception as exc:
            result.status = Status.ERROR
            result.summary = f"Stopped on unexpected error: {exc.__class__.__name__}: {exc}"
            audit.emit("run.error", error=f"{exc.__class__.__name__}: {exc}", unexpected=True)

        from .report import close_run, tally

        tally(result, inc.meter)
        try:
            path = run_dir / "postmortem.md"
            path.write_text(write_postmortem(self.service, inc, list(read_events(run_dir / "events.jsonl"))))
            result.postmortem_path = str(path)
            audit.emit("postmortem.written", path=str(path))
        except Exception as exc:  # the postmortem is a convenience; never lose the result over it
            audit.emit("run.error", error=f"postmortem: {exc.__class__.__name__}: {exc}", unexpected=True)
        from .notify import announce_finished

        result.tickets = announce_finished(
            self.notifier, audit, result.to_dict(), self.service.name,
            f"Guardian incident {run_id} ({self.service.name}): {result.status.value}.\n{result.summary}"[:2000])
        close_run(run_dir, audit, result, inc.meter, self.reporter, inc.kill, self.reporter_prices)
        return result

    def _body(self, inc: Incident, alert: dict[str, Any]) -> None:
        audit, result = inc.audit, inc.result
        audit.emit("phase", name="triage")
        first = self._probe(inc, "triage")
        if first.healthy:
            time.sleep(self.service.probe_interval_s)
            second = self._probe(inc, "triage")
            if second.healthy:
                result.status = Status.NOT_REPRODUCED
                result.summary = (f"{self.service.name} passed Guardian's probes twice, so the alert did not reproduce. "
                                  "No action was taken.")
                return
            first = second

        audit.emit("phase", name="evidence")
        inc.history = self._deploys(inc)
        logs = self._logs(inc, None, 120)
        audit.emit("evidence.logs", lines=len(logs.splitlines()), output=truncate(logs, 4000))
        task = prompts.incident_task(
            self.service.name, json.dumps(alert, indent=1)[:3000], first.describe(),
            _format_history(inc.history), truncate(logs, 8000), self._describe_actions())
        if self._respond(inc, task):
            self._hand_off(inc)

    # ------------------------------------------------------------------ the model loop

    def _respond(self, inc: Incident, task: str) -> bool:
        audit, meter, result = inc.audit, inc.meter, inc.result
        audit.emit("phase", name="diagnose_and_mitigate")
        messages: list[dict[str, Any]] = [{"role": "system", "content": prompts.INCIDENT_SYSTEM},
                                          {"role": "user", "content": task}]
        tools = [spec.as_openai() for spec in TOOL_SPECS]
        rejected = nudges = 0
        while True:
            inc.kill.check()
            meter.check()
            meter.steps += 1
            audit.emit("step.started", step=meter.steps)
            response = complete_with_kill(self.llm, messages, tools, inc.kill, "incident")
            free = is_scripted(self.llm) and self.settings.llm.price_source != "configured"
            meter.add(response, role="incident", model=self.llm.model,
                      price_in=0.0 if free else None, price_out=0.0 if free else None)
            if response.rejected:
                audit.emit("llm.rejected", step=meter.steps, reason=response.rejected)
            else:
                audit.emit("llm.response", step=meter.steps, role="incident", model=self.llm.model, content=response.content,
                           tool_calls=[{"name": t.name, "arguments": t.arguments} for t in response.tool_calls],
                           input_tokens=response.input_tokens, output_tokens=response.output_tokens,
                           cost_usd_total=meter.cost_usd)
                messages.append(response.as_message())
            if not response.tool_calls:
                nudges += 1
                if nudges > MAX_NUDGES:
                    result.status = Status.ESCALATED
                    result.summary = ("The model kept sending invalid tool calls; a human needs to take over."
                                      if response.rejected else
                                      "The model stopped calling tools; a human needs to take over.")
                    return False
                messages.append({"role": "user", "content":
                                 prompts.rejected_tool_call(response.rejected, "resolve or escalate")
                                 if response.rejected else
                                 prompts.NUDGE_TOOL_CALL.replace("finish or give_up", "resolve or escalate")})
                continue
            for call in response.tool_calls:
                inc.kill.check()
                args = call.arguments if isinstance(call.arguments, dict) else {}
                audit.emit("tool.call", step=meter.steps, tool=call.name, arguments=call.arguments)
                if call.name == "escalate":
                    result.status = Status.ESCALATED
                    result.summary = str(args.get("reason") or "The agent escalated without a reason.")
                    audit.emit("decision", decision="escalate", reason=result.summary)
                    return False
                if call.name == "resolve":
                    audit.emit("phase", name="verify")
                    ok, reason, last = self._await_recovery(inc, "verify")
                    audit.emit("verify.result", ok=ok, reason=reason)
                    if ok:
                        result.status = Status.RESOLVED
                        result.root_cause = str(args.get("root_cause", ""))
                        result.summary = str(args.get("summary", ""))
                        inc.suspected_commit = str(args.get("suspected_commit", ""))
                        return True
                    rejected += 1
                    if rejected >= self.settings.budget.max_verify_attempts:
                        result.status = Status.ESCALATED
                        result.summary = f"The service never recovered ({reason}). A human needs to take over."
                        return False
                    messages.append({"role": "tool", "tool_call_id": call.id,
                                     "content": prompts.recovery_failed(reason, last.describe())})
                    continue
                output = self._tool(inc, call.name, args)
                messages.append({"role": "tool", "tool_call_id": call.id,
                                 "content": prompts.wrap_tool_output(call.name, output)})

    def _tool(self, inc: Incident, name: str, args: dict[str, Any]) -> str:
        step = inc.meter.steps
        try:
            if name == "check_service":
                output = self._probe(inc, "check").describe()
            elif name == "get_logs":
                output = self._logs(inc, args.get("grep"), args.get("lines", 100))
            elif name == "get_metrics":
                output = self.prober.metrics()
            elif name == "list_deploys":
                inc.history = self._deploys(inc)
                output = _format_history(inc.history)
            elif name == "show_commit":
                output = self._show_commit(str(args.get("ref", "")))
            elif name == "run_action":
                output = self._run_action(inc, args)
            else:
                raise PolicyViolation("tool.unknown", f"there is no tool named {name!r}")
        except PolicyViolation as exc:
            inc.audit.emit("policy.denied", step=step, tool=name, rule=exc.rule, detail=exc.detail)
            return f"DENIED by policy ({exc.rule}): {exc.detail}"
        except (ValueError, GitError) as exc:
            inc.audit.emit("tool.result", step=step, tool=name, ok=False, output=str(exc))
            return f"ERROR: {exc}"
        if name != "run_action":
            inc.audit.emit("tool.result", step=step, tool=name, ok=True, output=truncate(output, 4000))
        return output

    # ------------------------------------------------------------------ evidence

    def _probe(self, inc: Incident, phase: str) -> ProbeRound:
        r = self.prober.round()
        inc.audit.emit("probe.result", phase=phase, healthy=r.healthy, error_rate=r.error_rate, checks=r.checks)
        return r

    def _deploys(self, inc: Incident) -> list[dict[str, Any]]:
        if not self.service.deploys_command:
            return []
        out = run_argv(list(self.service.deploys_command), 60, inc.kill)
        if out.killed:
            raise Killed("stop requested while reading the deploy history")
        history = []
        if out.ok:
            for line in out.output.splitlines():
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict) and SHA.match(str(item.get("sha", ""))):
                    history.append({"sha": item["sha"], "subject": str(item.get("subject", ""))[:200],
                                    "deployed_at": str(item.get("deployed_at", ""))})
        inc.audit.emit("deploys.listed", ok=out.ok, deploys=history[-10:],
                       error="" if out.ok else truncate(out.output, 1000))
        return history

    def _logs(self, inc: Incident, grep: Any, lines: Any) -> str:
        if not self.service.logs_command:
            return "No logs_command is configured for this service."
        try:
            n = max(1, min(int(lines), MAX_LOG_LINES))
        except (TypeError, ValueError):
            n = 100
        pattern = None
        if grep:
            if not isinstance(grep, str) or len(grep) > 200:
                raise ValueError("grep must be a regular expression of at most 200 characters")
            try:
                pattern = re.compile(grep)
            except re.error as exc:
                raise ValueError(f"bad regular expression: {exc}") from exc
        out = run_argv(list(self.service.logs_command), 60, inc.kill)
        if out.killed:
            raise Killed("stop requested while reading logs")
        text = out.output.splitlines()
        if pattern:
            text = [line for line in text if pattern.search(line)]
        body = "\n".join(text[-n:]) or "(no matching log lines)"
        return body if out.ok else f"logs command failed (exit {out.exit_code}):\n{body}"

    def _show_commit(self, ref: str) -> str:
        if not self.service.repo:
            raise ValueError("no repository is configured for this service")
        return truncate(Workspace(self.service.repo).show(ref), 8000)

    def _describe_actions(self) -> str:
        if not self.service.actions:
            return "(none: this service has no runbook actions, so escalate once you know the cause)"
        lines = []
        for a in self.service.actions.values():
            needs = " Requires target: a deployed sha or 'previous'." if a.target else ""
            approval = "runs immediately" if a.tier == "safe" else "waits for human approval"
            lines.append(f"- {a.name} ({a.tier}, {approval}, at most {a.max_runs}x): {a.description}{needs}")
        return "\n".join(lines)

    # ------------------------------------------------------------------ actions

    def _resolve_target(self, inc: Incident, action: Action, target: Any) -> str | None:
        if action.target is None:
            if target not in (None, ""):
                raise PolicyViolation("action.target_unexpected", f"{action.name} takes no target")
            return None
        if not target:
            raise PolicyViolation("action.target_required", f"{action.name} needs a target")
        inc.history = self._deploys(inc)
        if len(inc.history) < 2:
            raise PolicyViolation("action.target_unknown", "the deploy history has no earlier release")
        current = inc.history[-1]["sha"]
        target = str(target).strip().lower()
        if target == "previous":
            earlier = [d for d in inc.history if d["sha"] != current]
            return earlier[-1]["sha"]
        if not SHA.match(target):
            raise PolicyViolation("action.target_invalid", "target must be a hex sha or 'previous'")
        matches = {d["sha"] for d in inc.history if d["sha"].startswith(target)}
        if len(matches) != 1:
            raise PolicyViolation("action.target_unknown", f"{target} is not exactly one release in the deploy history")
        sha = matches.pop()
        if sha == current:
            raise PolicyViolation("action.target_current", f"{sha[:7]} is the release running now")
        return sha

    def _run_action(self, inc: Incident, args: dict[str, Any]) -> str:
        audit, step = inc.audit, inc.meter.steps
        name = str(args.get("name", ""))
        reason = str(args.get("reason", "")).strip()[:1000]
        action = self.service.actions.get(name)
        if action is None:
            raise PolicyViolation("action.unknown", f"{name!r} is not a configured action; available: "
                                  f"{', '.join(self.service.actions) or 'none'}")
        if inc.runs.get(name, 0) >= action.max_runs:
            raise PolicyViolation("action.limit", f"{name} already ran {action.max_runs} time(s) in this incident")
        if not reason:
            raise PolicyViolation("action.reason_required", "give a reason for the action")
        target = self._resolve_target(inc, action, args.get("target"))
        argv = [part.replace("{target}", target or "") for part in action.command]
        current = inc.history[-1] if inc.history else None

        if action.tier == "gated":
            n = inc.gate.request(action=name, target=target, reason=reason, command=argv, service=self.service.name)
            audit.emit("approval.requested", step=step, id=n, action=name, target=target, reason=reason, command=argv)
            from .notify import announce_approval

            announce_approval(self.notifier, audit, inc.id, f"{name}{' to ' + target[:7] if target else ''}", reason,
                              "action", self.service.name,
                              f"Guardian needs approval for incident {inc.id} ({self.service.name}): "
                              f"{name}{' to ' + target[:7] if target else ''}.\nReason: {reason}\n"
                              f"Approve with `guardian approve {inc.id}` or on the dashboard.")
            waited = time.monotonic()
            decision = inc.gate.wait(n, inc.kill, self.service.approval_timeout_s)
            inc.meter.started += time.monotonic() - waited  # waiting for a human does not use the agent's time budget
            if decision is None:
                audit.emit("approval.decided", id=n, approved=False, by="timeout",
                           note=f"no answer within {int(self.service.approval_timeout_s)}s")
                return (f"No human answered the approval request within {int(self.service.approval_timeout_s)}s. "
                        f"{name} was not run. Escalate.")
            audit.emit("approval.decided", id=n, approved=decision.approved, by=decision.by, note=decision.note)
            if not decision.approved:
                return f"A human DENIED {name} ({decision.by}): {decision.note or 'no note'}. It was not run."

        inc.runs[name] = inc.runs.get(name, 0) + 1
        audit.emit("action.started", step=step, action=name, tier=action.tier, target=target, command=argv)
        out = run_argv(argv, action.timeout_s, inc.kill)
        audit.emit("action.finished", step=step, action=name, ok=out.ok, exit_code=out.exit_code,
                   timed_out=out.timed_out, duration_s=out.duration_s, output=truncate(out.output, 3000))
        if out.killed:
            raise Killed("stop requested during an action")
        if out.ok and action.target == "deploy" and current and target:
            inc.rolled_back_from = current
        recovered, reason, last = self._await_recovery(inc, f"after_{name}")
        audit.emit("action.verified", action=name, recovered=recovered, reason=reason, error_rate=last.error_rate)
        status = "succeeded" if out.ok else f"FAILED (exit {out.exit_code})"
        return (f"{name} {status} in {out.duration_s}s.\n{truncate(out.output, 1500)}\n\n"
                f"Guardian's check afterwards: {'RECOVERED' if recovered else 'NOT recovered'}: {reason}\n"
                f"{last.describe()}")

    def _await_recovery(self, inc: Incident, phase: str) -> tuple[bool, str, ProbeRound]:
        """Healthy for `recovery_rounds` consecutive probe rounds, within `recovery_timeout_s`."""
        s = self.service
        deadline = time.monotonic() + s.recovery_timeout_s
        streak = 0
        while True:
            inc.kill.check()
            last = self._probe(inc, phase)
            streak = streak + 1 if last.healthy else 0
            if streak >= s.recovery_rounds:
                return True, f"healthy for {streak} consecutive probe rounds", last
            if time.monotonic() + s.probe_interval_s > deadline:
                return False, f"still unhealthy after {int(s.recovery_timeout_s)}s (error rate {last.error_rate:.0%})", last
            time.sleep(s.probe_interval_s)

    # ------------------------------------------------------------------ hand-off

    def _hand_off(self, inc: Incident) -> None:
        """A rolled-back release still has its bad commit on the branch; ask the build fixer to repair it."""
        if not (self.service.hand_off_fix and self.service.repo and self.fix_doctor):
            return
        if not (inc.rolled_back_from or inc.suspected_commit):
            return
        inc.audit.emit("phase", name="hand_off")
        inc.audit.emit("handoff.started", repo=str(self.service.repo),
                       rolled_back_from=(inc.rolled_back_from or {}).get("sha"), suspected=inc.suspected_commit)
        child = self.fix_doctor().run(str(self.service.repo), trigger="incident")
        inc.result.fix_run_id = child.run_id
        inc.result.pr_url = child.pr_url
        inc.result.patch_path = child.patch_path
        inc.audit.emit("handoff.finished", run_id=child.run_id, status=child.status.value, pr_url=child.pr_url,
                       patch=child.patch_path, summary=child.summary)
        if child.status is Status.FIXED:
            inc.result.summary += f" The build fixer repaired the bad commit in run {child.run_id}."
        elif child.status is Status.NO_FAILURE:
            inc.result.summary += (" The test suite passes on the bad commit, so the build fixer had nothing to repair: "
                                   "the regression needs a test.")
        else:
            inc.result.summary += f" The build fixer did not produce a fix ({child.status.value}); see run {child.run_id}."


def _format_history(history: list[dict[str, Any]]) -> str:
    if not history:
        return "(no deploy history available)"
    lines = []
    for i, d in enumerate(history[-10:]):
        marker = "  <- running now" if i == len(history[-10:]) - 1 else ""
        lines.append(f"{d['sha'][:12]}  {d['deployed_at']}  {d['subject']}{marker}")
    return "\n".join(lines)


# --------------------------------------------------------------------------------------- postmortem


def write_postmortem(service: ServiceConfig, inc: Incident, events: list[dict[str, Any]]) -> str:
    """A postmortem built from the trace. Facts come from events; the diagnosis is labelled as the agent's."""
    r = inc.result
    probes = [e for e in events if e["type"] == "probe.result"]
    first_bad = next((e for e in probes if not e["data"]["healthy"]), None)
    recovered = next((e for e in events if e["type"] == "verify.result" and e["data"]["ok"]), None)
    timeline = []
    for e in events:
        d, t = e["data"], e["ts"][11:19]
        line = None
        if e["type"] == "alert.received":
            labels = d["alert"].get("labels", {})
            line = f"Alert received: {labels.get('alertname', 'alert')}"
        elif e["type"] == "probe.result" and e is first_bad:
            line = f"Guardian's probe confirms the outage: error rate {d['error_rate']:.0%}"
        elif e["type"] == "approval.requested":
            line = f"Approval requested for {d['action']}{' to ' + d['target'][:7] if d.get('target') else ''}: {d['reason']}"
        elif e["type"] == "approval.decided":
            line = f"{'Approved' if d['approved'] else 'Not approved'} by {d['by']}" + (f": {d['note']}" if d.get("note") else "")
        elif e["type"] == "action.finished":
            line = f"Ran {d['action']}: {'ok' if d['ok'] else 'failed, exit ' + str(d['exit_code'])}"
        elif e["type"] == "action.verified":
            line = f"After {d['action']}: {'recovered' if d['recovered'] else 'not recovered'} ({d['reason']})"
        elif e["type"] == "policy.denied":
            line = f"Blocked by policy: {d['rule']}: {d['detail']}"
        elif e["type"] == "verify.result":
            line = f"Recovery {'verified' if d['ok'] else 'not verified'}: {d['reason']}"
        elif e["type"] == "handoff.finished":
            line = f"Build fixer run {d['run_id']}: {d['status']}" + (f", PR {d['pr_url']}" if d.get("pr_url") else "")
        if line:
            timeline.append(f"| {t} | {line.replace('|', '/')} |")

    impact = "Guardian's probes did not see the service unhealthy."
    if first_bad:
        impact = f"Probes failing from {first_bad['ts'][11:19]} UTC"
        impact += f" until {recovered['ts'][11:19]} UTC." if recovered else "; recovery was not verified."
    follow_ups = []
    if r.pr_url:
        follow_ups.append(f"Review and merge the fix: {r.pr_url}")
    elif r.patch_path:
        follow_ups.append(f"Review the verified fix in `{r.patch_path}` (run {r.fix_run_id}), then redeploy.")
    if inc.rolled_back_from:
        follow_ups.append(f"Release {inc.rolled_back_from['sha'][:7]} ({inc.rolled_back_from['subject']}) was rolled "
                          f"back. Do not redeploy it without the fix.")
    if r.status is Status.ESCALATED:
        follow_ups.append("A human needs to take over; the evidence and every step are in the trace.")
    follow_ups.append("Find out why this change reached production without its tests failing the deploy.")
    sections = [
        f"# Incident {inc.id}: {service.name}",
        "",
        f"**Status:** {r.status.value}  ",
        f"**Impact:** {impact}  ",
        f"**Agent steps:** {inc.meter.steps}, cost ${inc.meter.cost_usd:.4f}",
        "",
        "## Summary",
        "",
        r.summary or "(none)",
        "",
        "## Root cause (the agent's diagnosis)",
        "",
        r.root_cause or "Not established.",
        "",
        "## Timeline (UTC)",
        "",
        "| Time | Event |",
        "| --- | --- |",
        *timeline,
        "",
        "## Follow-ups",
        "",
        *[f"- {item}" for item in follow_ups],
        "",
        "---",
        f"Written by Guardian from the hash-chained trace `runs/{inc.id}/events.jsonl`. Facts in the timeline "
        "come from Guardian's own probes and command results; the root cause is the agent's diagnosis.",
        "",
    ]
    return "\n".join(sections)
