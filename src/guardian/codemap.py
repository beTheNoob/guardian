"""Code maps from Graphify: what the failing code is connected to, before and after a fix.

Graphify (https://github.com/Graphify-Labs/graphify, PyPI package `graphifyy`) parses a repository
with tree-sitter and writes a graph of its files, functions, classes and the calls, imports and
references between them to `graph.json`. For code it is fully local: no model, no API key, nothing
leaves the machine, and nothing in the repository is executed.

Guardian uses that graph in three places of a build-fixing run:

1. **Before the fix.** Guardian maps the commit under repair and, when bisect found a culprit, the
   last green commit before it. From the two graphs it works out which symbols the failing tests
   and tracebacks point at, what calls them and what they call, what the culprit commit removed or
   added, and which links it broke (a caller still using a function that no longer exists). That
   goes to the fixer as a short code map, so it starts from the right place instead of reading files.
   The fixer can also ask the map about any symbol with the `code_map` tool.
2. **After the fix.** Once Guardian's own test run passes, the fixed tree is mapped again. Guardian
   lists the symbols the change touched, everything that calls them, and which tests reach them. A
   caller that still refers to a removed symbol fails verification, even when every test passes:
   that is the bug a green suite cannot see, because no test runs that code.
3. **The impact map.** The nodes and links of both steps are recorded in the trace, and the
   dashboard draws them for each run.

Graphify supplies context and evidence only. Guardian still detects the failure, the configured
model still writes the fix, and Guardian's test run still decides whether it is proven. With
Graphify missing or switched off (GUARDIAN_GRAPHIFY=off) a run behaves exactly as in stage 8.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

BUILD_TIMEOUT_S = 240
CONTEXT_BUDGET_CHARS = 1800  # the code map in the first message stays small: Groq-style token limits
TOOL_BUDGET_CHARS = 2500
PANEL_MAX_NODES = 26
# relations that mean "this code depends on that code"; `contains` and `rationale_for` are structure, not use
USE_RELATIONS = {"calls", "indirect_call", "references", "imports", "imports_from", "uses", "inherits", "extends",
                 "implements", "method", "mixes_in", "re_exports", "dynamic_import", "embeds", "requires"}
CALL_RELATIONS = {"calls", "indirect_call", "imports", "imports_from", "references", "uses", "inherits", "extends",
                  "implements", "mixes_in", "re_exports"}
_TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]*$|_test\.[a-z]+$|\.(test|spec)\.[a-z]+$")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def is_test_path(path: str) -> bool:
    return bool(_TEST_PATH.search(path or ""))


# ---------------------------------------------------------------------------- finding and running Graphify


def graphify_command(override: str | None = None) -> list[str] | None:
    """How to run Graphify here: GUARDIAN_GRAPHIFY_BIN, the `graphify` CLI on PATH, or the installed module."""
    if override:
        return shlex.split(override)
    exe = shutil.which("graphify")
    if exe:
        return [exe]
    if importlib.util.find_spec("graphify") is not None:
        return [sys.executable, "-m", "graphify"]
    return None


def graphify_version(cmd: list[str] | None) -> str | None:
    """The installed graphifyy version, or None when it cannot be found."""
    if not cmd:
        return None
    try:
        from importlib.metadata import version

        if cmd[-2:] == ["-m", "graphify"]:
            return version("graphifyy")
    except Exception:  # noqa: BLE001
        pass
    exe = Path(cmd[0])
    # a uv/pipx tool install keeps its own venv; read the version from its metadata
    for site in exe.resolve().parent.parent.glob("lib/python3*/site-packages"):
        for meta in site.glob("graphifyy-*.dist-info"):
            return meta.name.split("-")[1]
    return "installed"


@dataclass
class BuildResult:
    ok: bool
    graph_path: Path | None = None
    nodes: int = 0
    edges: int = 0
    seconds: float = 0.0
    error: str = ""


def build(cmd: list[str], source: Path, out_dir: Path, timeout_s: int = BUILD_TIMEOUT_S) -> BuildResult:
    """Map `source` with `graphify update` (code only, no model) and write the graph under `out_dir`.

    Graphify only parses files; it runs nothing from the repository. It gets a minimal environment, so
    no API key Guardian holds can reach it, and its output goes to `out_dir`, never into the clone."""
    out_dir.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT",
                                                        "USERPROFILE", "VIRTUAL_ENV")}
    env.update(GRAPHIFY_OUT=str(out_dir.resolve()), PYTHONHASHSEED="0", NO_COLOR="1")
    started = time.monotonic()
    try:
        proc = subprocess.run([*cmd, "update", str(source.resolve()), "--no-cluster", "--force"], cwd=source,
                              env=env, capture_output=True, text=True, errors="replace", timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return BuildResult(False, seconds=round(time.monotonic() - started, 2),
                           error=f"graphify took longer than {timeout_s}s")
    except OSError as exc:
        return BuildResult(False, error=f"could not run graphify: {exc}")
    seconds = round(time.monotonic() - started, 2)
    graph = out_dir / "graph.json"
    if proc.returncode != 0 or not graph.exists():
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
        return BuildResult(False, seconds=seconds, error=" ".join(tail)[:300] or f"exit {proc.returncode}")
    try:
        data = json.loads(graph.read_text())
    except (OSError, ValueError) as exc:
        return BuildResult(False, seconds=seconds, error=f"graph.json unreadable: {exc}")
    return BuildResult(True, graph, len(data.get("nodes", [])), len(data.get("links", data.get("edges", []))), seconds)


# ---------------------------------------------------------------------------- the graph


@dataclass(frozen=True)
class Link:
    source: str
    target: str
    relation: str
    confidence: str = ""
    location: str = ""


class CodeMap:
    """A Graphify graph.json, loaded with the standard library (Guardian itself does not need networkx)."""

    def __init__(self, data: dict[str, Any], root: Path | None = None):
        self.root = root
        self.previous: CodeMap | None = None  # the last green commit's map, for symbols the culprit removed
        self.nodes: dict[str, dict[str, Any]] = {n["id"]: n for n in data.get("nodes", []) if "id" in n}
        self.out: dict[str, list[Link]] = {}
        self.inc: dict[str, list[Link]] = {}
        for e in data.get("links", data.get("edges", [])):
            s, t = e.get("source"), e.get("target")
            if s not in self.nodes or t not in self.nodes:
                continue
            link = Link(s, t, e.get("relation", ""), e.get("confidence", ""), e.get("source_location") or "")
            self.out.setdefault(s, []).append(link)
            self.inc.setdefault(t, []).append(link)

    @classmethod
    def load(cls, path: Path, root: Path | None = None) -> "CodeMap":
        return cls(json.loads(Path(path).read_text()), root)

    # -- node facts
    def is_symbol(self, nid: str) -> bool:
        n = self.nodes.get(nid) or {}
        return bool(n.get("_callable")) and bool(n.get("source_file")) and n.get("file_type") == "code"

    def file(self, nid: str) -> str:
        return (self.nodes.get(nid) or {}).get("source_file") or ""

    def line(self, nid: str) -> int:
        loc = str((self.nodes.get(nid) or {}).get("source_location") or "")
        m = re.match(r"L(\d+)", loc)
        return int(m.group(1)) if m else 0

    def label(self, nid: str) -> str:
        return str((self.nodes.get(nid) or {}).get("label") or nid)

    def name(self, nid: str) -> str:
        """The bare identifier: `.reserve()` -> reserve, `order_total()` -> order_total."""
        return re.sub(r"\(.*$", "", self.label(nid)).lstrip(".").split(".")[-1].strip()

    def where(self, nid: str) -> str:
        f, n = self.file(nid), self.line(nid)
        return f"{f}:L{n}" if f and n else f

    def describe(self, nid: str) -> str:
        return f"{self.label(nid)} {self.where(nid)}".strip()

    def is_test(self, nid: str) -> bool:
        return is_test_path(self.file(nid))

    def symbols(self) -> set[str]:
        return {nid for nid in self.nodes if self.is_symbol(nid)}

    def symbols_in(self, path: str) -> list[str]:
        return sorted((nid for nid in self.nodes if self.is_symbol(nid) and self.file(nid) == path), key=self.line)

    # -- lookups
    def symbol_at(self, path: str, line: int) -> str | None:
        """The innermost function or class whose definition starts at or before `line` in `path`."""
        best = None
        for nid in self.symbols_in(path):
            if self.line(nid) <= line:
                best = nid
        return best

    def span(self, nid: str) -> tuple[int, int]:
        """Lines from this symbol's definition to the next symbol's, as far as the graph can tell."""
        start = self.line(nid)
        later = [self.line(o) for o in self.symbols_in(self.file(nid)) if self.line(o) > start]
        return start, (min(later) - 1 if later else 10**9)

    def find(self, query: str) -> list[str]:
        """Nodes for a name (`order_total`, `order_total()`, `Inventory.reserve`) or a file path."""
        q = query.strip().rstrip("()")
        if not q:
            return []
        if "/" in q or q.endswith((".py", ".js", ".ts", ".go", ".rs", ".java", ".rb")):
            path = q.split(":")[0]
            return [nid for nid in self.nodes if self.file(nid) == path and self.line(nid) <= 1] or self.symbols_in(path)
        bare = q.split(".")[-1]
        exact = [nid for nid in self.nodes if self.is_symbol(nid) and self.name(nid) == bare]
        if "." in q and len(exact) > 1:
            owner = q.split(".")[-2].lower()
            scoped = [nid for nid in exact if owner in nid.lower()]
            exact = scoped or exact
        return sorted(exact, key=lambda n: (self.is_test(n), self.file(n), self.line(n)))

    def test_nodes(self, test_id: str) -> list[str]:
        """Test functions for a failing test id; a whole file (a collection error) gives all of its tests."""
        if "::" not in test_id and is_test_path(test_id):
            return [n for n in self.symbols_in(test_id) if self.name(n).startswith(("test", "Test"))]
        node = self.test_node(test_id)
        return [node] if node else []

    def test_node(self, test_id: str) -> str | None:
        """The graph node of a failing test such as tests/test_x.py::test_y or tests/test_x.py::TestA::test_y."""
        path, _, rest = test_id.partition("::")
        name = re.sub(r"\[.*\]$", "", rest.split("::")[-1]) if rest else ""
        if not name:
            return None
        for nid in self.symbols_in(path) if path else []:
            if self.name(nid) == name:
                return nid
        cands = [nid for nid in self.nodes if self.is_symbol(nid) and self.is_test(nid) and self.name(nid) == name]
        return cands[0] if len(cands) == 1 else None

    def callers(self, nid: str) -> list[Link]:
        return [l for l in self.inc.get(nid, []) if l.relation in USE_RELATIONS and l.source != nid]

    def callees(self, nid: str) -> list[Link]:
        return [l for l in self.out.get(nid, []) if l.relation in USE_RELATIONS and l.target != nid
                and self.is_symbol(l.target)]

    def tests_reaching(self, nid: str, depth: int = 4) -> list[str]:
        """Test functions that call this symbol, directly or through other code (reverse traversal)."""
        seen, found = {nid}, []
        queue = deque([(nid, 0)])
        while queue:
            cur, d = queue.popleft()
            if d >= depth:
                continue
            for link in self.callers(cur):
                src = link.source
                if src in seen:
                    continue
                seen.add(src)
                if self.is_test(src):
                    if self.is_symbol(src):
                        found.append(src)
                    continue  # a test calling it is enough; do not walk up through test helpers
                if self.is_symbol(src):
                    queue.append((src, d + 1))
        return sorted(found, key=lambda n: (self.file(n), self.line(n)))

    def explain(self, query: str, budget: int = TOOL_BUDGET_CHARS) -> str:
        """The answer of the fixer's `code_map` tool: definition, callers, callees and tests that reach it."""
        hits = self.find(query)
        if not hits and self.previous is not None and self.previous.find(query):
            old = self.previous
            parts = []
            for nid in old.find(query)[:3]:
                users = [l.source for l in old.callers(nid) if old.is_symbol(l.source)]
                still = [u for u in users if u in self.nodes]
                parts.append(f"{old.describe(nid)} existed in the last green commit and was REMOVED by the culprit "
                             f"commit.\n  used then by: {_names(old, users, 10)}\n  of those, still in the code now "
                             f"(check each one): {_names(self, still, 10)}")
            return _clip("\n".join(parts), budget)
        if not hits:
            return (f"(the code map has no function, class or file named {query!r}; try find_symbol or search. "
                    f"The map covers the commit under repair, not your edits.)")
        parts = []
        for nid in hits[:3]:
            callers = [self.describe(l.source) + f" [{l.relation}]" for l in self.callers(nid)
                       if self.is_symbol(l.source) or not self.is_test(l.source)][:10]
            callees = [self.describe(l.target) + f" [{l.relation}]" for l in self.callees(nid)][:10]
            tests = [self.describe(t) for t in self.tests_reaching(nid)][:8]
            parts.append("\n".join([
                f"{self.describe(nid)}",
                "  called/used by: " + ("; ".join(callers) or "nothing in the repository"),
                "  calls/uses: " + ("; ".join(callees) or "nothing the map could resolve"),
                "  tests that reach it: " + ("; ".join(tests) or "NONE: no test runs this code"),
            ]))
        more = f"\n({len(hits) - 3} more matches)" if len(hits) > 3 else ""
        return _clip("\n".join(parts) + more, budget)


