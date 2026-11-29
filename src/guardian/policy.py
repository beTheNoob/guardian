"""Permission rules enforced in code.

The model never gets a shell, never gets credentials, and every tool call passes through this
module. Nothing here depends on the model behaving: a prompt injection can change what the model
asks for, but not what this module allows.
"""

from __future__ import annotations

import re
from enum import Enum
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Iterable


class Tier(str, Enum):
    READ = "read"  # inspect the workspace copy
    SANDBOX = "sandbox"  # change the workspace copy or run tests in the container
    EXTERNAL = "external"  # push a branch / open a PR; only the orchestrator can do this, after verification


class PolicyViolation(Exception):
    def __init__(self, rule: str, detail: str):
        super().__init__(f"{rule}: {detail}")
        self.rule = rule
        self.detail = detail


# Characters allowed in a test selector such as "tests/test_x.py::test_y[case-1]".
_SELECTOR = re.compile(r"^[A-Za-z0-9_./:\[\]\-]{1,200}$")
_BRANCH = re.compile(r"^[A-Za-z0-9._/\-]{1,100}$")


def matches_any(path: str, patterns: Iterable[str]) -> bool:
    for pattern in patterns:
        if fnmatchcase(path, pattern):
            return True
        if pattern.startswith("**/") and fnmatchcase(path, pattern[3:]):
            return True
    return False


class Policy:
    def __init__(
        self,
        workspace: Path,
        protected_paths: Iterable[str],
        max_files_changed: int = 5,
        max_diff_lines: int = 200,
        branch_prefix: str = "guardian/",
        protected_branches: Iterable[str] = ("main", "master", "develop", "release", "production"),
    ):
        self.workspace = workspace.resolve()
        self.protected_paths = tuple(protected_paths)
        self.max_files_changed = max_files_changed
        self.max_diff_lines = max_diff_lines
        self.branch_prefix = branch_prefix
        self.protected_branches = set(protected_branches)

    def resolve(self, rel: str) -> Path:
        """Map a model-supplied path to a real path inside the workspace, or refuse."""
        if not isinstance(rel, str) or not rel.strip():
            raise PolicyViolation("path.invalid", "path must be a non-empty string")
        if "\x00" in rel:
            raise PolicyViolation("path.invalid", "path contains a NUL byte")
        candidate = (self.workspace / rel).resolve()
        if candidate != self.workspace and self.workspace not in candidate.parents:
            raise PolicyViolation("path.escape", f"{rel!r} resolves outside the workspace")
        relative = candidate.relative_to(self.workspace).as_posix()
        if relative == ".git" or relative.startswith(".git/"):
            raise PolicyViolation("path.git_internal", "the .git directory is off limits")
        return candidate

    def relative(self, path: Path) -> str:
        return PurePosixPath(path.relative_to(self.workspace)).as_posix()

    def is_protected(self, rel_posix: str) -> bool:
        return matches_any(rel_posix, self.protected_paths)

    def check_write(self, rel: str) -> Path:
        path = self.resolve(rel)
        relative = self.relative(path)
        if self.is_protected(relative):
            raise PolicyViolation(
                "write.protected_path",
                f"{relative} is protected (tests, CI and build config cannot be changed by the agent)",
            )
        if path.is_symlink():
            raise PolicyViolation("write.symlink", f"{relative} is a symlink")
        return path

    def check_create(self, rel: str, content: str, max_bytes: int = 20_000) -> Path:
        """A new source file: inside the workspace, not protected, not hidden, small, and not already there."""
        path = self.check_write(rel)
        relative = self.relative(path)
        if path.exists():
            raise PolicyViolation("create.exists", f"{relative} already exists; edit it with replace_in_file")
        if any(part.startswith(".") for part in PurePosixPath(relative).parts):
            raise PolicyViolation("create.hidden", "hidden files and folders cannot be created")
        if not path.parent.is_dir():
            raise PolicyViolation("create.no_folder", f"the folder {PurePosixPath(relative).parent} does not exist")
        if len(content.encode()) > max_bytes:
            raise PolicyViolation("create.too_large", f"new files are limited to {max_bytes} bytes")
        if "\x00" in content:
            raise PolicyViolation("create.binary", "new files must be text")
        return path

    def check_test_selector(self, selector: str) -> str:
        if not _SELECTOR.match(selector or ""):
            raise PolicyViolation("tests.selector", "selector may only contain letters, digits and _ . / : [ ] -")
        if selector.startswith("-"):
            raise PolicyViolation("tests.selector", "selector may not start with '-' (no extra flags)")
        self.resolve(selector.split("::", 1)[0])
        return selector

    def check_diff(self, changed_files: list[str], diff_lines: int) -> None:
        protected = [f for f in changed_files if self.is_protected(f)]
        if protected:
            raise PolicyViolation("diff.protected_path", f"protected files changed: {protected}")
        if len(changed_files) > self.max_files_changed:
            raise PolicyViolation(
                "diff.too_many_files", f"{len(changed_files)} files changed, limit is {self.max_files_changed}"
            )
        if diff_lines > self.max_diff_lines:
            raise PolicyViolation("diff.too_large", f"{diff_lines} changed lines, limit is {self.max_diff_lines}")

    def check_push(self, branch: str, base_branch: str) -> None:
        if not _BRANCH.match(branch) or ".." in branch:
            raise PolicyViolation("push.branch_name", f"invalid branch name {branch!r}")
        if branch == base_branch or branch in self.protected_branches:
            raise PolicyViolation("push.protected_branch", f"pushing to {branch!r} is never allowed")
        if not branch.startswith(self.branch_prefix):
            raise PolicyViolation("push.branch_prefix", f"agent branches must start with {self.branch_prefix!r}")
