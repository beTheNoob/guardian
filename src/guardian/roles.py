"""The agent team: dedicated roles, each with its own model, and the optional human approval gates.

Stage 4 had one model doing everything (plus a fallback). Stage 5 splits the work:

    planner   reads the diagnosis and the code, and writes a repair plan. Read-only.
    fixer     edits the code until Guardian's own verification passes (the stage 4 loop).
    reviewer  reviews the verified diff like a senior engineer; it can send it back with comments.
    tester    writes a regression test, which Guardian proves fails before the fix and passes after.
    reporter  writes the plain-language summary at the top of the run report.
    incident  the production incident responder (`guardian respond`, `guardian watch`).

Every role can point at a different model and endpoint, so a team can mix a hosted model with
local ones (Ollama, LM Studio, llama.cpp server, vLLM: anything OpenAI-compatible). A role with no
model of its own uses the main model. Only the fixer and incident roles are always on; the others
join the team when they are given a model or listed in GUARDIAN_TEAM.

Model output never decides anything on its own: the reviewer can only send work back, never
approve past a failed verification, and the tester's test is kept only once Guardian has run it
both ways. Human gates (GUARDIAN_APPROVALS) sit on top of all of that.
"""

from __future__ import annotations

import ipaddress
import os
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

from .config import LLMSettings, default_prices, is_local_url  # noqa: F401 (is_local_url re-exported)

ROLES = ("planner", "fixer", "reviewer", "tester", "reporter", "incident")
OPTIONAL_ROLES = ("planner", "reviewer", "tester", "reporter")
ALWAYS_ON = ("fixer", "incident")

ROLE_INFO = {
    "planner": "Reads the diagnosis and the code and writes a repair plan before any edit. Read-only tools.",
    "fixer": "Edits the source until Guardian's verification passes. The only role that may change code.",
    "reviewer": "Reviews the verified diff and approves it or sends it back to the fixer with comments.",
    "tester": "Writes a regression test; Guardian keeps it only if it fails before the fix and passes after.",
    "reporter": "Writes the plain-language summary at the top of each run report. No tools.",
    "incident": "Diagnoses and mitigates production incidents with the service's runbook actions.",
}

# Human approval gates a run can stop at. "verify" is accepted as another name for "publish".
GATES = ("plan", "publish")
GATE_ALIASES = {"verify": "publish", "approve": "publish", "pr": "publish"}
GATE_INFO = {
    "plan": "After the planner (or the diagnosis, without one): a person approves the plan before any edit.",
    "publish": "After verification and review: a person approves the verified change before it is committed "
               "or a PR is opened.",
}

# Suggested local models per role for `guardian agents init`. Coding models for the roles that read
# and write code, a small fast model for the summary.
LOCAL_PREFERENCES = {
    "fixer": ("qwen2.5-coder", "deepseek-coder", "codellama", "codegemma", "starcoder", "qwen3", "llama3"),
    "planner": ("qwen3", "deepseek-r1", "qwen2.5-coder", "llama3.1", "mistral", "gemma"),
    "reviewer": ("deepseek-r1", "qwen3", "llama3.1", "mistral", "gemma", "qwen2.5"),
    "tester": ("qwen2.5-coder", "deepseek-coder", "codegemma", "codellama", "qwen3"),
    "reporter": ("llama3.2", "phi", "gemma", "qwen2.5", "mistral", "llama3"),
    "incident": ("qwen3", "llama3.1", "qwen2.5", "mistral"),
}




def needs_key(settings: LLMSettings) -> bool:
    return not settings.api_key and not is_local_url(settings.base_url)


@dataclass(frozen=True)
class TeamConfig:
    """Which roles run, which model each one uses, and where a person must approve."""

    models: dict[str, LLMSettings] = field(default_factory=dict)  # role -> its own model (only roles that have one)
    enabled: tuple[str, ...] = ()  # optional roles switched on
    approvals: tuple[str, ...] = ()  # human gates, from GATES
    approval_timeout_s: float = 1800.0
    review_rounds: int = 2  # times the reviewer may send a change back before the run stops
    tester_commit: bool = False  # add the proven regression test to the PR as its own commit
    source: str = ""  # where the team came from, for `guardian agents`

    def active(self, role: str) -> bool:
        return role in ALWAYS_ON or role in self.enabled

    def model_for(self, role: str, main: LLMSettings) -> LLMSettings:
        return self.models.get(role, main)

    def with_overrides(self, team: str | None = None, approvals: str | None = None) -> "TeamConfig":
        """Apply CLI overrides such as --team planner,reviewer and --approve plan,publish."""
        out = self
        if team is not None:
            out = replace(out, enabled=parse_team(team))
        if approvals is not None:
            out = replace(out, approvals=parse_gates(approvals))
        return out


