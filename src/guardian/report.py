"""The run report: written at the end of every run, from the run's own trace.

Every run (fix, deps, incident) leaves three files in its run folder:

    report.md    for people and pull requests
    report.html  a standalone page, printable, linked from the dashboard
    report.json  the same facts for tools

Everything in the report is measured by Guardian or copied from the hash-chained trace. The only
model-written part is the optional summary at the top from the reporter agent, and it is labelled
as such. `build_summary` rolls every run in a folder up into one SUMMARY report.
"""

from __future__ import annotations

import html
import json
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .audit import AuditLog, read_events, verify_chain

if TYPE_CHECKING:
    from .doctor import Meter, RunResult
    from .killswitch import KillSwitch
    from .llm import LLMClient

STATUS_LABEL = {
    "fixed": ("good", "Fixed and verified"),
    "no_failure": ("good", "Nothing to fix"),
    "no_vulnerabilities": ("good", "No vulnerable dependencies"),
    "resolved": ("good", "Incident resolved and verified"),
    "not_reproduced": ("good", "Alert did not reproduce"),
    "flaky": ("warn", "Flaky test, handed to a human"),
    "gave_up": ("warn", "Handed to a human"),
    "unverified": ("warn", "No fix passed verification"),
    "escalated": ("warn", "Escalated to a human"),
    "budget_exceeded": ("warn", "Stopped at the budget limit"),
    "rejected": ("warn", "Declined by a human at an approval gate"),
    "killed": ("bad", "Stopped by the kill switch"),
    "error": ("bad", "Stopped on an error"),
    "interrupted": ("bad", "Interrupted"),
}

NEXT_STEP = {
    "fixed": "Review and merge the pull request (or apply fix.patch).",
    "no_failure": "Nothing to do.",
    "no_vulnerabilities": "Nothing to do.",
    "resolved": "Read the postmortem and merge the follow-up fix, if one was opened.",
    "not_reproduced": "Check the alert rule if this keeps happening.",
    "flaky": "Stabilise or quarantine the flaky tests listed in the hand-off.",
    "gave_up": "Read handoff.md: it lists what was measured and tried.",
    "unverified": "Read handoff.md; the failed attempts are saved as attempt-*.patch.",
    "escalated": "A human must take over the incident; the postmortem has the evidence.",
    "budget_exceeded": "Raise the budget or fix by hand using the hand-off.",
    "rejected": "The change was not published. rejected.patch holds it if you change your mind.",
    "killed": "Nothing was published. Run again when ready (guardian resume clears a global stop).",
    "error": "Fix the error below and run the same command again.",
}


# --------------------------------------------------------------------------------------- closing a run


def tally(result: "RunResult", meter: "Meter") -> None:
    result.steps = meter.steps
    result.input_tokens, result.output_tokens = meter.input_tokens, meter.output_tokens
    result.cost_usd = meter.cost_usd
    result.duration_s = round(time.monotonic() - meter.started, 2)
    result.usage = {role: dict(v) for role, v in meter.by_role.items()}


def close_run(run_dir: Path, audit: AuditLog, result: "RunResult", meter: "Meter", reporter: "LLMClient | None",
              kill: "KillSwitch", prices: tuple[float, float] = (0.0, 0.0)) -> None:
    """Finish a run: the reporter's summary (when the team has one), run.finished, result.json, the report.

    Shared by the build doctor and the incident responder. The report never costs the result: any
    failure while writing it is recorded and swallowed.
    """
    tally(result, meter)
    result.report_path = str(run_dir / "report.md")
    if reporter is not None and result.status.value != "killed" and not kill.requested():
        try:
            draft = render_markdown(build_report(run_dir, result.to_dict()))
            ai_summary(reporter, draft, kill, audit, meter, prices)
        except Exception as exc:  # the summary is a convenience
            audit.emit("agent.error", role="reporter", error=f"{exc.__class__.__name__}: {exc}")
        tally(result, meter)
    audit.emit("run.finished", **result.to_dict())
    (run_dir / "result.json").write_text(json.dumps(audit.redact(result.to_dict()), indent=2))
    try:
        write_report(run_dir)
    except Exception as exc:
        (run_dir / "report.md").write_text(f"# Run {run_dir.name}\n\nThe report could not be built: "
                                           f"{exc.__class__.__name__}: {exc}\n\nSee events.jsonl.\n")


