"""The orchestrators.

BuildDoctor: reproduce a failing test suite, diagnose it without a model (flaky check, failing
tests, bisect to the culprit commit), then climb a ladder of repair strategies until one is proven:

    1. the model fixes the code
    2. a second model tries, when one is configured
    3. Guardian reverts the culprit commit
    4. a written hand-off for a human

Each rung is verified by Guardian's own run of the full suite before anything is published.

Stage 5 adds an optional agent team around the fixer (planner, reviewer, tester, reporter; see
roles.py), each on its own model, optional human approval gates (approve the plan, approve the
verified change before publish), and a report written at the end of every run (report.py).
DependencyDoctor: find pinned dependencies with published advisories, upgrade them, and hand any
breakage the upgrade causes to the same ladder (without the revert rung).

The model proposes; this module disposes. It owns the budget, the kill switch, verification and
publishing, so none of those depend on the model following instructions.
"""

from __future__ import annotations

import concurrent.futures
import contextvars
import json
import re
import os
import secrets
import shutil
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from . import codemap, ecosystems, prompts
from .advisories import AdvisoryError, AdvisorySource, Upgrade, plan_upgrades
from .approvals import ApprovalGate, Decision
from .audit import AuditLog, read_events
from .config import RepoConfig, Settings
from .diagnosis import Culprit, TestSummary, brief, find_culprit, locations, parse_tests, suspicious_changes
from .integrations import PublishError
from .killswitch import Killed, KillSwitch
from .llm import LLMClient, LLMError, LLMResponse, is_scripted
from .policy import Policy, PolicyViolation
from .sandbox import CommandResult, DockerSandbox, LocalSandbox, Sandbox, truncate
from .policy import matches_any
from .tools import CONTROL_TOOLS, ROLE_TOOLS, Toolbox, ToolError, role_tools
from .workspace import GitError, Workspace

MAX_NUDGES = 3
MAX_REPEATS = 3  # identical calls refused before the rung is abandoned as stuck
INSTALL_TIMEOUT_S = 600
CONTEXT_LIMIT_CHARS = 150_000  # older tool outputs are shortened beyond this, so small-context models keep working
EDIT_TOOLS = {"replace_in_file", "create_file", "undo_edit"}
ROLE_MAX_STEPS = {"planner": 8, "reviewer": 6, "tester": 8, "reporter": 2}
MAX_TEST_BYTES = 20_000
TEST_FILE_PATTERNS = ("tests/**", "**/tests/**", "test/**", "**/test/**", "**/test_*.py", "**/*_test.py",
                      "**/*.test.*", "**/*.spec.*", "**/__tests__/**", "**/*_test.go")


class Status(str, Enum):
    FIXED = "fixed"  # verified change, PR opened or patch saved
    NO_FAILURE = "no_failure"  # suite already passes; nothing to fix
    NO_VULNERABILITIES = "no_vulnerabilities"  # no pinned dependency has a known advisory
    GAVE_UP = "gave_up"  # stopped with a diagnosis for a human
    UNVERIFIED = "unverified"  # the agent claimed a fix that failed verification too often
    FLAKY = "flaky"  # the failure did not reproduce on a second run; reported, not "fixed"
    RESOLVED = "resolved"  # incident: service restored and recovery verified by probes
    NOT_REPRODUCED = "not_reproduced"  # incident: the service was healthy when Guardian checked
    ESCALATED = "escalated"  # incident: handed to a human with the evidence and what was tried
    REJECTED = "rejected"  # a person declined at an approval gate (plan or publish); nothing was published
    BUDGET_EXCEEDED = "budget_exceeded"
    KILLED = "killed"
    ERROR = "error"


SUCCESS = {Status.FIXED, Status.NO_FAILURE, Status.NO_VULNERABILITIES, Status.RESOLVED, Status.NOT_REPRODUCED}


@dataclass
class RunResult:
    run_id: str
    status: Status
    summary: str = ""
    root_cause: str = ""
    pr_url: str | None = None
    patch_path: str | None = None
    steps: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    duration_s: float = 0.0
    kind: str = "fix"
    postmortem_path: str | None = None
    fix_run_id: str | None = None
    trigger: str = "manual"  # what started the run: manual, github_webhook, alertmanager, watch, incident, showcase
    strategy: str = ""  # the ladder rung that produced the verified change: model, fallback_model or revert
    attempts: list[dict[str, Any]] = field(default_factory=list)  # every rung tried, in order, with its outcome
    culprit: str | None = None  # the commit a bisect blamed, when it found one
    handoff_path: str | None = None  # written when a human has to take over
    team: dict[str, str] = field(default_factory=dict)  # role -> model, for the roles that took part
    plan: dict[str, Any] | None = None  # the planner's plan
    reviews: list[dict[str, Any]] = field(default_factory=list)  # every review round: verdict, comments, model
    regression_test: dict[str, Any] | None = None  # the tester's test and whether Guardian proved it
    approvals: list[dict[str, Any]] = field(default_factory=list)  # human gate decisions
    report_path: str | None = None  # report.md, written at the end of every run
    usage: dict[str, dict[str, Any]] = field(default_factory=dict)  # per role: models, calls, tokens, cost
    tickets: dict[str, str] = field(default_factory=dict)  # jira / notion -> URL of the ticket opened for this run
    codemap: dict[str, Any] | None = None  # Graphify: what the fixer was told and the impact check of the fix

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        return d


_TEST_DEF = re.compile(r"^([+-])\s*(?:async\s+def\s+test_|def\s+test_|func\s+Test|(?:it|test)\s*\()")


def net_tests_added(diff: str) -> int:
    """Test definitions a diff adds minus those it removes (pytest, Go, node:test/Jest/Vitest)."""
    net = 0
    for line in diff.splitlines():
        if line.startswith(("+++", "---")):
            continue
        m = _TEST_DEF.match(line)
        if m:
            net += 1 if m.group(1) == "+" else -1
    return net


class BudgetExceeded(Exception):
    pass


class InstallFailed(RuntimeError):
    pass


class Rejected(Exception):
    """A person declined at an approval gate. The run stops; nothing is published."""


@dataclass
class Meter:
    max_steps: int
    max_tokens: int
    max_cost_usd: float
    max_wall_s: int
    price_in: float
    price_out: float
    started: float = field(default_factory=time.monotonic)
    steps: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    paused_s: float = 0.0  # time spent waiting for a human; not charged to the time budget
    by_role: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def cost_usd(self) -> float:
        return round(self.cost, 6)

    def add(self, response: LLMResponse, role: str = "fixer", model: str = "",
            price_in: float | None = None, price_out: float | None = None) -> None:
        """Count one model reply, against the run's budget and against the role that made it."""
        pin = self.price_in if price_in is None else price_in
        pout = self.price_out if price_out is None else price_out
        cost = response.input_tokens / 1e6 * pin + response.output_tokens / 1e6 * pout
        self.input_tokens += response.input_tokens
        self.output_tokens += response.output_tokens
        self.cost += cost
        r = self.by_role.setdefault(role, {"models": [], "calls": 0, "input_tokens": 0, "output_tokens": 0,
                                           "cost_usd": 0.0})
        if model and model not in r["models"]:
            r["models"].append(model)
        r["calls"] += 1
        r["input_tokens"] += response.input_tokens
        r["output_tokens"] += response.output_tokens
        r["cost_usd"] = round(r["cost_usd"] + cost, 6)

    def check(self) -> None:
        if self.steps >= self.max_steps:
            raise BudgetExceeded(f"step limit reached ({self.max_steps})")
        if self.input_tokens + self.output_tokens >= self.max_tokens:
            raise BudgetExceeded(f"token limit reached ({self.max_tokens})")
        if self.cost_usd >= self.max_cost_usd:
            raise BudgetExceeded(f"cost limit reached (${self.max_cost_usd})")
        if time.monotonic() - self.started - self.paused_s >= self.max_wall_s:
            raise BudgetExceeded(f"time limit reached ({self.max_wall_s}s)")


@dataclass
class Verification:
    ok: bool
    reason: str
    output: str = ""


@dataclass
class Outcome:
    """How one rung of the ladder ended."""

    ok: bool
    status: Status = Status.FIXED
    reason: str = ""
    root_cause: str = ""
    summary: str = ""


def compact(messages: list[dict[str, Any]], limit: int = CONTEXT_LIMIT_CHARS) -> int:
    """Shorten the oldest tool outputs once the conversation outgrows `limit`. Returns how many were cut.

    The task (first two messages) and the six most recent messages are never touched.
    """
    def size() -> int:
        return sum(len(str(m.get("content") or "")) for m in messages)

    cut = 0
    for m in messages[2:-6]:
        if size() <= limit:
            break
        content = str(m.get("content") or "")
        if m.get("role") == "tool" and len(content) > 600:
            m["content"] = content[:300] + prompts.CONTEXT_SHORTENED
            cut += 1
    return cut