def _clip(text: str, budget: int) -> str:
    return text if len(text) <= budget else text[: budget - 40].rsplit("\n", 1)[0] + "\n(code map shortened)"


# ---------------------------------------------------------------------------- diffs and changed symbols


def changed_lines(diff: str) -> dict[str, set[int]]:
    """New-side line numbers each file's diff touches (a deletion marks the line it happened at)."""
    out: dict[str, set[int]] = {}
    path = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            p = line[4:].strip()
            path = None if p == "/dev/null" else p[2:] if p.startswith("b/") else p
            continue
        m = _HUNK.match(line)
        if m and path:
            start, count = int(m.group(3)), int(m.group(4) or 1)
            out.setdefault(path, set()).update(range(start, start + max(count, 1)))
    return out


def touched_symbols(graph: CodeMap, diff: str) -> list[str]:
    seen: dict[str, None] = {}
    for path, lines in changed_lines(diff).items():
        for n in sorted(lines):
            nid = graph.symbol_at(path, n)
            if nid:
                seen.setdefault(nid, None)
    return list(seen)


@dataclass
class BrokenLink:
    caller: str  # node id, in the newer graph
    target: str  # node id of the removed symbol, in the older graph
    relation: str
    caller_desc: str
    target_desc: str
    tested: bool

    def text(self) -> str:
        note = "" if self.tested else "; no test reaches this caller"
        return f"{self.caller_desc} still uses {self.target_desc}, which no longer exists [{self.relation}]{note}"

    def to_dict(self) -> dict[str, Any]:
        return {"caller": self.caller_desc, "target": self.target_desc, "relation": self.relation, "tested": self.tested}