def parse_team(raw: str) -> tuple[str, ...]:
    words = [w.strip().lower() for w in raw.replace(";", ",").split(",") if w.strip()]
    if words in (["all"], ["full"]):
        return OPTIONAL_ROLES
    if words in (["none"], ["off"], ["solo"]):
        return ()
    unknown = [w for w in words if w not in OPTIONAL_ROLES and w not in ALWAYS_ON]
    if unknown:
        raise ValueError(f"GUARDIAN_TEAM: unknown role(s) {unknown}; choose from {', '.join(OPTIONAL_ROLES)} or 'all'")
    return tuple(r for r in OPTIONAL_ROLES if r in words)


def parse_gates(raw: str) -> tuple[str, ...]:
    words = [GATE_ALIASES.get(w.strip().lower(), w.strip().lower()) for w in raw.replace(";", ",").split(",")
             if w.strip()]
    if words in (["all"],):
        return GATES
    if words in (["none"], ["off"]):
        return ()
    unknown = [w for w in words if w not in GATES]
    if unknown:
        raise ValueError(f"GUARDIAN_APPROVALS: unknown gate(s) {unknown}; choose from {', '.join(GATES)}, 'all' or 'none'")
    return tuple(g for g in GATES if g in words)


def _num(raw: Any, name: str, default: float) -> float:
    if raw in (None, ""):
        return default
    try:
        return float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


def _role_settings(role: str, spec: Mapping[str, Any], main: LLMSettings, where: str) -> LLMSettings | None:
    """One role's model from a mapping with model / base_url / api_key / prices. None when it names no model."""
    model = str(spec.get("model") or "").strip()
    if not model:
        return None
    base = str(spec.get("base_url") or "").strip()
    key = spec.get("api_key")
    if key in (None, ""):
        # same endpoint as the main model: reuse its key; a different endpoint never receives it
        key = main.api_key if (not base or base.rstrip("/") == main.base_url.rstrip("/")) else None
    max_out = spec.get("max_output_tokens")
    if max_out in ("", None):
        max_out = main.max_output_tokens
    else:
        max_out = int(_num(max_out, f"{where} max_output_tokens", 0)) or None
    if base and base.rstrip("/") != main.base_url.rstrip("/"):
        din, dout, dsource = default_prices(base)
    else:
        din, dout, dsource = main.price_in_per_mtok, main.price_out_per_mtok, main.price_source
    pin = _num(spec.get("price_in_per_mtok"), f"{where} price_in_per_mtok", din)
    pout = _num(spec.get("price_out_per_mtok"), f"{where} price_out_per_mtok", dout)
    if spec.get("price_in_per_mtok") not in (None, "") or spec.get("price_out_per_mtok") not in (None, ""):
        dsource = "configured"
    return LLMSettings(
        base_url=base or main.base_url,
        api_key=str(key) if key else None,
        model=model,
        price_in_per_mtok=pin,
        price_out_per_mtok=pout,
        price_source=dsource,
        timeout_s=_num(spec.get("timeout_s"), f"{where} timeout_s", max(main.timeout_s, 300.0) if is_local_url(base or main.base_url) else main.timeout_s),
        max_output_tokens=max_out,
    )


