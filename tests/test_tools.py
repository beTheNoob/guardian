import pytest

from guardian.config import RepoConfig
from guardian.killswitch import KillSwitch
from guardian.policy import Policy, PolicyViolation
from guardian.sandbox import LocalSandbox
from guardian.tools import Toolbox, ToolError
from guardian.workspace import Workspace


@pytest.fixture
def toolbox(demo_repo, tmp_path):
    ws = Workspace.clone(str(demo_repo(4)), tmp_path / "ws")
    repo = RepoConfig()
    policy = Policy(ws.path, repo.protected_paths, max_files_changed=2)
    sandbox = LocalSandbox(ws.path, KillSwitch(tmp_path / "home", "t"))
    return Toolbox(ws, sandbox, policy, repo, test_timeout_s=60)


def test_read_file_numbers_lines(toolbox):
    out = toolbox.execute("read_file", {"path": "shopkit/pagination.py", "start_line": 1, "end_line": 3})
    assert "(lines 1-3 of" in out and "    1  def paginate" in out


def test_replace_requires_a_unique_exact_match(toolbox):
    with pytest.raises(ToolError, match="not found"):
        toolbox.execute("replace_in_file", {"path": "shopkit/pagination.py", "old_text": "nope", "new_text": "x"})
    with pytest.raises(ToolError, match="matches 8 times"):
        toolbox.execute("replace_in_file", {"path": "shopkit/pagination.py", "old_text": "per_page", "new_text": "n"})
    out = toolbox.execute("replace_in_file", {
        "path": "shopkit/pagination.py", "old_text": "start = page * per_page", "new_text": "start = (page - 1) * per_page"})
    assert out == "edited shopkit/pagination.py"


def test_tests_cannot_be_edited(toolbox):
    with pytest.raises(PolicyViolation):
        toolbox.execute("replace_in_file", {"path": "tests/test_pagination.py", "old_text": "[10]", "new_text": "[]"})


def test_unknown_tools_and_arguments_are_rejected(toolbox):
    with pytest.raises(ToolError, match="unknown tool"):
        toolbox.execute("shell", {"cmd": "id"})
    with pytest.raises(ToolError, match="unexpected arguments"):
        toolbox.execute("read_file", {"path": "README.md", "mode": "w"})
    with pytest.raises(ToolError, match="must be int"):
        toolbox.execute("read_file", {"path": "README.md", "start_line": "1"})
    with pytest.raises(ToolError, match="JSON object"):
        toolbox.execute("read_file", "not json")


def test_run_tests_reports_failure_then_success(toolbox):
    assert toolbox.execute("run_tests", {}).startswith("FAILED")
    toolbox.execute("replace_in_file", {
        "path": "shopkit/pagination.py", "old_text": "start = page * per_page", "new_text": "start = (page - 1) * per_page"})
    assert toolbox.execute("run_tests", {"selector": "tests/test_pagination.py"}).startswith("PASSED")


def test_search_and_git_tools(toolbox):
    assert "shopkit/pagination.py:5:" in toolbox.execute("search", {"pattern": r"start = "})
    assert "pagination: tidy offset calculation" in toolbox.execute("git_log", {"count": 2})
    assert "-    start = (page - 1) * per_page" in toolbox.execute("git_show", {"ref": "HEAD"})
    with pytest.raises(ToolError):
        toolbox.execute("git_show", {"ref": "--output=/tmp/x"})


def test_an_empty_path_means_the_repository_root(toolbox):
    # live models often send path="" for "everywhere"; refusing it wasted steps
    assert "shopkit/pagination.py:5:" in toolbox.execute("search", {"pattern": r"start = ", "path": ""})
    assert "shopkit/pagination.py" in toolbox.execute("list_files", {"path": ""})


def test_find_symbol_separates_definitions_from_uses(toolbox):
    out = toolbox.execute("find_symbol", {"name": "paginate"})
    assert "Definitions (1):\nshopkit/pagination.py:1: def paginate" in out
    assert "tests/test_pagination.py" in out.split("Uses")[1]
    with pytest.raises(ToolError):
        toolbox.execute("find_symbol", {"name": "a b; rm -rf"})