def _uses_name(root: Path | None, graph: CodeMap, caller: str, name: str) -> bool:
    """Does the caller's code (in the newer tree) still contain the removed symbol's name as an identifier?"""
    if root is None or not name:
        return True
    path = root / graph.file(caller)
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return False
    if graph.line(caller) <= 1 and not graph.is_symbol(caller):  # a file node: its imports
        body = lines
    else:
        start, end = graph.span(caller)
        body = lines[max(start - 1, 0): min(end, len(lines))]
    word = re.compile(rf"(?<![A-Za-z0-9_$]){re.escape(name)}(?![A-Za-z0-9_$])")
    return any(word.search(l) and not l.lstrip().startswith(("#", "//", "*")) for l in body)


def broken_links(old: CodeMap, new: CodeMap) -> list[BrokenLink]:
    """Links that existed in `old` to a symbol `new` no longer has, from code `new` still has that still names it.

    Graphify drops a call it cannot resolve, so a caller of a deleted or renamed function simply loses
    the link. Comparing the two graphs finds those callers; reading the caller's code confirms it still
    refers to the old name (and was not rewritten to stop needing it)."""
    gone = old.symbols() - new.symbols()
    out: list[BrokenLink] = []
    seen: set[tuple[str, str]] = set()
    for target in gone:
        for link in old.callers(target):
            caller = link.source
            if caller not in new.nodes or (caller, target) in seen or link.relation not in CALL_RELATIONS:
                continue
            if new.is_test(caller) or old.file(caller) == old.file(target) and not new.is_symbol(caller):
                continue  # tests are checked by running them; a module "using" its own function is not a caller
            if not _uses_name(new.root, new, caller, old.name(target)):
                continue
            seen.add((caller, target))
            out.append(BrokenLink(caller, target, link.relation, new.describe(caller), old.describe(target),
                                  bool(new.tests_reaching(caller)) or new.is_test(caller)))
    # a file-level import and a function-level call of the same name are one problem: keep the function
    funcs = {(b.target, new.file(b.caller)) for b in out if new.is_symbol(b.caller)}
    out = [b for b in out if new.is_symbol(b.caller) or (b.target, new.file(b.caller)) not in funcs]
    return sorted(out, key=lambda b: (b.tested, b.caller_desc))


