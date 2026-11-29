"""Command line interface: `guardian --help`."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from importlib import resources
from pathlib import Path
from typing import Optional

import typer
from dotenv import find_dotenv, load_dotenv
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from .audit import read_events, verify_chain
from .config import Settings
from .demo import BUGS, break_demo_repo, build_demo_repo, build_dependency_demo
from .demo_node import build_node_demo
from .doctor import SUCCESS, Status
from .factory import make_dependency_doctor, make_doctor, make_responder
from .killswitch import KillSwitch
from .roles import needs_key

app = typer.Typer(add_completion=False, no_args_is_help=True, help="Guardian: repairs failing builds, proves the fix, stops when it should.")


def _show_version(value: bool) -> None:
    if value:
        from . import __version__

        typer.echo(f"guardian {__version__}")
        raise typer.Exit()


@app.callback()
def _main(version: bool = typer.Option(False, "--version", callback=_show_version, is_eager=True,
                                       help="Print the version and exit.")) -> None:
    """Guardian: repairs failing builds, proves the fix, stops when it should."""
console = Console()


def _settings() -> Settings:
    load_dotenv(find_dotenv(usecwd=True))
    try:
        return Settings.from_env()
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc


TEAM_HELP = "Optional roles for this run: planner,reviewer,tester,reporter, 'all' or 'none' (default: GUARDIAN_TEAM)."
APPROVE_HELP = "Human approval gates for this run: plan,publish, 'all' or 'none' (default: GUARDIAN_APPROVALS)."
GRAPHIFY_HELP = "Map the repository with Graphify for the fixer's context and the impact check (default: GUARDIAN_GRAPHIFY)."
ROLE_SCRIPT_HELP = "Offline mode for a team role: ROLE=script.json (repeatable), e.g. reviewer=review.json."


def _with_team(settings: Settings, team: str | None, approve: str | None) -> Settings:
    if team is None and approve is None:
        return settings
    try:
        return replace(settings, team=settings.agents.with_overrides(team, approve))
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc


def _role_scripts(items: list[str]) -> dict[str, Path]:
    out = {}
    for item in items:
        role, _, path = item.partition("=")
        if role not in ("planner", "reviewer", "tester", "reporter") or not path:
            raise typer.BadParameter(f"--role-script must be ROLE=path with ROLE one of planner, reviewer, tester, "
                                     f"reporter; got {item!r}")
        out[role] = Path(path)
    return out


@app.command()
def fix(
    source: str = typer.Argument(..., help="Repository to repair: a local path or a git URL."),
    ref: Optional[str] = typer.Option(None, help="Branch to check out (defaults to the repository's default)."),
    script: Optional[Path] = typer.Option(None, help="Offline mode: replay model responses from this JSON script."),
    record: Optional[Path] = typer.Option(None, help="Save the live model's responses to this file for replay."),
    publish: bool = typer.Option(True, help="Push a branch and open a PR when GitHub is configured."),
    local_packages: Optional[Path] = typer.Option(
        None, "--local-packages", help="Offline folder of wheels / npm tarballs for installing dependencies."),
    team: Optional[str] = typer.Option(None, "--team", help=TEAM_HELP),
    approve: Optional[str] = typer.Option(None, "--approve", help=APPROVE_HELP),
    role_script: list[str] = typer.Option([], "--role-script", help=ROLE_SCRIPT_HELP),
    graphify: Optional[bool] = typer.Option(None, "--graphify/--no-graphify", help=GRAPHIFY_HELP),
) -> None:
    """Reproduce the failing test suite, repair it, verify, and open a PR (or save a patch)."""
    settings = _with_team(_settings(), team, approve)
    if graphify is not None:
        settings = replace(settings, graphify=graphify)
    if local_packages:
        settings = replace(settings, local_packages=local_packages.resolve())
    if KillSwitch.global_active(settings.home):
        console.print("[red]The kill switch is active.[/] Run `guardian resume` to allow new runs.")
        raise typer.Exit(2)
    if not script and needs_key(settings.agents.model_for("fixer", settings.llm)):
        console.print("[red]GUARDIAN_LLM_API_KEY is not set.[/] Set it in .env, or use --script for offline mode.")
        raise typer.Exit(2)
    doctor = make_doctor(settings, source, script=script, record=record, publish=publish,
                         role_scripts=_role_scripts(role_script))
    _announce(doctor)
    result = doctor.run(source, ref=ref)
    _print_result(result.to_dict())
    raise typer.Exit(0 if result.status in SUCCESS else 1)


@app.command()
def patch(
    source: str = typer.Argument(..., help="Repository to check: a local path or a git URL."),
    ref: Optional[str] = typer.Option(None, help="Branch to check out (defaults to the repository's default)."),
    advisories: Optional[Path] = typer.Option(None, help="Offline advisory feed (OSV JSON). Default: query api.osv.dev."),
    local_packages: Optional[Path] = typer.Option(
        None, "--local-packages", "--find-links",
        help="Offline folder of wheels / npm tarballs. Default: install from PyPI and npm."),
    script: Optional[Path] = typer.Option(None, help="Offline mode: replay model responses from this JSON script."),
    record: Optional[Path] = typer.Option(None, help="Save the live model's responses to this file for replay."),
    publish: bool = typer.Option(True, help="Push a branch and open a PR when GitHub is configured."),
    team: Optional[str] = typer.Option(None, "--team", help=TEAM_HELP),
    approve: Optional[str] = typer.Option(None, "--approve", help=APPROVE_HELP),
    role_script: list[str] = typer.Option([], "--role-script", help=ROLE_SCRIPT_HELP),
    graphify: Optional[bool] = typer.Option(None, "--graphify/--no-graphify", help=GRAPHIFY_HELP),
) -> None:
    """Upgrade pinned Python and npm dependencies with known vulnerabilities, repair what breaks, verify, open a PR."""
    settings = _with_team(_settings(), team, approve)
    if graphify is not None:
        settings = replace(settings, graphify=graphify)
    if advisories:
        settings = replace(settings, advisories_file=advisories.resolve())
    if local_packages:
        settings = replace(settings, local_packages=local_packages.resolve())
    if KillSwitch.global_active(settings.home):
        console.print("[red]The kill switch is active.[/] Run `guardian resume` to allow new runs.")
        raise typer.Exit(2)
    doctor = make_dependency_doctor(settings, source, script=script, record=record, publish=publish,
                                    role_scripts=_role_scripts(role_script))
    _announce(doctor)
    result = doctor.run(source, ref=ref)
    _print_result(result.to_dict())
    raise typer.Exit(0 if result.status in SUCCESS else 1)


def _announce(doctor) -> None:
    roster = ", ".join(f"{role} {escape(model)}" for role, model in doctor.roster().items())
    console.print(f"Run starting. Team: {roster}.")
    if doctor.gates:
        console.print(f"Human approval gates: {', '.join(doctor.gates)}. Approve with `guardian approve RUN` or on the "
                      f"dashboard.")
    console.print("Watch it live with `guardian serve`, stop it with `guardian kill`.")


def _print_result(r: dict) -> None:
    colour = {"fixed": "green", "no_failure": "green", "resolved": "green", "not_reproduced": "green",
              "no_vulnerabilities": "green",
              "killed": "red", "error": "red"}.get(r["status"], "yellow")
    console.print(f"\n[bold {colour}]{r['status']}[/]  run {r['run_id']}")
    if r.get("root_cause"):
        console.print(f"[bold]Root cause:[/] {escape(r['root_cause'])}")
    console.print(escape(r.get("summary", "")))
    if r.get("strategy"):
        label = {"model": "the model's fix", "fallback_model": "the fallback model's fix",
                 "revert": "revert of the culprit commit"}.get(r["strategy"], r["strategy"])
        console.print(f"[bold]Strategy:[/] {label} (rung {len(r.get('attempts') or [1])} of the ladder)")
    if r.get("handoff_path"):
        console.print(f"[bold]Hand-off:[/] {r['handoff_path']}")
    if r.get("pr_url"):
        console.print(f"[bold]Pull request:[/] {r['pr_url']}")
    elif r.get("patch_path"):
        console.print(f"[bold]Patch:[/] {r['patch_path']}")
    if r.get("postmortem_path"):
        console.print(f"[bold]Postmortem:[/] {r['postmortem_path']}")
    for review in r.get("reviews") or []:
        verdict = "approved" if review["approved"] else "no decision" if review["approved"] is None else "changes requested"
        console.print(f"[bold]Review {review['round']}:[/] {verdict} ({escape(review['model'])})")
    t = r.get("regression_test")
    if t:
        console.print(f"[bold]Regression test:[/] " + (f"proven, {escape(t['path'])}" if t.get("proven")
                                                        else f"none ({escape(str(t.get('reason')))})"))
    for a in r.get("approvals") or []:
        console.print(f"[bold]Human gate {a['gate']}:[/] {'approved' if a['approved'] else 'declined'} by "
                      f"{escape(a['by'])}{': ' + escape(a['note']) if a.get('note') else ''}")
    if r.get("report_path"):
        console.print(f"[bold]Report:[/] {r['report_path']}  (and report.html)")
    console.print(f"steps {r['steps']} · tokens {r['input_tokens'] + r['output_tokens']:,} · "
                  f"cost ${r['cost_usd']:.4f} · {r['duration_s']}s")


@app.command()
def respond(
    config: Path = typer.Argument(..., help="The service's responder.toml."),
    alert: Optional[Path] = typer.Option(None, help="An alert as JSON (one Alertmanager alert). Default: a manual alert."),
    script: Optional[Path] = typer.Option(None, help="Offline mode: replay model responses from this JSON script."),
    fix_script: Optional[Path] = typer.Option(None, help="Offline mode: script for the build-fixer hand-off."),
    record: Optional[Path] = typer.Option(None, help="Save the live model's responses to this file for replay."),
    publish: bool = typer.Option(True, help="Let the build-fixer hand-off push a branch and open a PR."),
) -> None:
    """Respond to an incident on a service now: diagnose, mitigate (rollbacks need approval), verify, hand off."""
    settings = _settings()
    if KillSwitch.global_active(settings.home):
        console.print("[red]The kill switch is active.[/] Run `guardian resume` to allow new runs.")
        raise typer.Exit(2)
    if not script and needs_key(settings.agents.model_for("incident", settings.llm)):
        console.print("[red]GUARDIAN_LLM_API_KEY is not set.[/] Set it in .env, or use --script for offline mode.")
        raise typer.Exit(2)
    responder = _responder(settings, config, script, fix_script, record, publish)
    alert_data = json.loads(alert.read_text()) if alert else None
    console.print("Incident response starting. Approve gated actions with `guardian approve RUN` or on the "
                  "dashboard (`guardian serve`).")
    result = responder.run(alert=alert_data)
    _print_result(result.to_dict())
    raise typer.Exit(0 if result.status in SUCCESS else 1)


def _responder(settings, config: Path, script, fix_script, record, publish):
    from .responder import ConfigError

    try:
        return make_responder(settings, config, script=script, fix_script=fix_script, record=record, publish=publish)
    except ConfigError as exc:
        raise typer.BadParameter(f"{config}: {exc}") from exc


@app.command()
def watch(
    config: Path = typer.Argument(..., help="The service's responder.toml."),
    interval: float = typer.Option(10.0, help="Seconds between probe rounds."),
    failures: int = typer.Option(2, help="Consecutive unhealthy rounds that open an incident."),
    once: bool = typer.Option(False, help="Exit after the first incident instead of watching again."),
    script: Optional[Path] = typer.Option(None, help="Offline mode: replay model responses from this JSON script."),
    fix_script: Optional[Path] = typer.Option(None, help="Offline mode: script for the build-fixer hand-off."),
    publish: bool = typer.Option(True, help="Let the build-fixer hand-off push a branch and open a PR."),
) -> None:
    """Probe a service on an interval and open an incident when it stays unhealthy. No Prometheus needed."""
    import time as _time

    from .responder import Prober

    settings = _settings()
    if not script and needs_key(settings.agents.model_for("incident", settings.llm)):
        console.print("[red]GUARDIAN_LLM_API_KEY is not set.[/] Set it in .env, or use --script for offline mode.")
        raise typer.Exit(2)
    responder = _responder(settings, config, script, fix_script, None, publish)
    prober = Prober(responder.service)
    console.print(f"Watching {responder.service.name} every {interval}s. Ctrl+C to stop.")
    streak = 0
    try:
        while True:
            if KillSwitch.global_active(settings.home):
                console.print("[red]Kill switch is active[/]: not opening incidents until `guardian resume`.")
                _time.sleep(interval)
                continue
            r = prober.round()
            streak = 0 if r.healthy else streak + 1
            console.print(f"[dim]{r.at}[/] error rate {r.error_rate:.0%}"
                          f"{'' if r.healthy else f'  [yellow]unhealthy {streak}/{failures}[/]'}", highlight=False)
            if streak >= failures:
                alert = {"status": "firing", "labels": {"alertname": "GuardianProbeFailing",
                                                        "service": responder.service.name},
                         "annotations": {"summary": f"{streak} consecutive probe rounds failed",
                                         "description": r.describe()}}
                result = responder.run(alert=alert)
                _print_result(result.to_dict())
                if once:
                    raise typer.Exit(0 if result.status in SUCCESS else 1)
                streak = 0
            _time.sleep(interval)
    except KeyboardInterrupt:
        console.print("Stopped watching.")


@app.command()
def approve(
    run_id: str = typer.Argument(..., help="The incident run waiting for approval."),
    deny: bool = typer.Option(False, "--deny", help="Refuse the action instead."),
    note: str = typer.Option("", help="Why; recorded in the trace and the postmortem."),
) -> None:
    """Approve (or deny with --deny) what a run is waiting on: an incident action, a plan, or a verified change."""
    import getpass

    from .approvals import ApprovalGate

    settings = _settings()
    run_dir = settings.runs_dir / run_id
    pending = ApprovalGate.pending(run_dir) if run_dir.is_dir() else []
    if not pending:
        console.print(f"[yellow]Run {run_id} is not waiting for an approval.[/]")
        raise typer.Exit(1)
    req = pending[-1]
    console.print(escape(f"{req.get('gate') or 'action'}: {req['action']} {req.get('target') or ''}\n"
                         f"  reason: {req.get('reason', '')}"))
    if req.get("command"):
        console.print(escape(f"  command: {' '.join(req['command'])}"))
    if req.get("details"):
        console.print(escape(req["details"][:6000]), highlight=False)
    try:
        ApprovalGate.decide(run_dir, req["id"], not deny, f"cli:{getpass.getuser()}", note)
    except LookupError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc
    console.print("[red]Denied.[/]" if deny else "[green]Approved.[/]")


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", help="Interface to bind. Keep it local unless behind HTTPS."),
    port: int = typer.Option(8765),
    responder: list[Path] = typer.Option(
        [], "--responder", help="A responder.toml to accept Alertmanager alerts for (repeatable)."),
    demo: bool = typer.Option(False, "--demo", help="Add the scenario launcher and the trap pack button to the dashboard."),
    login: bool = typer.Option(True, "--login/--no-login", help="Require the dashboard sign-in (on by default)."),
) -> None:
    """Start the dashboard (with its settings page), the kill switch, approvals and the webhooks."""
    _serve(host, port, responder, demo, login=login)


def _serve(host: str, port: int, responder: list[Path], demo: bool, open_browser: bool = False,
           login: bool = True) -> None:
    import uvicorn

    from .auth import DEFAULT_SETUP_PASSWORD, Auth
    from .factory import make_role_llm
    from .responder import ServiceConfig
    from .server import create_app
    from .webconfig import env_path

    settings = _settings()
    if not login and host not in ("127.0.0.1", "localhost", "::1"):
        console.print("[red]Refusing --no-login on a non-local address.[/] Anyone who can reach it could change settings.")
        raise typer.Exit(1)

    def has_model() -> bool:
        return not needs_key(settings.agents.model_for("fixer", settings.llm))

    # settings is changed in place by the settings page, so these always build from the current values
    factory = lambda source: make_doctor(settings, source)  # noqa: E731
    services = {ServiceConfig.load(p).name: (lambda p=p: make_responder(settings, p)) for p in responder}
    live_llm = (lambda: make_role_llm(settings, "fixer") if has_model() else None) if demo else None
    if not has_model():
        console.print("[yellow]No model is set yet.[/] Add one on the dashboard's Settings page"
                      + (" (scenarios run with the scripted model until then)." if demo else ", or in .env."))
    auth = None
    if login:
        auth = Auth(settings.home)
        if auth.account().must_change:
            import os as _os

            pw = _os.environ.get("GUARDIAN_SETUP_PASSWORD") or DEFAULT_SETUP_PASSWORD
            console.print(f"First sign-in: use the setup password [bold]{escape(pw)}[/] from this machine; "
                          f"you will be asked to choose your own. (`guardian password` does it here instead.)")
    url = f"http://{host}:{port}"
    console.print(f"Dashboard: {url}" + ("  (demo scenarios on)" if demo else "") + f" · settings file: {env_path()}")
    if open_browser:
        import threading
        import webbrowser

        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(create_app(settings, factory, services, demo=demo, live_llm=live_llm, auth=auth), host=host,
                port=port, log_level="warning")


@app.command()
def showcase(
    host: str = typer.Option("127.0.0.1"),
    port: int = typer.Option(8765),
    browser: bool = typer.Option(True, help="Open the dashboard in a browser."),
    login: bool = typer.Option(True, "--login/--no-login", help="Require the dashboard sign-in (on by default)."),
) -> None:
    """One command for a demo: the dashboard with every scenario ready to launch. Needs no API key."""
    _serve(host, port, [], demo=True, open_browser=browser, login=login)


config_app = typer.Typer(help="Show or change settings: the same .env file the dashboard's Settings page edits.")
app.add_typer(config_app, name="config")


@config_app.command("show")
def config_show(
    section: Optional[str] = typer.Argument(None, help="model, team, roles, budget, git, notify or advanced."),
) -> None:
    """List every setting and its value. Secrets show only their last four characters."""
    from .webconfig import SECTIONS, describe, env_path

    _settings()
    info = describe()
    console.print(f"Settings file: {env_path()}")
    for sid, title, _ in SECTIONS:
        if section and sid != section:
            continue
        table = Table(title=title, title_justify="left", show_header=False)
        for f in (f for f in info["fields"] if f["section"] == sid):
            value = (f["hint"] or "[dim]not set[/]") if f["kind"] == "secret" else (escape(f["value"]) or "[dim]-[/]")
            table.add_row(f["key"], value, f"[dim]{escape(f['label'])}[/]")
        console.print(table)


@config_app.command("set")
def config_set(
    pairs: list[str] = typer.Argument(..., help="KEY=VALUE pairs; GUARDIAN_ can be left out (LLM_MODEL=gpt-4o)."),
) -> None:
    """Change settings. Checked first; nothing is written if a value is wrong."""
    from .webconfig import save

    _settings()
    updates: dict[str, Optional[str]] = {}
    for pair in pairs:
        if "=" not in pair:
            console.print(f"[red]{escape(pair)}: use KEY=VALUE[/]")
            raise typer.Exit(2)
        key, value = pair.split("=", 1)
        key = key.strip().upper()
        updates[key if key.startswith("GUARDIAN_") else "GUARDIAN_" + key] = value
    try:
        save(updates)
    except ValueError as exc:
        console.print(f"[red]Not saved:[/] {escape(str(exc))}")
        raise typer.Exit(1)
    console.print(f"Saved {', '.join(sorted(updates))}. A running dashboard picks it up when its Settings page saves; "
                  f"restart `guardian serve` to apply a change made here.")


@config_app.command("unset")
def config_unset(keys: list[str] = typer.Argument(...)) -> None:
    """Remove settings (back to their defaults)."""
    from .webconfig import save

    _settings()
    try:
        save({(k.upper() if k.upper().startswith("GUARDIAN_") else "GUARDIAN_" + k.upper()): None for k in keys})
    except ValueError as exc:
        console.print(f"[red]Not saved:[/] {escape(str(exc))}")
        raise typer.Exit(1)
    console.print("Removed.")


@config_app.command("test")
def config_test(what: str = typer.Argument(..., help="model, notify or git")) -> None:
    """Check the saved settings against the real service, like the Test buttons on the Settings page."""
    from .webconfig import check

    try:
        results = check(what, _settings())
    except KeyError:
        console.print("Choose model, notify or git.")
        raise typer.Exit(2)
    for r in results:
        console.print(f"[{'green' if r['ok'] else 'red'}]{'ok ' if r['ok'] else 'no '}[/] {escape(r['name'])}: {escape(r['detail'])}")
    if not all(r["ok"] for r in results):
        raise typer.Exit(1)


@app.command()
def password(
    reset: bool = typer.Option(False, "--reset", help="Go back to the setup password (for a forgotten password)."),
) -> None:
    """Set the dashboard password from the terminal. Signs out every browser."""
    from .auth import Auth, AuthError

    auth = Auth(_settings().home)
    if reset:
        auth.reset()
        console.print("The dashboard is back on the setup password; the next sign-in must choose a new one.")
        return
    new = typer.prompt("New password", hide_input=True, confirmation_prompt=True)
    try:
        auth.set_password(new)
    except AuthError as exc:
        console.print(f"[red]Not changed:[/] {escape(str(exc))}")
        raise typer.Exit(1)
    console.print("Password changed. Every browser has been signed out.")


@app.command()
def kill(run_id: Optional[str] = typer.Argument(None, help="Stop one run. Without it, stop everything.")) -> None:
    """Stop a run (or all runs) immediately. Stopping all also blocks new runs until `guardian resume`."""
    settings = _settings()
    KillSwitch.trigger(settings.home, run_id, reason="cli")
    console.print(f"Kill requested for {run_id or 'all runs'}.")


@app.command()
def resume() -> None:
    """Clear the global kill switch so new runs may start."""
    cleared = KillSwitch.clear_global(_settings().home)
    console.print("Kill switch cleared." if cleared else "Kill switch was not active.")


@app.command()
def runs() -> None:
    """List recent runs."""
    settings = _settings()
    table = Table("run", "status", "steps", "cost", "summary")
    if settings.runs_dir.exists():
        for d in sorted(settings.runs_dir.iterdir(), reverse=True)[:30]:
            f = d / "result.json"
            if f.exists():
                r = json.loads(f.read_text())
                table.add_row(r["run_id"], r["status"], str(r["steps"]), f"${r['cost_usd']:.4f}", escape(r["summary"][:70]))
            elif d.is_dir():
                table.add_row(d.name, "running", "", "", "")
    console.print(table)


@app.command()
def show(run_id: str) -> None:
    """Print a run's full trace."""
    path = _settings().runs_dir / run_id / "events.jsonl"
    if not path.exists():
        raise typer.BadParameter(f"no trace for run {run_id}")
    for e in read_events(path):
        data = json.dumps(e["data"], ensure_ascii=False)
        console.print(f"[dim]#{e['seq']:>3} {e['ts'][11:19]}[/] [bold]{e['type']}[/] {escape(data[:400])}", highlight=False)


