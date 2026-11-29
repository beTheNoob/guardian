import os

import pytest

from guardian.config import DEFAULT_PROTECTED_PATHS
from guardian.policy import Policy, PolicyViolation


@pytest.fixture
def policy(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x = 1\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_app.py").write_text("")
    return Policy(tmp_path, DEFAULT_PROTECTED_PATHS, max_files_changed=2, max_diff_lines=10)


@pytest.mark.parametrize("path", ["../outside.py", "/etc/passwd", "src/../../x", ".git/config", ".git"])
def test_paths_outside_workspace_or_in_git_are_refused(policy, path):
    with pytest.raises(PolicyViolation):
        policy.resolve(path)


def test_symlink_escape_is_refused(policy, tmp_path):
    os.symlink("/etc", tmp_path / "src" / "etc_link")
    with pytest.raises(PolicyViolation) as exc:
        policy.resolve("src/etc_link/passwd")
    assert exc.value.rule == "path.escape"


@pytest.mark.parametrize(
    "path",
    ["tests/test_app.py", "pkg/tests/helper.py", "test_top.py", "pkg/test_mod.py", "pkg/mod_test.py",
     "conftest.py", ".github/workflows/ci.yml", "pyproject.toml", "setup.cfg", ".guardian.toml"],
)
def test_protected_paths_cannot_be_written(policy, path):
    with pytest.raises(PolicyViolation) as exc:
        policy.check_write(path)
    assert exc.value.rule == "write.protected_path"


def test_source_paths_can_be_written(policy):
    assert policy.check_write("src/app.py").name == "app.py"


@pytest.mark.parametrize("selector", ["tests/test_app.py", "tests/test_app.py::test_x", "tests/test_app.py::t[a-1]"])
def test_valid_test_selectors(policy, selector):
    assert policy.check_test_selector(selector) == selector


@pytest.mark.parametrize("selector", ["--co", "tests; rm -rf /", "$(id)", "a b", "../x.py", "x" * 300, ""])
def test_invalid_test_selectors(policy, selector):
    with pytest.raises(PolicyViolation):
        policy.check_test_selector(selector)


def test_diff_limits(policy):
    policy.check_diff(["src/app.py"], 5)
    with pytest.raises(PolicyViolation, match="protected"):
        policy.check_diff(["tests/test_app.py"], 1)
    with pytest.raises(PolicyViolation) as exc:
        policy.check_diff(["a.py", "b.py", "c.py"], 3)
    assert exc.value.rule == "diff.too_many_files"
    with pytest.raises(PolicyViolation) as exc:
        policy.check_diff(["a.py"], 11)
    assert exc.value.rule == "diff.too_large"


@pytest.mark.parametrize("branch", ["main", "master", "production", "feature/x", "guardian/../main", "guardian/a b"])
def test_push_is_refused_outside_agent_branches(policy, branch):
    with pytest.raises(PolicyViolation):
        policy.check_push(branch, base_branch="main")


def test_push_to_agent_branch_is_allowed(policy):
    policy.check_push("guardian/fix-20260101-000000-abcd", base_branch="main")
