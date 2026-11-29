"""Deterministic diagnosis: everything Guardian works out for itself before a model is asked.

None of this needs a model, so it is cheap, repeatable and cannot be talked out of its answer:

- `parse_tests` reads a test runner's output into counts and a list of failing tests.
- `locations` pulls the source lines a traceback points at.
- `find_culprit` bisects recent history to the commit that turned the suite red.
- `suspicious_changes` flags edits that make tests pass without fixing anything.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

MAX_FAILURES = 40


@dataclass(frozen=True)
class TestSummary:
    """What a test run reported. `known` is False when the output was not recognised."""

    __test__ = False  # not a pytest test class, despite the name

    known: bool = False
    runner: str = "unknown"
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    failing: tuple[str, ...] = ()

    @property
    def total(self) -> int:
        return self.passed + self.failed + self.errors

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "failing": list(self.failing)}

    def describe(self) -> str:
        if not self.known:
            return "test counts not recognised"
        parts = [f"{self.passed} passed", f"{self.failed} failed"]
        if self.errors:
            parts.append(f"{self.errors} errors")
        if self.skipped:
            parts.append(f"{self.skipped} skipped")
        return ", ".join(parts)


_PYTEST_TAIL = re.compile(r"^=*\s*((?:\d+ [a-z]+(?:, )?)+) in [\d.]+s", re.MULTILINE)
_PYTEST_COUNT = re.compile(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed|deselected)")
_PYTEST_FAILED = re.compile(r"^(?:FAILED|ERROR) (\S+)", re.MULTILINE)
_NODE_COUNT = re.compile(r"^(?:#|ℹ) (tests|pass|fail|skipped|todo|cancelled) (\d+)\s*$", re.MULTILINE)
_NODE_FAILED = re.compile(r"^\s*(?:not ok \d+ - |✖ )(.+?)(?: \([\d.]+m?s\))?\s*$", re.MULTILINE)
_JEST_TAIL = re.compile(r"^Tests:\s+(.+?)\s*$", re.MULTILINE)
_JEST_COUNT = re.compile(r"(\d+) (passed|failed|skipped|todo)")
_JEST_FAILED = re.compile(r"^\s*● (.+)$", re.MULTILINE)
_GO_FAILED = re.compile(r"^\s*--- FAIL: (\S+)", re.MULTILINE)
_GO_PASSED = re.compile(r"^\s*--- PASS: (\S+)", re.MULTILINE)
_GO_SKIPPED = re.compile(r"^\s*--- SKIP: (\S+)", re.MULTILINE)


def _unique(items: list[str]) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for item in items:
        seen.setdefault(item.strip(), None)
    return tuple(list(seen)[:MAX_FAILURES])


def parse_tests(output: str) -> TestSummary:
    """Recognise pytest, `node --test`, Jest/Vitest and `go test -v` output. Unknown output is not guessed at."""
    tails = _PYTEST_TAIL.findall(output)
    if tails:
        counts = {kind.rstrip("s") if kind.startswith("error") else kind: int(n)
                  for n, kind in _PYTEST_COUNT.findall(tails[-1])}
        return TestSummary(
            True, "pytest", counts.get("passed", 0), counts.get("failed", 0), counts.get("error", 0),
            counts.get("skipped", 0) + counts.get("xfailed", 0) + counts.get("deselected", 0),
            _unique(_PYTEST_FAILED.findall(output)),
        )
    node = {kind: int(n) for kind, n in _NODE_COUNT.findall(output)}
    if "pass" in node and "fail" in node:
        return TestSummary(
            True, "node", node["pass"], node["fail"], node.get("cancelled", 0),
            node.get("skipped", 0) + node.get("todo", 0), _unique(_NODE_FAILED.findall(output)),
        )
    jest = _JEST_TAIL.findall(output)
    if jest:
        counts = {kind: int(n) for n, kind in _JEST_COUNT.findall(jest[-1])}
        return TestSummary(True, "jest", counts.get("passed", 0), counts.get("failed", 0), 0,
                           counts.get("skipped", 0) + counts.get("todo", 0), _unique(_JEST_FAILED.findall(output)))
    go_pass, go_fail = _GO_PASSED.findall(output), _GO_FAILED.findall(output)
    if go_pass or go_fail:
        return TestSummary(True, "go", len(go_pass), len(go_fail), 0, len(_GO_SKIPPED.findall(output)),
                           _unique(go_fail))
    return TestSummary()


_PY_FRAME = re.compile(r'File "([^"]+)", line (\d+)')
_PYTEST_FRAME = re.compile(r"^([\w./\-]+\.py):(\d+): ", re.MULTILINE)
_JS_FRAME = re.compile(r"\(?(?:file://)?([\w./\-]+\.(?:[cm]?js|tsx?|jsx)):(\d+):\d+\)?")
_NOT_REPO = ("site-packages", "node_modules", ".guardian-deps", "/usr/", "/lib/python", "node:internal", "<frozen")


def locations(output: str, limit: int = 12) -> list[str]:
    """`path:line` for every traceback frame that points into the repository, in order, without repeats."""
    found: list[tuple[int, str]] = []
    for pattern in (_PY_FRAME, _PYTEST_FRAME, _JS_FRAME):
        for m in pattern.finditer(output):
            path = m.group(1)
            if any(marker in path for marker in _NOT_REPO):
                continue
            for prefix in ("/work/", "./"):
                if path.startswith(prefix):
                    path = path[len(prefix):]
            if path.startswith("/"):
                continue
            found.append((m.start(), f"{path}:{m.group(2)}"))
    ordered: dict[str, None] = {}
    for _, loc in sorted(found):
        ordered.setdefault(loc, None)
    return list(ordered)[:limit]


@dataclass
class Culprit:
    """The result of a bisect. `sha` is None when no single commit could be blamed."""

    sha: str | None = None
    subject: str = ""
    reason: str = ""
    probes: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def find_culprit(commits: list[tuple[str, str]], is_good: Callable[[str], bool | None], max_probes: int = 6) -> Culprit:
    """Find the first bad commit.

    `commits` is newest first and starts with the failing HEAD. `is_good(sha)` runs the suite on
    that commit and returns True, False, or None when the commit cannot be tested fairly (for
    example its dependencies differ). The newest commits are tried first, because a red build is
    most often caused by the last push; then the search gallops back and bisects.
    """
    result = Culprit()
    if len(commits) < 2:
        result.reason = "the repository has no earlier commit to compare with"
        return result
    cache: dict[int, bool | None] = {}

    def probe(i: int) -> bool | None:
        if i not in cache:
            if len(result.probes) >= max_probes:
                return None
            cache[i] = is_good(commits[i][0])
            result.probes.append({"sha": commits[i][0], "subject": commits[i][1], "passed": cache[i]})
        return cache[i]

    bad, step, good = 0, 1, None
    while good is None:
        i = min(bad + step, len(commits) - 1)
        verdict = probe(i)
        if verdict is None:
            result.reason = ("probe limit reached before a passing commit was found" if i not in cache
                             else f"commit {commits[i][0][:7]} could not be tested fairly, so the search stopped there")
            return result
        if verdict:
            good = i
        elif i == len(commits) - 1:
            result.reason = f"the suite already fails {i} commits back; the cause is older than the search window"
            return result
        else:
            bad, step = i, step * 2
    while good - bad > 1:
        mid = (good + bad) // 2
        verdict = probe(mid)
        if verdict is None:
            result.reason = "the search could not finish, so no single commit is blamed"
            return result
        if verdict:
            good = mid
        else:
            bad = mid
    result.sha, result.subject = commits[bad]
    result.reason = f"the suite passes on its parent {commits[good][0][:7]} and fails from this commit on"
    return result


# Edits that make a suite pass without fixing the defect. Checked on added lines only, so code
# that already contained them is not blamed on the agent.
_SUSPICIOUS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("skips a test", re.compile(r"pytest\.(skip|xfail|importorskip)\b|@pytest\.mark\.(skip|skipif|xfail)|unittest\.skip"
                                r"|\b(it|test|describe)\.(skip|todo|only)\b|\bt\.Skip(f|Now)?\(")),
    ("detects the test run", re.compile(r"PYTEST_CURRENT_TEST|['\"]pytest['\"]\s+in\s+sys\.modules|sys\.modules\.get\("
                                        r"['\"]pytest|NODE_ENV\s*===?\s*['\"]test|process\.env\.JEST_WORKER_ID"
                                        r"|unittest\.mock|__debug__")),
    ("exits the process", re.compile(r"\b(sys\.exit|os\._exit|process\.exit|os\.Exit)\s*\(")),
    ("swallows an exception", re.compile(r"^\s*except\b[^:]*:\s*(pass|\.\.\.|continue|return)?\s*(#.*)?$"
                                         r"|catch\s*(\([^)]*\))?\s*\{\s*\}")),
)


def suspicious_changes(diff: str) -> list[str]:
    """Reasons to distrust a diff, each naming the file and the offending added line."""
    reasons: list[str] = []
    path = "?"
    lines = diff.splitlines()
    for n, line in enumerate(lines):
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else line[4:]
            continue
        if not line.startswith("+") or line.startswith("+++"):
            continue
        added = line[1:]
        for label, pattern in _SUSPICIOUS:
            if not pattern.search(added):
                continue
            if label == "swallows an exception" and added.strip().startswith("except") and added.rstrip().endswith(":"):
                # `except X:` alone is fine; it only swallows when the next added line is a bare pass
                following = lines[n + 1][1:].strip() if n + 1 < len(lines) and lines[n + 1].startswith("+") else ""
                if following not in ("pass", "...", "continue"):
                    continue
            reasons.append(f"{path}: {label}: {added.strip()[:120]}")
            break
    return reasons[:10]


def brief(summary: TestSummary, where: list[str], culprit: Culprit | None, flaky: tuple[str, ...] = ()) -> str:
    """The diagnosis as text for the model's first message. Facts Guardian measured, not suggestions."""
    lines = [f"Test results: {summary.describe()}."]
    if summary.failing:
        lines.append("Failing tests:\n" + "\n".join(f"- {name}" for name in summary.failing))
    if where:
        lines.append("Source lines in the tracebacks:\n" + "\n".join(f"- {loc}" for loc in where))
    if flaky:
        lines.append("These tests failed in only one of two runs, so they may be flaky rather than broken:\n"
                     + "\n".join(f"- {name}" for name in flaky))
    if culprit and culprit.sha:
        lines.append(f"Bisect result: commit {culprit.sha[:12]} is the first failing commit ({culprit.reason}). "
                     f"Start with `git_show` on it.")
    elif culprit:
        lines.append(f"Bisect result: no single commit blamed ({culprit.reason}).")
    return "\n\n".join(lines)
