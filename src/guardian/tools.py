"""The tools the model may call. Each one validates its arguments and goes through the policy.

Deliberately absent: a shell, deleting tracked files, network access, git push, and anything that
touches credentials. The orchestrator, not the model, decides when a branch is pushed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .config import RepoConfig
from .policy import Policy, PolicyViolation, Tier
from .diagnosis import parse_tests
from .sandbox import DEPS_DIR, Sandbox, truncate
from .workspace import GitError, Workspace

MAX_READ_LINES = 400
MAX_SEARCH_RESULTS = 60
MAX_FILE_BYTES = 1_000_000
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "node_modules", ".venv", "venv"}


class ToolError(Exception):
    """A tool failed in a way the model can learn from (bad argument, no match, and so on)."""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    tier: Tier

    def as_openai(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": self.parameters},
        }


def _obj(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


STR = {"type": "string"}
INT = {"type": "integer"}

SPECS: list[ToolSpec] = [
    ToolSpec("list_files", "List files under a directory of the repository.", _obj({"path": STR}, []), Tier.READ),
    ToolSpec(
        "read_file",
        f"Read a text file with line numbers. At most {MAX_READ_LINES} lines per call.",
        _obj({"path": STR, "start_line": INT, "end_line": INT}, ["path"]),
        Tier.READ,
    ),
    ToolSpec(
        "search",
        "Search file contents with a regular expression. Returns path:line: text.",
        _obj({"pattern": STR, "path": STR}, ["pattern"]),
        Tier.READ,
    ),
    ToolSpec(
        "find_symbol",
        "Find where a function, class, method or variable is defined and where it is used. "
        "Faster and more exact than search for a known name.",
        _obj({"name": STR}, ["name"]),
        Tier.READ,
    ),
    ToolSpec(
        "git_blame",
        "Show which commit last changed each line of a file range (at most 60 lines).",
        _obj({"path": STR, "start_line": INT, "end_line": INT}, ["path", "start_line"]),
        Tier.READ,
    ),
    ToolSpec("view_diff", "Show every change you have made so far, as a diff against the commit under repair.",
             _obj({}, []), Tier.READ),
    ToolSpec("git_log", "Show the most recent commits with changed files.", _obj({"count": INT}, []), Tier.READ),
    ToolSpec(
        "git_show", "Show one commit's message and diff. ref is a sha or HEAD~N.", _obj({"ref": STR}, ["ref"]), Tier.READ
    ),
    ToolSpec(
        "replace_in_file",
        "Replace one exact occurrence of old_text with new_text in a source file. old_text must match exactly once, "
        "including whitespace. Test files, CI and build config are protected and cannot be edited.",
        _obj({"path": STR, "old_text": STR, "new_text": STR}, ["path", "old_text", "new_text"]),
        Tier.SANDBOX,
    ),
    ToolSpec(
        "create_file",
        "Create a new text source file (for example a module the fix needs). Fails if the file exists; "
        "protected and hidden paths are refused.",
        _obj({"path": STR, "content": STR}, ["path", "content"]),
        Tier.SANDBOX,
    ),
    ToolSpec(
        "undo_edit",
        "Put one file back to its committed state, discarding your edits to it (a file you created is removed).",
        _obj({"path": STR}, ["path"]),
        Tier.SANDBOX,
    ),
    ToolSpec(
        "run_tests",
        "Run the repository's test command in the sandbox. Optionally pass one test selector "
        "such as tests/test_x.py::test_name to run only that file or test.",
        _obj({"selector": STR}, []),
        Tier.SANDBOX,
    ),
    ToolSpec(
        "finish",
        "Call when the fix is complete. Guardian then reruns the full test suite and checks the diff itself; "
        "if that fails you get the reason back.",
        _obj({"root_cause": STR, "summary": STR}, ["root_cause", "summary"]),
        Tier.READ,
    ),
    ToolSpec(
        "give_up",
        "Call when the failure cannot be fixed safely within the rules (for example the test itself is wrong, "
        "or the fix needs a protected file). Explain what a human should do.",
        _obj({"reason": STR}, ["reason"]),
        Tier.READ,
    ),
]

CONTROL_TOOLS = {"finish", "give_up"}

# Stage 9: offered only when Graphify mapped the repository for this run (see codemap.py)
CODE_MAP_SPEC = ToolSpec(
    "code_map",
    "Ask the code map (built with Graphify from the commit under repair) about a function, class, method or file: "
    "where it is defined, what calls it, what it calls, and which tests reach it. Cheaper than reading files to "
    "find callers. It does not reflect your edits.",
    _obj({"name": STR}, ["name"]),
    Tier.READ,
)

# Stage 5: the other roles of the agent team. They read; only the fixer edits.
READ_ONLY_TOOLS = ("list_files", "read_file", "search", "find_symbol", "git_blame", "view_diff", "git_log", "git_show")

ROLE_SPECS: dict[str, ToolSpec] = {s.name: s for s in [
    ToolSpec("submit_plan", "Hand the repair plan to the fixer. Call once, when your investigation is done.",
             _obj({"root_cause": STR, "files": STR, "steps": STR}, ["root_cause", "steps"]), Tier.READ),
    ToolSpec("approve_change", "Approve the change: it fixes the root cause and is clean and minimal.",
             _obj({"summary": STR}, ["summary"]), Tier.READ),
    ToolSpec("request_changes", "Send the change back to the fixer with specific, actionable comments.",
             _obj({"comments": STR}, ["comments"]), Tier.READ),
    ToolSpec("submit_regression_test", "Submit one new regression test file. Guardian runs it before and after the fix.",
             _obj({"path": STR, "content": STR, "explanation": STR}, ["path", "content"]), Tier.READ),
    ToolSpec("skip_test", "Explain why no useful regression test can be written.", _obj({"reason": STR}, ["reason"]),
             Tier.READ),
    ToolSpec("submit_summary", "Submit the plain-language summary for the report.", _obj({"summary": STR}, ["summary"]),
             Tier.READ),
]}

ROLE_TOOLS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    # role: (tools it may run, tools that end its turn)
    "planner": (READ_ONLY_TOOLS, ("submit_plan",)),
    "reviewer": (READ_ONLY_TOOLS, ("approve_change", "request_changes")),
    "tester": (READ_ONLY_TOOLS + ("run_tests",), ("submit_regression_test", "skip_test")),
    "reporter": ((), ("submit_summary",)),
}


def role_tools(role: str) -> list[dict[str, Any]]:
    """The OpenAI tool list for a team role: its read-only tools plus the calls that end its turn."""
    runnable, terminal = ROLE_TOOLS[role]
    by_name = {s.name: s for s in SPECS}
    return [by_name[n].as_openai() for n in runnable] + [ROLE_SPECS[n].as_openai() for n in terminal]


def _arg(args: dict[str, Any], key: str, kind: type, default: Any = ...) -> Any:
    if key not in args or args[key] is None:
        if default is ...:
            raise ToolError(f"missing required argument {key!r}")
        return default
    value = args[key]
    if kind is int and isinstance(value, float) and value.is_integer():
        value = int(value)
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise ToolError(f"argument {key!r} must be {kind.__name__}")
    return value


class Toolbox:
    def __init__(self, workspace: Workspace, sandbox: Sandbox, policy: Policy, repo: RepoConfig, test_timeout_s: int):
        self.ws = workspace
        self.sandbox = sandbox
        self.policy = policy
        self.repo = repo
        self.test_timeout_s = test_timeout_s
        self.specs = {s.name: s for s in SPECS}
        self.code_map: Any = None  # a codemap.CodeMap once Graphify has mapped the repository
        self._handlers: dict[str, Callable[[dict[str, Any]], str]] = {
            "list_files": self.list_files,
            "read_file": self.read_file,
            "search": self.search,
            "git_log": self.git_log,
            "git_show": self.git_show,
            "replace_in_file": self.replace_in_file,
            "create_file": self.create_file,
            "undo_edit": self.undo_edit,
            "find_symbol": self.find_symbol,
            "git_blame": self.git_blame,
            "view_diff": self.view_diff,
            "run_tests": self.run_tests,
            "code_map": self.code_map_query,
        }

    def enable_code_map(self, graph: Any) -> None:
        self.code_map = graph
        self.specs["code_map"] = CODE_MAP_SPEC

    def openai_tools(self) -> list[dict[str, Any]]:
        tools = [s.as_openai() for s in SPECS]
        if self.code_map is not None:
            tools.insert(4, CODE_MAP_SPEC.as_openai())
        return tools

    def code_map_query(self, args: dict[str, Any]) -> str:
        if self.code_map is None:
            raise ToolError("there is no code map for this run (Graphify is off or not installed); use find_symbol")
        name = _arg(args, "name", str).strip()
        if not name or len(name) > 200:
            raise ToolError("name must be a function, class or method name, or a file path")
        return self.code_map.explain(name)

    def execute(self, name: str, args: Any) -> str:
        if name not in self._handlers or name not in self.specs:
            raise ToolError(f"unknown tool {name!r}")
        if not isinstance(args, dict):
            raise ToolError("arguments must be a JSON object")
        allowed = set(self.specs[name].parameters["properties"])
        extra = set(args) - allowed
        if extra:
            raise ToolError(f"unexpected arguments: {sorted(extra)}")
        return self._handlers[name](args)

    def _files(self, root: Path):
        """Regular files under root as (path, posix path relative to the workspace).

        Symlinks are never followed: a link committed to the repository could point at a file
        outside the workspace, and reading through it would bypass the path policy.
        """
        for p in sorted(root.rglob("*") if root.is_dir() else [root]):
            rel = p.relative_to(self.policy.workspace)
            if any(part in SKIP_DIRS or part == DEPS_DIR for part in rel.parts):
                continue
            try:
                if p.is_symlink() or not p.is_file() or p.stat().st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            yield p, rel.as_posix()

    def list_files(self, args: dict[str, Any]) -> str:
        root = self.policy.resolve(_arg(args, "path", str, ".").strip() or ".")  # "" means the repository root
        if not root.is_dir():
            raise ToolError("not a directory")
        files = []
        for _, rel in self._files(root):
            files.append(rel)
            if len(files) >= 500:
                files.append("... (truncated at 500 files)")
                break
        return "\n".join(files) or "(no files)"

    def read_file(self, args: dict[str, Any]) -> str:
        path = self.policy.resolve(_arg(args, "path", str))
        if not path.is_file():
            raise ToolError("file not found")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise ToolError("file too large to read")
        lines = path.read_text(errors="replace").splitlines()
        start = max(1, _arg(args, "start_line", int, 1))
        end = min(len(lines), _arg(args, "end_line", int, start + MAX_READ_LINES - 1), start + MAX_READ_LINES - 1)
        if start > max(len(lines), 1):
            raise ToolError(f"start_line {start} is past the end of the file ({len(lines)} lines)")
        body = "\n".join(f"{i:>5}  {lines[i - 1]}" for i in range(start, end + 1))
        more = f"\n... ({len(lines) - end} more lines)" if end < len(lines) else ""
        return f"{self.policy.relative(path)} (lines {start}-{end} of {len(lines)})\n{body}{more}"

    def search(self, args: dict[str, Any]) -> str:
        try:
            pattern = re.compile(_arg(args, "pattern", str)[:200])
        except re.error as exc:
            raise ToolError(f"invalid regular expression: {exc}") from exc
        root = self.policy.resolve(_arg(args, "path", str, ".").strip() or ".")  # "" means the repository root
        hits: list[str] = []
        for p, rel in self._files(root):
            try:
                text = p.read_text()
            except (UnicodeDecodeError, OSError):
                continue
            for n, line in enumerate(text.splitlines(), start=1):
                if pattern.search(line):
                    hits.append(f"{rel}:{n}: {line.strip()[:200]}")
                    if len(hits) >= MAX_SEARCH_RESULTS:
                        return "\n".join(hits) + "\n... (more results omitted)"
        return "\n".join(hits) or "(no matches)"

    def git_log(self, args: dict[str, Any]) -> str:
        count = min(max(_arg(args, "count", int, 5), 1), 20)
        return truncate(self.ws.recent_commits(count), 8000)

    def git_show(self, args: dict[str, Any]) -> str:
        try:
            return truncate(self.ws.show(_arg(args, "ref", str)), 12000)
        except GitError as exc:
            raise ToolError(str(exc)) from exc

    def replace_in_file(self, args: dict[str, Any]) -> str:
        rel = _arg(args, "path", str)
        old = _arg(args, "old_text", str)
        new = _arg(args, "new_text", str)
        path = self.policy.check_write(rel)
        if not path.is_file():
            raise ToolError("file not found (this tool only edits existing files)")
        if not old:
            raise ToolError("old_text must not be empty")
        if old == new:
            raise ToolError("old_text and new_text are identical")
        text = path.read_text()
        count = text.count(old)
        if count == 0:
            raise ToolError("old_text not found; read the file again and copy the text exactly")
        if count > 1:
            raise ToolError(f"old_text matches {count} times; include more surrounding lines so it matches once")
        path.write_text(text.replace(old, new, 1))
        if len(self.ws.changed_files()) > self.policy.max_files_changed:
            path.write_text(text)
            raise PolicyViolation("diff.too_many_files", f"edit would exceed {self.policy.max_files_changed} changed files")
        return f"edited {self.policy.relative(path)}"

    def create_file(self, args: dict[str, Any]) -> str:
        rel = _arg(args, "path", str)
        content = _arg(args, "content", str)
        path = self.policy.check_create(rel, content)
        path.write_text(content if content.endswith("\n") or not content else content + "\n")
        if len(self.ws.changed_files()) > self.policy.max_files_changed:
            path.unlink()
            raise PolicyViolation("diff.too_many_files", f"edit would exceed {self.policy.max_files_changed} changed files")
        return f"created {self.policy.relative(path)} ({len(content.splitlines())} lines)"

    def undo_edit(self, args: dict[str, Any]) -> str:
        path = self.policy.check_write(_arg(args, "path", str))
        rel = self.policy.relative(path)
        if rel not in self.ws.changed_files():
            raise ToolError(f"{rel} has no changes to undo")
        return f"{self.ws.restore(rel)} {rel}"

    def find_symbol(self, args: dict[str, Any]) -> str:
        name = _arg(args, "name", str).strip()
        if not re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]{0,80}", name):
            raise ToolError("name must be a single identifier, such as paginate or OrderService")
        word = re.compile(rf"(?<![A-Za-z0-9_$]){re.escape(name)}(?![A-Za-z0-9_$])")
        definition = re.compile(
            rf"^\s*(?:(?:async\s+)?def|class|func|fn|function\*?|interface|type|enum|struct)\s+(?:\([^)]*\)\s*)?{re.escape(name)}\b"
            rf"|^\s*(?:export\s+)?(?:default\s+)?(?:const|let|var|async\s+function|function|class)\s+{re.escape(name)}\b"
            rf"|^\s*{re.escape(name)}\s*(?::[^=]+)?=(?!=)")
        defs: list[str] = []
        uses: list[str] = []
        for p, rel in self._files(self.policy.workspace):
            try:
                text = p.read_text()
            except (UnicodeDecodeError, OSError):
                continue
            if name not in text:
                continue
            for n, line in enumerate(text.splitlines(), start=1):
                if not word.search(line):
                    continue
                entry = f"{rel}:{n}: {line.strip()[:160]}"
                (defs if definition.search(line) else uses).append(entry)
        if not defs and not uses:
            return f"(no occurrences of {name})"
        shown = uses[:MAX_SEARCH_RESULTS]
        more = f"\n... ({len(uses) - len(shown)} more uses omitted)" if len(uses) > len(shown) else ""
        return (f"Definitions ({len(defs)}):\n" + ("\n".join(defs[:20]) or "(none found)")
                + f"\n\nUses ({len(uses)}):\n" + ("\n".join(shown) or "(none)") + more)

    def git_blame(self, args: dict[str, Any]) -> str:
        path = self.policy.resolve(_arg(args, "path", str))
        if not path.is_file():
            raise ToolError("file not found")
        start = max(1, _arg(args, "start_line", int))
        end = min(_arg(args, "end_line", int, start + 19), start + 59)
        if end < start:
            raise ToolError("end_line is before start_line")
        try:
            return truncate(self.ws.blame(self.policy.relative(path), start, end), 8000)
        except GitError as exc:
            raise ToolError(str(exc)) from exc

    def view_diff(self, args: dict[str, Any]) -> str:
        return truncate(self.ws.diff(), 12000) or "(no changes yet)"

    def run_tests(self, args: dict[str, Any]) -> str:
        command = self.repo.test_command
        selector = _arg(args, "selector", str, "")
        if selector:
            command = f"{command} {self.policy.check_test_selector(selector)}"
        result = self.sandbox.run(command, self.test_timeout_s)
        status = "PASSED" if result.ok else ("TIMED OUT" if result.timed_out else f"FAILED (exit {result.exit_code})")
        summary = parse_tests(result.output)
        counts = f" ({summary.describe()})" if summary.known else ""
        return f"{status} in {result.duration_s}s{counts}\n{truncate(result.output, 12000)}"