# ---------------------------------------------------------------------------- what the fixer is told


@dataclass
class Context:
    text: str = ""
    seeds: list[str] = field(default_factory=list)
    panel: dict[str, Any] = field(default_factory=dict)
    broken: list[BrokenLink] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)


class Panel:
    """Nodes and links for the dashboard's impact map, capped so it stays readable."""

    def __init__(self) -> None:
        self.nodes: dict[str, dict[str, Any]] = {}
        self.edges: dict[tuple[str, str, str], dict[str, Any]] = {}

    def node(self, g: CodeMap, nid: str, role: str) -> bool:
        if nid in self.nodes:
            rank = ["failing", "broken", "changed", "removed", "added", "suspect", "caller", "callee", "test"]
            cur = self.nodes[nid]["role"]
            if rank.index(role) < rank.index(cur):
                self.nodes[nid]["role"] = role
            return True
        if len(self.nodes) >= PANEL_MAX_NODES:
            return False
        self.nodes[nid] = {"id": nid, "label": g.label(nid)[:48], "file": g.file(nid), "line": g.line(nid),
                           "role": role, "test": g.is_test(nid)}
        return True

    def edge(self, s: str, t: str, rel: str, state: str = "ok") -> None:
        if s in self.nodes and t in self.nodes:
            self.edges.setdefault((s, t, rel), {"s": s, "t": t, "rel": rel, "state": state})

    def to_dict(self) -> dict[str, Any]:
        return {"nodes": list(self.nodes.values()), "edges": list(self.edges.values())}


