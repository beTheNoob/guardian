"""Runtime settings (from the environment) and per-repository settings (from .guardian.toml)."""

from __future__ import annotations

import ipaddress
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

DEFAULT_PROTECTED_PATHS = (
    "tests/**",
    "**/tests/**",
    "**/test_*.py",
    "**/*_test.py",
    "**/conftest.py",
    "**/*.test.*",
    "**/*.spec.*",
    "**/__tests__/**",
    "**/test/**",
    "**/*_test.go",
    "**/testdata/**",
    "**/jest.config.*",
    "**/vitest.config.*",
    "**/karma.conf.*",
    "**/.mocharc*",
    ".github/**",
    ".guardian.toml",
    "pytest.ini",
    "tox.ini",
    "setup.cfg",
    "pyproject.toml",
    "requirements*.txt",
    "**/requirements*.txt",
    "**/package.json",
    "**/package-lock.json",
    "**/npm-shrinkwrap.json",
    "**/yarn.lock",
    "**/pnpm-lock.yaml",
    "**/go.mod",
    "**/go.sum",
    "**/pom.xml",
    "**/build.gradle",
    "**/build.gradle.kts",
    "**/settings.gradle*",
    "**/Cargo.toml",
    "**/Cargo.lock",
)



# Hard ceilings on what .guardian.toml may ask for. The file is read from the commit under repair.
MAX_FILES_CEILING = 20
MAX_DIFF_CEILING = 1000


# The cost limit only means something if every token has a price. When no price is configured for a
# hosted endpoint, Guardian charges this conservative estimate (USD per million tokens, about the list
# price of a frontier model), so the hard cost limit can never be silently off. A local endpoint
# (Ollama, LM Studio, vLLM on this machine or the LAN) really is free. Set GUARDIAN_PRICE_IN_PER_MTOK
# and GUARDIAN_PRICE_OUT_PER_MTOK to your provider's prices, or to 0 for a free tier.
ESTIMATED_PRICE_IN_PER_MTOK = 3.0
ESTIMATED_PRICE_OUT_PER_MTOK = 15.0


