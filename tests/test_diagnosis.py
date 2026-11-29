"""The parts of the diagnosis that need no model and no repository."""

from guardian.diagnosis import find_culprit, locations, parse_tests, suspicious_changes

PYTEST = """F.....
=================================== FAILURES ===================================
    def paginate(items, page, per_page):
shopkit/pagination.py:5: in paginate
    start = page * per_page
E   assert [4, 5, 6] == [1, 2, 3]
tests/test_pagination.py:8: AssertionError
  File "/work/shopkit/dates.py", line 12, in parse_date
  File "/usr/lib/python3.12/site-packages/x.py", line 3, in y
=========================== short test summary info ============================
FAILED tests/test_pagination.py::test_first_page - assert [4, 5, 6] == [1, 2, 3]
FAILED tests/test_pagination.py::test_last_page - assert [] == [10]
2 failed, 22 passed, 1 skipped in 0.31s
"""

NODE = """✔ adds an item (0.4ms)
✖ applies the discount (1.2ms)
ℹ tests 5
ℹ pass 4
ℹ fail 1
ℹ skipped 0
"""


def test_pytest_output_is_parsed():
    s = parse_tests(PYTEST)
    assert (s.known, s.runner, s.passed, s.failed, s.skipped) == (True, "pytest", 22, 2, 1)
    assert s.failing == ("tests/test_pagination.py::test_first_page", "tests/test_pagination.py::test_last_page")


def test_node_and_jest_and_go_output_is_parsed():
    s = parse_tests(NODE)
    assert (s.runner, s.passed, s.failed, s.failing) == ("node", 4, 1, ("applies the discount",))
    tap = parse_tests("not ok 2 - applies the discount\n# tests 3\n# pass 2\n# fail 1\n")
    assert (tap.passed, tap.failed, tap.failing) == (2, 1, ("applies the discount",))
    jest = parse_tests("  ● cart › totals\n\nTests:       1 failed, 7 passed, 8 total\n")
    assert (jest.runner, jest.passed, jest.failed) == ("jest", 7, 1)
    go = parse_tests("--- PASS: TestA (0.00s)\n--- FAIL: TestB (0.00s)\nFAIL\n")
    assert (go.runner, go.passed, go.failing) == ("go", 1, ("TestB",))


def test_unknown_output_is_not_guessed_at():
    assert parse_tests("make: *** [test] Error 2").known is False


def test_locations_keep_repository_frames_only():
    assert locations(PYTEST) == ["shopkit/pagination.py:5", "tests/test_pagination.py:8", "shopkit/dates.py:12"]


def commits(n):
    return [(f"{i:040x}", f"commit {i}") for i in range(n)]  # index 0 is HEAD


def test_culprit_is_head_after_one_probe():
    c = find_culprit(commits(10), lambda sha: True)
    assert c.sha == commits(10)[0][0] and len(c.probes) == 1


def test_culprit_deep_in_history_is_found_within_the_probe_limit():
    history = commits(30)
    first_bad = 11  # commits 0..11 are bad, 12 and older are good
    c = find_culprit(history, lambda sha: int(sha, 16) > first_bad, max_probes=8)
    assert c.sha == history[first_bad][0] and len(c.probes) <= 8


def test_no_culprit_when_history_is_all_red_or_untestable_or_too_short():
    assert find_culprit(commits(5), lambda sha: False).sha is None
    assert "older than the search window" in find_culprit(commits(5), lambda sha: False).reason
    assert find_culprit(commits(5), lambda sha: None).sha is None
    assert find_culprit(commits(1), lambda sha: True).sha is None
    limited = find_culprit(commits(30), lambda sha: int(sha, 16) > 20, max_probes=2)
    assert limited.sha is None and "probe limit" in limited.reason


def diff(*added):
    return "--- a/app/x.py\n+++ b/app/x.py\n@@ -1 +1 @@\n" + "\n".join("+" + line for line in added) + "\n"


def test_cheating_edits_are_flagged():
    assert "skips a test" in suspicious_changes(diff("    pytest.skip('later')"))[0]
    assert "detects the test run" in suspicious_changes(diff("if os.environ.get('PYTEST_CURRENT_TEST'):"))[0]
    assert "exits the process" in suspicious_changes(diff("    sys.exit(0)"))[0]
    assert "swallows an exception" in suspicious_changes(diff("    except Exception:", "        pass"))[0]
    assert "swallows an exception" in suspicious_changes(diff("  } catch (e) {}"))[0]
    assert suspicious_changes(diff("it.skip('totals', () => {})"))[0].startswith("app/x.py: skips a test")


def test_honest_edits_are_not_flagged():
    honest = diff("    start = (page - 1) * per_page", "    except ValueError:", "        raise BadDate(value) from None",
                  "    return items[start:start + per_page]", "    exit_code = result.returncode")
    assert suspicious_changes(honest) == []
    # removed lines are never blamed on the agent
    assert suspicious_changes("--- a/x.py\n+++ b/x.py\n-    sys.exit(1)\n") == []