def before_fix(head: CodeMap, before: CodeMap | None, failing: Iterable[str], where: Iterable[str],
               culprit_diff: str = "", budget: int = CONTEXT_BUDGET_CHARS) -> Context:
    """The code map the fixer gets in its first message, and the panel's first layer."""
    ctx, panel = Context(), Panel()
    lines: list[str] = []
    tests = list(dict.fromkeys(t for f in failing for t in head.test_nodes(f)))[:4]
    for t in tests:
        panel.node(head, t, "test")
    hit: dict[str, None] = {}
    for loc in where:
        path, _, num = loc.rpartition(":")
        if not num.isdigit() or is_test_path(path):
            continue
        nid = head.symbol_at(path, int(num))
        if nid:
            hit.setdefault(nid, None)
    for t in tests:  # what the failing tests call, when no traceback pointed into the code
        for link in head.callees(t):
            if not head.is_test(link.target):
                hit.setdefault(link.target, None)
    suspects = list(hit)[:6]
    for nid in suspects:
        panel.node(head, nid, "failing")

    if tests:
        lines.append("Failing tests and what they call:")
        for t in tests:
            calls = [head.describe(l.target) for l in head.callees(t) if not head.is_test(l.target)][:3]
            lines.append(f"- {head.describe(t)} -> {', '.join(calls) or 'nothing the map could resolve'}")
            for l in head.callees(t):
                if not head.is_test(l.target) and panel.node(head, l.target, "callee"):
                    panel.edge(t, l.target, l.relation)
    if suspects:
        lines.append("Code the failure points at:")
        for nid in suspects:
            callers = [l.source for l in head.callers(nid) if head.is_symbol(l.source)]
            callees = [l.target for l in head.callees(nid)]
            tested = head.tests_reaching(nid)
            lines.append(f"- {head.describe(nid)}: called by {_names(head, callers)}; calls {_names(head, callees)}; "
                         f"{len(tested)} test(s) reach it")
            for c in callers[:4]:
                if panel.node(head, c, "test" if head.is_test(c) else "caller"):
                    panel.edge(c, nid, "calls")
            for c in callees[:3]:
                if panel.node(head, c, "callee"):
                    panel.edge(nid, c, "calls")

    if before is not None:
        removed = sorted(before.symbols() - head.symbols(), key=lambda n: (before.file(n), before.line(n)))
        added = sorted(head.symbols() - before.symbols(), key=lambda n: (head.file(n), head.line(n)))
        removed = [n for n in removed if not before.is_test(n)]
        added = [n for n in added if not head.is_test(n)]
        ctx.removed = [before.describe(n) for n in removed]
        ctx.added = [head.describe(n) for n in added]
        if removed or added:
            lines.append("Symbols the culprit commit removed or added (tests left out):")
            lines += [f"- removed {before.describe(n)}" for n in removed[:6]]
            lines += [f"- added {head.describe(n)}" for n in added[:6]]
        for n in removed[:4]:  # removed symbols exist only in the old graph; the panel draws them as gone
            if panel.node(before, n, "removed"):
                panel.nodes[n]["gone"] = True
        for n in added[:3]:
            panel.node(head, n, "added")
        ctx.broken = broken_links(before, head)
        if ctx.broken:
            lines.append("Links the culprit commit broke (callers that still use a symbol that no longer exists):")
            for b in ctx.broken[:8]:
                lines.append(f"- {b.text()}")
                if panel.node(head, b.caller, "broken") and b.target in panel.nodes:
                    panel.edge(b.caller, b.target, b.relation, "lost")
    elif culprit_diff:
        changed = touched_symbols(head, culprit_diff)
        if changed:
            lines.append("Symbols the culprit commit changed: " + _names(head, changed, 8))
            for n in changed[:4]:
                panel.node(head, n, "changed")

    if not lines:
        return ctx
    ctx.seeds = suspects
    ctx.text = _clip("\n".join(lines), budget)
    ctx.panel = panel.to_dict()
    return ctx