def is_local_url(base_url: str) -> bool:
    """True for an endpoint on this machine or the local network, where no API key is expected."""
    host = (urlparse(base_url).hostname or "").lower()
    if host in ("localhost", "host.docker.internal", "0.0.0.0") or host.endswith((".local", ".lan", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def default_prices(base_url: str) -> tuple[float, float, str]:
    """Prices for an endpoint with none configured: free when local, the conservative estimate otherwise."""
    if is_local_url(base_url):
        return 0.0, 0.0, "local"
    return ESTIMATED_PRICE_IN_PER_MTOK, ESTIMATED_PRICE_OUT_PER_MTOK, "estimate"


def resolve_prices(env: Mapping[str, str], base_url: str, prefix: str = "GUARDIAN_") -> tuple[float, float, str]:
    """Configured prices win (each side separately); anything unset falls back to default_prices."""
    din, dout, source = default_prices(base_url)
    raw_in = (env.get(f"{prefix}PRICE_IN_PER_MTOK") or "").strip()
    raw_out = (env.get(f"{prefix}PRICE_OUT_PER_MTOK") or "").strip()
    out = []
    for name, raw, default in ((f"{prefix}PRICE_IN_PER_MTOK", raw_in, din), (f"{prefix}PRICE_OUT_PER_MTOK", raw_out, dout)):
        if not raw:
            out.append(default)
            continue
        try:
            value = float(raw)
        except ValueError as exc:
            raise ValueError(f"{name} must be a number, got {raw!r}") from exc
        if value < 0:
            raise ValueError(f"{name} cannot be negative, got {raw!r}")
        out.append(value)
    if raw_in and raw_out:
        source = "configured"
    elif raw_in or raw_out:
        source = "configured+" + source
    return out[0], out[1], source


def _path(value: str | None) -> Path | None:
    return Path(value).expanduser().resolve() if value else None


def _positive_int_or_none(env: Mapping[str, str], name: str) -> int | None:
    raw = (env.get(name) or "").strip()
    if not raw:
        return None
    if not raw.isdigit() or int(raw) < 1:
        raise ValueError(f"{name} must be a positive whole number, got {raw!r}")
    return int(raw)


@dataclass(frozen=True)
class LLMSettings:
    base_url: str
    api_key: str | None
    model: str
    price_in_per_mtok: float = 0.0
    price_out_per_mtok: float = 0.0
    price_source: str = "configured"  # configured, local (free), estimate (no price set: conservative default)
    timeout_s: float = 120.0
    max_retries: int = 4
    # Sent as max_tokens when set. Some providers (Groq's free tier) reserve the model's full default
    # output length against a per-minute output limit and refuse the request as too large; a cap
    # that fits under the limit avoids that. None leaves the provider's default.
    max_output_tokens: int | None = None


@dataclass(frozen=True)
class Budget:
    max_steps: int = 25
    max_tokens: int = 400_000
    max_cost_usd: float = 2.0
    max_wall_s: int = 900
    max_verify_attempts: int = 3
    test_timeout_s: int = 300
    flake_reruns: int = 1  # extra runs of a failing suite before any repair; 0 turns the flaky check off
    bisect_probes: int = 6  # most test runs spent finding the culprit commit; 0 turns bisect off
    bisect_window: int = 30  # how many commits back the search may go


@dataclass(frozen=True)
class Settings:
    home: Path
    llm: LLMSettings
    budget: Budget = field(default_factory=Budget)
    sandbox: str = "docker"
    sandbox_image: str = "guardian-sandbox:py312"
    github_token: str | None = None
    github_repo: str | None = None
    slack_webhook_url: str | None = None
    webhook_secret: str | None = None
    local_packages: Path | None = None  # folder of wheels / npm tarballs; when set, installs never touch the network
    advisories_file: Path | None = None  # offline advisory feed (OSV JSON); when unset, api.osv.dev is queried
    osv_url: str = "https://api.osv.dev"
    alert_token: str | None = None  # bearer token Alertmanager must send to /webhook/alertmanager
    llm_fallback: LLMSettings | None = None  # a second model, tried when the first fails or cannot fix the build
    revert_fallback: bool = True  # when no model produces a verified fix, propose a verified revert of the culprit
    team: Any = None  # roles.TeamConfig: the agent team, per-role models and human approval gates
    forges: Any = None  # forges.ForgeConfig: GitHub, GitLab and Gitea accounts
    notify: Any = None  # notify.NotifyConfig: chat, webhook and ticket channels
    stream: str = "auto"  # live model text on the dashboard: auto (on, falls back), on, off
    graphify: bool = True  # map the repository with Graphify for context and the impact check (codemap.py)
    graphify_bin: str | None = None  # how to run Graphify; default: `graphify` on PATH or the installed module

    @property
    def forge_config(self) -> Any:
        if self.forges is None:
            from .forges import ForgeConfig, ForgeAccount

            return ForgeConfig((ForgeAccount("github", "https://github.com", self.github_token, "x-access-token",
                                             self.webhook_secret),))
        return self.forges

    @property
    def notify_config(self) -> Any:
        if self.notify is None:
            from .notify import NotifyConfig

            return NotifyConfig(slack=self.slack_webhook_url)
        return self.notify

    @property
    def agents(self) -> Any:
        """The agent team (roles.TeamConfig). A solo fixer with no gates when none was configured."""
        if self.team is None:
            from .roles import TeamConfig

            return TeamConfig()
        return self.team

    @property
    def runs_dir(self) -> Path:
        return self.home / "runs"

    def secrets(self) -> list[str]:
        """Values that must never appear in logs or traces."""
        fallback_key = self.llm_fallback.api_key if self.llm_fallback else None
        role_keys = tuple(m.api_key for m in self.agents.models.values())
        extra = tuple(self.forge_config.secrets()) + tuple(self.notify_config.secrets())
        return [s for s in (self.llm.api_key, fallback_key, self.github_token, self.slack_webhook_url,
                            self.webhook_secret, self.alert_token, *role_keys, *extra) if s]

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        e = os.environ if env is None else env

        def num(name: str, default: float) -> float:
            raw = e.get(name)
            if raw in (None, ""):
                return default
            try:
                return float(raw)
            except ValueError as exc:
                raise ValueError(f"{name} must be a number, got {raw!r}") from exc

        def flag(name: str, default: bool) -> bool:
            raw = (e.get(name) or "").strip().lower()
            if not raw:
                return default
            if raw in ("1", "true", "yes", "on"):
                return True
            if raw in ("0", "false", "no", "off"):
                return False
            raise ValueError(f"{name} must be 1 or 0, got {raw!r}")

        fallback = None
        if e.get("GUARDIAN_FALLBACK_LLM_MODEL"):
            base = (e.get("GUARDIAN_FALLBACK_LLM_BASE_URL") or e.get("GUARDIAN_LLM_BASE_URL")
                    or "https://generativelanguage.googleapis.com/v1beta/openai")
            # Its own GUARDIAN_FALLBACK_PRICE_* if set; on the main endpoint the main prices; on another
            # endpoint that endpoint's defaults (free when local, the estimate when hosted).
            if e.get("GUARDIAN_FALLBACK_PRICE_IN_PER_MTOK") or e.get("GUARDIAN_FALLBACK_PRICE_OUT_PER_MTOK"):
                fb_in, fb_out, fb_source = resolve_prices(e, base, "GUARDIAN_FALLBACK_")
            elif e.get("GUARDIAN_FALLBACK_LLM_BASE_URL"):
                fb_in, fb_out, fb_source = default_prices(base)
            else:
                fb_in, fb_out, fb_source = resolve_prices(e, base)
            fallback = LLMSettings(
                base_url=base,
                api_key=e.get("GUARDIAN_FALLBACK_LLM_API_KEY") or (
                    e.get("GUARDIAN_LLM_API_KEY") if not e.get("GUARDIAN_FALLBACK_LLM_BASE_URL") else None) or None,
                model=e["GUARDIAN_FALLBACK_LLM_MODEL"],
                price_in_per_mtok=fb_in,
                price_out_per_mtok=fb_out,
                price_source=fb_source,
                timeout_s=num("GUARDIAN_LLM_TIMEOUT_S", 120.0),
                max_output_tokens=_positive_int_or_none(e, "GUARDIAN_LLM_MAX_OUTPUT_TOKENS"),
            )

        sandbox = (e.get("GUARDIAN_SANDBOX") or "docker")
        if sandbox not in ("docker", "local"):
            raise ValueError("GUARDIAN_SANDBOX must be 'docker' or 'local'")

        main_base = (e.get("GUARDIAN_LLM_BASE_URL") or "https://generativelanguage.googleapis.com/v1beta/openai")
        main_in, main_out, main_source = resolve_prices(e, main_base)
        main = LLMSettings(
            base_url=main_base,
            api_key=e.get("GUARDIAN_LLM_API_KEY") or None,
            model=(e.get("GUARDIAN_LLM_MODEL") or "gemini-3.8-flash"),
            price_in_per_mtok=main_in,
            price_out_per_mtok=main_out,
            price_source=main_source,
            timeout_s=num("GUARDIAN_LLM_TIMEOUT_S", 120.0),
            max_output_tokens=_positive_int_or_none(e, "GUARDIAN_LLM_MAX_OUTPUT_TOKENS"),
        )
        from .forges import load_forges
        from .notify import load_notify
        from .roles import OPTIONAL_ROLES, load_team

        team = load_team(e, main)
        # Each extra role spends steps of its own. Unless the budget is set by hand, give the team room:
        # 8 more steps per planner, reviewer or tester (the reporter takes one or two).
        default_steps = 25 + 8 * sum(1 for r in OPTIONAL_ROLES if r != "reporter" and team.active(r))

        return cls(
            home=Path((e.get("GUARDIAN_HOME") or ".guardian")).resolve(),
            llm=main,
            budget=Budget(
                max_steps=int(num("GUARDIAN_MAX_STEPS", default_steps)),
                max_tokens=int(num("GUARDIAN_MAX_TOKENS", 400_000)),
                max_cost_usd=num("GUARDIAN_MAX_COST_USD", 2.0),
                max_wall_s=int(num("GUARDIAN_MAX_WALL_S", 900)),
                test_timeout_s=int(num("GUARDIAN_TEST_TIMEOUT_S", 300)),
                flake_reruns=int(num("GUARDIAN_FLAKE_RERUNS", 1)),
                bisect_probes=int(num("GUARDIAN_BISECT_PROBES", 6)),
            ),
            sandbox=sandbox,
            sandbox_image=(e.get("GUARDIAN_SANDBOX_IMAGE") or "guardian-sandbox:py312"),
            github_token=e.get("GUARDIAN_GITHUB_TOKEN") or None,
            github_repo=e.get("GUARDIAN_GITHUB_REPO") or None,
            slack_webhook_url=e.get("GUARDIAN_SLACK_WEBHOOK_URL") or None,
            webhook_secret=e.get("GUARDIAN_WEBHOOK_SECRET") or None,
            local_packages=_path(e.get("GUARDIAN_LOCAL_PACKAGES") or e.get("GUARDIAN_PIP_FIND_LINKS")),
            advisories_file=_path(e.get("GUARDIAN_ADVISORIES_FILE")),
            osv_url=(e.get("GUARDIAN_OSV_URL") or "https://api.osv.dev"),
            alert_token=e.get("GUARDIAN_ALERT_TOKEN") or None,
            llm_fallback=fallback,
            revert_fallback=flag("GUARDIAN_REVERT_FALLBACK", True),
            team=team,
            forges=load_forges(e, e.get("GUARDIAN_GITHUB_TOKEN") or None, e.get("GUARDIAN_WEBHOOK_SECRET") or None),
            notify=load_notify(e),
            stream=_stream_mode(e.get("GUARDIAN_LLM_STREAM")),
            graphify=flag("GUARDIAN_GRAPHIFY", True),
            graphify_bin=e.get("GUARDIAN_GRAPHIFY_BIN") or None,
        )


def _stream_mode(raw: str | None) -> str:
    value = (raw or "auto").strip().lower()
    value = {"1": "on", "true": "on", "yes": "on", "0": "off", "false": "off", "no": "off"}.get(value, value)
    if value not in ("auto", "on", "off"):
        raise ValueError(f"GUARDIAN_LLM_STREAM must be auto, on or off, got {raw!r}")
    return value


@dataclass(frozen=True)
class RepoConfig:
    """Settings the repository owner commits as .guardian.toml. Read once, before the agent runs."""

    test_command: str = "python -m pytest -q -p no:cacheprovider"
    protected_paths: tuple[str, ...] = DEFAULT_PROTECTED_PATHS
    max_files_changed: int = 5
    max_diff_lines: int = 200
    image: str | None = None
    requirements_file: str = "requirements.txt"
    allow_revert: bool = True  # may Guardian propose reverting the culprit commit when no fix is verified

    @classmethod
    def load(cls, repo_root: Path) -> "RepoConfig":
        path = repo_root / ".guardian.toml"
        if not path.exists():
            return cls()
        data = tomllib.loads(path.read_text())
        known = {"test_command", "protected_paths", "extra_protected_paths", "max_files_changed", "max_diff_lines",
                 "image", "requirements_file", "allow_revert"}
        unknown = set(data) - known
        if unknown:
            raise ValueError(f".guardian.toml has unknown keys: {sorted(unknown)}")
        # A repository can add protection but never remove it: this file comes from the commit under
        # repair, so whoever broke the build could otherwise switch the rules off in the same push.
        protected = DEFAULT_PROTECTED_PATHS + tuple(data.get("protected_paths", ()))
        protected += tuple(data.get("extra_protected_paths", ()))
        protected = tuple(dict.fromkeys(str(p) for p in protected))
        if not isinstance(data.get("allow_revert", True), bool):
            raise ValueError(".guardian.toml: allow_revert must be true or false")
        return cls(
            test_command=data.get("test_command", cls.test_command),
            protected_paths=protected,
            max_files_changed=max(1, min(int(data.get("max_files_changed", cls.max_files_changed)), MAX_FILES_CEILING)),
            max_diff_lines=max(1, min(int(data.get("max_diff_lines", cls.max_diff_lines)), MAX_DIFF_CEILING)),
            image=data.get("image"),
            requirements_file=data.get("requirements_file", cls.requirements_file),
            allow_revert=data.get("allow_revert", True),
        )