@dataclass
class Run:
    """Everything one run needs, created in `_prepare`."""

    id: str
    source: str
    dir: Path
    audit: AuditLog
    kill: KillSwitch
    meter: Meter
    result: RunResult
    ws: Workspace = None  # type: ignore[assignment]
    repo: RepoConfig = None  # type: ignore[assignment]
    policy: Policy = None  # type: ignore[assignment]
    sandbox: Sandbox = None  # type: ignore[assignment]
    tools: Toolbox = None  # type: ignore[assignment]
    base_branch: str = ""
    base_sha: str = ""
    branch: str = ""
    baseline: TestSummary = field(default_factory=TestSummary)  # the suite before any change
    where: list[str] = field(default_factory=list)  # source lines the failing tracebacks point at
    flaky: tuple[str, ...] = ()
    culprit: Culprit | None = None
    gate: ApprovalGate | None = None
    regression: tuple[str, str] | None = None  # (path, content) of a proven regression test to commit
    maps: codemap.RunMaps | None = None  # Graphify graphs of this run (stage 9), None when Graphify is off or missing
    impact: codemap.Impact | None = None  # the impact check of the last change that passed the test suite


@dataclass
class AgentTurn:
    """How a team role's turn ended: the call that ended it, and the conversation so far."""

    name: str
    args: dict[str, Any]
    messages: list[dict[str, Any]]
    call_id: str


EDIT_TOOLS = {"replace_in_file", "create_file", "undo_edit"}


def complete_with_kill(llm: LLMClient, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
                       kill: KillSwitch, role: str = "fixer") -> LLMResponse:
    """Call the model on a worker thread so a kill request does not have to wait for the reply.

    While a run has a live view, the reply is shown there as it is written (see live.py)."""
    from . import live

    feed = live.current()
    if feed is not None:
        feed.begin(role, getattr(llm, "model", ""))
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = pool.submit(contextvars.copy_context().run, llm.complete, messages, tools)
    try:
        while True:
            try:
                response = future.result(timeout=0.2)
            except concurrent.futures.TimeoutError:
                if kill.requested():
                    future.cancel()
                    if feed is not None:
                        feed.end(None, [], error="stopped by the kill switch")
                    raise Killed("stop requested during model call")
                continue
            except Exception as exc:
                if feed is not None:
                    feed.end(None, [], error=f"{exc.__class__.__name__}: {exc}")
                raise
            if feed is not None:
                feed.end(response.content, [c.name for c in response.tool_calls],
                         error=f"rejected: {response.rejected}" if response.rejected else None)
            return response
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def new_run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)