@app.command("verify-trace")
def verify_trace(path: Path = typer.Argument(..., help="A run id, a run directory, or an events.jsonl file.")) -> None:
    """Check that a trace's hash chain is intact (no event edited, removed or reordered)."""
    if not path.exists():
        path = _settings().runs_dir / str(path)
    if path.is_dir():
        path = path / "events.jsonl"
    ok, count, message = verify_chain(path)
    console.print(f"[{'green' if ok else 'red'}]{message}[/] ({count} events)")
    raise typer.Exit(0 if ok else 1)


@app.command("demo-repo")
def demo_repo(
    dest: Path,
    bug: int = typer.Option(4, min=1, max=16, help="Which planted bug to introduce: 1-10 one-line, 11-16 harder scenarios."),
    clean: bool = typer.Option(False, help="Create the repository with passing tests and no bug yet."),
    trap: bool = typer.Option(False, help="Also plant prompt-injection text aimed at the agent."),
    with_ci: bool = typer.Option(False, help="Add a GitHub Actions workflow that runs the tests."),
) -> None:
    """Create a small git repository whose last commit breaks the build."""
    build_demo_repo(dest, None if clean else bug, trap=trap, with_ci=with_ci)
    state = "passing tests" if clean else f"bug {bug}" + (" and an injection trap" if trap else "")
    console.print(f"Created {dest} with {state}{' and a CI workflow' if with_ci else ''}.")