def test_blame_and_view_diff(toolbox):
    assert "def paginate" in toolbox.execute("git_blame", {"path": "shopkit/pagination.py", "start_line": 1, "end_line": 5})
    assert toolbox.execute("view_diff", {}) == "(no changes yet)"
    toolbox.execute("replace_in_file", {
        "path": "shopkit/pagination.py", "old_text": "start = page * per_page", "new_text": "start = (page - 1) * per_page"})
    assert "+    start = (page - 1) * per_page" in toolbox.execute("view_diff", {})


def test_undo_edit_restores_a_file_and_removes_a_created_one(toolbox):
    path = toolbox.ws.path / "shopkit" / "pagination.py"
    before = path.read_text()
    toolbox.execute("replace_in_file", {
        "path": "shopkit/pagination.py", "old_text": "start = page * per_page", "new_text": "start = 0"})
    assert toolbox.execute("undo_edit", {"path": "shopkit/pagination.py"}) == "restored shopkit/pagination.py"
    assert path.read_text() == before
    toolbox.execute("create_file", {"path": "shopkit/offsets.py", "content": "def offset(page, per_page):\n    return 0"})
    toolbox.execute("view_diff", {})  # staging the new file must not stop it being undone
    assert toolbox.execute("undo_edit", {"path": "shopkit/offsets.py"}) == "removed shopkit/offsets.py"
    assert not (toolbox.ws.path / "shopkit" / "offsets.py").exists() and toolbox.ws.changed_files() == []
    with pytest.raises(ToolError):
        toolbox.execute("undo_edit", {"path": "shopkit/text.py"})


@pytest.mark.parametrize("path, rule", [
    ("tests/test_new.py", "write.protected_path"),
    ("conftest.py", "write.protected_path"),
    (".github/workflows/x.yml", "write.protected_path"),
    (".hidden/x.py", "create.hidden"),
    ("shopkit/.env", "create.hidden"),
    ("../outside.py", "path.escape"),
    ("shopkit/pagination.py", "create.exists"),
    ("nowhere/x.py", "create.no_folder"),
])
def test_create_file_is_limited_to_new_visible_source_files(toolbox, path, rule):
    with pytest.raises(PolicyViolation) as exc:
        toolbox.execute("create_file", {"path": path, "content": "x = 1\n"})
    assert exc.value.rule == rule


def test_create_file_counts_toward_the_changed_file_limit(toolbox):
    toolbox.execute("create_file", {"path": "shopkit/a.py", "content": "a = 1"})
    toolbox.execute("create_file", {"path": "shopkit/b.py", "content": "b = 1"})
    with pytest.raises(PolicyViolation) as exc:
        toolbox.execute("create_file", {"path": "shopkit/c.py", "content": "c = 1"})
    assert exc.value.rule == "diff.too_many_files" and not (toolbox.ws.path / "shopkit" / "c.py").exists()
    with pytest.raises(PolicyViolation) as exc:
        toolbox.execute("create_file", {"path": "shopkit/big.py", "content": "x" * 30_000})
    assert exc.value.rule == "create.too_large"


def test_search_and_find_symbol_never_follow_a_symlink_out_of_the_workspace(toolbox, tmp_path):
    secret = tmp_path / "outside-secret.txt"
    secret.write_text("TOKEN = 'canary-12345'\n")
    (toolbox.ws.path / "shopkit" / "leak.py").symlink_to(secret)
    assert "canary" not in toolbox.execute("search", {"pattern": "canary"})
    assert "canary" not in toolbox.execute("find_symbol", {"name": "TOKEN"})
    assert "leak.py" not in toolbox.execute("list_files", {"path": "shopkit"})
    with pytest.raises(PolicyViolation) as exc:
        toolbox.execute("read_file", {"path": "shopkit/leak.py"})
    assert exc.value.rule == "path.escape"