def ai_summary(llm: "LLMClient", draft_md: str, kill: "KillSwitch", audit: AuditLog, meter: "Meter",
               prices: tuple[float, float]) -> str | None:
    """Ask the reporter agent for a short plain-language summary of the measured report."""
    from . import prompts
    from .doctor import complete_with_kill
    from .tools import role_tools

    messages: list[dict[str, Any]] = [{"role": "system", "content": prompts.REPORTER_SYSTEM},
                                      {"role": "user", "content": prompts.reporter_task(draft_md)}]
    audit.emit("agent.started", role="reporter", model=llm.model)
    for _ in range(2):
        meter.steps += 1
        audit.emit("step.started", step=meter.steps, role="reporter")
        response = complete_with_kill(llm, messages, role_tools("reporter"), kill, "reporter")
        meter.add(response, role="reporter", model=llm.model, price_in=prices[0], price_out=prices[1])
        audit.emit("llm.response", step=meter.steps, role="reporter", model=llm.model, content=response.content,
                   tool_calls=[{"name": t.name, "arguments": t.arguments} for t in response.tool_calls],
                   input_tokens=response.input_tokens, output_tokens=response.output_tokens,
                   cost_usd_total=meter.cost_usd)
        text = ""
        for call in response.tool_calls:
            if call.name == "submit_summary" and isinstance(call.arguments, dict):
                text = str(call.arguments.get("summary") or "")
        if not text and not response.tool_calls and response.content:
            text = response.content  # small local models often just answer in text; that is fine here
        text = " ".join(text.split())[:2000]
        if text:
            audit.emit("report.summary", role="reporter", model=llm.model, text=text)
            audit.emit("agent.finished", role="reporter", model=llm.model, decision="submit_summary")
            return text
        if not response.rejected:
            messages.append(response.as_message())
        messages.append({"role": "user", "content": "Call submit_summary with the summary text."})
    audit.emit("agent.finished", role="reporter", model=llm.model, decision=None, reason="no summary")
    return None


# --------------------------------------------------------------------------------------- building the report


def _diff_stats(patch: str) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"diff --git a/(.+?) b/(.+)$", line)
            current = {"file": m.group(2) if m else line[11:], "added": 0, "removed": 0}
            files.append(current)
        elif current is not None and line.startswith("+") and not line.startswith("+++"):
            current["added"] += 1
        elif current is not None and line.startswith("-") and not line.startswith("---"):
            current["removed"] += 1
    return files


def _endpoint(model: str, endpoints: dict[str, str], role: str) -> str:
    if role in endpoints:
        return endpoints[role]
    if model.startswith("scripted") or model == "none":
        return "scripted" if model != "none" else "none"
    return ""