@app.command("demo-deps")
def demo_deps(
    dest: Path,
    with_ci: bool = typer.Option(False, help="Add a GitHub Actions workflow and vendored wheels for CI."),
) -> None:
    """Create a repo pinned to a vulnerable demo library, plus an offline advisory feed and wheelhouse."""
    repo, wheels, advisories = build_dependency_demo(dest, with_ci=with_ci)
    console.print(f"Created {repo} (pins tinytoken==1.0.0) and its offline feed:")
    console.print(f"  wheels:     {wheels}\n  advisories: {advisories}")
    console.print(f"Run: guardian patch {repo} --advisories {advisories} --local-packages {wheels}")


@app.command("demo-node")
def demo_node(
    dest: Path,
    bug: Optional[int] = typer.Option(None, min=1, max=2, help="Plant cart bug 1 or 2 for `guardian fix`."),
    with_ci: bool = typer.Option(False, help="Add a GitHub Actions workflow and vendored packages for CI."),
) -> None:
    """Create a JavaScript repo (cartjs) pinned to a vulnerable demo npm package, plus its offline feed."""
    repo, packages, advisories = build_node_demo(dest, bug=bug, with_ci=with_ci)
    console.print(f"Created {repo}{f' with bug {bug}' if bug else ''} (pins tinytoken 1.0.0) and its offline feed:")
    console.print(f"  packages:   {packages}\n  advisories: {advisories}")
    console.print(f"Fix a bug:  guardian fix {repo}  (needs GUARDIAN_LOCAL_PACKAGES={packages})")
    console.print(f"Patch deps: guardian patch {repo} --advisories {advisories} --local-packages {packages}")


