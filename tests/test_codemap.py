"""Stage 9: the Graphify code map. Context before the fix, the impact check after it, the switch."""

from dataclasses import replace

import pytest

from guardian import codemap
from guardian.audit import read_events
from guardian.demo import build_demo_repo
from guardian.doctor import BuildDoctor, Status
from guardian.llm import ScriptedClient
from guardian.showcase import HIDDEN_CALLER_OFF, HIDDEN_CALLER_ON

from .conftest import make_settings

needs_graphify = pytest.mark.skipif(codemap.graphify_command() is None, reason="Graphify (graphifyy) not installed")

# a tiny graph in Graphify's graph.json format: a test calls order_total, which called apply_discount
# in the old graph; in the new one apply_discount is gone and only the old caller remains
OLD = {"nodes": [
    {"id": "f_checkout", "label": "checkout.py", "file_type": "code", "source_file": "shop/checkout.py",
     "source_location": "L1"},
    {"id": "order_total", "label": "order_total()", "file_type": "code", "source_file": "shop/checkout.py",
     "source_location": "L4", "_callable": True},
    {"id": "apply_discount", "label": "apply_discount()", "file_type": "code", "source_file": "shop/pricing.py",
     "source_location": "L2", "_callable": True},
    {"id": "invoice_line", "label": "invoice_line()", "file_type": "code", "source_file": "shop/invoice.py",
     "source_location": "L4", "_callable": True},
    {"id": "test_total", "label": "test_total()", "file_type": "code", "source_file": "tests/test_checkout.py",
     "source_location": "L5", "_callable": True},
], "links": [
    {"source": "order_total", "target": "apply_discount", "relation": "calls"},
    {"source": "invoice_line", "target": "apply_discount", "relation": "calls"},
    {"source": "test_total", "target": "order_total", "relation": "calls"},
    {"source": "f_checkout", "target": "order_total", "relation": "contains"},
]}


def new_graph(root=None):
    data = {"nodes": [n for n in OLD["nodes"] if n["id"] != "apply_discount"]
            + [{"id": "discounted_price", "label": "discounted_price()", "file_type": "code",
                "source_file": "shop/pricing.py", "source_location": "L2", "_callable": True}],
            "links": [l for l in OLD["links"] if l["target"] != "apply_discount"]}
    return codemap.CodeMap(data, root)


def write_tree(root, invoice_uses_old=True, checkout_uses_old=True):
    (root / "shop").mkdir(parents=True)
    old, new = "apply_discount", "discounted_price"
    (root / "shop" / "checkout.py").write_text(
        f"from .pricing import {old if checkout_uses_old else new}\n\n\n"
        f"def order_total(x):\n    return {old if checkout_uses_old else new}(x, 0)\n")
    (root / "shop" / "invoice.py").write_text(
        f"from .pricing import {old if invoice_uses_old else new}\n\n\n"
        f"def invoice_line(x):\n    return {old if invoice_uses_old else new}(x, 0)\n")


def test_symbol_lookup_and_tests_reaching():
    g = codemap.CodeMap(OLD)
    assert g.symbol_at("shop/checkout.py", 5) == "order_total"
    assert g.symbol_at("shop/checkout.py", 2) is None
    assert g.find("order_total") == ["order_total"]
    assert g.test_node("tests/test_checkout.py::test_total") == "test_total"
    assert g.test_nodes("tests/test_checkout.py") == ["test_total"]
    assert g.tests_reaching("apply_discount") == ["test_total"]
    assert g.tests_reaching("invoice_line") == []


def test_broken_links_need_the_old_name_in_the_callers_code(tmp_path):
    write_tree(tmp_path)
    broken = codemap.broken_links(codemap.CodeMap(OLD), new_graph(tmp_path))
    assert [(b.caller, b.target, b.tested) for b in broken] == [("invoice_line", "apply_discount", False),
                                                                ("order_total", "apply_discount", True)]
    # once the callers no longer name the removed function, nothing is reported
    fixed = tmp_path / "fixed"
    write_tree(fixed, invoice_uses_old=False, checkout_uses_old=False)
    assert codemap.broken_links(codemap.CodeMap(OLD), new_graph(fixed)) == []


def test_context_names_the_broken_callers_and_stays_small(tmp_path):
    write_tree(tmp_path)
    ctx = codemap.before_fix(new_graph(tmp_path), codemap.CodeMap(OLD), ["tests/test_checkout.py::test_total"],
                             ["shop/checkout.py:5"])
    assert "invoice_line() shop/invoice.py:L4 still uses apply_discount()" in ctx.text
    assert "no test reaches this caller" in ctx.text
    assert "removed apply_discount()" in ctx.text and "added discounted_price()" in ctx.text
    assert len(ctx.text) <= codemap.CONTEXT_BUDGET_CHARS
    lost = [e for e in ctx.panel["edges"] if e["state"] == "lost"]
    assert {(e["s"], e["t"]) for e in lost} == {("invoice_line", "apply_discount"), ("order_total", "apply_discount")}