def build_report(run_dir: Path, result: dict[str, Any] | None = None) -> dict[str, Any]:
    events = list(read_events(run_dir / "events.jsonl"))
    if result is None:
        path = run_dir / "result.json"
        result = json.loads(path.read_text()) if path.exists() else {}
    started = next((e for e in events if e["type"] == "run.started"), {"data": {}, "ts": None})
    sd = started["data"]
    by_type: dict[str, list[dict[str, Any]]] = {}
    for e in events:
        by_type.setdefault(e["type"], []).append(e)

    def datas(kind: str) -> list[dict[str, Any]]:
        return [e["data"] for e in by_type.get(kind, [])]

    status = result.get("status", "running")
    tone, label = STATUS_LABEL.get(status, ("", status))

    # the team: who took part, on which model, with what usage
    team = dict(result.get("team") or {})
    if not team and sd.get("model"):
        team = {"incident" if sd.get("kind") == "incident" else "fixer": sd["model"]}
    endpoints = sd.get("team_endpoints") or {}
    usage = result.get("usage") or {}
    if not usage:  # an older trace: rebuild token counts from the replies
        for d in datas("llm.response"):
            role = d.get("role") or ("incident" if sd.get("kind") == "incident" else "fixer")
            u = usage.setdefault(role, {"models": [], "calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0})
            u["calls"] += 1
            u["input_tokens"] += d.get("input_tokens") or 0
            u["output_tokens"] += d.get("output_tokens") or 0
    roster = []
    order = ["planner", "fixer", "fixer (fallback)", "reviewer", "tester", "reporter", "incident"]
    for role, model in sorted(team.items(), key=lambda kv: order.index(kv[0]) if kv[0] in order else 99):
        base = role.split(" ")[0]
        u = usage.get(base, {}) if " " not in role else {}
        roster.append({"role": role, "model": model, "endpoint": _endpoint(model, endpoints, role),
                       "calls": u.get("calls", 0), "input_tokens": u.get("input_tokens", 0),
                       "output_tokens": u.get("output_tokens", 0), "cost_usd": u.get("cost_usd", 0.0)})

    # phases with their durations
    phases = []
    stamps = [(e["data"].get("name", ""), e["ts"]) for e in by_type.get("phase", [])]
    end_ts = events[-1]["ts"] if events else None
    for i, (name, ts) in enumerate(stamps):
        nxt = stamps[i + 1][1] if i + 1 < len(stamps) else end_ts
        phases.append({"name": name, "at": ts, "seconds": _seconds(ts, nxt)})

    diag = (datas("diagnosis") or [{}])[-1]
    tests = [{"phase": d.get("phase"), "passed": d.get("passed"), "timed_out": d.get("timed_out"),
              "duration_s": d.get("duration_s"), "counts": _describe_counts(d.get("counts"))}
             for d in datas("tests.result")]
    verification = [{"ok": d.get("ok"), "reason": d.get("reason"), "strategy": d.get("strategy", "model"),
                     "files": d.get("changed_files") or []} for d in datas("verify.result")]

    requested = {d.get("id"): d for d in datas("approval.requested")}
    approvals = []
    for d in datas("approval.decided"):
        req = requested.get(d.get("id"), {})
        approvals.append({"gate": req.get("gate") or d.get("gate") or "action", "action": req.get("action", ""),
                          "target": req.get("target"), "approved": d.get("approved"), "by": d.get("by"),
                          "note": d.get("note", ""), "waited_s": d.get("waited_s")})
    for n, req in requested.items():
        if not any(a for a in datas("approval.decided") if a.get("id") == n):
            approvals.append({"gate": req.get("gate") or "action", "action": req.get("action", ""), "approved": None,
                              "by": "", "note": "waiting", "waited_s": None})

    denied = [{"rule": d.get("rule"), "detail": d.get("detail"), "role": d.get("role") or "fixer",
               "tool": d.get("tool")} for d in datas("policy.denied")]
    patch_path = run_dir / "fix.patch"
    changes = _diff_stats(patch_path.read_text(errors="replace")) if patch_path.exists() else []
    budget = sd.get("budget") or {}
    ok, count, message = verify_chain(run_dir / "events.jsonl")
    summary_ev = (datas("report.summary") or [None])[-1]
    actions = [{"action": d.get("action"), "tier": d.get("tier"), "target": d.get("target")}
               for d in datas("action.started")]

    return {
        "run_id": run_dir.name,
        "kind": sd.get("kind") or result.get("kind"),
        "trigger": sd.get("trigger") or result.get("trigger"),
        "source": sd.get("source"),
        "started_at": started.get("ts"),
        "finished_at": end_ts,
        "status": status,
        "tone": tone,
        "headline": label,
        "next_step": NEXT_STEP.get(status, "Review the trace."),
        "summary": result.get("summary", ""),
        "root_cause": result.get("root_cause", ""),
        "strategy": result.get("strategy", ""),
        "culprit": result.get("culprit"),
        "pr_url": result.get("pr_url"),
        "files": {k: result.get(k) for k in ("patch_path", "handoff_path", "postmortem_path") if result.get(k)},
        "ai_summary": {"model": summary_ev.get("model"), "text": summary_ev.get("text")} if summary_ev else None,
        "team": roster,
        "gates": sd.get("gates") or [],
        "phases": phases,
        "diagnosis": {"tests": diag.get("tests"), "locations": diag.get("locations") or [],
                      "flaky": diag.get("flaky") or [], "culprit": diag.get("culprit")},
        "codemap": _codemap_section(datas),
        "plan": result.get("plan"),
        "attempts": result.get("attempts") or [],
        "reviews": result.get("reviews") or [],
        "regression_test": result.get("regression_test"),
        "approvals": approvals,
        "tests": tests,
        "verification": verification,
        "actions": actions,
        "changes": changes,
        "safety": {"denied": denied, "loops": len(by_type.get("loop.detected", [])),
                   "invalid_tool_calls": len(by_type.get("llm.rejected", [])),
                   "errors": [d.get("error") for d in datas("run.error") + datas("agent.error")]},
        "usage": {"steps": result.get("steps", 0), "max_steps": budget.get("max_steps"),
                  "tokens": (result.get("input_tokens") or 0) + (result.get("output_tokens") or 0),
                  "max_tokens": budget.get("max_tokens"), "cost_usd": result.get("cost_usd", 0.0),
                  "max_cost_usd": budget.get("max_cost_usd"), "duration_s": result.get("duration_s"),
                  "max_wall_s": budget.get("max_wall_s"),
                  "human_wait_s": round(sum(a.get("waited_s") or 0 for a in approvals), 1)},
        "integrity": {"ok": ok, "events": count, "message": message},
    }


def _codemap_section(datas: Any) -> dict[str, Any] | None:
    """Stage 9: what Graphify mapped, what the fixer was told, and every impact check."""
    ctx = (datas("codemap.context") or [None])[-1]
    skipped = (datas("codemap.skipped") or [None])[-1]
    if ctx is None:
        return {"skipped": skipped["reason"]} if skipped else None
    builds = datas("codemap.built")
    impacts = datas("codemap.impact")
    return {"graphify": ctx.get("graphify"), "builds": [{k: b.get(k) for k in ("graph", "nodes", "edges", "seconds")}
                                                          for b in builds],
            "text": ctx.get("text") or "", "chars": ctx.get("chars", 0), "broken": ctx.get("broken") or [],
            "impacts": [{k: i.get(k) for k in ("ok", "summary", "changed", "callers", "tests", "untested", "broken")}
                        for i in impacts]}


def _seconds(a: str | None, b: str | None) -> float | None:
    from datetime import datetime

    try:
        return round((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds(), 1)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _describe_counts(counts: dict[str, Any] | None) -> str:
    if not counts:
        return ""
    keys = ("passed", "failed", "errors", "skipped")
    return ", ".join(f"{counts[k]} {k}" for k in keys if counts.get(k))


# --------------------------------------------------------------------------------------- rendering


def _cell(text: Any) -> str:
    return str(text if text is not None else "-").replace("|", "/").replace("\n", " ")


def render_markdown(r: dict[str, Any]) -> str:
    L: list[str] = [f"# Guardian report: run {r['run_id']}", ""]
    L += [f"**{r['headline']}** (`{r['status']}`) · {r.get('kind') or '?'} run · trigger `{r.get('trigger') or '?'}`"
          f" · {r.get('source') or ''}", ""]
    if r.get("ai_summary") and r["ai_summary"].get("text"):
        L += ["## Summary", "", r["ai_summary"]["text"], "",
              f"_Written by the reporter agent ({r['ai_summary']['model']}) from the measured facts below._", ""]
    L += ["## Result", "", r["summary"] or "(no summary)", ""]
    if r.get("root_cause"):
        L += [f"**Root cause:** {r['root_cause']}", ""]
    facts = []
    if r.get("strategy"):
        facts.append(f"- Strategy: `{r['strategy']}`")
    if r.get("culprit"):
        facts.append(f"- Culprit commit (bisect): `{str(r['culprit'])[:12]}`")
    if r.get("pr_url"):
        facts.append(f"- Pull request: {r['pr_url']}")
    for name, path in r["files"].items():
        facts.append(f"- {name.replace('_path', '').replace('_', ' ').title()}: `{Path(path).name}`")
    facts.append(f"- Next step: {r['next_step']}")
    L += facts + [""]

    if r["team"]:
        L += ["## Agent team", "", "| Role | Model | Endpoint | Calls | Tokens in | Tokens out | Cost (USD) |",
              "| --- | --- | --- | --- | --- | --- | --- |"]
        L += [f"| {t['role']} | `{t['model']}` | {t['endpoint'] or '-'} | {t['calls']} | {t['input_tokens']} | "
              f"{t['output_tokens']} | {t['cost_usd']:.4f} |" for t in r["team"]]
        if r.get("gates"):
            L += ["", f"Human approval gates: {', '.join(r['gates'])}."]
        L.append("")

    if r["phases"]:
        L += ["## Timeline", "", "| Phase | Started | Seconds |", "| --- | --- | --- |"]
        L += [f"| {p['name']} | {str(p['at'])[11:19]} | {p['seconds'] if p['seconds'] is not None else '-'} |"
              for p in r["phases"]]
        L.append("")

    d = r["diagnosis"]
    if d.get("tests") or d.get("locations") or d.get("culprit"):
        L += ["## Diagnosis (measured by Guardian)", ""]
        tests = d.get("tests") or {}
        if tests.get("failing"):
            L += ["Failing tests:"] + [f"- `{t}`" for t in tests["failing"][:15]]
        if d.get("locations"):
            L += ["", "Source lines in the tracebacks:"] + [f"- `{x}`" for x in d["locations"][:10]]
        if d.get("flaky"):
            L += ["", "Possibly flaky:"] + [f"- `{x}`" for x in d["flaky"]]
        c = d.get("culprit") or {}
        if c.get("sha"):
            L += ["", f"Culprit: `{c['sha'][:12]}` {c.get('subject', '')} ({c.get('reason', '')})."]
        L.append("")

    cm = r.get("codemap")
    if cm and cm.get("skipped"):
        L += ["## Code map (Graphify)", "", f"No code map: {cm['skipped']}.", ""]
    elif cm:
        head = next((b for b in cm["builds"] if b["graph"] == "head"), {})
        L += ["## Code map (Graphify)", "",
              f"Graphify {cm.get('graphify') or ''} mapped the commit under repair ({head.get('nodes', '?')} nodes, "
              f"{head.get('edges', '?')} links) with no model and no repository code run. Graphs built: "
              + ", ".join(f"{b['graph']} ({b['seconds']}s)" for b in cm["builds"]) + ".", "",
              f"Broken links found before the fix: {len(cm['broken'])}. Context sent to the fixer: {cm['chars']} "
              f"characters.", ""]
        if cm["text"]:
            L += ["```text", cm["text"], "```", ""]
        for n, imp in enumerate(cm["impacts"], start=1):
            L += [f"Impact check {n}: **{'passed' if imp['ok'] else 'refused the change'}**: {imp['summary']}.", ""]

    if r.get("plan"):
        p = r["plan"]
        L += [f"## Plan (planner: `{p.get('model')}`, model-written)", "", f"- Root cause: {p.get('root_cause')}",
              f"- Files: {p.get('files') or '-'}", f"- Steps: {p.get('steps')}", ""]

    if r["attempts"]:
        L += ["## Repair ladder", "", "| Strategy | Model | Result |", "| --- | --- | --- |"]
        L += [f"| {a['strategy']} | {a.get('model') or '-'} | {_cell(a['reason'])} |" for a in r["attempts"]]
        L.append("")

    if r["reviews"]:
        L += ["## Code review", "", "| Round | Reviewer | Verdict | Comments |", "| --- | --- | --- | --- |"]
        for v in r["reviews"]:
            verdict = "approved" if v["approved"] else ("no decision" if v["approved"] is None else "changes requested")
            L.append(f"| {v['round']} | `{v['model']}` | {verdict} | {_cell(v['comments'])[:500]} |")
        L.append("")

    t = r.get("regression_test")
    if t:
        L += ["## Regression test", ""]
        if t.get("proven"):
            L += [f"`{t['path']}` from the tester agent (`{t['model']}`): **proven**. It fails on the code before the "
                  f"fix ({t.get('before') or 'failed'}) and passes after it ({t.get('after') or 'passed'}). "
                  + ("Committed with the fix." if t.get("committed") else "Saved in the run folder, not committed.")]
        else:
            L += [f"No proven test (tester `{t.get('model')}`): {t.get('reason') or 'not submitted'}."]
        L.append("")

    if r["approvals"]:
        L += ["## Human decisions", "", "| Gate | Action | Decision | By | Note | Waited (s) |",
              "| --- | --- | --- | --- | --- | --- |"]
        for a in r["approvals"]:
            dec = "approved" if a["approved"] else ("waiting" if a["approved"] is None else "declined")
            L.append(f"| {a['gate']} | {_cell(a['action'])} | {dec} | {_cell(a['by'])} | {_cell(a['note'])} | "
                     f"{a['waited_s'] if a['waited_s'] is not None else '-'} |")
        L.append("")

    if r["actions"]:
        L += ["## Runbook actions", ""] + [f"- {a['action']} ({a['tier']})" + (f" to `{str(a['target'])[:12]}`"
                                                                                 if a.get("target") else "")
                                           for a in r["actions"]] + [""]

    if r["tests"] or r["verification"]:
        L += ["## Verification", ""]
        for x in r["tests"]:
            state = "passed" if x["passed"] else ("timed out" if x["timed_out"] else "failed")
            L.append(f"- Suite `{x['phase']}`: {state}" + (f" ({x['counts']})" if x["counts"] else "")
                     + (f", {x['duration_s']}s" if x.get("duration_s") is not None else ""))
        for v in r["verification"]:
            L.append(f"- Check ({v['strategy']}): {'accepted' if v['ok'] else 'rejected'}: {v['reason']}")
        L.append("")

    if r["changes"]:
        L += ["## Changes", "", "| File | Added | Removed |", "| --- | --- | --- |"]
        L += [f"| `{c['file']}` | {c['added']} | {c['removed']} |" for c in r["changes"]]
        L.append("")

    s = r["safety"]
    L += ["## Safety", "", f"- Actions refused by policy: {len(s['denied'])}",
          f"- Repeated-call loops caught: {s['loops']}", f"- Invalid tool calls from models: {s['invalid_tool_calls']}"]
    L += [f"  - `{x['rule']}` ({x['role']}): {_cell(x['detail'])[:200]}" for x in s["denied"][:15]]
    if s["errors"]:
        L += ["- Errors:"] + [f"  - {_cell(e)[:300]}" for e in s["errors"][:10]]
    L.append("")

    u = r["usage"]
    L += ["## Budget", "", "| | Used | Limit |", "| --- | --- | --- |",
          f"| Steps | {u['steps']} | {u.get('max_steps') or '-'} |",
          f"| Tokens | {u['tokens']:,} | {u.get('max_tokens') or '-'} |",
          f"| Cost (USD) | {u['cost_usd']:.4f} | {u.get('max_cost_usd') if u.get('max_cost_usd') is not None else '-'} |",
          f"| Time (s) | {u.get('duration_s')} | {u.get('max_wall_s') or '-'} |"]
    if u.get("human_wait_s"):
        L.append(f"| Waiting for humans (s, not charged) | {u['human_wait_s']} | |")
    i = r["integrity"]
    L += ["", "## Trace integrity", "", f"{'Intact' if i['ok'] else 'BROKEN'}: {i['message']} ({i['events']} events). "
          f"Check it yourself with `guardian verify-trace {r['run_id']}`.", ""]
    return "\n".join(L)


CSS = """
:root{--bg:#f6f7f9;--panel:#fff;--text:#16181d;--muted:#5d6470;--line:#e2e5ea;--good:#0f7b4f;--good-bg:#e5f5ee;
--warn:#9a5b00;--warn-bg:#fff4e0;--bad:#b42318;--bad-bg:#fdecea;--accent:#2f5bd3;--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--panel:#171a21;--text:#e8eaee;--muted:#9aa3b2;--line:#2a2f3a;
--good:#4cc38a;--good-bg:#11291f;--warn:#f0b54a;--warn-bg:#2b2213;--bad:#ff7b72;--bad-bg:#2d1615;--accent:#7aa2ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.55 system-ui,-apple-system,Segoe UI,sans-serif}
main{max-width:980px;margin:0 auto;padding:28px 16px 60px}h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:28px 0 10px}
.meta{color:var(--muted);font-size:13px}.badge{display:inline-block;padding:3px 10px;border-radius:999px;font-weight:700;font-size:13px}
.good{background:var(--good-bg);color:var(--good)}.warn{background:var(--warn-bg);color:var(--warn)}.bad{background:var(--bad-bg);color:var(--bad)}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px 18px;margin:12px 0}
.ai{border-left:4px solid var(--accent)}.small{font-size:12.5px;color:var(--muted)}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}.kpi{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px 12px}
.kpi b{display:block;font-size:20px}.kpi span{color:var(--muted);font-size:12px}
table{width:100%;border-collapse:collapse;font-size:13.5px}th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:600}code{font-family:var(--mono);font-size:12.5px}.wrap{overflow-x:auto}
ul{margin:6px 0;padding-left:20px}@media print{body{background:#fff}.card{break-inside:avoid}}
"""


def _e(x: Any) -> str:
    return html.escape(str(x if x is not None else "-"))


def _table(head: list[str], rows: list[list[Any]]) -> str:
    return ("<div class=wrap><table><tr>" + "".join(f"<th>{_e(h)}</th>" for h in head) + "</tr>"
            + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows) + "</table></div>")


def render_html(r: dict[str, Any]) -> str:
    u = r["usage"]
    parts = [f"<h1>Guardian report · run {_e(r['run_id'])}</h1>",
             f"<div class=meta>{_e(r.get('kind'))} run · trigger {_e(r.get('trigger'))} · {_e(r.get('source'))} · "
             f"started {_e(str(r.get('started_at'))[:19].replace('T', ' '))} UTC</div>",
             f"<p><span class='badge {r['tone']}'>{_e(r['headline'])}</span></p>"]
    if r.get("ai_summary") and r["ai_summary"].get("text"):
        parts.append(f"<div class='card ai'><b>Summary</b><p>{_e(r['ai_summary']['text'])}</p>"
                     f"<div class=small>Written by the reporter agent ({_e(r['ai_summary']['model'])}) from the measured "
                     f"facts below.</div></div>")
    body = f"<p>{_e(r['summary'])}</p>"
    if r.get("root_cause"):
        body += f"<p><b>Root cause.</b> {_e(r['root_cause'])}</p>"
    body += f"<p><b>Next step.</b> {_e(r['next_step'])}</p>"
    if r.get("pr_url"):
        body += f"<p><b>Pull request.</b> <a href='{_e(r['pr_url'])}'>{_e(r['pr_url'])}</a></p>"
    parts.append(f"<div class=card><b>Result</b>{body}</div>")
    kpis = [("Strategy", r.get("strategy") or "-"), ("Steps", f"{u['steps']} / {u.get('max_steps') or '-'}"),
            ("Tokens", f"{u['tokens']:,}"), ("Cost", f"${u['cost_usd']:.4f}"), ("Time", f"{u.get('duration_s')}s"),
            ("Policy refusals", len(r["safety"]["denied"])), ("Human decisions", len(r["approvals"]))]
    parts.append("<div class=kpis>" + "".join(f"<div class=kpi><b>{_e(v)}</b><span>{_e(k)}</span></div>"
                                              for k, v in kpis) + "</div>")
    if r["team"]:
        parts.append("<h2>Agent team</h2>" + _table(
            ["Role", "Model", "Endpoint", "Calls", "Tokens in", "Tokens out", "Cost"],
            [[_e(t["role"]), f"<code>{_e(t['model'])}</code>", _e(t["endpoint"] or "-"), t["calls"], t["input_tokens"],
              t["output_tokens"], f"${t['cost_usd']:.4f}"] for t in r["team"]]))
        if r.get("gates"):
            parts.append(f"<p class=small>Human approval gates: {_e(', '.join(r['gates']))}.</p>")
    if r["phases"]:
        parts.append("<h2>Timeline</h2>" + _table(["Phase", "Started (UTC)", "Seconds"], [
            [_e(p["name"]), _e(str(p["at"])[11:19]), _e(p["seconds"])] for p in r["phases"]]))
    d = r["diagnosis"]
    tests = d.get("tests") or {}
    if tests.get("failing") or d.get("culprit"):
        items = "".join(f"<li><code>{_e(t)}</code></li>" for t in (tests.get("failing") or [])[:15])
        c = d.get("culprit") or {}
        extra = (f"<p>Culprit commit <code>{_e(c['sha'][:12])}</code> {_e(c.get('subject'))}: {_e(c.get('reason'))}.</p>"
                 if c.get("sha") else "")
        parts.append(f"<h2>Diagnosis (measured)</h2><div class=card>{'<b>Failing tests</b><ul>' + items + '</ul>' if items else ''}{extra}</div>")
    cm = r.get("codemap")
    if cm and cm.get("skipped"):
        parts.append(f"<h2>Code map (Graphify)</h2><div class=card>No code map: {_e(cm['skipped'])}.</div>")
    elif cm:
        head = next((b for b in cm["builds"] if b["graph"] == "head"), {})
        checks = "".join(f"<li><b>{'passed' if i['ok'] else 'refused the change'}</b>: {_e(i['summary'])}</li>"
                         for i in cm["impacts"])
        parts.append(f"<h2>Code map (Graphify)</h2><div class=card><p>Graphify {_e(cm.get('graphify') or '')} mapped "
                     f"the commit under repair ({_e(head.get('nodes', '?'))} nodes, {_e(head.get('edges', '?'))} links), "
                     f"with no model and no repository code run. {len(cm['broken'])} broken link(s) found before the "
                     f"fix; {cm['chars']} characters of context sent to the fixer.</p>"
                     + (f"<pre>{_e(cm['text'])}</pre>" if cm["text"] else "")
                     + (f"<b>Impact checks</b><ul>{checks}</ul>" if checks else "") + "</div>")
    if r.get("plan"):
        p = r["plan"]
        parts.append(f"<h2>Plan</h2><div class=card><p><b>Root cause.</b> {_e(p.get('root_cause'))}</p>"
                     f"<p><b>Files.</b> {_e(p.get('files') or '-')}</p><p>{_e(p.get('steps'))}</p>"
                     f"<div class=small>Planner agent {_e(p.get('model'))}; model-written.</div></div>")
    if r["attempts"]:
        parts.append("<h2>Repair ladder</h2>" + _table(["Strategy", "Model", "Result"], [
            [_e(a["strategy"]), _e(a.get("model")), _e(a["reason"])] for a in r["attempts"]]))
    if r["reviews"]:
        parts.append("<h2>Code review</h2>" + _table(["Round", "Reviewer", "Verdict", "Comments"], [
            [v["round"], f"<code>{_e(v['model'])}</code>",
             "<span class='badge good'>approved</span>" if v["approved"] else
             ("no decision" if v["approved"] is None else "<span class='badge warn'>changes requested</span>"),
             _e(v["comments"])] for v in r["reviews"]]))
    t = r.get("regression_test")
    if t:
        if t.get("proven"):
            txt = (f"<span class='badge good'>proven</span> <code>{_e(t['path'])}</code> fails before the fix "
                   f"({_e(t.get('before'))}) and passes after it ({_e(t.get('after'))}). "
                   + ("Committed with the fix." if t.get("committed") else "Saved in the run folder."))
        else:
            txt = f"No proven test: {_e(t.get('reason'))}"
        parts.append(f"<h2>Regression test</h2><div class=card>{txt}<div class=small>Tester agent {_e(t.get('model'))}.</div></div>")
    if r["approvals"]:
        parts.append("<h2>Human decisions</h2>" + _table(["Gate", "Action", "Decision", "By", "Note", "Waited (s)"], [
            [_e(a["gate"]), _e(a["action"]),
             "<span class='badge good'>approved</span>" if a["approved"] else
             ("waiting" if a["approved"] is None else "<span class='badge bad'>declined</span>"),
             _e(a["by"]), _e(a["note"]), _e(a["waited_s"])] for a in r["approvals"]]))
    if r["tests"] or r["verification"]:
        rows = [[_e(f"suite: {x['phase']}"), "passed" if x["passed"] else ("timed out" if x["timed_out"] else "failed"),
                 _e(x["counts"])] for x in r["tests"]]
        rows += [[_e(f"check: {v['strategy']}"), "accepted" if v["ok"] else "rejected", _e(v["reason"])]
                 for v in r["verification"]]
        parts.append("<h2>Verification</h2>" + _table(["What", "Outcome", "Detail"], rows))
    if r["changes"]:
        parts.append("<h2>Changes</h2>" + _table(["File", "Added", "Removed"], [
            [f"<code>{_e(c['file'])}</code>", c["added"], c["removed"]] for c in r["changes"]]))
    s = r["safety"]
    deny = "".join(f"<li><code>{_e(x['rule'])}</code> ({_e(x['role'])}): {_e(str(x['detail'])[:200])}</li>"
                   for x in s["denied"][:15])
    parts.append(f"<h2>Safety</h2><div class=card>Refused by policy: <b>{len(s['denied'])}</b> · loops caught: "
                 f"<b>{s['loops']}</b> · invalid tool calls: <b>{s['invalid_tool_calls']}</b>"
                 f"{'<ul>' + deny + '</ul>' if deny else ''}</div>")
    i = r["integrity"]
    parts.append(f"<h2>Trace integrity</h2><div class=card><span class='badge {'good' if i['ok'] else 'bad'}'>"
                 f"{'intact' if i['ok'] else 'broken'}</span> {_e(i['message'])} ({i['events']} events)</div>")
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,"
            f"initial-scale=1'><title>Guardian run report</title><style>{CSS}</style></head><body><main>"
            + "".join(parts) + "</main></body></html>")


def write_report(run_dir: Path) -> dict[str, Any]:
    report = build_report(run_dir)
    (run_dir / "report.json").write_text(json.dumps(report, indent=2))
    (run_dir / "report.md").write_text(render_markdown(report))
    (run_dir / "report.html").write_text(render_html(report))
    return report


# --------------------------------------------------------------------------------------- all runs


def build_summary(runs_dir: Path, limit: int = 200) -> dict[str, Any]:
    rows = []
    roles: dict[str, dict[str, Any]] = {}
    gates = {"requested": 0, "approved": 0, "declined": 0}
    for d in sorted((p for p in runs_dir.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)[:limit] \
            if runs_dir.exists() else []:
        if not (d / "result.json").exists():
            continue
        try:
            r = json.loads((d / "result.json").read_text())
        except (OSError, json.JSONDecodeError):
            continue
        rows.append(r)
        for role, u in (r.get("usage") or {}).items():
            agg = roles.setdefault(role, {"calls": 0, "tokens": 0, "cost_usd": 0.0, "models": set()})
            agg["calls"] += u.get("calls", 0)
            agg["tokens"] += u.get("input_tokens", 0) + u.get("output_tokens", 0)
            agg["cost_usd"] = round(agg["cost_usd"] + u.get("cost_usd", 0.0), 6)
            agg["models"].update(u.get("models") or [])
        for a in r.get("approvals") or []:
            gates["requested"] += 1
            gates["approved" if a.get("approved") else "declined"] += 1
    good = {"fixed", "resolved", "no_failure", "no_vulnerabilities", "not_reproduced"}
    by_status: dict[str, int] = {}
    for r in rows:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    return {
        "runs": len(rows), "succeeded": sum(1 for r in rows if r["status"] in good), "by_status": by_status,
        "tokens": sum(r.get("input_tokens", 0) + r.get("output_tokens", 0) for r in rows),
        "cost_usd": round(sum(r.get("cost_usd", 0.0) for r in rows), 4),
        "steps": sum(r.get("steps", 0) for r in rows),
        "roles": {k: {**v, "models": sorted(v["models"])} for k, v in roles.items()},
        "gates": gates,
        "rows": [{k: r.get(k) for k in ("run_id", "kind", "status", "strategy", "steps", "cost_usd", "duration_s",
                                         "trigger", "summary")} | {"team": r.get("team") or {}} for r in rows],
    }


def render_summary_markdown(s: dict[str, Any]) -> str:
    rate = f"{s['succeeded'] / s['runs']:.0%}" if s["runs"] else "-"
    L = ["# Guardian summary report", "",
         f"{s['runs']} runs · {s['succeeded']} succeeded ({rate}) · {s['steps']} steps · {s['tokens']:,} tokens · "
         f"${s['cost_usd']:.4f}", ""]
    if s["by_status"]:
        L += ["## Outcomes", "", "| Status | Runs |", "| --- | --- |"]
        L += [f"| {k} | {v} |" for k, v in sorted(s["by_status"].items(), key=lambda kv: -kv[1])] + [""]
    if s["roles"]:
        L += ["## Agent roles", "", "| Role | Models | Calls | Tokens | Cost (USD) |", "| --- | --- | --- | --- | --- |"]
        L += [f"| {k} | {', '.join(v['models']) or '-'} | {v['calls']} | {v['tokens']:,} | {v['cost_usd']:.4f} |"
              for k, v in sorted(s["roles"].items())] + [""]
    g = s["gates"]
    L += ["## Human approvals", "", f"{g['requested']} requested · {g['approved']} approved · {g['declined']} declined "
                                     f"or timed out", ""]
    if s["rows"]:
        L += ["## Runs", "", "| Run | Kind | Status | Strategy | Steps | Cost | Seconds | Summary |",
              "| --- | --- | --- | --- | --- | --- | --- | --- |"]
        L += [f"| `{r['run_id']}` | {r['kind']} | {r['status']} | {r.get('strategy') or '-'} | {r.get('steps')} | "
              f"{(r.get('cost_usd') or 0):.4f} | {r.get('duration_s')} | {_cell(r.get('summary'))[:120]} |"
              for r in s["rows"]]
    return "\n".join(L) + "\n"


def render_summary_html(s: dict[str, Any]) -> str:
    rate = f"{s['succeeded'] / s['runs']:.0%}" if s["runs"] else "-"
    kpis = [("Runs", s["runs"]), ("Succeeded", f"{s['succeeded']} ({rate})"), ("Steps", s["steps"]),
            ("Tokens", f"{s['tokens']:,}"), ("Cost", f"${s['cost_usd']:.4f}"),
            ("Human approvals", f"{s['gates']['approved']} of {s['gates']['requested']}")]
    parts = ["<h1>Guardian summary report</h1><div class=meta>Every recorded run, newest first.</div>",
             "<div class=kpis style='margin-top:14px'>" + "".join(
                 f"<div class=kpi><b>{_e(v)}</b><span>{_e(k)}</span></div>" for k, v in kpis) + "</div>"]
    if s["roles"]:
        parts.append("<h2>Agent roles</h2>" + _table(["Role", "Models", "Calls", "Tokens", "Cost"], [
            [_e(k), _e(", ".join(v["models"]) or "-"), v["calls"], f"{v['tokens']:,}", f"${v['cost_usd']:.4f}"]
            for k, v in sorted(s["roles"].items())]))
    if s["by_status"]:
        parts.append("<h2>Outcomes</h2>" + _table(["Status", "Runs"], [
            [f"<span class='badge {STATUS_LABEL.get(k, ('', ''))[0]}'>{_e(k)}</span>", v]
            for k, v in sorted(s["by_status"].items(), key=lambda kv: -kv[1])]))
    if s["rows"]:
        parts.append("<h2>Runs</h2>" + _table(["Run", "Kind", "Status", "Strategy", "Team", "Steps", "Cost", "Summary"], [
            [f"<a href='/api/runs/{_e(r['run_id'])}/report.html'><code>{_e(r['run_id'])}</code></a>", _e(r["kind"]),
             f"<span class='badge {STATUS_LABEL.get(r['status'], ('', ''))[0]}'>{_e(r['status'])}</span>",
             _e(r.get("strategy") or "-"), _e(len(r["team"]) or 1), _e(r.get("steps")),
             f"${(r.get('cost_usd') or 0):.4f}", _e(str(r.get("summary") or "")[:160])] for r in s["rows"]]))
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,"
            f"initial-scale=1'><title>Guardian summary</title><style>{CSS}</style></head><body><main>"
            + "".join(parts) + "</main></body></html>")