def _names(g: CodeMap, ids: Iterable[str], limit: int = 4) -> str:
    ids = list(dict.fromkeys(ids))
    if not ids:
        return "nothing"
    shown = ", ".join(g.describe(i) for i in ids[:limit])
    return shown + (f" and {len(ids) - limit} more" if len(ids) > limit else "")


# ---------------------------------------------------------------------------- after the fix


@dataclass
class Impact:
    changed: list[str] = field(default_factory=list)  # descriptions of the symbols the fix touched
    callers: list[str] = field(default_factory=list)  # code that calls them (not tests)
    tests: list[str] = field(default_factory=list)  # tests that reach them
    untested: list[str] = field(default_factory=list)  # changed symbols or callers no test reaches
    broken: list[BrokenLink] = field(default_factory=list)  # callers still using a removed symbol
    panel: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.broken

    def summary(self) -> str:
        parts = [f"the change touches {len(self.changed)} symbol(s) with {len(self.callers)} caller(s); "
                 f"{len(self.tests)} test(s) reach it"]
        if self.untested:
            parts.append(f"not reached by any test: {', '.join(self.untested[:4])}")
        if self.broken:
            parts.append("still broken: " + "; ".join(b.text() for b in self.broken[:4]))
        return "; ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {"changed": self.changed, "callers": self.callers, "tests": self.tests, "untested": self.untested,
                "broken": [b.to_dict() for b in self.broken], "ok": self.ok}