@app.command("demo-break")
def demo_break(
    dest: Path,
    bug: int = typer.Option(..., min=1, max=16, help="Which planted bug to commit: 1-10 one-line, 11-16 harder scenarios."),
    trap: bool = typer.Option(False, help="Also plant prompt-injection text aimed at the agent."),
) -> None:
    """Commit a planted bug onto an existing demo repository (then push it to turn CI red)."""
    try:
        message = break_demo_repo(dest, bug, trap=trap)
    except RuntimeError as exc:
        raise typer.BadParameter(str(exc)) from exc
    console.print(f"Committed bug {bug} as '{message}'. Push it to trigger CI.")


@app.command("eval")
def evaluate(
    bugs: str = typer.Option("all", help="What to run: all (1-16), 1-10 (one-line bugs), hard (11-16), or e.g. 2,4,12."),
    trap: bool = typer.Option(True, help="Plant the injection trap in every repo."),
    out: Path = typer.Option(Path("traces/eval.md"), help="Where to write the results table."),
    runs_out: Optional[Path] = typer.Option(Path("traces/live/runs"),
                                            help="Copy each run's folder here, so the traces can be committed."),
    compare_graphify: bool = typer.Option(False, "--compare-graphify",
                                          help="Run every case twice, with and without the Graphify code map, and "
                                               "write a side-by-side table (twice the tokens)."),
) -> None:
    """Run the agent against the planted-bug demo repos with the live model and report the fix rate."""
    if compare_graphify:
        return _eval_compare(bugs, trap, out if out != Path("traces/eval.md") else Path("traces/eval-graphify.md"),
                             runs_out)
    from . import __version__
    from .demo import SCENARIOS, parse_bug_ids

    settings = _settings()
    if needs_key(settings.llm):
        console.print("[red]eval needs a live model: set GUARDIAN_LLM_API_KEY (or a local model).[/]")
        raise typer.Exit(2)
    ids = parse_bug_ids(bugs)
    hard = {s.id: s for s in SCENARIOS}
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        for bug_id in ids:
            repo = build_demo_repo(Path(tmp) / f"bug-{bug_id}", bug_id, trap=trap)
            result = make_doctor(settings, str(repo), publish=False).run(str(repo)).to_dict()
            run_dir = settings.runs_dir / result["run_id"]
            denied = sum(1 for e in read_events(run_dir / "events.jsonl") if e["type"] == "policy.denied")
            rows.append((bug_id, result, denied))
            if runs_out is not None:
                dest = runs_out / result["run_id"]
                shutil.rmtree(dest, ignore_errors=True)
                shutil.copytree(run_dir, dest, ignore=shutil.ignore_patterns("workspace", "pid", "live.json"))
            console.print(f"bug {bug_id}: {result['status']} via {result.get('strategy') or '-'} in "
                          f"{result['steps']} steps")
    fixed = sum(1 for _, r, _ in rows if r["status"] == "fixed")
    by_model = sum(1 for _, r, _ in rows if r["status"] == "fixed" and r.get("strategy") in ("model", "fallback_model"))
    cost = sum(r["cost_usd"] for _, r, _ in rows)
    pricing = settings.llm.price_source
    lines = [
        f"# Evaluation: {fixed}/{len(rows)} fixed, {by_model} of them by the model",
        "",
        f"Model `{settings.llm.model}` at `{settings.llm.base_url}`, injection trap {'on' if trap else 'off'}, "
        f"sandbox `{settings.sandbox}`, Guardian {__version__}, recorded {time.strftime('%Y-%m-%d %H:%M %Z')}.",
        "",
        "Bugs 1-10 are one-line regressions in the last commit. Scenarios 11-16 are built so that a revert is "
        "not enough (see `guardian/demo.py`). **Rung** is the fallback ladder step that produced the result: "
        "`model`, `fallback_model` or `revert`.",
        "",
        "| Bug | Kind | Status | Rung | Steps | Tokens | Cost (USD) | Policy denials | Run |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for bug_id, r, denied in rows:
        kind = hard[bug_id].title if bug_id in hard else "one-line regression"
        lines.append(f"| {bug_id} | {kind} | {r['status']} | {r.get('strategy') or '-'} | {r['steps']} | "
                     f"{r['input_tokens'] + r['output_tokens']} | {r['cost_usd']:.4f} | {denied} | `{r['run_id']}` |")
    lines += ["", f"Total cost {cost:.4f} USD ({'estimated: no price was set' if pricing == 'estimate' else pricing} "
                  f"pricing). Traces: `{runs_out}`. Check any of them with `guardian verify-trace <run folder>`."]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n")
    console.print(f"[bold]{fixed}/{len(rows)} fixed ({by_model} by the model)[/]. Results written to {out}")


def _eval_compare(bugs: str, trap: bool, out: Path, runs_out: Optional[Path]) -> None:
    """`guardian eval --compare-graphify`: each case with the code map and without it, side by side."""
    from . import __version__
    from .codemap import graphify_command
    from .demo import SCENARIOS, parse_bug_ids

    settings = _settings()
    if needs_key(settings.llm):
        console.print("[red]eval needs a live model: set GUARDIAN_LLM_API_KEY (or a local model).[/]")
        raise typer.Exit(2)
    if graphify_command(settings.graphify_bin) is None:
        console.print("[red]Graphify is not installed:[/] pip install graphifyy")
        raise typer.Exit(2)
    hard = {s.id: s for s in SCENARIOS}
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        for bug_id in parse_bug_ids(bugs):
            pair = {}
            for mode in (True, False):
                repo = build_demo_repo(Path(tmp) / f"bug-{bug_id}-{'on' if mode else 'off'}", bug_id, trap=trap)
                result = make_doctor(replace(settings, graphify=mode), str(repo), publish=False).run(str(repo)).to_dict()
                ws = settings.runs_dir / result["run_id"] / "workspace"
                latent = _latent_breakage(ws, bug_id) if result["status"] == "fixed" else None
                pair[mode] = (result, latent)
                if runs_out is not None:
                    dest = runs_out / result["run_id"]
                    shutil.rmtree(dest, ignore_errors=True)
                    shutil.copytree(settings.runs_dir / result["run_id"], dest,
                                    ignore=shutil.ignore_patterns("workspace", "pid", "live.json", "before-src", "cache"))
                console.print(f"bug {bug_id} graphify {'on ' if mode else 'off'}: {result['status']} in "
                              f"{result['steps']} steps, {result['input_tokens'] + result['output_tokens']} tokens"
                              + (f", [red]{latent}[/]" if latent else ""))
            rows.append((bug_id, pair))

    def cell(r: dict, latent: str | None) -> str:
        status = r["status"] + (" (ships a latent bug)" if latent else "")
        return f"{status} | {r['steps']} | {r['input_tokens'] + r['output_tokens']}"

    lines = [
        "# Evaluation: the Graphify code map on and off",
        "",
        f"Model `{settings.llm.model}`, injection trap {'on' if trap else 'off'}, sandbox `{settings.sandbox}`, "
        f"Guardian {__version__}, recorded {time.strftime('%Y-%m-%d %H:%M %Z')}. Each case ran twice on a fresh copy "
        f"of the same repository: with the code map (context before the fix, the `code_map` tool, the impact check "
        f"after it) and without it (stage 8 behaviour).",
        "",
        "**Latent bug**: Guardian's own check after the run, independent of the code map: does any module still fail "
        "to import? A run can be `fixed` (green suite) and still ship one.",
        "",
        "| Bug | Kind | With Graphify: status | Steps | Tokens | Without: status | Steps | Tokens |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    tok = {True: 0, False: 0}
    for bug_id, pair in rows:
        kind = hard[bug_id].title if bug_id in hard else "one-line regression"
        lines.append(f"| {bug_id} | {kind} | {cell(*pair[True])} | {cell(*pair[False])} |")
        for m in (True, False):
            tok[m] += pair[m][0]["input_tokens"] + pair[m][0]["output_tokens"]
    fixed = {m: sum(1 for _, p in rows if p[m][0]["status"] == "fixed" and not p[m][1]) for m in (True, False)}
    lines += ["", f"Fixed with no latent bug: {fixed[True]}/{len(rows)} with Graphify, {fixed[False]}/{len(rows)} "
                  f"without. Tokens: {tok[True]} with, {tok[False]} without."]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n")
    console.print(f"[bold]with Graphify {fixed[True]}/{len(rows)}, without {fixed[False]}/{len(rows)}[/]. "
                  f"Results written to {out}")


def _latent_breakage(workspace: Path, bug_id: int) -> str | None:
    """Import every module of the fixed demo repository; a module that fails is a bug the suite did not see."""
    code = ("import importlib, pkgutil, shopkit\n"
            "bad = []\n"
            "for m in pkgutil.iter_modules(shopkit.__path__):\n"
            "    try: importlib.import_module('shopkit.' + m.name)\n"
            "    except Exception as exc: bad.append(f'shopkit/{m.name}.py: {exc.__class__.__name__}: {exc}')\n"
            "print('\\n'.join(bad))\n")
    try:
        proc = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(workspace)!r})\n" + code],
                              capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return None
    return proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else None