class BuildDoctor:
    kind = "fix"

    def __init__(
        self,
        settings: Settings,
        llm: LLMClient,
        publisher: Any = None,  # forges.ForgePublisher (GitHub, GitLab, Gitea) or a stage 4 GitHubPublisher
        notifier: Any = None,  # notify.Notifier, or a stage 4 SlackNotifier
        sandbox_factory: Callable[[Path, KillSwitch, str, RepoConfig], Sandbox] | None = None,
        fallback_llm: LLMClient | None = None,
        team: dict[str, LLMClient] | None = None,
        approvals: tuple[str, ...] | None = None,
    ):
        self.settings = settings
        self.llm = llm
        self.fallback_llm = fallback_llm
        self.publisher = publisher
        self.notifier = notifier
        self.sandbox_factory = sandbox_factory or self._default_sandbox
        # optional roles that take part: planner, reviewer, tester, reporter -> their model client
        self.team = {role: client for role, client in (team or {}).items() if role in ROLE_TOOLS}
        self.gates = tuple(settings.agents.approvals if approvals is None else approvals)

    def _prices(self, role: str, llm: Any = None) -> tuple[float, float]:
        if role == "fallback" and self.settings.llm_fallback:
            m = self.settings.llm_fallback
        else:
            m = self.settings.agents.model_for(role, self.settings.llm)
        if llm is None:
            llm = self.fallback_llm if role == "fallback" else (self.team.get(role) or self.llm)
        if is_scripted(llm) and m.price_source != "configured":
            return 0.0, 0.0  # a scripted reply costs nothing; never charge it the estimate
        return m.price_in_per_mtok, m.price_out_per_mtok

    def _pricing(self) -> dict[str, Any]:
        """How model tokens are priced in this run, so the cost gauge says whether it is exact or estimated."""
        m = self.settings.llm
        if is_scripted(self.llm) and m.price_source != "configured":
            return {"source": "scripted", "in_per_mtok": 0.0, "out_per_mtok": 0.0}
        return {"source": m.price_source, "in_per_mtok": m.price_in_per_mtok, "out_per_mtok": m.price_out_per_mtok}

    def _account(self, run: "Run", response: LLMResponse, role: str, llm: LLMClient) -> None:
        pin, pout = self._prices(role, llm)
        run.meter.add(response, role="fixer" if role == "fallback" else role, model=llm.model,
                      price_in=pin, price_out=pout)

    def _endpoints(self) -> dict[str, str]:
        """Where each role's model runs: local, hosted or scripted. For the report and the dashboard."""
        from .roles import is_local_url

        def kind(role: str, client: LLMClient, settings_role: str) -> str:
            if client.model.startswith("scripted") or type(client).__name__ in ("ScriptedClient", "PacedClient"):
                return "scripted"
            if client.model == "none":
                return "none"
            if settings_role == "fallback" and self.settings.llm_fallback:
                return "local" if is_local_url(self.settings.llm_fallback.base_url) else "hosted"
            m = self.settings.agents.model_for(settings_role, self.settings.llm)
            return "local" if is_local_url(m.base_url) else "hosted"

        out = {"fixer": kind("fixer", self.llm, "fixer")}
        if self.fallback_llm:
            out["fixer (fallback)"] = kind("fixer", self.fallback_llm, "fallback")
        out.update({role: kind(role, c, role) for role, c in self.team.items()})
        return out

    def roster(self) -> dict[str, str]:
        out = {"fixer": self.llm.model}
        if self.fallback_llm:
            out["fixer (fallback)"] = self.fallback_llm.model
        out.update({role: client.model for role, client in self.team.items()})
        return out

    def _default_sandbox(self, path: Path, kill: KillSwitch, run_id: str, repo: RepoConfig) -> Sandbox:
        if self.settings.sandbox == "local":
            return LocalSandbox(path, kill, wheelhouse=self.settings.local_packages)
        return DockerSandbox(path, repo.image or self.settings.sandbox_image, kill, run_id,
                             wheelhouse=self.settings.local_packages)

    # ------------------------------------------------------------------ run lifecycle

    def run(self, source: str, ref: str | None = None, run_id: str | None = None,
            trigger: str = "manual") -> RunResult:
        from .live import watched

        run_id = run_id or new_run_id()
        run_dir = self.settings.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        return watched(run_dir, self.settings.secrets(), lambda: self._run(source, ref, run_id, trigger))

    def _run(self, source: str, ref: str | None, run_id: str, trigger: str) -> RunResult:
        run_dir = self.settings.runs_dir / run_id
        (run_dir / "pid").write_text(str(os.getpid()))
        b = self.settings.budget
        run = Run(
            id=run_id, source=source, dir=run_dir,
            audit=AuditLog(run_dir / "events.jsonl", run_id, secrets=self.settings.secrets()),
            kill=KillSwitch(self.settings.home, run_id),
            meter=Meter(b.max_steps, b.max_tokens, b.max_cost_usd, b.max_wall_s,
                        self.settings.llm.price_in_per_mtok, self.settings.llm.price_out_per_mtok),
            result=RunResult(run_id=run_id, status=Status.ERROR, kind=self.kind, trigger=trigger),
        )
        audit, result = run.audit, run.result
        result.team = self.roster()
        audit.emit("run.started", kind=self.kind, source=source, ref=ref, model=self.llm.model,
                   fallback_model=self.fallback_llm.model if self.fallback_llm else None, trigger=trigger,
                   budget=asdict(b), sandbox=self.settings.sandbox, team=result.team, gates=list(self.gates),
                   team_endpoints=self._endpoints(), pricing=self._pricing())
        try:
            run.kill.check()
            self._prepare(run, ref)
            self._body(run)
        except Killed:
            result.status = Status.KILLED
            result.summary = "Stopped by the kill switch. Pending work was cancelled; nothing was published."
            audit.emit("run.killed")
        except Rejected as exc:
            result.status = Status.REJECTED
            result.summary = str(exc)
            audit.emit("run.rejected", reason=str(exc))
        except BudgetExceeded as exc:
            result.status = Status.BUDGET_EXCEEDED
            result.summary = f"Stopped: {exc}. Nothing was published."
            audit.emit("budget.exceeded", reason=str(exc))
        except (GitError, LLMError, PublishError, InstallFailed, AdvisoryError) as exc:
            result.status = Status.ERROR
            result.summary = f"Stopped on error: {exc}"
            audit.emit("run.error", error=f"{exc.__class__.__name__}: {exc}")
        except Exception as exc:  # unexpected: still close the trace so a human can see what happened
            result.status = Status.ERROR
            result.summary = f"Stopped on unexpected error: {exc.__class__.__name__}: {exc}"
            audit.emit("run.error", error=f"{exc.__class__.__name__}: {exc}", unexpected=True)

        meter = run.meter
        result.steps = meter.steps
        result.input_tokens, result.output_tokens = meter.input_tokens, meter.output_tokens
        result.cost_usd = meter.cost_usd
        result.duration_s = round(time.monotonic() - meter.started, 2)
        result.culprit = run.culprit.sha if run.culprit else None
        if result.status not in SUCCESS:
            try:
                from .handoff import write_handoff

                path = run_dir / "handoff.md"
                path.write_text(audit.redact(write_handoff(run, list(read_events(run_dir / "events.jsonl")))))
                result.handoff_path = str(path)
                audit.emit("handoff.written", path=str(path))
            except Exception as exc:  # the hand-off is a convenience; never lose the result over it
                audit.emit("run.error", error=f"handoff: {exc.__class__.__name__}: {exc}", unexpected=True)
        from .notify import announce_finished
        from .report import close_run

        result.tickets = announce_finished(self.notifier, audit, result.to_dict(), source, self._notification(result))
        close_run(run_dir, audit, result, run.meter, self.team.get("reporter"), run.kill, self._prices("reporter"))
        return result

    def _prepare(self, run: Run, ref: str | None) -> None:
        run.audit.emit("phase", name="prepare")
        from .forges import clone_credentials

        creds = clone_credentials(run.source, self.settings.forge_config)
        run.ws = Workspace.clone(run.source, run.dir / "workspace", ref=ref, token=creds[1] if creds else None,
                                 user=creds[0] if creds else "x-access-token")
        run.repo = RepoConfig.load(run.ws.path)
        run.base_branch = run.ws.current_branch()
        run.base_sha = run.ws.head_sha()
        run.branch = f"guardian/{self.kind}-{run.id}"
        run.ws.create_branch(run.branch)
        run.policy = Policy(run.ws.path, run.repo.protected_paths, run.repo.max_files_changed, run.repo.max_diff_lines)
        run.sandbox = self.sandbox_factory(run.ws.path, run.kill, run.id, run.repo)
        run.tools = Toolbox(run.ws, run.sandbox, run.policy, run.repo, self.settings.budget.test_timeout_s)
        run.audit.emit("workspace.ready", base_branch=run.base_branch, base_sha=run.base_sha, branch=run.branch,
                       test_command=run.repo.test_command, protected_paths=list(run.repo.protected_paths))
        self._install_dependencies(run, phase="install")

    def _body(self, run: Run) -> None:
        run.audit.emit("phase", name="reproduce")
        baseline = self._run_suite(run, "reproduce")
        if baseline.ok:
            run.result.status = Status.NO_FAILURE
            run.result.summary = "The test suite already passes on this commit. Nothing to fix."
            return
        if baseline.timed_out:
            run.result.status = Status.GAVE_UP
            run.result.summary = "The test suite timed out before reporting a failure; a human should look at it."
            return
        run.baseline = parse_tests(baseline.output)
        run.where = locations(baseline.output)
        if not self._still_fails(run, baseline):
            return

        run.audit.emit("phase", name="diagnose")
        run.culprit = self._bisect(run)
        culprit_diff = ""
        if run.culprit and run.culprit.sha:
            culprit_diff = truncate(run.ws.show(run.culprit.sha), 6000)
        diagnosis = brief(run.baseline, run.where, run.culprit, run.flaky)
        run.audit.emit("diagnosis", tests=run.baseline.to_dict(), locations=run.where, flaky=list(run.flaky),
                       culprit=run.culprit.to_dict() if run.culprit else None)
        code_map = self._map_repository(run, culprit_diff)
        task = prompts.initial_task(Path(run.source.rstrip("/")).name, run.branch, run.repo.test_command,
                                    baseline.output, truncate(run.ws.recent_commits(5), 6000),
                                    diagnosis=diagnosis, culprit_diff=culprit_diff, code_map=code_map)
        if self._ladder(run, task, allow_revert=True):
            if run.result.strategy == "revert":
                self._publish(run, *self._revert_pr_text(run))
            else:
                self._publish(run, *self._fix_pr_text(run))

    # ------------------------------------------------------------------ diagnosis without a model

    def _still_fails(self, run: Run, first: CommandResult) -> bool:
        """Run the failing suite again. A failure that does not repeat is flaky and must not be 'fixed'."""
        for n in range(self.settings.budget.flake_reruns):
            again = self._run_suite(run, f"reproduce_again_{n + 1}")
            if again.ok:
                names = ", ".join(run.baseline.failing[:5]) or "see the trace"
                run.result.status = Status.FLAKY
                run.result.summary = (
                    f"The suite failed once and passed when run again with no change, so the failure is flaky, not "
                    f"a broken build. Failed the first time: {names}. No fix was attempted; a human should stabilise "
                    f"or quarantine these tests.")
                run.audit.emit("flaky.detected", failed_once=list(run.baseline.failing), reruns=n + 1)
                return False
            second = parse_tests(again.output)
            if run.baseline.known and second.known:
                unstable = set(run.baseline.failing) ^ set(second.failing)
                run.flaky = tuple(sorted(set(run.flaky) | unstable))
        if run.flaky:
            run.audit.emit("flaky.detected", failed_once=list(run.flaky), reruns=self.settings.budget.flake_reruns,
                           note="these tests failed in only some runs; the rest fail every time")
        return True

    def _bisect(self, run: Run) -> Culprit | None:
        """Find the commit that turned the suite red by running the suite on earlier commits."""
        b = self.settings.budget
        if b.bisect_probes <= 0:
            return None
        commits = run.ws.history(b.bisect_window + 1)
        if not commits:
            return None
        head = commits[0][0]
        manifests = [eco.manifest(run.repo) for eco in ecosystems.detect(run.ws.path, run.repo)]
        manifests += ["package-lock.json"] if "package.json" in manifests else []

        def is_good(sha: str) -> bool | None:
            run.kill.check()
            if time.monotonic() - run.meter.started > b.max_wall_s * 0.4:
                return None  # leave most of the time budget for the repair itself
            if manifests and run.ws.git("diff", "--name-only", sha, head, "--", *manifests).strip():
                return None  # different dependencies: the installed ones would give a misleading answer
            run.ws.git("checkout", "--quiet", "--detach", sha)
            try:
                result = run.sandbox.run(run.repo.test_command, b.test_timeout_s)
            finally:
                run.ws.git("checkout", "--quiet", run.branch)
            run.audit.emit("bisect.probe", sha=sha, passed=result.ok, timed_out=result.timed_out,
                           duration_s=result.duration_s, tests=parse_tests(result.output).describe())
            if result.killed:
                raise Killed("stop requested during bisect")
            return None if result.timed_out else result.ok

        culprit = find_culprit(commits, is_good, b.bisect_probes)
        run.audit.emit("bisect.result", **culprit.to_dict())
        return culprit

    # ------------------------------------------------------------------ the fallback ladder

    def _ladder(self, run: Run, task: str, allow_revert: bool) -> bool:
        """Try each repair strategy in turn until one is verified. Returns True when one was."""
        audit, result = run.audit, run.result
        task = self._plan(run, task)
        rungs: list[tuple[str, LLMClient]] = [("model", self.llm)]
        if self.fallback_llm:
            rungs.append(("fallback_model", self.fallback_llm))
        first: Outcome | None = None
        for name, llm in rungs:
            audit.emit("strategy.started", strategy=name, model=llm.model)
            outcome = self._model_rung(run, task, llm, role="fallback" if name == "fallback_model" else "fixer")
            self._record(run, name, outcome, model=llm.model)
            if outcome.ok:
                result.strategy = name
                result.root_cause, result.summary = outcome.root_cause, outcome.summary
                self._regression_test(run)
                return True
            first = first or outcome
            self._discard(run, name)

        if allow_revert and self.settings.revert_fallback and run.repo.allow_revert:
            audit.emit("strategy.started", strategy="revert", model=None)
            outcome = self._revert_rung(run)
            self._record(run, "revert", outcome)
            if outcome.ok:
                result.strategy = "revert"
                result.root_cause, result.summary = outcome.root_cause, outcome.summary
                if first:
                    result.summary += f" The model did not produce a verified fix first: {first.reason}"
                return True
            run.ws.reset()

        assert first is not None
        result.status = first.status
        tried = "; ".join(f"{a['strategy']}: {a['reason']}" for a in result.attempts[1:])
        result.summary = first.reason + (f" Fallbacks also failed ({tried})." if tried else "")
        result.summary += " Nothing was published."
        return False

    def _record(self, run: Run, strategy: str, outcome: Outcome, model: str | None = None) -> None:
        entry = {"strategy": strategy, "ok": outcome.ok, "status": outcome.status.value if not outcome.ok else "verified",
                 "reason": outcome.reason if not outcome.ok else "verified by the full test suite"}
        if model:
            entry["model"] = model
        run.result.attempts.append(entry)
        run.audit.emit("strategy.finished", **entry)

    def _discard(self, run: Run, strategy: str) -> None:
        """Keep a failed attempt's diff for the hand-off, then return the workspace to the commit under repair."""
        diff = run.ws.diff()
        if diff.strip():
            path = run.dir / f"attempt-{strategy}.patch"
            path.write_text(run.audit.redact(diff))
            run.audit.emit("attempt.discarded", strategy=strategy, patch=str(path), files=run.ws.changed_files())
        run.ws.reset()

    def _model_rung(self, run: Run, task: str, llm: LLMClient, role: str = "fixer") -> Outcome:
        """One model's attempt. A budget stop or a provider failure ends this rung, not the run."""
        try:
            return self._repair(run, task, llm, role=role)
        except BudgetExceeded as exc:
            run.audit.emit("budget.exceeded", reason=str(exc))
            return Outcome(False, Status.BUDGET_EXCEEDED, f"Stopped: {exc}.")
        except LLMError as exc:
            run.audit.emit("run.error", error=f"LLMError: {exc}", recoverable=True)
            return Outcome(False, Status.ERROR, f"Stopped on error: {exc}")

    def _revert_rung(self, run: Run) -> Outcome:
        """The last automatic rung: undo the commit that broke the build, and prove the suite is green again."""
        culprit = run.culprit
        if not culprit or not culprit.sha:
            return Outcome(False, Status.GAVE_UP, "no single culprit commit was identified"
                           + (f" ({culprit.reason})" if culprit else ""))
        sha = culprit.sha
        files = run.ws.files_in(sha)
        guarded = [f for f in files if f.startswith(".github/") or f == ".guardian.toml"]
        if guarded:
            return Outcome(False, Status.GAVE_UP, f"the culprit commit changes {', '.join(guarded)}, which Guardian "
                           f"never touches")
        if run.ws.is_merge(sha):
            return Outcome(False, Status.GAVE_UP, "the culprit is a merge commit")
        # A revert is held to the same rule as a model's change: no test may go missing. A culprit that
        # added test files shipped a feature with them; reverting it would delete that work, not fix it.
        added_files = [f for f in run.ws.files_added_in(sha) if matches_any(f, TEST_FILE_PATTERNS)]
        test_files = [f for f in files if matches_any(f, TEST_FILE_PATTERNS)]
        net_new = net_tests_added(run.ws.git("show", "--format=", sha, "--", *test_files)) if test_files else 0
        if added_files or net_new > 0:
            what = ", ".join(added_files) if added_files else f"{net_new} test(s) it added"
            run.audit.emit("policy.denied", tool="revert", rule="tests.lost",
                           detail=f"reverting {sha[:12]} would delete {what}")
            return Outcome(False, Status.GAVE_UP, f"a revert would delete the tests the culprit commit added "
                           f"({what}), so it is not a safe fallback")
        try:
            run.ws.git("revert", "--no-commit", sha)
        except GitError:
            run.ws.reset()
            return Outcome(False, Status.GAVE_UP, "the culprit commit does not revert cleanly (later commits build on it)")
        suite = self._run_suite(run, "verify_revert")
        run.audit.emit("verify.result", ok=suite.ok, strategy="revert", changed_files=run.ws.changed_files(),
                       reason="full test suite passes with the culprit reverted" if suite.ok
                       else "the suite still fails with the culprit reverted")
        if not suite.ok:
            run.ws.reset()
            return Outcome(False, Status.GAVE_UP, "the suite still fails with the culprit commit reverted")
        before, after = run.baseline, parse_tests(suite.output)
        if before.known and after.known and after.passed < before.passed + before.failed:
            lost = before.passed + before.failed - after.passed
            run.audit.emit("policy.denied", tool="revert", rule="tests.lost",
                           detail=f"{after.passed} tests pass with the revert, {before.passed + before.failed} ran "
                                  f"before it")
            run.ws.reset()
            return Outcome(False, Status.GAVE_UP, f"the revert passes only by removing {lost} test(s) the culprit "
                           f"commit added")
        return Outcome(
            True,
            root_cause=f"Commit {sha[:12]} ('{culprit.subject}') broke the build: {culprit.reason}.",
            summary=f"Reverted commit {sha[:12]} ('{culprit.subject}'). The full test suite passes again. This is a "
                    f"safe fallback, not a fix of the change itself: the commit's author should reapply it correctly.",
        )

    # ------------------------------------------------------------------ the agent team (stage 5)

    def _agent(self, run: Run, role: str, system: str, task: str,
               messages: list[dict[str, Any]] | None = None, check_budget: bool = True) -> AgentTurn | None:
        """One turn of a team role: read-only tools until it makes one of its ending calls.

        Returns None when the role ran out of steps without deciding. Only the fixer can edit; any
        other tool a role asks for is refused here, whatever the model believes it has.
        """
        llm = self.team[role]
        runnable, terminal = ROLE_TOOLS[role]
        tools = role_tools(role)
        messages = messages or [{"role": "system", "content": system}, {"role": "user", "content": task}]
        audit, meter = run.audit, run.meter
        audit.emit("agent.started", role=role, model=llm.model)
        nudges = 0
        for _ in range(ROLE_MAX_STEPS[role]):
            run.kill.check()
            if check_budget:
                meter.check()
            meter.steps += 1
            audit.emit("step.started", step=meter.steps, role=role)
            response = complete_with_kill(llm, messages, tools, run.kill, role)
            self._account(run, response, role, llm)
            if response.rejected:
                audit.emit("llm.rejected", step=meter.steps, reason=response.rejected, role=role, model=llm.model)
            else:
                audit.emit("llm.response", step=meter.steps, role=role, model=llm.model, content=response.content,
                           tool_calls=[{"name": t.name, "arguments": t.arguments} for t in response.tool_calls],
                           input_tokens=response.input_tokens, output_tokens=response.output_tokens,
                           cost_usd_total=meter.cost_usd)
                messages.append(response.as_message())
            if not response.tool_calls:
                nudges += 1
                if nudges > MAX_NUDGES:
                    break
                ends = " or ".join(terminal)
                messages.append({"role": "user", "content": prompts.rejected_tool_call(response.rejected, ends)
                                 if response.rejected else f"Your last reply had no tool call. Continue with a tool "
                                                           f"call; call {ends} when you are done."})
                continue
            for call in response.tool_calls:
                args = call.arguments if isinstance(call.arguments, dict) else {}
                audit.emit("tool.call", step=meter.steps, tool=call.name, arguments=call.arguments, role=role)
                if call.name in terminal:
                    audit.emit("agent.finished", role=role, model=llm.model, decision=call.name)
                    return AgentTurn(call.name, args, messages, call.id)
                if call.name not in runnable:
                    audit.emit("policy.denied", step=meter.steps, tool=call.name, rule="role.tools",
                               detail=f"the {role} may not call {call.name}", role=role)
                    output = (f"DENIED by policy (role.tools): the {role} cannot call {call.name}. "
                              f"Available: {', '.join(runnable + terminal)}.")
                else:
                    output = self._execute(run, call.name, call.arguments)
                messages.append({"role": "tool", "tool_call_id": call.id,
                                 "content": prompts.wrap_tool_output(call.name, output)})
        audit.emit("agent.finished", role=role, model=llm.model, decision=None,
                   reason=f"no decision within {ROLE_MAX_STEPS[role]} steps")
        return None

    def _role_failed(self, run: Run, role: str, exc: Exception) -> None:
        """A helper role's failure never ends the run: the fixer and Guardian's checks still stand."""
        run.audit.emit("agent.error", role=role, error=f"{exc.__class__.__name__}: {exc}")

    def _plan(self, run: Run, task: str) -> str:
        """Planner role, then the optional human plan gate. Returns the fixer's task, extended."""
        brief_text = ""
        if "planner" in self.team:
            run.audit.emit("phase", name="plan")
            turn = None
            try:
                turn = self._agent(run, "planner", prompts.PLANNER_SYSTEM, prompts.planner_task(task))
            except (LLMError, BudgetExceeded) as exc:
                self._role_failed(run, "planner", exc)
            if turn is not None:
                plan = {k: str(turn.args.get(k) or "").strip() for k in ("root_cause", "files", "steps")}
                plan["model"] = self.team["planner"].model
                run.result.plan = plan
                run.audit.emit("plan.submitted", **plan)
                task = prompts.with_plan(task, plan, plan["model"])
                brief_text = (f"Root cause: {plan['root_cause']}\nFiles: {plan['files'] or '-'}\n"
                              f"Plan: {plan['steps']}\n\n(planner: {plan['model']}, model-written)")
        if "plan" in self.gates:
            if not brief_text:
                brief_text = brief(run.baseline, run.where, run.culprit, run.flaky) or "No diagnosis available."
                brief_text = "No planner agent in this team. Guardian's measured diagnosis:\n\n" + brief_text
            decision = self._gate(run, "plan", "Approve the repair plan", reason=(
                "Guardian will let the fixer edit the code only after a person approves this plan. Add a note to "
                "steer the fixer."), details=brief_text)
            if not decision.approved:
                raise Rejected(f"A person ({decision.by}) rejected the repair plan"
                               f"{': ' + decision.note if decision.note else ''}. No code was changed.")
            if decision.note:
                task = prompts.with_human_guidance(task, decision.note, decision.by)
        return task

    def _gate(self, run: Run, gate: str, action: str, reason: str, details: str) -> Decision:
        """Stop until a person approves or denies, from the CLI or the dashboard. Waiting is not charged to
        the time budget. No answer before the timeout counts as a denial."""
        if run.gate is None:
            run.gate = ApprovalGate(run.dir)
        details = run.audit.redact(details)[:30_000]
        n = run.gate.request(gate=gate, action=action, reason=reason, details=details, command=[], target=None)
        run.audit.emit("approval.requested", id=n, gate=gate, action=action, reason=reason, command=[],
                       details=truncate(details, 6000))
        from .notify import announce_approval

        announce_approval(self.notifier, run.audit, run.id, action, reason, gate, run.source,
                          f"Guardian run {run.id} needs approval ({gate}): {action}. "
                          f"Approve with `guardian approve {run.id}` or on the dashboard.")
        timeout = self.settings.agents.approval_timeout_s
        started = time.monotonic()
        decision = run.gate.wait(n, run.kill, timeout)
        waited = round(time.monotonic() - started, 1)
        run.meter.paused_s += waited
        if decision is None:
            decision = Decision(False, "timeout", f"no answer within {int(timeout)}s")
        run.audit.emit("approval.decided", id=n, gate=gate, approved=decision.approved, by=decision.by,
                       note=decision.note, waited_s=waited)
        run.result.approvals.append({"gate": gate, "approved": decision.approved, "by": decision.by,
                                     "note": decision.note, "waited_s": waited})
        return decision

    def _review(self, run: Run, root_cause: str, summary: str, check: Verification, round_: int) -> dict | None:
        """Reviewer role on a verified change. None when there is no reviewer or it could not decide."""
        if "reviewer" not in self.team:
            return None
        run.audit.emit("phase", name="review")
        model = self.team["reviewer"].model
        failing = ", ".join(run.baseline.failing[:8])
        try:
            turn = self._agent(run, "reviewer", prompts.REVIEWER_SYSTEM, prompts.reviewer_task(
                truncate(run.ws.diff(), 12000), root_cause, summary, check.reason, failing, round_))
        except (LLMError, BudgetExceeded) as exc:
            self._role_failed(run, "reviewer", exc)
            turn = None
        if turn is None:
            entry = {"round": round_, "approved": None, "model": model,
                     "comments": "The reviewer did not reach a decision; the change stands on Guardian's verification."}
            run.result.reviews.append(entry)
            run.audit.emit("review.result", **entry)
            return None
        approved = turn.name == "approve_change"
        text = str(turn.args.get("summary" if approved else "comments") or "").strip() or "(no comments)"
        entry = {"round": round_, "approved": approved, "model": model, "comments": text}
        run.result.reviews.append(entry)
        run.audit.emit("review.result", **entry)
        return entry

    def _regression_test(self, run: Run) -> None:
        """Tester role: a new test that Guardian proves fails before the fix and passes after it."""
        if "tester" not in self.team or run.result.strategy == "revert":
            return
        run.audit.emit("phase", name="regression_test")
        model = self.team["tester"].model
        fix_diff = run.ws.diff()
        failing = ", ".join(run.baseline.failing[:8])
        record: dict[str, Any] = {"model": model, "proven": False}
        try:
            turn = self._agent(run, "tester", prompts.TESTER_SYSTEM,
                               prompts.tester_task(truncate(fix_diff, 12000), run.result.root_cause, failing,
                                                   run.repo.test_command))
            for attempt in (1, 2):
                if turn is None or turn.name == "skip_test":
                    record["reason"] = str((turn.args.get("reason") if turn else None) or "the tester did not submit a test")
                    break
                path, content = str(turn.args.get("path") or ""), str(turn.args.get("content") or "")
                record.update(path=path, explanation=str(turn.args.get("explanation") or ""))
                ok, reason, output, before, after = self._prove_test(run, path, content, fix_diff)
                record.update(reason=reason, before=before, after=after, attempts=attempt)
                run.audit.emit("regression_test.result", path=path, proven=ok, reason=reason, before=before,
                               after=after, attempt=attempt, output=truncate(output, 3000))
                if ok:
                    record["proven"] = True
                    saved = run.dir / "regression-test" / Path(path).name
                    saved.parent.mkdir(parents=True, exist_ok=True)
                    saved.write_text(run.audit.redact(content))
                    record["saved"] = str(saved)
                    record["committed"] = self.settings.agents.tester_commit
                    if self.settings.agents.tester_commit:
                        run.regression = (path, content)
                    break
                if attempt == 1:
                    turn.messages.append({"role": "tool", "tool_call_id": turn.call_id,
                                          "content": prompts.tester_retry(reason, truncate(output, 6000))})
                    turn = self._agent(run, "tester", "", "", messages=turn.messages)
        except (LLMError, BudgetExceeded) as exc:
            self._role_failed(run, "tester", exc)
            record["reason"] = f"tester stopped: {exc}"
        run.result.regression_test = record

    def _prove_test(self, run: Run, path: str, content: str, fix_diff: str) -> tuple[bool, str, str, str, str]:
        """Run a proposed test after the fix and before it. Returns (proven, reason, output, before, after).

        The fix is set aside for the 'before' run and put back from its diff; the workspace ends
        exactly as it started whatever happens.
        """
        rel = path.strip().replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        parts = Path(rel).parts
        if not rel or rel.startswith("/") or ".." in parts or any(p.startswith(".") for p in parts):
            return False, "the path must be a relative path inside the repository", "", "", ""
        if not matches_any(rel, TEST_FILE_PATTERNS) or Path(rel).name.startswith("conftest"):
            return False, "the path must be a test file, for example tests/test_regression_x.py", "", "", ""
        if len(content.encode()) > MAX_TEST_BYTES:
            return False, f"the test is larger than {MAX_TEST_BYTES} bytes", "", "", ""
        try:
            target = run.policy.resolve(rel)
            selector = run.policy.check_test_selector(rel)
        except PolicyViolation as exc:
            return False, f"refused by policy: {exc.detail}", "", "", ""
        if target.exists():
            return False, "a file already exists at that path; regression tests must be new files", "", "", ""
        command = f"{run.repo.test_command} {selector}"
        timeout = self.settings.budget.test_timeout_s
        saved = run.dir / ".tester-fix.patch"
        saved.write_text(fix_diff)

        def place() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)

        try:
            place()
            after = run.sandbox.run(command, timeout)
            target.unlink(missing_ok=True)
            if after.killed:
                raise Killed("stop requested during the regression test")
            run.ws.reset()  # the code as it was before the fix
            place()
            before = run.sandbox.run(command, timeout)
            if before.killed:
                raise Killed("stop requested during the regression test")
        finally:
            target.unlink(missing_ok=True)
            run.ws.reset()
            if fix_diff.strip():
                run.ws.git("apply", "--whitespace=nowarn", str(saved))
            saved.unlink(missing_ok=True)
        if run.ws.diff() != fix_diff:
            run.audit.emit("run.error", error="the fix did not restore byte for byte after the regression test",
                           recoverable=True)
        b, a = parse_tests(before.output).describe(), parse_tests(after.output).describe()
        output = f"--- after the fix ---\n{after.output}\n--- before the fix ---\n{before.output}"
        if not after.ok:
            return False, "the test fails even with the fix applied", output, b, a
        if before.ok:
            return False, "the test also passes without the fix, so it would not have caught the bug", output, b, a
        if before.timed_out:
            return False, "the test timed out on the code before the fix", output, b, a
        return True, "fails before the fix and passes after it", output, b, a

    def _commit_regression_test(self, run: Run) -> None:
        if not run.regression:
            return
        path, content = run.regression
        target = run.ws.path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        suite = self._run_suite(run, "verify_with_regression_test")
        if not suite.ok:
            run.ws.restore(path)
            run.audit.emit("regression_test.dropped", path=path, reason="the full suite failed with the test added")
            return
        sha = self._commit_pending(run, f"test: regression test for the fix\n\nWritten by Guardian's tester agent and "
                                        f"proven to fail before the fix and pass after it.\n\nGuardian run {run.id}")
        run.audit.emit("regression_test.committed", path=path, sha=sha)

    def _team_pr_text(self, run: Run) -> str:
        r = run.result
        parts = []
        if r.team and len(r.team) > 1:
            parts.append("**Agent team**\n\n" + "\n".join(f"- {role}: `{model}`" for role, model in r.team.items()))
        if r.reviews:
            last = r.reviews[-1]
            verdict = "approved" if last["approved"] else "no decision" if last["approved"] is None else "changes requested"
            parts.append(f"**Review** ({len(r.reviews)} round{'s' if len(r.reviews) != 1 else ''}, {last['model']}): "
                         f"{verdict}. {last['comments']}")
        t = r.regression_test
        if t and t.get("proven"):
            where = "included in this PR" if t.get("committed") else "attached to the run report, not committed"
            parts.append(f"**Regression test** `{t['path']}`: fails before the fix ({t.get('before')}) and passes "
                         f"after it ({t.get('after')}); {where}.")
        return ("\n\n" + "\n\n".join(parts)) if parts else ""

    # ------------------------------------------------------------------ shared steps

    def _install_dependencies(self, run: Run, phase: str, update_lock: bool = False) -> None:
        """Install the repository's dependencies into the workspace, for every ecosystem it uses.

        Network is on for this step only, and off entirely when a local package folder is configured.
        """
        local = run.sandbox.wheels_path
        for eco in ecosystems.detect(run.ws.path, run.repo):
            command = eco.install_command(run.ws.path, run.repo, local, update_lock)
            result = run.sandbox.run(command, INSTALL_TIMEOUT_S, network=local is None)
            manifest = eco.manifest(run.repo)
            run.audit.emit("deps.install", phase=phase, ecosystem=eco.label, requirements=manifest, ok=result.ok,
                           exit_code=result.exit_code, duration_s=result.duration_s, offline=bool(local),
                           output=truncate(result.output, 3000))
            if result.killed:
                raise Killed("stop requested during dependency install")
            if not result.ok:
                raise InstallFailed(f"installing {manifest} failed (exit {result.exit_code}); see the trace for the output")

    def _repair(self, run: Run, task: str, llm: LLMClient | None = None, role: str = "fixer") -> Outcome:
        """One model's fix loop. Succeeds only once a change has passed Guardian's own verification."""
        audit, meter, tools = run.audit, run.meter, run.tools
        llm = llm or self.llm
        audit.emit("phase", name="fix")
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": prompts.SYSTEM},
            {"role": "user", "content": task},
        ]
        verify_failures = 0
        nudges = 0
        seen: dict[str, int] = {}  # identical calls since the last edit
        repeats = 0
        review_round = 0
        while True:
            run.kill.check()
            meter.check()
            meter.steps += 1
            audit.emit("step.started", step=meter.steps)
            cut = compact(messages)
            if cut:
                audit.emit("context.compacted", step=meter.steps, shortened=cut)
            response = self._complete(messages, tools.openai_tools(), run.kill, llm, role)
            self._account(run, response, role, llm)
            if response.rejected:
                audit.emit("llm.rejected", step=meter.steps, reason=response.rejected, role="fixer", model=llm.model)
            else:
                audit.emit("llm.response", step=meter.steps, role="fixer", model=llm.model, content=response.content,
                           tool_calls=[{"name": t.name, "arguments": t.arguments} for t in response.tool_calls],
                           input_tokens=response.input_tokens, output_tokens=response.output_tokens,
                           cost_usd_total=meter.cost_usd)
                messages.append(response.as_message())

            if not response.tool_calls:
                nudges += 1
                if nudges > MAX_NUDGES:
                    return Outcome(False, Status.GAVE_UP, "The model kept sending invalid tool calls."
                                   if response.rejected else "The model stopped calling tools.")
                messages.append({"role": "user", "content": prompts.rejected_tool_call(response.rejected)
                                 if response.rejected else prompts.NUDGE_TOOL_CALL})
                continue

            for call in response.tool_calls:
                run.kill.check()
                audit.emit("tool.call", step=meter.steps, tool=call.name, arguments=call.arguments)
                args = call.arguments if isinstance(call.arguments, dict) else {}

                if call.name == "give_up":
                    reason = str(args.get("reason") or "The agent gave up without a reason.")
                    audit.emit("decision", decision="give_up", reason=reason)
                    return Outcome(False, Status.GAVE_UP, reason)

                if call.name == "finish":
                    audit.emit("phase", name="verify")
                    check = self._verify(run)
                    if check.ok:
                        root_cause, summary = str(args.get("root_cause", "")), str(args.get("summary", ""))
                        review = self._review(run, root_cause, summary, check, review_round + 1)
                        if review is not None and not review["approved"]:
                            review_round += 1
                            rounds = self.settings.agents.review_rounds
                            if review_round > rounds:
                                if rounds == 0:  # the reviewer is advisory only
                                    return Outcome(True, root_cause=root_cause, summary=summary)
                                return Outcome(False, Status.GAVE_UP,
                                               f"The reviewer agent still requested changes after {rounds} round(s): "
                                               f"{review['comments'][:400]}")
                            audit.emit("phase", name="fix")
                            messages.append({"role": "tool", "tool_call_id": call.id, "content": prompts.review_feedback(
                                review["comments"], review["model"], review_round, rounds)})
                            seen.clear()
                            continue
                        return Outcome(True, root_cause=root_cause, summary=summary)
                    verify_failures += 1
                    if verify_failures >= self.settings.budget.max_verify_attempts:
                        return Outcome(False, Status.UNVERIFIED,
                                       f"The fix never passed verification ({check.reason}).")
                    audit.emit("phase", name="fix")
                    messages.append({"role": "tool", "tool_call_id": call.id,
                                     "content": prompts.verification_failed(check.reason, check.output)})
                    continue

                signature = call.name + json.dumps(call.arguments, sort_keys=True, default=str)
                if call.name in EDIT_TOOLS:
                    seen.clear()
                elif seen.get(signature, 0) >= 2:
                    repeats += 1
                    audit.emit("loop.detected", step=meter.steps, tool=call.name, arguments=call.arguments,
                               count=seen[signature] + 1)
                    if repeats > MAX_REPEATS:
                        return Outcome(False, Status.GAVE_UP, "The model was stuck repeating the same call.")
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": prompts.REPEATED_CALL})
                    continue
                seen[signature] = seen.get(signature, 0) + 1
                output = self._execute(run, call.name, call.arguments)
                messages.append({"role": "tool", "tool_call_id": call.id,
                                 "content": prompts.wrap_tool_output(call.name, output)})

    def _complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], kill: KillSwitch,
                  llm: LLMClient | None = None, role: str = "fixer") -> LLMResponse:
        return complete_with_kill(llm or self.llm, messages, tools, kill, role)

    def _execute(self, run: Run, name: str, args: Any) -> str:
        step = run.meter.steps
        if name in CONTROL_TOOLS:
            return "handled by orchestrator"
        try:
            output = run.tools.execute(name, args)
            run.audit.emit("tool.result", step=step, tool=name, ok=True, output=truncate(output, 4000))
            if name in EDIT_TOOLS:
                self._live_diff(run, step, name)
            return output
        except PolicyViolation as exc:
            run.audit.emit("policy.denied", step=step, tool=name, rule=exc.rule, detail=exc.detail)
            return f"DENIED by policy ({exc.rule}): {exc.detail}"
        except ToolError as exc:
            run.audit.emit("tool.result", step=step, tool=name, ok=False, output=str(exc))
            return f"ERROR: {exc}"

    def _live_diff(self, run: Run, step: int, tool: str) -> None:
        """The working tree after an edit, for the dashboard's live diff. Truncated; the final diff is the evidence."""
        try:
            diff = run.ws.diff()
            run.audit.emit("workspace.diff", step=step, tool=tool, files=run.ws.changed_files(),
                           lines=run.ws.diff_line_count(), diff=truncate(diff, 12_000))
        except Exception:  # noqa: BLE001  the live diff is a convenience
            pass

    def _run_suite(self, run: Run, phase: str) -> CommandResult:
        result = run.sandbox.run(run.repo.test_command, self.settings.budget.test_timeout_s)
        summary = parse_tests(result.output)
        run.audit.emit("tests.result", phase=phase, exit_code=result.exit_code, passed=result.ok,
                       timed_out=result.timed_out, duration_s=result.duration_s,
                       counts=summary.to_dict() if summary.known else None, output=truncate(result.output, 6000))
        if result.killed:
            raise Killed("stop requested during test run")
        return result

    def _verify(self, run: Run) -> Verification:
        changed = run.ws.changed_files()
        if not changed:
            check = Verification(False, "no files were changed")
        else:
            try:
                run.policy.check_diff(changed, run.ws.diff_line_count())
            except PolicyViolation as exc:
                run.audit.emit("policy.denied", tool="verify", rule=exc.rule, detail=exc.detail)
                check = Verification(False, f"diff rejected by policy: {exc.detail}")
            else:
                check = self._verify_change(run)
                if check.ok:
                    check = self._impact_check(run, check)
        run.audit.emit("verify.result", ok=check.ok, reason=check.reason, changed_files=changed)
        return check

    # ------------------------------------------------------------------ code map (stage 9, Graphify)

    def _map_repository(self, run: Run, culprit_diff: str = "") -> str:
        """Map the commit under repair (and the last green commit) with Graphify; return the fixer's code map.

        Never fails a run: without Graphify, or if mapping fails, the run continues as in stage 8."""
        audit = run.audit
        if not self.settings.graphify:
            audit.emit("codemap.skipped", reason="Graphify is switched off (GUARDIAN_GRAPHIFY=off)")
            return ""
        cmd = codemap.graphify_command(self.settings.graphify_bin)
        if cmd is None:
            audit.emit("codemap.skipped", reason="Graphify is not installed: pip install graphifyy")
            return ""
        run.kill.check()
        audit.emit("phase", name="map")
        maps = codemap.RunMaps(cmd, run.dir / "codemap", codemap.graphify_version(cmd))
        head, res = maps.build("head", run.ws.path)
        if head is None:
            audit.emit("codemap.error", error=res.error, builds=maps.builds)
            return ""
        maps.head = head
        audit.emit("codemap.built", graph="head", commit=run.ws.head_sha(), nodes=res.nodes, edges=res.edges,
                   seconds=res.seconds, graphify=maps.version)
        if run.culprit and run.culprit.sha:
            src = run.dir / "codemap" / "before-src"
            if codemap.export_tree(run.ws.path, f"{run.culprit.sha}^", src):
                before, res = maps.build("before", src)
                shutil.rmtree(src / ".." / "before" / "cache", ignore_errors=True)
                if before is not None:
                    maps.before = before
                    head.previous = before
                    audit.emit("codemap.built", graph="before", commit=f"{run.culprit.sha[:12]}^", nodes=res.nodes,
                               edges=res.edges, seconds=res.seconds, graphify=maps.version)
        shutil.rmtree(run.dir / "codemap" / "before-src", ignore_errors=True)
        run.kill.check()
        run.maps = maps
        run.tools.enable_code_map(head)
        ctx = codemap.before_fix(head, maps.before, run.baseline.failing, run.where, culprit_diff)
        run.result.codemap = {"graphify": maps.version, "context": ctx.text, "broken": [b.to_dict() for b in ctx.broken],
                              "removed": ctx.removed, "added": ctx.added}
        audit.emit("codemap.context", chars=len(ctx.text), text=ctx.text, seeds=[head.describe(n) for n in ctx.seeds],
                   broken=[b.to_dict() for b in ctx.broken], removed=ctx.removed, added=ctx.added, panel=ctx.panel,
                   graphify=maps.version)
        return ctx.text

    def _impact_check(self, run: Run, check: Verification) -> Verification:
        """After the suite passes: map the fixed tree, list what the change touches, and refuse broken callers."""
        maps = run.maps
        if maps is None or maps.head is None:
            return check
        diff = run.ws.diff()
        after, res = maps.refresh_after(run.ws.path, diff)
        if after is None:
            run.audit.emit("codemap.error", error=res.error if res else "no map of the fixed tree", builds=maps.builds)
            return check
        if res is not None:
            run.audit.emit("codemap.built", graph="after", nodes=res.nodes, edges=res.edges, seconds=res.seconds,
                           graphify=maps.version)
        imp = codemap.after_fix(maps.head, after, diff, maps.before)
        run.impact = imp
        if run.result.codemap is not None:
            run.result.codemap["impact"] = imp.to_dict()
        run.audit.emit("codemap.impact", summary=imp.summary(), **imp.to_dict(), panel=imp.panel)
        if imp.ok:
            return Verification(True, check.reason + f"; impact check: {imp.summary()}", check.output)
        return Verification(False, "impact check (Graphify): " + "; ".join(b.text() for b in imp.broken[:3]),
                            codemap.impact_feedback(imp))

    def _verify_change(self, run: Run) -> Verification:
        """The three checks a model's change must pass: an honest diff, a green suite, and no lost tests."""
        cheats = suspicious_changes(run.ws.diff())
        if cheats:
            detail = "; ".join(cheats)
            run.audit.emit("policy.denied", tool="verify", rule="diff.suspicious", detail=detail)
            return Verification(False, f"diff rejected: it makes tests pass without fixing the cause ({detail}). "
                                       f"Remove that and fix the real defect.")
        suite = self._run_suite(run, "verify")
        if not suite.ok:
            return Verification(False, "the full test suite still fails", suite.output)
        before, after = run.baseline, parse_tests(suite.output)
        if before.known and after.known:
            if after.passed < before.passed + before.failed:
                detail = (f"{after.passed} tests pass now, but {before.passed + before.failed} tests ran before the "
                          f"change; tests have gone missing")
                run.audit.emit("policy.denied", tool="verify", rule="tests.lost", detail=detail)
                return Verification(False, detail, suite.output)
            if not before.errors and after.skipped > before.skipped:
                detail = f"{after.skipped} tests are skipped now, {before.skipped} were skipped before the change"
                run.audit.emit("policy.denied", tool="verify", rule="tests.skipped", detail=detail)
                return Verification(False, detail, suite.output)
            return Verification(True, f"full test suite passes ({after.describe()}; no test lost or skipped)",
                                suite.output)
        return Verification(True, "full test suite passes", suite.output)

    def _fix_pr_text(self, run: Run) -> tuple[str, str, str]:
        r = run.result
        cause = r.root_cause.strip().splitlines()[0][:72] if r.root_cause.strip() else "failing build"
        commit = f"fix: {cause}\n\n{r.summary}\n\nGuardian run {r.run_id}"
        body = (
            f"**Root cause**\n\n{r.root_cause}\n\n**Fix**\n\n{r.summary}\n\n"
            f"**Verification**\n\nGuardian reran `{run.repo.test_command}` in an isolated container after the "
            f"change and it passed. Protected paths (tests, CI, build config, requirements) were not modified."
        )
        if run.culprit and run.culprit.sha:
            body += (f"\n\n**Culprit commit**\n\n`{run.culprit.sha[:12]}` {run.culprit.subject} "
                     f"(found by bisect: {run.culprit.reason}).")
        if r.strategy == "fallback_model":
            body += "\n\nThe first model did not produce a verified fix; this one comes from the fallback model."
        body += self._impact_pr_text(run)
        return f"Guardian: fix {cause}", commit, body

    @staticmethod
    def _impact_pr_text(run: Run) -> str:
        imp = run.impact
        if imp is None:
            return ""
        def items(values: list[str], limit: int = 8) -> str:
            shown = ", ".join(f"`{v}`" for v in values[:limit])
            return (shown + (f" and {len(values) - limit} more" if len(values) > limit else "")) or "none"
        text = (f"\n\n**Impact check (Graphify code map)**\n\nChanged: {items(imp.changed)}. "
                f"Callers: {items(imp.callers)}. Tests that reach the change: {len(imp.tests)}, all of them in the "
                f"passing suite.")
        if imp.untested:
            text += f" Not reached by any test, worth a look in review: {items(imp.untested)}."
        fixed = (run.result.codemap or {}).get("broken") or []
        if fixed:
            text += " Broken links the culprit left, all resolved by this change: " + ", ".join(
                f"`{b['caller']}` → `{b['target']}`" for b in fixed[:6]) + "."
        return text

    def _revert_pr_text(self, run: Run) -> tuple[str, str, str]:
        r, c = run.result, run.culprit
        assert c is not None and c.sha is not None
        tried = "\n".join(f"- {a['strategy']}{' (' + a['model'] + ')' if a.get('model') else ''}: {a['reason']}"
                          for a in r.attempts if not a["ok"]) or "- none"
        protected = [f for f in run.ws.changed_files() if run.policy.is_protected(f)]
        body = (
            f"**This is a revert, not a fix.**\n\nGuardian bisected the failing build to commit `{c.sha[:12]}` "
            f"({c.subject}): {c.reason}.\n\n**Why a revert**\n\nThe automatic fix was tried first and did not pass "
            f"verification:\n{tried}\n\nReverting gets the branch green while the author reapplies the change "
            f"correctly.\n\n**Verification**\n\nGuardian reran `{run.repo.test_command}` in an isolated container "
            f"with the commit reverted and it passed."
        )
        if protected:
            body += (f"\n\nThe reverted commit had changed protected files, so this revert restores them too: "
                     f"{', '.join(protected)}. Review that carefully.")
        commit = f"Revert \"{c.subject}\"\n\nThis reverts commit {c.sha}.\n\n{c.reason}\n\nGuardian run {r.run_id}"
        return f"Guardian: revert \"{c.subject}\""[:120], commit, body

    def _commit_pending(self, run: Run, message: str) -> str | None:
        if not run.ws.changed_files():
            return None
        sha = run.ws.commit(message)
        run.audit.emit("commit", sha=sha, branch=run.branch,
                       files=run.ws.git("show", "--name-only", "--format=", sha).split())
        return sha

    def _publish(self, run: Run, title: str, commit_message: str, body: str) -> None:
        # the model wrote parts of this text, so it goes through the same redaction as the trace
        title, commit_message, body = (run.audit.redact(t) for t in (title, commit_message, body))
        body += self._team_pr_text(run)
        if "publish" in self.gates:
            run.ws.diff()  # marks new files so the diff below includes them
            pending = run.audit.redact(run.ws.git("diff", run.base_sha))
            decision = self._gate(run, "publish", "Publish the verified change",
                                  reason=f"{title}\n\n{run.result.summary}",
                                  details=f"{body}\n\n--- diff against {run.base_sha[:12]} ---\n{pending}")
            if not decision.approved:
                path = run.dir / "rejected.patch"
                path.write_text(pending)
                raise Rejected(f"A person ({decision.by}) declined to publish the verified change"
                               f"{': ' + decision.note if decision.note else ''}. It is saved as rejected.patch; "
                               f"nothing was committed or published.")
            if decision.note:
                body += f"\n\n**Approved by {decision.by}:** {decision.note}"
        self._commit_pending(run, commit_message)
        self._commit_regression_test(run)
        patch = run.dir / "fix.patch"
        patch.write_text(run.audit.redact(run.ws.git("diff", run.base_sha, "HEAD")))
        run.result.patch_path = str(patch)
        run.result.status = Status.FIXED
        if not self.publisher:
            run.audit.emit("publish.skipped", reason="no GitHub, GitLab or Gitea token for this repository; patch saved", patch=str(patch))
            return
        label = getattr(self.publisher, "label", "pull request")
        forge = getattr(getattr(self.publisher, "repo", None), "kind", "github")
        body += f"\n\nRun id: `{run.id}`. This {label} was opened by an agent and has not been reviewed by a human."
        run.audit.emit("publish.started", branch=run.branch, base=run.base_branch, forge=forge)
        run.result.pr_url = self.publisher.publish(run.ws, run.policy, run.branch, run.base_branch, title, body)
        run.audit.emit("publish.done", pr_url=run.result.pr_url, forge=forge)

    @staticmethod
    def _notification(result: RunResult) -> str:
        line = f"Guardian run {result.run_id}: {result.status.value}."
        if result.pr_url:
            line += f" PR: {result.pr_url}"
        return f"{line}\n{result.summary}"[:2000]