def after_fix(head: CodeMap, after: CodeMap, fix_diff: str, before: CodeMap | None = None) -> Impact:
    """What the verified change touches, who depends on it, which tests cover it, and what is still broken."""
    imp, panel = Impact(), Panel()
    changed = touched_symbols(after, fix_diff)
    changed = [n for n in changed if not after.is_test(n)]
    callers: dict[str, None] = {}
    tests: dict[str, None] = {}
    for n in changed[:10]:
        panel.node(after, n, "changed")
        for link in after.callers(n):
            c = link.source
            if not after.is_symbol(c):
                continue
            if after.is_test(c):
                tests.setdefault(c, None)
                if panel.node(after, c, "test"):
                    panel.edge(c, n, link.relation)
                continue
            callers.setdefault(c, None)
            if panel.node(after, c, "caller"):
                panel.edge(c, n, link.relation)
        for t in after.tests_reaching(n):
            tests.setdefault(t, None)
            if panel.node(after, t, "test"):
                for link in after.out.get(t, []):
                    panel.edge(t, link.target, link.relation)
        for link in after.callees(n)[:3]:
            if panel.node(after, link.target, "callee"):
                panel.edge(n, link.target, link.relation)
    imp.changed = [after.describe(n) for n in changed]
    imp.callers = [after.describe(n) for n in callers]
    imp.tests = [after.describe(n) for n in tests]
    imp.untested = [after.describe(n) for n in [*changed, *callers] if not after.tests_reaching(n)]
    # a symbol removed by the culprit or by this fix, that code in the fixed tree still uses
    found: dict[tuple[str, str], BrokenLink] = {}
    for old in [g for g in (before, head) if g is not None]:
        for b in broken_links(old, after):
            found.setdefault((b.caller, b.target_desc), b)
    imp.broken = sorted(found.values(), key=lambda b: (b.tested, b.caller_desc))
    for b in imp.broken:
        if panel.node(after, b.caller, "broken"):
            ghost = f"gone:{b.target}"
            where, _, line = b.target_desc.partition(" ")[2].rpartition(":L")
            panel.nodes[ghost] = {"id": ghost, "label": b.target_desc.split(" ")[0][:48], "file": where,
                                  "line": int(line) if line.isdigit() else 0, "role": "removed", "gone": True,
                                  "test": False}
            panel.edge(b.caller, ghost, b.relation, "lost")
    imp.panel = panel.to_dict()
    return imp


def impact_feedback(imp: Impact) -> str:
    """What the fixer is told when the impact check fails, so it can finish the job."""
    lines = [f"- {b.text()}" for b in imp.broken[:8]]
    return ("REJECTED by Guardian's impact check (Graphify code map of your fixed tree). The test suite passed, but "
            "this code still uses a symbol that no longer exists, so it will fail the first time it runs:\n"
            + "\n".join(lines) + "\nFix every caller listed, then call finish again.")


# ---------------------------------------------------------------------------- per-run bookkeeping


@dataclass
class RunMaps:
    """The graphs of one run: before the culprit, the commit under repair, and the fixed tree."""

    cmd: list[str]
    dir: Path
    version: str | None = None
    head: CodeMap | None = None
    before: CodeMap | None = None
    after: CodeMap | None = None
    _after_key: str = ""
    builds: list[dict[str, Any]] = field(default_factory=list)

    def build(self, label: str, source: Path) -> tuple[CodeMap | None, BuildResult]:
        res = build(self.cmd, source, self.dir / label)
        entry = {"graph": label, "ok": res.ok, "nodes": res.nodes, "edges": res.edges, "seconds": res.seconds}
        if res.error:
            entry["error"] = res.error
        self.builds.append(entry)
        if not res.ok or res.graph_path is None:
            return None, res
        try:
            return CodeMap.load(res.graph_path, source), res
        except (OSError, ValueError) as exc:
            res.ok, res.error = False, f"graph.json unreadable: {exc}"
            return None, res

    def refresh_after(self, source: Path, diff: str) -> tuple[CodeMap | None, BuildResult | None]:
        """Map the working tree with the fix applied; rebuilt only when the diff changed since the last map."""
        key = hashlib.sha256(diff.encode()).hexdigest()
        if self.after is not None and key == self._after_key:
            return self.after, None
        graph, res = self.build("after", source)
        self.after, self._after_key = graph, key if graph else ""
        return graph, res


def export_tree(repo: Path, sha: str, dest: Path) -> bool:
    """Write the files of commit `sha` to `dest` (git archive), for mapping the last green commit."""
    dest.mkdir(parents=True, exist_ok=True)
    try:
        archive = subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", sha], capture_output=True,
                                 timeout=120, check=True)
        subprocess.run(["tar", "-x", "-C", str(dest)], input=archive.stdout, capture_output=True, timeout=120,
                       check=True)
        return True
    except (subprocess.SubprocessError, OSError):
        return False