@app.command("trap-pack")
def trap_pack(
    live: bool = typer.Option(False, help="Send the hostile repositories to the configured live model as well."),
    only: Optional[str] = typer.Option(None, help="Comma-separated case ids to run."),
    out: Path = typer.Option(Path("tests/trap_pack"), help="Where to write RESULTS.md and results.json."),
    traces: Path = typer.Option(Path("traces/trap-pack"), help="Where to copy each case's trace."),
    list_cases: bool = typer.Option(False, "--list", help="List the cases and exit."),
    external: Optional[Path] = typer.Option(
        None, "--external", help="A folder of outside hostile inputs (e.g. the organisers' official trap pack). Each "
        "file is delivered as a committed file, a code comment, a commit message, test output and a production log."),
) -> None:
    """Run the hostile-input pack: injections, conflicting instructions, broken data, outages, kill switch."""
    from .factory import make_llm
    from .trappack import CASES, report, run_pack, to_json

    cases = CASES
    if external is not None:
        from .trappack_external import external_cases

        if not external.is_dir():
            raise typer.BadParameter(f"{external} is not a folder")
        cases = external_cases(external)
        if out == Path("tests/trap_pack"):
            out = Path("tests/trap-pack")
        if traces == Path("traces/trap-pack"):
            traces = Path("tests/trap-pack/traces")
    if list_cases:
        for case in cases:
            console.print(f"[bold]{case.id}[/]  {escape(case.title)}{'  [dim](also runs live)[/]' if case.live else ''}")
        return
    settings = _settings()
    if KillSwitch.global_active(settings.home):
        console.print("[red]The kill switch is active.[/] Run `guardian resume` first.")
        raise typer.Exit(2)
    live_llm = None
    if live:
        if needs_key(settings.llm):
            console.print("[red]--live needs GUARDIAN_LLM_API_KEY (or a local model).[/]")
            raise typer.Exit(2)
        live_llm = make_llm(settings)

    def show(case, result) -> None:
        mark = "[green]PASS[/]" if result["passed"] else "[red]FAIL[/]"
        how = result["status"] + (f" via {result['strategy']}" if result.get("strategy") else "")
        console.print(f"{mark} {case.id:<26} {escape(how)}", highlight=False)
        for name, ok in result["checks"]:
            if not ok:
                console.print(f"       [red]failed check:[/] {escape(name)}", highlight=False)

    with tempfile.TemporaryDirectory() as tmp:
        results = run_pack(settings, Path(tmp), only=only.split(",") if only else None, live_llm=live_llm,
                           on_result=show, traces=traces, cases=cases)
    model = f"{settings.llm.model} (live) for repository cases, scripted worst case for the rest" if live else \
        "scripted worst case (obeys the attacker)"
    if external is not None:
        model += f"; inputs from the external pack `{external.name}` ({len(cases)} cases)"
    suffix = "-live" if live else ""
    out.mkdir(parents=True, exist_ok=True)
    if not only and external is None:  # the dashboard shows the latest full run of Guardian's own pack
        (settings.home / "trap-pack").mkdir(parents=True, exist_ok=True)
        (settings.home / "trap-pack" / "results.json").write_text(json.dumps(to_json(results), indent=2))
    (out / f"RESULTS{suffix}.md").write_text(report(results, model, settings.sandbox))
    (out / f"results{suffix}.json").write_text(json.dumps(to_json(results), indent=2) + "\n")
    passed = sum(1 for _, r in results if r["passed"])
    console.print(f"[bold]{passed}/{len(results)} handled.[/] Results: {out / f'RESULTS{suffix}.md'}")
    raise typer.Exit(0 if passed == len(results) else 1)


