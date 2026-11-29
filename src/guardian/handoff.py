"""The last rung of the ladder: a written hand-off for the human who has to take over.

Written whenever a build or dependency run ends without a verified change. Everything in it comes
from the run's own state and trace, so it says what Guardian measured and tried, not what a model
claimed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .doctor import Run

NEXT_STEP = {
    "flaky": "Stabilise or quarantine the tests listed below. Guardian will not change code for a failure it cannot reproduce.",
    "gave_up": "Read the agent's reason below. It usually means the tests and the code disagree in a way only an owner can settle.",
    "unverified": "The model's attempts are saved as attempt-*.patch in the run folder. They did not pass the full suite.",
    "budget_exceeded": "Raise the budget in .env if the repository needs more steps, or fix by hand using the diagnosis below.",
    "killed": "A person stopped this run. Nothing was published. Run `guardian resume` if the global stop is still on.",
    "error": "Check the error below (model provider, git or install). Run the same command again once it is resolved.",
}


def _quote(text: str, limit: int = 1500) -> str:
    text = text.strip()
    if len(text) > limit:
        text = text[:limit] + "\n... (shortened; the full text is in events.jsonl)"
    return "\n".join("> " + line for line in text.splitlines()) or "> (empty)"


def write_handoff(run: "Run", events: list[dict[str, Any]]) -> str:
    r = run.result
    lines = [
        f"# Hand-off: run {r.run_id}",
        "",
        f"**Outcome:** `{r.status.value}`. Nothing was published.",
        "",
        r.summary or "(no summary)",
        "",
        "## What to do next",
        "",
        NEXT_STEP.get(r.status.value, "Review the trace."),
        "",
        "## What Guardian measured",
        "",
        f"- Repository: `{run.source}`" + (f", commit `{run.base_sha[:12]}` on `{run.base_branch}`" if run.base_sha else ""),
    ]
    if run.repo is not None:
        lines.append(f"- Test command: `{run.repo.test_command}`")
    if run.baseline.known:
        lines.append(f"- Test results before any change: {run.baseline.describe()}")
    if run.baseline.failing:
        lines += ["- Failing tests:"] + [f"  - `{name}`" for name in run.baseline.failing]
    if run.where:
        lines += ["- Source lines in the tracebacks:"] + [f"  - `{loc}`" for loc in run.where]
    if run.flaky:
        lines += ["- Failed in only some runs (possibly flaky):"] + [f"  - `{name}`" for name in run.flaky]
    if run.culprit is not None:
        if run.culprit.sha:
            lines.append(f"- Culprit commit (bisect): `{run.culprit.sha[:12]}` {run.culprit.subject}. {run.culprit.reason}.")
        else:
            lines.append(f"- Bisect: no single commit blamed ({run.culprit.reason}).")

    lines += ["", "## What was tried", ""]
    if r.attempts:
        lines += ["| Strategy | Model | Result |", "| --- | --- | --- |"]
        lines += [f"| {a['strategy']} | {a.get('model') or '-'} | {a['reason'].replace('|', '/')} |" for a in r.attempts]
    else:
        lines.append("No repair strategy was started.")

    denied = [e for e in events if e["type"] == "policy.denied"]
    if denied:
        lines += ["", "## Actions the policy refused", ""]
        lines += [f"- `{e['data'].get('rule')}`: {e['data'].get('detail')}" for e in denied[:20]]

    said = [e["data"].get("reason", "") for e in events if e["type"] == "decision"]
    if said:
        lines += ["", "## The agent's own reason (model text, not verified)", "", _quote(said[-1])]
    errors = [e["data"].get("error", "") for e in events if e["type"] == "run.error"]
    if errors:
        lines += ["", "## Errors", ""] + [f"- {err}" for err in errors[:10]]

    lines += [
        "",
        "## Reproduce",
        "",
        "```",
        f"guardian show {r.run_id}          # the full trace",
        f"guardian verify-trace {r.run_id}  # check the trace was not edited",
        "```",
        "",
        f"Steps {run.meter.steps}, tokens {run.meter.input_tokens + run.meter.output_tokens}, "
        f"cost ${run.meter.cost_usd:.4f}.",
        "",
    ]
    return "\n".join(lines)