def load_team(env: Mapping[str, str], main: LLMSettings) -> TeamConfig:
    """Read the team from GUARDIAN_AGENTS_FILE (TOML) and then GUARDIAN_<ROLE>_* variables, which win."""
    models: dict[str, LLMSettings] = {}
    enabled: tuple[str, ...] = ()
    approvals: tuple[str, ...] = ()
    timeout = 1800.0
    rounds = 2
    tester_commit = False
    source = []

    file_ = (env.get("GUARDIAN_AGENTS_FILE") or "").strip()
    if file_:
        path = Path(file_).expanduser()
        if not path.is_file():
            raise ValueError(f"GUARDIAN_AGENTS_FILE: {path} does not exist")
        try:
            data = tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"GUARDIAN_AGENTS_FILE: {path} is not valid TOML: {exc}") from exc
        unknown = set(data) - {"defaults", "roles", "team", "approvals"}
        if unknown:
            raise ValueError(f"{path.name}: unknown sections {sorted(unknown)}")
        defaults = data.get("defaults") or {}
        for role, spec in (data.get("roles") or {}).items():
            if role not in ROLES:
                raise ValueError(f"{path.name}: unknown role {role!r}; roles are {', '.join(ROLES)}")
            merged = {**defaults, **(spec or {})}
            got = _role_settings(role, merged, main, f"{path.name} [roles.{role}]")
            if got:
                models[role] = got
        team = data.get("team") or {}
        if "enabled" in team:
            enabled = parse_team(",".join(team["enabled"]) if isinstance(team["enabled"], list) else str(team["enabled"]))
        else:
            enabled = tuple(r for r in OPTIONAL_ROLES if r in models)
        rounds = int(_num(team.get("review_rounds"), "review_rounds", rounds))
        tester_commit = bool(team.get("tester_commit", tester_commit))
        gates = data.get("approvals") or {}
        if "gates" in gates:
            approvals = parse_gates(",".join(gates["gates"]) if isinstance(gates["gates"], list) else str(gates["gates"]))
        timeout = _num(gates.get("timeout_s"), "approvals timeout_s", timeout)
        source.append(str(path))

    for role in ROLES:
        prefix = f"GUARDIAN_{role.upper()}_"
        spec = {k: env.get(prefix + k.upper()) for k in
                ("model", "base_url", "api_key", "max_output_tokens", "price_in_per_mtok", "price_out_per_mtok",
                 "timeout_s")}
        got = _role_settings(role, spec, main, prefix + "*")
        if got:
            models[role] = got
            if role in OPTIONAL_ROLES and role not in enabled:
                enabled = tuple(r for r in OPTIONAL_ROLES if r in enabled or r == role)
            source.append(prefix + "MODEL")

    if (env.get("GUARDIAN_TEAM") or "").strip():
        enabled = parse_team(env["GUARDIAN_TEAM"])
        source.append("GUARDIAN_TEAM")
    if (env.get("GUARDIAN_APPROVALS") or "").strip():
        approvals = parse_gates(env["GUARDIAN_APPROVALS"])
    timeout = _num(env.get("GUARDIAN_APPROVAL_TIMEOUT_S"), "GUARDIAN_APPROVAL_TIMEOUT_S", timeout)
    rounds = int(_num(env.get("GUARDIAN_REVIEW_ROUNDS"), "GUARDIAN_REVIEW_ROUNDS", rounds))
    raw_commit = (env.get("GUARDIAN_TESTER_COMMIT") or "").strip().lower()
    if raw_commit:
        tester_commit = raw_commit in ("1", "true", "yes", "on")
    return TeamConfig(models=models, enabled=enabled, approvals=approvals, approval_timeout_s=timeout,
                      review_rounds=max(0, rounds), tester_commit=tester_commit, source=", ".join(source))


def suggest_local_team(available: list[str]) -> dict[str, str]:
    """Pick a local model for each role from what the local server has installed."""
    out: dict[str, str] = {}
    lowered = [(m, m.lower()) for m in available]
    for role in ROLES:
        for family in LOCAL_PREFERENCES[role]:
            hit = next((m for m, low in lowered if low.startswith(family) or f"/{family}" in low), None)
            if hit:
                out[role] = hit
                break
        else:
            if available:
                out[role] = available[0]
    return out


def local_team_toml(base_url: str, picks: dict[str, str], gates: tuple[str, ...] = ("publish",)) -> str:
    lines = [
        "# Guardian agent team on local models. Point GUARDIAN_AGENTS_FILE at this file.",
        "# Every role can use its own model and endpoint; delete a [roles.X] block to use the main model.",
        "",
        "[defaults]",
        f'base_url = "{base_url}"',
        "timeout_s = 600            # local models can be slow on a laptop",
        "",
        "[team]",
        'enabled = ["planner", "reviewer", "tester", "reporter"]',
        "review_rounds = 2",
        "tester_commit = false",
        "",
        "[approvals]",
        f"gates = [{', '.join(repr(g).replace(chr(39), chr(34)) for g in gates)}]   # plan, publish",
        "timeout_s = 1800",
        "",
    ]
    for role in ROLES:
        if role in picks:
            lines += [f"[roles.{role}]", f'model = "{picks[role]}"', ""]
    return "\n".join(lines)


def env_or(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env