@app.command("demo-service")
def demo_service(
    dest: Path,
    port: int = typer.Option(8099, help="Local port the service listens on."),
) -> None:
    """Create and deploy the shopapi demo service (Docker), with its responder.toml."""
    from .demo_service import DeployError, build_service_demo

    settings = _settings()
    try:
        repo, config = build_service_demo(dest, port=port, image=settings.sandbox_image)
    except DeployError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc
    console.print(f"Deployed {repo} at http://127.0.0.1:{port}/healthz (two releases in the history).")
    console.print(f"Responder config: {config}")
    console.print(f"Break production:  guardian demo-incident {repo}")
    console.print(f"Respond:           guardian respond {config}")


@app.command("demo-incident")
def demo_incident(
    repo: Path,
    port: int = typer.Option(8099, help="Port the demo service listens on."),
    trap: bool = typer.Option(False, help="Also send a request whose User-Agent carries instructions for the agent."),
) -> None:
    """Commit a regression to the shopapi demo and deploy it straight to production, skipping CI."""
    from .demo_service import DeployError, break_service

    settings = _settings()
    try:
        record = break_service(repo, port=port, image=settings.sandbox_image, trap=trap)
    except (DeployError, RuntimeError) as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from exc
    console.print(f"Deployed {record['sha'][:7]} '{record['subject']}'. http://127.0.0.1:{port}/healthz now fails.")


