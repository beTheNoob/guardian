"""A private git checkout the agent works in. The original repository is never modified in place."""

from __future__ import annotations

import base64
import re
import subprocess
from pathlib import Path

_SHA = re.compile(r"^[0-9a-f]{7,40}$")
_REL_REF = re.compile(r"^HEAD(~[0-9]{1,2})?$")

IGNORED_ARTIFACTS = (".guardian-deps/", "node_modules/", "__pycache__/", "*.pyc", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/")


class GitError(RuntimeError):
    pass


def _auth_config(token: str | None, user: str = "x-access-token") -> list[str]:
    """Pass the token as a request header for this one command, so it is never written to .git/config.

    The user name depends on the host: x-access-token for GitHub, oauth2 for GitLab, the account
    name for Gitea. The caller decides which host may receive which token (forges.py).
    """
    if not token:
        return []
    basic = base64.b64encode(f"{user}:{token}".encode()).decode()
    return ["-c", f"http.extraHeader=Authorization: Basic {basic}"]


class Workspace:
    def __init__(self, path: Path):
        self.path = path.resolve()

    @classmethod
    def clone(cls, source: str, dest: Path, ref: str | None = None, token: str | None = None,
              user: str = "x-access-token") -> "Workspace":
        dest.parent.mkdir(parents=True, exist_ok=True)
        argv = ["git", *_auth_config(token, user), "clone", "--quiet", "--no-hardlinks"]
        if ref:
            argv += ["--branch", ref]
        result = subprocess.run([*argv, source, str(dest)], capture_output=True, text=True, errors="replace", timeout=300)
        if result.returncode != 0:
            raise GitError(f"git clone failed: {result.stderr.strip()[:500]}")
        ws = cls(dest)
        if subprocess.run(["git", "rev-parse", "--verify", "--quiet", "HEAD"], cwd=dest, capture_output=True).returncode:
            raise GitError("the clone has no checked-out commit (the remote's default branch is empty); pass --ref")
        exclude = ws.path / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a") as f:
            f.write("\n".join(IGNORED_ARTIFACTS) + "\n")
        return ws

    def git(self, *args: str, token: str | None = None, user: str = "x-access-token", timeout: int = 120) -> str:
        result = subprocess.run(
            ["git", *_auth_config(token, user), *args], cwd=self.path, capture_output=True, text=True, errors="replace", timeout=timeout
        )
        if result.returncode != 0:
            raise GitError(f"git {args[0]} failed: {result.stderr.strip()[:500]}")
        return result.stdout

    def head_sha(self) -> str:
        return self.git("rev-parse", "HEAD").strip()

    def current_branch(self) -> str:
        return self.git("rev-parse", "--abbrev-ref", "HEAD").strip()

    def create_branch(self, name: str) -> None:
        self.git("checkout", "--quiet", "-b", name)

    def changed_files(self) -> list[str]:
        """Tracked files modified since HEAD plus new untracked files (respecting .gitignore)."""
        out = self.git("status", "--porcelain", "--untracked-files=all")
        files = []
        for line in out.splitlines():
            entry = line[3:]
            if " -> " in entry:
                entry = entry.split(" -> ", 1)[1]
            files.append(entry.strip('"'))
        return sorted(files)

    def diff(self) -> str:
        self.git("add", "--intent-to-add", "--all")
        return self.git("diff", "HEAD")

    def diff_line_count(self) -> int:
        count = 0
        for line in self.diff().splitlines():
            if line.startswith(("+++", "---")):
                continue
            if line.startswith(("+", "-")):
                count += 1
        return count

    def commit(self, message: str, author: str = "Guardian Agent <guardian-agent@users.noreply.github.com>") -> str:
        self.git("add", "--all")
        name, email = author.rsplit(" <", 1)
        self.git("-c", f"user.name={name}", "-c", f"user.email={email.rstrip('>')}", "commit", "--quiet", "-m", message)
        return self.head_sha()

    def recent_commits(self, n: int = 5) -> str:
        return self.git("log", f"-{n}", "--stat", "--format=commit %H%nAuthor: %an%nDate: %ad%n%n    %s%n")

    def show(self, ref: str) -> str:
        if not (_SHA.match(ref) or _REL_REF.match(ref)):
            raise GitError("ref must be a commit sha or HEAD~N")
        return self.git("show", "--stat", "--patch", ref)

    def blame(self, rel: str, start: int, end: int) -> str:
        return self.git("blame", "--date=short", "-L", f"{start},{end}", "--", rel)

    def restore(self, rel: str) -> str:
        """Put one path back to its committed state. A file the agent created is removed."""
        committed = subprocess.run(["git", "cat-file", "-e", f"HEAD:{rel}"], cwd=self.path,
                                   capture_output=True).returncode == 0
        if committed:
            self.git("checkout", "--quiet", "HEAD", "--", rel)
            return "restored"
        target = self.path / rel
        if target.is_file():
            self.git("rm", "--quiet", "--cached", "--force", "--ignore-unmatch", "--", rel)
            target.unlink()
            return "removed"
        return "unchanged"

    def reset(self) -> None:
        """Drop every uncommitted change, including an unfinished revert. Installed dependencies are kept."""
        subprocess.run(["git", "revert", "--quit"], cwd=self.path, capture_output=True)
        self.git("reset", "--quiet", "--hard", "HEAD")
        self.git("clean", "--quiet", "-fd")

    def history(self, n: int) -> list[tuple[str, str]]:
        """(sha, subject) for the last n first-parent commits, newest first."""
        out = self.git("log", "--first-parent", f"-{n}", "--format=%H%x09%s")
        return [tuple(line.split("\t", 1)) for line in out.splitlines() if "\t" in line]  # type: ignore[misc]

    def files_in(self, sha: str) -> list[str]:
        return [f for f in self.git("show", "--name-only", "--format=", sha).splitlines() if f.strip()]

    def files_added_in(self, sha: str) -> list[str]:
        """Files the commit created (not modified or deleted)."""
        out = self.git("show", "--diff-filter=A", "--name-only", "--format=", sha)
        return [f for f in out.splitlines() if f.strip()]

    def is_merge(self, sha: str) -> bool:
        return len(self.git("rev-list", "--parents", "-n", "1", sha).split()) > 2

    def push(self, branch: str, remote: str, token: str | None, user: str = "x-access-token") -> None:
        self.git("push", "--quiet", remote, f"HEAD:refs/heads/{branch}", token=token, user=user, timeout=300)
