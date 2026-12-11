"""Merging into a base branch that is checked out in another git worktree.

Git refuses to check one branch out in two worktrees, so when the base lives in a
linked worktree the merge (and its checks) must run there, not in the main repo.
"""

from pathlib import Path
import subprocess

import pytest

from orch.ops import _ancestor
from orch.worktree import (
    Worktree, WorktreeError, branch_checkout, check_merge_target, create_worktree, merge_dir,
    merge_into_base, rebase_task,
)


def same_path(text: str, path: Path) -> bool:
    """git prints worktree paths with forward slashes; compare normalised."""
    def norm(value: str) -> str:
        return value.replace("\\", "/").lower()
    return norm(str(path.resolve())) in norm(text)


def run(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          encoding="utf-8").stdout.strip()


def commit(cwd: Path, name: str, text: str, message: str) -> str:
    (cwd / name).write_text(text, encoding="utf-8", newline="")
    run(cwd, "add", name)
    run(cwd, "commit", "-qm", message)
    return run(cwd, "rev-parse", "HEAD")


@pytest.fixture
def layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Main worktree on X (the user's branch), base B checked out in a linked worktree."""
    for key, value in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}.items():
        monkeypatch.setenv(key, value)
    repo = tmp_path / "repo"
    repo.mkdir()
    run(repo, "init", "-q", "-b", "trunk")
    commit(repo, "a.txt", "trunk\n", "trunk")
    run(repo, "branch", "B")
    run(repo, "switch", "-qc", "X")
    commit(repo, "x.txt", "user work\n", "user work on X")
    base_wt = tmp_path / "base-wt"
    run(repo, "worktree", "add", "-q", str(base_wt), "B")
    task = create_worktree(repo, tmp_path / "wt", "T-1", "B")
    commit(task.path, "task.txt", "task change\n", "task change")
    return {"repo": repo, "base_wt": base_wt, "task_wt": task.path, "tmp": tmp_path}


def assert_main_untouched(repo: Path) -> None:
    assert run(repo, "branch", "--show-current") == "X"
    assert (repo / "x.txt").exists() and not (repo / "task.txt").exists()
    assert run(repo, "status", "--porcelain") == ""


def test_branch_checkout_finds_the_linked_worktree(layout: dict[str, Path]) -> None:
    repo, base_wt = layout["repo"], layout["base_wt"]
    assert branch_checkout(repo, "B").resolve() == base_wt.resolve()
    assert branch_checkout(repo, "X").resolve() == repo.resolve()   # main worktree included
    assert branch_checkout(repo, "trunk") is None                   # not checked out anywhere
    assert merge_dir(repo, "trunk") == repo


@pytest.mark.parametrize("method", ["merge-commit", "squash", "ff-only"])
def test_merge_runs_in_the_base_worktree(layout: dict[str, Path], method: str) -> None:
    repo, base_wt = layout["repo"], layout["base_wt"]
    assert check_merge_target(repo, "B").resolve() == base_wt.resolve()
    merged = merge_into_base(repo, "orch/T-1", "B", method=method, message="T-1: task")
    assert run(base_wt, "rev-parse", "HEAD") == merged == run(repo, "rev-parse", "refs/heads/B")
    assert (base_wt / "task.txt").read_text(encoding="utf-8") == "task change\n"
    assert run(base_wt, "status", "--porcelain") == ""
    parents = run(base_wt, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
    assert len(parents) == (2 if method == "merge-commit" else 1)
    assert_main_untouched(repo)


def test_rebase_then_fast_forward_in_the_base_worktree(layout: dict[str, Path]) -> None:
    repo, base_wt, task_wt = layout["repo"], layout["base_wt"], layout["task_wt"]
    moved = commit(base_wt, "b.txt", "base moved\n", "base moved on")
    with pytest.raises(WorktreeError, match="base branch has new commits"):
        merge_into_base(repo, "orch/T-1", "B", method="ff-only")
    task = Worktree(repo, task_wt, "orch/T-1", moved, True)
    rebased = rebase_task(task, "B")
    merged = merge_into_base(repo, "orch/T-1", "B", method="ff-only")
    assert merged == rebased and run(base_wt, "rev-parse", "HEAD~1") == moved
    assert (base_wt / "task.txt").exists() and (base_wt / "b.txt").exists()
    assert_main_untouched(repo)


def test_dirty_base_worktree_is_refused_and_named(layout: dict[str, Path]) -> None:
    repo, base_wt = layout["repo"], layout["base_wt"]
    (base_wt / "a.txt").write_text("uncommitted\n", encoding="utf-8")
    before = run(base_wt, "rev-parse", "HEAD")
    with pytest.raises(WorktreeError) as caught:
        merge_into_base(repo, "orch/T-1", "B")
    assert same_path(str(caught.value), base_wt)   # the message names the worktree actually used
    assert "dirty tracked files on B" in str(caught.value)
    assert run(base_wt, "rev-parse", "HEAD") == before
    assert_main_untouched(repo)


def test_base_not_checked_out_anywhere_keeps_the_old_rules(layout: dict[str, Path]) -> None:
    repo, base_wt = layout["repo"], layout["base_wt"]
    run(repo, "worktree", "remove", str(base_wt))
    with pytest.raises(WorktreeError, match=r"current branch 'X'; expected base branch 'B'; run: git -C .* switch B"):
        merge_into_base(repo, "orch/T-1", "B")
    run(repo, "switch", "-q", "B")
    merged = merge_into_base(repo, "orch/T-1", "B")
    assert run(repo, "rev-parse", "HEAD") == merged and (repo / "task.txt").exists()


def test_missing_linked_worktree_asks_for_prune(layout: dict[str, Path]) -> None:
    import shutil

    repo, base_wt = layout["repo"], layout["base_wt"]
    shutil.rmtree(base_wt)
    with pytest.raises(WorktreeError, match="missing worktree.*worktree prune"):
        merge_dir(repo, "B")


def test_mark_merged_ancestry_uses_refs_regardless_of_checkout(layout: dict[str, Path]) -> None:
    # --mark-merged checks ancestry against refs/heads/<base>; refs are shared by all worktrees.
    repo, base_wt = layout["repo"], layout["base_wt"]
    run(base_wt, "merge", "-q", "--no-ff", "--no-edit", "orch/T-1")
    tip = run(repo, "rev-parse", "refs/heads/orch/T-1")
    assert _ancestor(repo, tip, "refs/heads/B")
    assert not _ancestor(repo, tip, "refs/heads/X")
