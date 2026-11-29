"""Wires settings into ready doctors. Shared by the CLI and the server."""

from __future__ import annotations

from pathlib import Path

from .advisories import AdvisorySource, FileAdvisories, OSVClient
from .config import Settings
from .doctor import BuildDoctor, DependencyDoctor
from .roles import needs_key
from .llm import FailoverClient, LLMClient, OpenAICompatClient, RecordingClient, ScriptedClient, UnavailableClient


def make_notifier(settings: Settings):
    """Every configured notification channel behind one object, or None when there is none."""
    from .notify import Notifier

    config = settings.notify_config
    return Notifier(config, secrets=settings.secrets()) if config.channels() else None


def make_llm(settings: Settings, script: Path | None = None, record: Path | None = None) -> LLMClient:
    if script:
        return ScriptedClient.from_file(script)
    if needs_key(settings.llm):
        return UnavailableClient()
    client: LLMClient = OpenAICompatClient(settings.llm, stream=settings.stream)
    if record:
        client = RecordingClient(client, record)
    return client


def make_role_llm(settings: Settings, role: str, script: Path | None = None) -> LLMClient:
    """The client for one team role: its own model when it has one, otherwise the main model."""
    if script:
        return ScriptedClient.from_file(script)
    role_settings = settings.agents.model_for(role, settings.llm)
    if needs_key(role_settings):
        return UnavailableClient()
    return OpenAICompatClient(role_settings, stream=settings.stream)


def make_team(settings: Settings, scripts: dict[str, Path] | None = None, scripted: bool = False) -> dict[str, LLMClient]:
    """Clients for the optional roles that are switched on. In a scripted (offline) run, only the roles
    that were given a script of their own take part."""
    scripts = scripts or {}
    team: dict[str, LLMClient] = {}
    for role in ("planner", "reviewer", "tester", "reporter"):
        if role in scripts:
            team[role] = ScriptedClient.from_file(scripts[role])
        elif settings.agents.active(role) and not scripted:
            team[role] = make_role_llm(settings, role)
    return team


def make_fallback_llm(settings: Settings, fallback_script: Path | None = None) -> LLMClient | None:
    if fallback_script:
        return ScriptedClient.from_file(fallback_script)
    if settings.llm_fallback is None:
        return None
    return OpenAICompatClient(settings.llm_fallback, stream=settings.stream)


def make_doctor(
    settings: Settings,
    source: str,
    script: Path | None = None,
    record: Path | None = None,
    publish: bool = True,
    fallback_script: Path | None = None,
    role_scripts: dict[str, Path] | None = None,
) -> BuildDoctor:
    publisher = None
    if publish:
        from .forges import make_publisher

        publisher = make_publisher(settings.forge_config, source, settings.github_repo)
    notifier = make_notifier(settings)
    fallback = make_fallback_llm(settings, fallback_script) if (fallback_script or not script) else None
    fixer = make_llm(settings, script, record)
    if not script and "fixer" in settings.agents.models:
        fixer = make_role_llm(settings, "fixer")
        if record:
            fixer = RecordingClient(fixer, record)
    return BuildDoctor(settings, fixer, publisher=publisher, notifier=notifier, fallback_llm=fallback,
                       team=make_team(settings, role_scripts, scripted=bool(script)))


def make_advisories(settings: Settings) -> AdvisorySource:
    if settings.advisories_file:
        return FileAdvisories(settings.advisories_file)
    return OSVClient(settings.osv_url)


def make_dependency_doctor(
    settings: Settings,
    source: str,
    script: Path | None = None,
    record: Path | None = None,
    publish: bool = True,
    role_scripts: dict[str, Path] | None = None,
) -> DependencyDoctor:
    base = make_doctor(settings, source, script=script, record=record, publish=publish, role_scripts=role_scripts)
    return DependencyDoctor(settings, base.llm, make_advisories(settings),
                            publisher=base.publisher, notifier=base.notifier, fallback_llm=base.fallback_llm,
                            team=base.team)


def make_responder(
    settings: Settings,
    service_config: Path,
    script: Path | None = None,
    fix_script: Path | None = None,
    record: Path | None = None,
    publish: bool = True,
):
    """An IncidentResponder for one service; its build-fixer hand-off uses `fix_script` when replaying."""
    from .responder import IncidentResponder, ServiceConfig

    service = ServiceConfig.load(service_config)
    notifier = make_notifier(settings)

    def fix_doctor() -> BuildDoctor:
        source = str(service.repo)
        return make_doctor(settings, source, script=fix_script if script else None, publish=publish)

    llm = make_llm(settings, script, record)
    if not script and "incident" in settings.agents.models:
        llm = make_role_llm(settings, "incident")
    if not script and settings.llm_fallback is not None:
        llm = FailoverClient(llm, OpenAICompatClient(settings.llm_fallback, stream=settings.stream))
    reporter = None if script else make_team(settings).get("reporter")
    return IncidentResponder(settings, llm, service, notifier=notifier,
                             fix_doctor=fix_doctor if service.repo else None, reporter=reporter)
