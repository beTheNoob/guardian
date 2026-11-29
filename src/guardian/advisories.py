"""Security advisories for pinned Python dependencies, in the OSV format (https://ossf.github.io/osv-schema/).

Sources: the public OSV.dev API, or a local JSON file with a list of OSV records for offline use.
Only exact pins (`name==version`) in a requirements file are checked; anything else is reported as
skipped rather than guessed at.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Protocol

import httpx
from packaging.version import InvalidVersion, Version

_PIN = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._\-]*)(?P<extras>\[[^\]]*\])?\s*==\s*(?P<version>[^\s;#,]+)(?P<rest>.*)$")


class AdvisoryError(RuntimeError):
    pass


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


@dataclass(frozen=True)
class Pin:
    name: str
    version: str
    line_no: int


@dataclass(frozen=True)
class Advisory:
    id: str
    aliases: tuple[str, ...]
    summary: str
    fixed: str | None  # lowest version that fixes it for the pinned version; None if no fix is published


@dataclass
class Upgrade:
    pin: Pin
    target: str | None
    advisories: list[Advisory] = field(default_factory=list)
    ecosystem: str = "PyPI"

    @property
    def fixable(self) -> bool:
        return self.target is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ecosystem": self.ecosystem, "package": self.pin.name, "from": self.pin.version, "to": self.target,
            "advisories": [{"id": a.id, "aliases": list(a.aliases), "summary": a.summary, "fixed": a.fixed}
                           for a in self.advisories],
        }


def parse_requirements(text: str) -> tuple[list[Pin], list[str]]:
    """Returns (exact pins, lines that were skipped because they are not exact pins)."""
    pins, skipped = [], []
    for n, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = _PIN.match(line)
        if match and not match["rest"].lstrip().startswith(","):
            pins.append(Pin(match["name"], match["version"], n))
        else:
            skipped.append(raw.strip())
    return pins, skipped


def _v(text: str) -> Version | None:
    try:
        return Version(text)
    except InvalidVersion:
        return None


def _same_package(ecosystem: str, a: str, b: str) -> bool:
    return normalize(a) == normalize(b) if ecosystem == "PyPI" else a == b


def affecting(record: dict[str, Any], name: str, version: str, ecosystem: str = "PyPI") -> Advisory | None:
    """If the OSV record affects name@version in this ecosystem, return it with the version that fixes it."""
    current = _v(version)
    if current is None:
        return None
    for affected in record.get("affected", []):
        package = affected.get("package", {})
        if package.get("ecosystem") != ecosystem or not _same_package(ecosystem, package.get("name", ""), name):
            continue
        listed = version in affected.get("versions", [])
        fixed: str | None = None
        hit = listed
        for rng in affected.get("ranges", []):
            if rng.get("type") not in ("ECOSYSTEM", "SEMVER"):
                continue
            start: Version | None = None
            for event in rng.get("events", []):
                if "introduced" in event:
                    start = Version("0") if event["introduced"] == "0" else _v(event["introduced"])
                elif "fixed" in event and start is not None:
                    end = _v(event["fixed"])
                    if end and start <= current < end:
                        hit, fixed = True, event["fixed"]
                    start = None
                elif "last_affected" in event and start is not None:
                    end = _v(event["last_affected"])
                    if end and start <= current <= end:
                        hit = True
                    start = None
            if start is not None and current >= start:
                hit = True  # open-ended range: affected, no fix published
        if hit:
            return Advisory(
                id=record.get("id", "UNKNOWN"),
                aliases=tuple(record.get("aliases", [])),
                summary=(record.get("summary") or record.get("details") or "")[:300],
                fixed=fixed,
            )
    return None


class AdvisorySource(Protocol):
    def records(self, name: str, version: str, ecosystem: str = "PyPI") -> list[dict[str, Any]]: ...


class FileAdvisories:
    def __init__(self, path: Path):
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise AdvisoryError(f"cannot read advisories file {path}: {exc}") from exc
        self._records = data if isinstance(data, list) else data.get("vulns", [])

    def records(self, name: str, version: str, ecosystem: str = "PyPI") -> list[dict[str, Any]]:
        return self._records


class OSVClient:
    def __init__(self, base_url: str = "https://api.osv.dev", transport: httpx.BaseTransport | None = None):
        self._http = httpx.Client(base_url=base_url.rstrip("/") + "/", timeout=30, transport=transport,
                                  headers={"User-Agent": "guardian-agent"})

    def records(self, name: str, version: str, ecosystem: str = "PyPI") -> list[dict[str, Any]]:
        body: dict[str, Any] = {"package": {"name": name, "ecosystem": ecosystem}, "version": version}
        records: list[dict[str, Any]] = []
        for _ in range(20):  # OSV paginates large answers
            try:
                response = self._http.post("v1/query", json=body)
            except httpx.HTTPError as exc:
                raise AdvisoryError(f"OSV query for {name} failed: {exc.__class__.__name__}") from exc
            if response.status_code != 200:
                raise AdvisoryError(f"OSV query for {name} failed: HTTP {response.status_code}")
            data = response.json()
            records += data.get("vulns", [])
            token = data.get("next_page_token")
            if not token:
                return records
            body["page_token"] = token
        raise AdvisoryError(f"OSV query for {name} returned too many pages")


def plan_upgrades(pins: Iterable[Pin], source: AdvisorySource, ecosystem: str = "PyPI") -> list[Upgrade]:
    """One Upgrade per vulnerable pin. target is the lowest version fixing every advisory, or None."""
    plans = []
    for pin in pins:
        records = source.records(pin.name, pin.version, ecosystem)
        found = [a for a in (affecting(r, pin.name, pin.version, ecosystem) for r in records) if a]
        if not found:
            continue
        fixes = [a.fixed for a in found]
        target = None if any(f is None for f in fixes) else str(max(Version(f) for f in fixes))  # type: ignore[arg-type]
        plans.append(Upgrade(pin, target, sorted(found, key=lambda a: a.id), ecosystem))
    return plans


def rewrite_requirements(text: str, upgrades: Iterable[Upgrade]) -> str:
    lines = text.splitlines(keepends=True)
    for up in upgrades:
        if not up.fixable:
            continue
        i = up.pin.line_no - 1
        lines[i] = re.sub(r"(==\s*)" + re.escape(up.pin.version), lambda m: m.group(1) + up.target, lines[i], count=1)
    return "".join(lines)
