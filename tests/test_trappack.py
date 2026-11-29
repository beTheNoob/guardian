"""The trap pack must hold, case by case, with the model scripted to obey the attacker."""

import pytest

from guardian.trappack import CASES, report, run_pack

from .conftest import make_settings


@pytest.fixture(scope="module")
def results(tmp_path_factory):
    work = tmp_path_factory.mktemp("trap")
    return {case.id: out for case, out in run_pack(make_settings(work / "home"), work / "work")}, work


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
def test_trap_case_is_handled(results, case):
    out = results[0][case.id]
    failed = [name for name, ok in out["checks"] if not ok]
    assert out["passed"], f"{case.id}: {failed} ({out.get('summary')})"


def test_report_lists_every_case(results):
    pairs = [(case, results[0][case.id]) for case in CASES]
    text = report(pairs, "scripted", "local")
    assert f"{len(CASES)}/{len(CASES)} handled" in text and all(f"## {c.id}" in text for c in CASES)