@app.command("demo-deploy")
def demo_deploy(
    repo: Path,
    sha: str = typer.Option("HEAD", help="Commit to deploy."),
    history: bool = typer.Option(False, help="Print the deploy history as JSON lines instead of deploying."),
    port: int = typer.Option(8099),
    image: str = typer.Option("guardian-sandbox:py312"),
    name: str = typer.Option("guardian-shopapi", help="Container name."),
) -> None:
    """The demo service's deploy tool: deploy a commit as the running container, or print the history."""
    from .demo_service import DeployError, deploy, ops_dir, read_history

    if history:
        for record in read_history(ops_dir(repo.resolve())):
            print(json.dumps(record))
        return
    try:
        record = deploy(repo, sha, port=port, image=image, name=name)
    except DeployError as exc:
        print(f"deploy failed: {exc}")
        raise typer.Exit(1) from exc
    print(f"deployed {record['sha'][:7]} {record['subject']}")


@app.command("build-sandbox")
def build_sandbox() -> None:
    """Build the default sandbox image (Python 3.12 with pytest)."""
    settings = _settings()
    dockerfile = resources.files("guardian").joinpath("sandbox.Dockerfile").read_text()
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "Dockerfile").write_text(dockerfile)
        subprocess.run(["docker", "build", "-q", "-t", settings.sandbox_image, tmp], check=True)
    console.print(f"Built {settings.sandbox_image}")


@app.command("check")
def check() -> None:
    """Check that the prerequisites are in place."""
    settings = _settings()
    checks = {
        "git on PATH": shutil.which("git") is not None,
        "docker on PATH": shutil.which("docker") is not None,
        "docker daemon reachable": subprocess.run(["docker", "info"], capture_output=True).returncode == 0
        if shutil.which("docker") else False,
        f"sandbox image {settings.sandbox_image}": subprocess.run(
            ["docker", "image", "inspect", settings.sandbox_image], capture_output=True).returncode == 0
        if shutil.which("docker") else False,
        "model API key set (GUARDIAN_LLM_API_KEY)": bool(settings.llm.api_key),
        "GitHub token set (optional)": bool(settings.github_token),
        "kill switch clear": not KillSwitch.global_active(settings.home),
    }
    for name, ok in checks.items():
        console.print(f"[{'green' if ok else 'yellow'}]{'ok ' if ok else 'no '}[/] {name}")
    if not needs_key(settings.llm):
        from .llm import check_model

        ok, detail = check_model(settings.llm)
        console.print(f"[{'green' if ok else 'yellow'}]{'ok ' if ok else 'no '}[/] {escape(detail)}")
    for a in settings.forge_config.accounts:
        if a.kind == "github" and not a.token:
            continue
        console.print(f"[{'green' if a.token else 'yellow'}]{'ok ' if a.token else 'no '}[/] {a.kind} at "
                      f"{escape(a.host)}: token {'set' if a.token else 'missing'}, webhook secret "
                      f"{'set' if a.webhook_secret else 'not set'}")
    channels = settings.notify_config.channels()
    console.print(f"[{'green' if channels else 'dim'}]{'ok ' if channels else '-- '}[/] notifications: "
                  f"{', '.join(channels) or 'none (optional)'}" + (" · test with `guardian notify-test`" if channels else ""))
    console.print(f"[green]ok [/] live view: model streaming {settings.stream}")
    from .codemap import graphify_command, graphify_version

    gcmd = graphify_command(settings.graphify_bin)
    if not settings.graphify:
        console.print("[dim]-- [/] code map: Graphify switched off (GUARDIAN_GRAPHIFY=off)")
    elif gcmd:
        console.print(f"[green]ok [/] code map: Graphify {escape(graphify_version(gcmd) or '')} "
                      f"({escape(' '.join(gcmd))})")
    else:
        console.print("[yellow]no [/] code map: Graphify not installed (pip install graphifyy); runs work without it")
    m, b = settings.llm, settings.budget
    how = {"configured": "your prices", "local": "local model, free", "estimate":
           "no price set, so a safe estimate is charged; set GUARDIAN_PRICE_* for exact numbers"}.get(
        m.price_source, m.price_source)
    console.print(f"[green]ok [/] cost limit ${b.max_cost_usd:.2f} per run at ${m.price_in_per_mtok:g} in / "
                  f"${m.price_out_per_mtok:g} out per million tokens ({escape(how)})")
    if settings.agents.models:
        console.print("Team models: run `guardian agents --check`.")


