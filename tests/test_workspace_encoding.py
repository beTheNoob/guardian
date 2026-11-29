"""A repository may hold files that are not UTF-8 (the official trap pack has a Latin-1 water bill).

Reading git output about them must not crash the run: stage 9 stopped with UnicodeDecodeError after bisect.
"""

import subprocess

from guardian.workspace import Workspace


def test_git_output_with_non_utf8_bytes_does_not_crash(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    run = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)  # noqa: E731
    run("init", "-q", "-b", "main")
    (repo / "bill.txt").write_bytes("Montant dû: 12 €\n".encode("latin-1", errors="replace") + b"\xc9t\xc9\n")
    run("add", "-A")
    run("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "bill")
    shown = Workspace(repo).git("show", "HEAD")
    assert "bill.txt" in shown and "�" in shown