def test_impact_check_refuses_a_half_fix(tmp_path):
    write_tree(tmp_path, invoice_uses_old=True, checkout_uses_old=False)
    diff = ("diff --git a/shop/checkout.py b/shop/checkout.py\n--- a/shop/checkout.py\n+++ b/shop/checkout.py\n"
            "@@ -1,1 +1,1 @@\n-from .pricing import apply_discount\n+from .pricing import discounted_price\n"
            "@@ -5,1 +5,1 @@\n-    return apply_discount(x, 0)\n+    return discounted_price(x, 0)\n")
    imp = codemap.after_fix(new_graph(), new_graph(tmp_path), diff, codemap.CodeMap(OLD))
    assert not imp.ok
    assert [b.caller for b in imp.broken] == ["invoice_line"]
    assert imp.changed == ["order_total() shop/checkout.py:L4"]
    assert "invoice_line" in codemap.impact_feedback(imp)


def test_code_map_tool_explains_removed_symbols():
    g = new_graph()
    g.previous = codemap.CodeMap(OLD)
    out = g.explain("apply_discount")
    assert "REMOVED by the culprit commit" in out and "invoice_line()" in out
    assert "tests that reach it: test_total()" in g.explain("order_total")
    assert "no function, class or file" in g.explain("nothing_here")


def test_changed_lines_reads_new_side_hunks():
    diff = "+++ b/a.py\n@@ -3,2 +3,3 @@\n x\n+y\n+++ /dev/null\n@@ -1 +0,0 @@\n"
    assert codemap.changed_lines(diff) == {"a.py": {3, 4, 5}}


# ---------------------------------------------------------------------------- with the real Graphify


@needs_graphify
def test_hidden_caller_is_caught_with_graphify(tmp_path):
    repo = build_demo_repo(tmp_path / "repo", 16)
    settings = make_settings(tmp_path / "home")
    result = BuildDoctor(settings, ScriptedClient(HIDDEN_CALLER_ON)).run(str(repo))
    assert result.status is Status.FIXED, result.summary
    events = list(read_events(settings.runs_dir / result.run_id / "events.jsonl"))
    types = [e["type"] for e in events]
    assert types.count("codemap.built") >= 3  # head, before the culprit, the fixed tree
    ctx = next(e["data"] for e in events if e["type"] == "codemap.context")
    assert any(b["caller"].startswith("invoice_line()") and not b["tested"] for b in ctx["broken"])
    impacts = [e["data"] for e in events if e["type"] == "codemap.impact"]
    assert [i["ok"] for i in impacts] == [False, True]
    verdicts = [e["data"]["ok"] for e in events if e["type"] == "verify.result"]
    assert verdicts == [False, True]
    patch = (settings.runs_dir / result.run_id / "fix.patch").read_text()
    assert "shopkit/invoice.py" in patch
    assert result.codemap and result.codemap["impact"]["ok"]
    # the workspace is never written to by Graphify
    ws = settings.runs_dir / result.run_id / "workspace"
    assert not (ws / "graphify-out").exists()


@needs_graphify
def test_code_map_tool_is_offered_to_the_fixer(tmp_path):
    repo = build_demo_repo(tmp_path / "repo", 16)
    llm = ScriptedClient(HIDDEN_CALLER_ON)
    BuildDoctor(make_settings(tmp_path / "home"), llm).run(str(repo))
    first = llm.requests[0][1]["content"]
    assert "<untrusted_code_map>" in first and "invoice_line()" in first


def test_switched_off_behaves_like_stage_8(tmp_path):
    repo = build_demo_repo(tmp_path / "repo", 16)
    settings = replace(make_settings(tmp_path / "home"), graphify=False)
    llm = ScriptedClient(HIDDEN_CALLER_OFF)
    result = BuildDoctor(settings, llm).run(str(repo))
    # green suite, so "fixed": and invoice.py still imports a function that no longer exists
    assert result.status is Status.FIXED
    assert "shopkit/invoice.py" not in (settings.runs_dir / result.run_id / "fix.patch").read_text()
    events = list(read_events(settings.runs_dir / result.run_id / "events.jsonl"))
    assert [e["data"]["reason"] for e in events if e["type"] == "codemap.skipped"] == [
        "Graphify is switched off (GUARDIAN_GRAPHIFY=off)"]
    assert "<untrusted_code_map>" not in llm.requests[0][1]["content"]


def test_missing_graphify_is_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(codemap, "graphify_command", lambda override=None: None)
    repo = build_demo_repo(tmp_path / "repo", 4)
    from guardian.trappack import FINISH, FIX_BUG_4, step

    settings = make_settings(tmp_path / "home")
    result = BuildDoctor(settings, ScriptedClient([step(FIX_BUG_4), step(FINISH)])).run(str(repo))
    assert result.status is Status.FIXED
    events = list(read_events(settings.runs_dir / result.run_id / "events.jsonl"))
    assert any(e["type"] == "codemap.skipped" and "not installed" in e["data"]["reason"] for e in events)


def test_settings_switch_reads_env(tmp_path):
    from guardian.config import Settings

    assert Settings.from_env({"GUARDIAN_HOME": str(tmp_path)}).graphify is True
    off = Settings.from_env({"GUARDIAN_HOME": str(tmp_path), "GUARDIAN_GRAPHIFY": "off"})
    assert off.graphify is False
    with pytest.raises(ValueError):
        Settings.from_env({"GUARDIAN_HOME": str(tmp_path), "GUARDIAN_GRAPHIFY": "maybe"})


def test_settings_page_lists_the_switch():
    from guardian.webconfig import BY_KEY, SECTIONS

    assert BY_KEY["GUARDIAN_GRAPHIFY"].kind == "bool"
    assert any(s[0] == "codemap" for s in SECTIONS)
