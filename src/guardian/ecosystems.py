"""Package ecosystems: how to read pins from a manifest, rewrite them, and install dependencies.

Supported: Python (requirements.txt, PyPI) and JavaScript/TypeScript (package.json, npm). Install
commands never run package build or lifecycle scripts: pip installs wheels only, npm runs with
--ignore-scripts.
"""

from __future__ import annotations

import json
import re
import shlex
from abc import ABC, abstractmethod
from pathlib import Path

from .advisories import Pin, Upgrade, parse_requirements, rewrite_requirements
from .config import RepoConfig
from .sandbox import DEPS_DIR

_SEMVER = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.\-]+)?$")
NPM_SECTIONS = ("dependencies", "devDependencies", "optionalDependencies")


class Ecosystem(ABC):
    osv_name: str  # the ecosystem name OSV uses
    label: str

    @abstractmethod
    def manifest(self, repo: RepoConfig) -> str: ...

    def present(self, root: Path, repo: RepoConfig) -> bool:
        return (root / self.manifest(repo)).is_file()

    @abstractmethod
    def parse(self, text: str) -> tuple[list[Pin], list[str]]: ...

    @abstractmethod
    def rewrite(self, text: str, upgrades: list[Upgrade]) -> str: ...

    @abstractmethod
    def install_command(self, root: Path, repo: RepoConfig, local_packages: str | None, update_lock: bool) -> str:
        """local_packages: a folder of package files visible to the sandbox, for offline installs."""


class Python(Ecosystem):
    osv_name = "PyPI"
    label = "Python"

    def manifest(self, repo: RepoConfig) -> str:
        return repo.requirements_file

    def parse(self, text: str) -> tuple[list[Pin], list[str]]:
        return parse_requirements(text)

    def rewrite(self, text: str, upgrades: list[Upgrade]) -> str:
        return rewrite_requirements(text, upgrades)

    def install_command(self, root: Path, repo: RepoConfig, local_packages: str | None, update_lock: bool) -> str:
        parts = ["python", "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                 "--no-warn-script-location", "--only-binary=:all:", "--target", DEPS_DIR, "-r", repo.requirements_file]
        if local_packages:
            parts += ["--no-index", "--find-links", local_packages]
        return f"rm -rf {DEPS_DIR} && " + " ".join(shlex.quote(p) for p in parts)


def npm_tarball_name(name: str, version: str) -> str:
    """The file name `npm pack` produces: @scope/pkg 1.2.3 -> scope-pkg-1.2.3.tgz."""
    return f"{name.lstrip('@').replace('/', '-')}-{version}.tgz"


class Npm(Ecosystem):
    osv_name = "npm"
    label = "JavaScript"

    def manifest(self, repo: RepoConfig) -> str:
        return "package.json"

    def parse(self, text: str) -> tuple[list[Pin], list[str]]:
        data = json.loads(text)
        pins, skipped = [], []
        for section in NPM_SECTIONS:
            for name, spec in (data.get(section) or {}).items():
                if isinstance(spec, str) and _SEMVER.match(spec.strip()):
                    pins.append(Pin(name, spec.strip(), 0))
                else:
                    skipped.append(f"{name}@{spec}")
        return pins, skipped

    def rewrite(self, text: str, upgrades: list[Upgrade]) -> str:
        data = json.loads(text)
        for up in upgrades:
            if not up.fixable:
                continue
            for section in NPM_SECTIONS:
                deps = data.get(section) or {}
                if deps.get(up.pin.name) == up.pin.version:
                    deps[up.pin.name] = up.target
        lines = text.splitlines()
        indent = (len(lines[1]) - len(lines[1].lstrip())) if len(lines) > 1 else 0
        return json.dumps(data, indent=indent or 2, ensure_ascii=False) + "\n"

    def install_command(self, root: Path, repo: RepoConfig, local_packages: str | None, update_lock: bool) -> str:
        quiet = ["--ignore-scripts", "--no-audit", "--no-fund", "--loglevel=error"]
        if local_packages:
            pins, _ = self.parse((root / "package.json").read_text())
            files = [f"{local_packages.rstrip('/')}/{npm_tarball_name(p.name, p.version)}" for p in pins]
            if not files:
                return "true"
            parts = ["npm", "install", "--offline", "--no-save", "--no-package-lock", *quiet, *files]
        elif (root / "package-lock.json").is_file() and not update_lock:
            parts = ["npm", "ci", *quiet]
        else:
            parts = ["npm", "install", *quiet]
        return " ".join(shlex.quote(p) for p in parts)


ALL: tuple[Ecosystem, ...] = (Python(), Npm())


def detect(root: Path, repo: RepoConfig) -> list[Ecosystem]:
    return [e for e in ALL if e.present(root, repo)]
