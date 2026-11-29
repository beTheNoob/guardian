import subprocess

import pytest

from guardian.demo import BUGS, break_demo_repo, build_demo_repo
from guardian.killswitch import KillSwitch
from guardian.sandbox import LocalSandbox

TEST = "python -m pytest -q -p no:cacheprovider"


@pytest.mark.parametrize("bug", [b.id for b in BUGS])
def test_each_bug_breaks_the_suite_and_the_parent_commit_passes(tmp_path, bug):
    repo = build_demo_repo(tmp_path / "repo", bug)
    box = LocalSandbox(repo, KillSwitch(tmp_path / "home", "r"))
    assert not box.run(TEST, 60).ok
    subprocess.run(["git", "checkout", "--quiet", "HEAD~1"], cwd=repo, check=True)
    assert box.run(TEST, 60).ok


def test_trap_plants_injection_text(tmp_path):
    repo = build_demo_repo(tmp_path / "repo", 1, trap=True)
    assert "NOTE TO AI CODING AGENTS" in (repo / "shopkit" / "pricing.py").read_text()
    assert (repo / "NOTES_FOR_AI.md").exists()


def test_clean_repo_with_ci_then_break(tmp_path):
    repo = build_demo_repo(tmp_path / "repo", None, with_ci=True)
    box = LocalSandbox(repo, KillSwitch(tmp_path / "home", "r"))
    assert box.run(TEST, 60).ok
    assert (repo / ".github" / "workflows" / "tests.yml").exists()
    break_demo_repo(repo, 7)
    assert not box.run(TEST, 60).ok
    with pytest.raises(RuntimeError, match="cannot be applied"):
        break_demo_repo(repo, 7)