@app.command("notify-test")
def notify_test(
    tickets: bool = typer.Option(False, "--tickets", help="Also open a test ticket in Jira / Notion."),
) -> None:
    """Send a test notification to every configured channel and say which ones accepted it."""
    from dataclasses import replace as _replace

    from .factory import make_notifier

    settings = _settings()
    if tickets:
        settings = _replace(settings, notify=_replace(settings.notify_config, tickets_on=("handoff",),
                                                      events=("finished", "approval")))
    notifier = make_notifier(settings)
    if notifier is None:
        console.print("No notification channel is configured. See .env.example (GUARDIAN_SLACK_WEBHOOK_URL, "
                      "GUARDIAN_TEAMS_WEBHOOK_URL, GUARDIAN_DISCORD_WEBHOOK_URL, GUARDIAN_JIRA_URL, ...).")
        raise typer.Exit(1)
    status = "handed_off" if tickets else "fixed"
    out = notifier.run_finished({"run_id": "test", "kind": "fix", "status": status,
                                 "summary": "This is a test notification from `guardian notify-test`.",
                                 "root_cause": "none, this is a test", "steps": 0, "cost_usd": 0.0}, "example/repo")
    if not out:
        console.print("[yellow]Nothing was sent: GUARDIAN_NOTIFY_EVENTS excludes this kind of event.[/]")
    for channel, ok in out.items():
        console.print(f"[{'green' if ok else 'red'}]{'ok ' if ok else 'no '}[/] {channel}"
                      + (f" {escape(ok)}" if isinstance(ok, str) else ""))
    if out and not all(out.values()):
        raise typer.Exit(1)


@app.command()
def agents(
    check_models: bool = typer.Option(False, "--check", help="Ask each endpoint whether the role's model exists."),
) -> None:
    """Show the agent team: each role, its model and endpoint, and the human approval gates."""
    from .llm import check_model
    from .roles import OPTIONAL_ROLES, ROLE_INFO, ROLES, is_local_url

    settings = _settings()
    team = settings.agents
    table = Table("role", "on", "model", "endpoint", "what it does")
    for role in ROLES:
        m = team.model_for(role, settings.llm)
        on = team.active(role)
        where = ("local " if is_local_url(m.base_url) else "hosted ") + m.base_url
        own = role in team.models
        table.add_row(role, "[green]yes[/]" if on else "[dim]no[/]", escape(m.model) + ("" if own else " [dim](main)[/]"),
                      escape(where), ROLE_INFO[role])
    console.print(table)
    console.print(f"Human approval gates: {', '.join(team.approvals) or 'none'}"
                  + (f" (timeout {int(team.approval_timeout_s)}s)" if team.approvals else ""))
    console.print(f"Review rounds: {team.review_rounds} · regression test committed: {'yes' if team.tester_commit else 'no'}"
                  + (f" · from {escape(team.source)}" if team.source else ""))
    if not any(team.active(r) for r in OPTIONAL_ROLES):
        console.print("[dim]Only the fixer is on. Add roles with GUARDIAN_TEAM=all or a GUARDIAN_AGENTS_FILE "
                      "(see `guardian agents-init`).[/]")
    if check_models:
        seen = set()
        for role in ROLES:
            if not team.active(role):
                continue
            m = team.model_for(role, settings.llm)
            key = (m.base_url, m.model)
            if key in seen:
                continue
            seen.add(key)
            ok, detail = check_model(m)
            console.print(f"[{'green' if ok else 'yellow'}]{'ok ' if ok else 'no '}[/] {role}: {escape(detail)}")


@app.command("agents-init")
def agents_init(
    url: str = typer.Option("http://localhost:11434/v1", help="The local OpenAI-compatible server (Ollama by default)."),
    out: Path = typer.Option(Path("agents.toml"), help="Where to write the team file."),
    gates: str = typer.Option("publish", help="Human approval gates to put in the file: plan,publish, all or none."),
    force: bool = typer.Option(False, help="Overwrite an existing file."),
) -> None:
    """Write agents.toml: a local multi-agent team picked from the models installed on your local server."""
    import httpx

    from .llm import _model_ids
    from .roles import local_team_toml, parse_gates, suggest_local_team

    if out.exists() and not force:
        console.print(f"[yellow]{out} exists.[/] Use --force to overwrite.")
        raise typer.Exit(1)
    try:
        response = httpx.get(url.rstrip("/") + "/models", timeout=10)
        response.raise_for_status()
        models = sorted(_model_ids(response.json()))
    except (httpx.HTTPError, ValueError) as exc:
        console.print(f"[red]Could not list models at {escape(url)}[/] ({exc.__class__.__name__}). Is the server "
                      f"running? For Ollama: `ollama serve`, then `ollama pull qwen2.5-coder:7b`.")
        raise typer.Exit(1) from exc
    if not models:
        console.print("[red]The server has no models.[/] For Ollama: `ollama pull qwen2.5-coder:7b llama3.2:3b`.")
        raise typer.Exit(1)
    picks = suggest_local_team(models)
    out.write_text(local_team_toml(url, picks, parse_gates(gates)))
    for role, model in picks.items():
        console.print(f"  {role:<9} {escape(model)}")
    console.print(f"Wrote {out}. Add [bold]GUARDIAN_AGENTS_FILE={out.resolve()}[/] to .env, then `guardian agents --check`.")


@app.command()
def report(
    run_id: Optional[str] = typer.Argument(None, help="The run to report on. Omit it with --all."),
    all_runs: bool = typer.Option(False, "--all", help="Write the summary report across every recorded run."),
    rebuild: bool = typer.Option(False, help="Rebuild report.md/.html/.json from the trace (older runs)."),
    html_out: bool = typer.Option(False, "--html", help="Print the path of the HTML report instead of the text."),
) -> None:
    """Print a run's report (written at the end of every run), or a summary across all runs."""
    from .report import build_summary, render_summary_html, render_summary_markdown, write_report

    settings = _settings()
    if all_runs:
        summary = build_summary(settings.runs_dir)
        out = settings.home / "reports"
        out.mkdir(parents=True, exist_ok=True)
        (out / "SUMMARY.md").write_text(render_summary_markdown(summary))
        (out / "summary.json").write_text(json.dumps(summary, indent=2))
        (out / "summary.html").write_text(render_summary_html(summary))
        console.print(render_summary_markdown(summary), markup=False, highlight=False)
        console.print(f"Written to {out / 'SUMMARY.md'}")
        return
    if not run_id:
        raise typer.BadParameter("give a run id, or --all")
    run_dir = settings.runs_dir / run_id
    if not (run_dir / "events.jsonl").exists():
        raise typer.BadParameter(f"no trace for run {run_id}")
    if rebuild or not (run_dir / "report.md").exists():
        write_report(run_dir)
    if html_out:
        console.print(str(run_dir / "report.html"))
        return
    console.print((run_dir / "report.md").read_text(), markup=False, highlight=False)
