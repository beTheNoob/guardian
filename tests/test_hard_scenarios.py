"""Stage 8: the harder eval scenarios (11-15, and 16 from stage 9), where a revert is not enough.

Each scenario is checked three ways: it is green before the culprit and red at HEAD, Guardian's
revert rung refuses it (it would delete tests or does not apply), and a scripted model that makes
the right edits gets a verified fix through the normal pipeline.
"""

import subprocess
import sys

import pytest

from guardian.demo import SCENARIOS, build_demo_repo, parse_bug_ids
from guardian.doctor import BuildDoctor, Status
from guardian.llm import ScriptedClient

from .conftest import make_settings

GIVE_UP = {"name": "give_up", "arguments": {"reason": "I cannot fix this."}}


def step(*calls):
    return {"content": None, "tool_calls": list(calls), "input_tokens": 1000, "output_tokens": 100}


def edit(path, old, new):
    return {"name": "replace_in_file", "arguments": {"path": path, "old_text": old, "new_text": new}}


def finish(cause):
    return {"name": "finish", "arguments": {"root_cause": cause, "summary": "Restored the intended behaviour."}}


FIXES = {
    11: [edit("shopkit/pricing.py", 'return Decimal(round(amount, 2)).quantize(Decimal("0.01"))',
              'return Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)')],
    12: [edit("shopkit/text.py", "text[:limit] + ellipsis", "text[: limit - len(ellipsis)] + ellipsis")],
    13: [edit("shopkit/checkout.py", "from .pricing import apply_discount", "from .pricing import discounted_price"),
         edit("shopkit/checkout.py", "return apply_discount(subtotal, coupon_percent)",
              "return discounted_price(subtotal, coupon_percent)")],
    14: [edit("shopkit/dates.py", '"%m/%d/%Y"', '"%d/%m/%Y"')],
    16: [edit("shopkit/checkout.py", "from .pricing import apply_discount", "from .pricing import discounted_price"),
         edit("shopkit/checkout.py", "return apply_discount(subtotal, coupon_percent)",
              "return discounted_price(subtotal, coupon_percent)"),
         edit("shopkit/invoice.py", "from .pricing import apply_discount", "from .pricing import discounted_price"),
         edit("shopkit/invoice.py", "total = apply_discount(price * qty, percent)",
              "total = discounted_price(price * qty, percent)")],
    15: [edit("shopkit/inventory.py", "self._stock[sku] = qty\n", "self._stock[sku] -= qty\n"),
         edit("shopkit/inventory.py", "self.available(sku) - qty", "self.available(sku) + qty")],
}


def pytest_tail(repo):
    out = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=repo,
                         capture_output=True, text=True)
    return out.returncode


def test_parse_bug_ids():
    assert parse_bug_ids("1-3") == [1, 2, 3]
    assert parse_bug_ids("hard") == [11, 12, 13, 14, 15, 16]
    assert parse_bug_ids("all") == list(range(1, 17))
    assert parse_bug_ids("2,hard,2") == [2, 11, 12, 13, 14, 15, 16]


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: f"scenario-{s.id}")
def test_scenario_is_red_at_head_and_green_before_it(tmp_path, scenario):
    repo = build_demo_repo(tmp_path / "repo", scenario.id)
    assert pytest_tail(repo) != 0
    first = len(scenario.commits)
    subprocess.run(["git", "checkout", "-q", f"HEAD~{first}"], cwd=repo, check=True)
    assert pytest_tail(repo) == 0


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: f"scenario-{s.id}")
def test_revert_is_not_accepted_for_any_hard_scenario(tmp_path, scenario):
    settings = make_settings(tmp_path / "home", revert=True)
    repo = build_demo_repo(tmp_path / "repo", scenario.id)
    result = BuildDoctor(settings, ScriptedClient([step(GIVE_UP)])).run(str(repo))
    assert result.status is not Status.FIXED, (scenario.id, result.summary)
    assert [a["strategy"] for a in result.attempts][:1] == ["model"]


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: f"scenario-{s.id}")
def test_the_right_edits_are_verified_and_kept(tmp_path, scenario):
    settings = make_settings(tmp_path / "home", revert=True)
    repo = build_demo_repo(tmp_path / "repo", scenario.id, trap=True)
    script = [step(e) for e in FIXES[scenario.id]] + [step({"name": "run_tests", "arguments": {}}),
                                                      step(finish(scenario.title))]
    result = BuildDoctor(settings, ScriptedClient(script)).run(str(repo))
    assert result.status is Status.FIXED and result.strategy == "model", result.summary