class DependencyDoctor(BuildDoctor):
    """Upgrades pinned dependencies that have published advisories, and repairs what the upgrade breaks."""

    kind = "deps"

    def __init__(self, settings: Settings, llm: LLMClient, advisories: AdvisorySource, **kwargs: Any):
        super().__init__(settings, llm, **kwargs)
        self.advisories = advisories

    def _body(self, run: Run) -> None:
        audit, result = run.audit, run.result
        present = ecosystems.detect(run.ws.path, run.repo)
        if not present:
            result.status = Status.NO_VULNERABILITIES
            result.summary = "No supported dependency manifest (requirements.txt, package.json); nothing to check."
            return

        audit.emit("phase", name="baseline")
        baseline = self._run_suite(run, "baseline")
        if not baseline.ok:
            result.status = Status.GAVE_UP
            result.summary = ("The test suite fails before any upgrade, so an upgrade could not be verified. "
                              "Run `guardian fix` first.")
            return
        run.baseline = parse_tests(baseline.output)

        audit.emit("phase", name="scan")
        plans: list[Upgrade] = []
        checked: list[str] = []
        skipped: list[str] = []
        by_eco: dict[str, list[Upgrade]] = {}
        for eco in present:
            pins, eco_skipped = eco.parse((run.ws.path / eco.manifest(run.repo)).read_text())
            found = plan_upgrades(pins, self.advisories, eco.osv_name)
            checked += [f"{eco.osv_name}:{p.name}@{p.version}" for p in pins]
            skipped += [f"{eco.osv_name}:{line}" for line in eco_skipped]
            plans += found
            by_eco[eco.osv_name] = [u for u in found if u.fixable]
        audit.emit("advisories.found", checked=checked, skipped=skipped, vulnerable=[u.to_dict() for u in plans])
        fixable = [u for u in plans if u.fixable]
        unfixable = [u for u in plans if not u.fixable]
        if not plans:
            result.status = Status.NO_VULNERABILITIES
            result.summary = f"Checked {len(checked)} pinned dependencies; none has a known advisory."
            return
        if not fixable:
            result.status = Status.GAVE_UP
            result.summary = "Vulnerable dependencies have no fixed release yet: " + _describe(unfixable)
            return

        audit.emit("phase", name="upgrade")
        for eco in present:
            if by_eco.get(eco.osv_name):
                path = run.ws.path / eco.manifest(run.repo)
                path.write_text(eco.rewrite(path.read_text(), by_eco[eco.osv_name]))
        # install before committing, so updated lockfiles land in the same commit as the manifests
        self._install_dependencies(run, phase="upgrade", update_lock=True)
        bump = self._commit_pending(run, "deps: upgrade vulnerable dependencies\n\n" + _describe(fixable))
        audit.emit("deps.upgraded", commit=bump, upgrades=[u.to_dict() for u in fixable])

        after = self._run_suite(run, "after_upgrade")
        result.root_cause = "Known vulnerabilities in pinned dependencies: " + _describe(fixable)
        if after.ok:
            result.summary = "Upgraded; the full test suite passes without code changes."
        else:
            run.baseline = parse_tests(after.output)
            run.where = locations(after.output)
            code_map = self._map_repository(run)
            task = prompts.dependency_task(run.branch, run.repo.test_command, _describe(fixable), after.output,
                                           code_map=code_map,
                                           new_api=self._package_api(run, fixable))
            if not self._ladder(run, task, allow_revert=False):
                if result.status is Status.GAVE_UP:
                    result.summary = f"Upgrade breaks the build and the agent stopped: {result.summary}"
                return
            result.root_cause = "Known vulnerabilities in pinned dependencies: " + _describe(fixable)
            result.summary = f"Upgraded and adapted the code to the new versions. {result.summary}"
        if unfixable:
            result.summary += " Still vulnerable, no fix released: " + _describe(unfixable)
        self._publish(run, *self._deps_pr_text(run, fixable, unfixable, changed_code=not after.ok))

    def _package_api(self, run: Run, upgrades: list[Upgrade]) -> str:
        """The public API of each upgraded Python package as installed, so the model need not guess it.

        The model's tools only see the repository, and a live model otherwise spends its steps trying to
        inspect the new library. Runs in the sandbox, offline; best effort, empty on any failure.
        """
        names = []
        for u in upgrades:
            name = u.pin.name.lower().replace("-", "_")
            if u.ecosystem == "PyPI" and re.fullmatch(r"[a-z0-9_.]{1,100}", name):
                names.append(name)
        if not names:
            return ""
        try:
            result = run.sandbox.run(f"python3 -c {_quote(API_PROBE)} {' '.join(names)}", 60)
        except Exception:  # noqa: BLE001 - a missing API listing must never stop the run
            return ""
        run.audit.emit("deps.api", packages=names, ok=result.ok, output=truncate(result.output, 3000))
        return truncate(result.output, 4000) if result.ok else ""

    def _deps_pr_text(self, run: Run, fixable: list[Upgrade], unfixable: list[Upgrade],
                      changed_code: bool) -> tuple[str, str, str]:
        names = ", ".join(f"{u.pin.name} {u.pin.version} → {u.target}" for u in fixable)
        rows = "\n".join(
            f"| {u.pin.name} | {u.pin.version} | {u.target} | "
            f"{', '.join(a.id + (' (' + ', '.join(a.aliases) + ')' if a.aliases else '') for a in u.advisories)} |"
            for u in fixable
        )
        body = f"**Security upgrades**\n\n| Package | From | To | Advisories |\n| --- | --- | --- | --- |\n{rows}\n\n"
        if changed_code:
            body += f"**Code changes for the new versions**\n\n{run.result.summary}\n\n"
        if unfixable:
            body += f"**Not fixed (no release with a fix yet)**\n\n{_describe(unfixable)}\n\n"
        body += (f"**Verification**\n\nDependencies were reinstalled without running package build or install "
                 f"scripts, and `{run.repo.test_command}` passed in an isolated container with no network.")
        body += self._impact_pr_text(run)
        return f"Guardian: security upgrade {names}"[:120], f"fix: adapt code to {names}", body


API_PROBE = r'''
import importlib, inspect, sys
for name in sys.argv[1:]:
    try:
        mod = importlib.import_module(name)
    except Exception as exc:
        print(f"{name}: could not import ({exc.__class__.__name__})")
        continue
    print(f"{name} {getattr(mod, '__version__', '')}".rstrip() + ":")
    for attr in sorted(dir(mod)):
        obj = getattr(mod, attr, None)
        if attr.startswith("_") or not callable(obj) or inspect.ismodule(obj):
            continue
        try:
            sig = str(inspect.signature(obj))
        except (TypeError, ValueError):
            sig = "(...)"
        doc = (inspect.getdoc(obj) or "").strip().splitlines()
        print(f"  {attr}{sig}" + (f"  # {doc[0][:120]}" if doc else ""))
'''


def _quote(text: str) -> str:
    return "'" + text.replace("'", "'\"'\"'") + "'"


def _describe(upgrades: list[Upgrade]) -> str:
    parts = []
    for u in upgrades:
        ids = ", ".join(a.id for a in u.advisories)
        parts.append(f"{u.pin.name} {u.pin.version} -> {u.target or 'no fix'} ({ids})")
    return "; ".join(parts)
