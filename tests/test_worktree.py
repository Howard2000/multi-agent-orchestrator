from pathlib import Path
import hashlib

import pytest

from orch.worktree import (
    ORCH_TMP, Snapshot, Worktree, WorktreeError, audit, changed_entries, changed_files, create_worktree,
    diff, diff_bytes, diff_files, export_patch, git, glob_match, in_place, open_worktree, remove_worktree,
    snapshot, commit_all, commit_tree, merge_detached,
)


def init_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty.gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    path = tmp_path / "repo"
    path.mkdir()
    git(["-c", "init.defaultBranch=main", "init"], path)
    git(["config", "user.name", "Worktree Test"], path)
    git(["config", "user.email", "worktree@example.invalid"], path)
    git(["config", "core.autocrlf", "false"], path)
    for name, content in {"first.txt": "original\n", "delete.txt": "delete me\n",
                          ".gitignore": "*.ignored\n"}.items():
        (path / name).write_bytes(content.encode("utf-8"))
    git(["add", "."], path)
    git(["commit", "-m", "base"], path)
    return path


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return init_repo(tmp_path, monkeypatch)


@pytest.fixture
def wt(repo: Path, tmp_path: Path) -> Worktree:
    return create_worktree(repo, tmp_path / "worktrees", "task", "HEAD")


def test_create_open_remove(wt: Worktree, tmp_path: Path) -> None:
    assert wt.path == tmp_path / "worktrees" / "task"
    assert wt.branch == "orch/task"
    assert wt.base_commit == git(["rev-parse", "HEAD"], wt.repo).strip()
    assert wt.isolated
    assert (wt.path / "first.txt").read_text(encoding="utf-8") == "original\n"
    assert open_worktree(wt.repo, wt.path, wt.branch, wt.base_commit) == wt
    with pytest.raises(WorktreeError, match="already exists"):
        create_worktree(wt.repo, wt.path.parent, "task", "HEAD")
    with pytest.raises(WorktreeError, match="stderr:"):
        create_worktree(wt.repo, tmp_path / "other-root", "task", "HEAD")
    (wt.path / "untracked.txt").write_text("dirty", encoding="utf-8")
    remove_worktree(wt)
    assert not wt.path.exists()
    assert git(["branch", "--list", "orch/task"], wt.repo).strip()


def test_remove_keeps_branch(wt: Worktree) -> None:
    remove_worktree(wt)
    assert "orch/task" in git(["branch", "--list", "orch/task"], wt.repo)


def test_remove_refuses_main_repository(repo: Path) -> None:
    wt = in_place(repo)
    wt.isolated = True
    with pytest.raises(WorktreeError, match="refusing to remove the main repository"):
        remove_worktree(wt)
    assert (repo / ".git").is_dir()


@pytest.mark.parametrize("mode", ["temp", "whole", "failure", "no_sandbox"])
def test_sandbox_removal(wt: Worktree, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    from orch import worktree as module

    temporary = wt.path / ORCH_TMP
    temporary.mkdir()
    blocked = temporary / "owner-only"
    blocked.mkdir()
    calls: list[tuple[Path, Path]] = []
    git_calls: list[list[str]] = []
    real_git, real_remove = module.git, module.shutil.rmtree

    def fake_git(args: list[str], cwd: Path, **kwargs: object) -> str:
        git_calls.append(args)
        if args[:2] == ["worktree", "remove"]:
            raise WorktreeError("git removal failed")
        return real_git(args, cwd, **kwargs)

    def remove(path: Path) -> None:
        if mode == "temp" and calls:
            real_remove(path)
        else:
            raise PermissionError(13, "Access denied", str(blocked))

    def sandbox_delete(target: Path, cwd: Path) -> bool:
        calls.append((target, cwd))
        if mode == "whole" and target == wt.path:
            real_remove(target)
            return True
        return mode == "temp"

    monkeypatch.setattr(module, "git", fake_git)
    monkeypatch.setattr(module.shutil, "rmtree", remove)
    callback = None if mode == "no_sandbox" else sandbox_delete
    if mode in {"failure", "no_sandbox"}:
        with pytest.raises(WorktreeError) as error:
            remove_worktree(wt, sandbox_delete=callback)
        assert str(wt.path) in str(error.value) and str(blocked) in str(error.value)
    else:
        remove_worktree(wt, sandbox_delete=callback)
        assert not wt.path.exists()
        assert ["worktree", "prune"] in git_calls
    expected = [] if mode == "no_sandbox" else [(temporary, wt.path)]
    if mode in {"whole", "failure"}:
        expected.append((wt.path, wt.path.parent))
    assert calls == expected
    assert real_git(["branch", "--list", wt.branch], wt.repo)


def test_snapshot(wt: Worktree) -> None:
    assert snapshot(wt).files == {}
    (wt.path / "first.txt").write_bytes(b"modified\n")
    (wt.path / "delete.txt").unlink()
    nested = wt.path / "nested" / "中文 file.txt"
    nested.parent.mkdir()
    nested.write_bytes(b"new\n")
    (wt.path / "skip.ignored").write_bytes(b"ignored")
    (wt.path / "staged.txt").write_bytes(b"staged")
    git(["add", "staged.txt"], wt.path)
    expected = {"delete.txt": None, "first.txt": hashlib.sha256(b"modified\n").hexdigest(),
                "nested/中文 file.txt": hashlib.sha256(b"new\n").hexdigest(),
                "staged.txt": hashlib.sha256(b"staged").hexdigest()}
    assert snapshot(wt).files == expected
    assert changed_files(wt) == sorted(expected)


def test_changed_entries_keeps_both_sides_of_rename(wt: Worktree) -> None:
    git(["mv", "first.txt", "demo file.txt"], wt.path)
    git(["commit", "-m", "rename"], wt.path)
    entries = changed_entries(wt.path, wt.base_commit, "HEAD")
    assert set(entries) == {"first.txt", "demo file.txt"}
    assert entries["first.txt"].endswith(" D") and entries["demo file.txt"].endswith(" A")
    assert not changed_entries(wt.path, "HEAD", "HEAD")


def test_temp_excluded_even_when_tracked(wt: Worktree) -> None:
    before = snapshot(wt)
    temporary = wt.path / ORCH_TMP / "nested"
    temporary.mkdir(parents=True)
    (temporary / "tracked.txt").write_text("tracked", encoding="utf-8")
    git(["add", ORCH_TMP], wt.path)
    (temporary / "untracked.txt").write_text("untracked", encoding="utf-8")
    (wt.path / "visible.txt").write_text("visible", encoding="utf-8")
    after = snapshot(wt)
    assert changed_files(wt) == ["visible.txt"]
    result = audit(before, after, [ORCH_TMP + "/**"], 1)
    assert result.ok and result.round_changed == ["visible.txt"]
    assert ORCH_TMP not in diff(wt)
    assert ORCH_TMP not in diff(wt, stat=True)


def test_audit_rounds_and_commit(wt: Worktree) -> None:
    clean = snapshot(wt)
    assert audit(clean, clean, ["**/*.sln"], 0).ok
    (wt.path / "first.txt").write_bytes(b"round one\n")
    before = snapshot(wt)
    (wt.path / "project.sln").write_bytes(b"forbidden\n")
    git(["add", "."], wt.path)
    git(["commit", "-m", "agent commit"], wt.path)
    after = snapshot(wt)
    result = audit(before, after, ["**/*.sln"], 1)
    assert result.head_moved
    assert result.changed == ["first.txt", "project.sln"]
    assert result.round_changed == ["project.sln"]
    assert result.forbidden == ["project.sln"]
    assert result.too_many and not result.ok
    assert len(result.violations) == 3
    (wt.path / "first.txt").write_bytes(b"original\n")
    reverted = audit(after, snapshot(wt), [], 10)
    assert reverted.round_changed == ["first.txt"]
    assert reverted.changed == ["project.sln"]
    assert reverted.ok


def test_audit_deleted_and_absent_are_different() -> None:
    before = Snapshot("head", {"gone": None, "same": "hash"})
    after = Snapshot("head", {"new-deletion": None, "same": "hash"})
    result = audit(before, after, [], 2)
    assert result.round_changed == ["gone", "new-deletion"]
    assert result.ok and not result.too_many


def test_audit_ignores_validation_outputs() -> None:
    before = Snapshot("head", {"modified": "old", "removed": "hash", "deleted": "hash",
                               "same": "hash"})
    after = Snapshot("head", {"modified": "new", "added": "hash", "deleted": None,
                              "same": "hash", "worker.py": "new"})
    ignore = {"modified", "removed", "deleted", "same", "added", "absent"}
    result = audit(before, after, ["modified", "added", "deleted"], 1, ignore=ignore)
    assert result.changed == result.round_changed == ["worker.py"]
    assert result.forbidden == result.violations == []
    assert not result.too_many and result.ok
    assert result.ignored == ["added", "deleted", "modified", "removed", "same"]
    default = audit(before, after, ["added"], 1)
    assert default.ignored == []
    assert default.too_many and default.forbidden == ["added"]
    assert audit(before, Snapshot("new-head", after.files), [], 1, ignore).head_moved


@pytest.mark.parametrize("path,pattern,expected", [
    ("a.sln", "**/*.sln", True), ("x/y/a.sln", "**/*.sln", True),
    ("A.SLN", "**/*.sln", True), ("a.sln.bak", "**/*.sln", False),
    ("Code/Lib/a", "Code/Lib/**", True), ("code/lib/x/y", "Code/Lib/**", True),
    ("Code/Library/a", "Code/Lib/**", False),
    ("a.props", "*.props", True), ("x/a.props", "*.props", False),
    ("a1.txt", "a?.txt", True), ("a12.txt", "a?.txt", False),
    ("a/.txt", "a?.txt", False), ("a/b", "a/**/b", True),
    ("a/x/y/b", "a/**/b", True), ("x/[a]", "x/[a]", True),
])
def test_glob_match(path: str, pattern: str, expected: bool) -> None:
    assert glob_match(path, pattern) is expected


def test_diff_export_and_index(wt: Worktree, tmp_path: Path) -> None:
    (wt.path / "first.txt").write_bytes(b"staged version\n")
    git(["add", "first.txt"], wt.path)
    (wt.path / "first.txt").write_bytes(b"working version\n")
    nested = wt.path / "目录" / "new file.txt"
    nested.parent.mkdir()
    nested.write_bytes(b"untracked content\n")
    (wt.path / "binary.bin").write_bytes(b"\0\xff\x01")
    status = git(["status", "--porcelain=v1", "-z"], wt.path)
    index = git(["ls-files", "--stage", "-z"], wt.path)
    entries = diff_files(wt)
    assert len(entries) == 3 and all(entry.startswith(b"diff --git ") for entry in entries)
    assert b"GIT binary patch" in entries[1]
    assert b"".join(entries) == diff_bytes(wt)
    patch = diff(wt)
    assert "+working version" in patch and "+untracked content" in patch
    assert "new file mode" in patch and "目录/new file.txt" in patch
    assert "GIT binary patch" in patch
    summary = diff(wt, stat=True)
    assert "first.txt" in summary and "new file.txt" in summary
    assert "insertion" in summary
    target = tmp_path / "changes.patch"
    assert export_patch(wt, target) == target
    assert target.read_bytes() == patch.encode("utf-8")
    assert git(["status", "--porcelain=v1", "-z"], wt.path) == status
    assert git(["ls-files", "--stage", "-z"], wt.path) == index
    # Exported diffs can be applied to a fresh checkout, including binary/untracked files.
    other = create_worktree(wt.repo, tmp_path / "worktrees", "apply", wt.base_commit)
    git(["apply", str(target)], other.path)
    assert (other.path / "目录" / "new file.txt").read_bytes() == nested.read_bytes()
    assert (other.path / "binary.bin").read_bytes() == b"\0\xff\x01"


def test_in_place(repo: Path) -> None:
    wt = in_place(repo)
    assert wt.path == repo and wt.repo == repo and wt.branch == "main"
    assert not wt.isolated
    assert wt.base_commit == git(["rev-parse", "HEAD"], repo).strip()
    (repo / "first.txt").write_bytes(b"in place\n")
    assert changed_files(wt) == ["first.txt"]
    remove_worktree(wt)
    assert repo.exists() and git(["branch", "--show-current"], repo).strip() == "main"


def test_git_error(repo: Path) -> None:
    with pytest.raises(WorktreeError, match=r"git(?:\.exe)?'.*stderr:"):
        git(["rev-parse", "--verify", "missing-ref"], repo)
    assert git(["rev-parse", "--verify", "missing-ref"], repo, check=False) == ""


def test_diff_handles_gbk_content(tmp_path):
    import subprocess
    from orch import worktree as w

    repo = tmp_path / "gbk"
    repo.mkdir()
    def run(*a: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)
    run("-c", "init.defaultBranch=main", "init")
    run("config", "user.name", "t")
    run("config", "user.email", "t@t")
    (repo / "a.cpp").write_bytes("// 旧注释\n".encode("gbk"))
    run("add", ".")
    run("commit", "-m", "init")
    wt = w.in_place(repo)
    (repo / "a.cpp").write_bytes("// 新注释\n".encode("gbk"))
    (repo / "b.cpp").write_bytes("// 新文件\n".encode("gbk"))
    assert "a.cpp" in w.diff(wt) and "b.cpp" in w.diff(wt)
    patch = w.export_patch(wt, tmp_path / "out.patch")
    assert "新注释".encode("gbk") in patch.read_bytes()


def test_diff_exclude_drops_tracked_and_untracked(tmp_path):
    import subprocess
    from orch import worktree as w

    repo = tmp_path / "ex"
    repo.mkdir()
    def run(*a: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)
    run("-c", "init.defaultBranch=main", "init")
    run("config", "user.name", "t")
    run("config", "user.email", "t@t")
    (repo / "keep.txt").write_text("a\n", encoding="utf-8")
    (repo / "gen.txt").write_text("a\n", encoding="utf-8")
    run("add", ".")
    run("commit", "-m", "init")
    wt = w.in_place(repo)
    (repo / "keep.txt").write_text("b\n", encoding="utf-8")
    (repo / "gen.txt").write_text("b\n", encoding="utf-8")
    (repo / "out").mkdir()
    (repo / "out" / "x.bin").write_bytes(b"\x00\x01")
    text = w.diff(wt, exclude={"gen.txt", "out/x.bin"})
    assert "keep.txt" in text and "gen.txt" not in text and "x.bin" not in text
    assert "x.bin" in w.diff(wt)



def test_artifact_globs(wt: Worktree) -> None:
    before = snapshot(wt)
    (wt.path / "first.txt").write_text("changed", encoding="utf-8")
    (wt.path / "delete.txt").unlink()
    (wt.path / "x64").mkdir()
    (wt.path / "x64" / "output.bin").write_bytes(b"artifact")
    (wt.path / "root.OBJ").write_bytes(b"artifact")
    patterns = ["**/x64/**", "**/*.obj", "delete.*"]
    result = audit(before, snapshot(wt), ["**/*.obj", "x64/**"], 1, artifact_paths=patterns)
    assert result.ok and result.changed == result.round_changed == ["first.txt"]
    assert result.ignored == ["delete.txt", "root.OBJ", "x64/output.bin"]
    for stat in (False, True):
        text = diff(wt, stat=stat, artifact_paths=patterns)
        assert "first.txt" in text
        assert all(name not in text for name in ("delete.txt", "root.OBJ", "output.bin"))
    restored = audit(snapshot(wt), before, [], 1, artifact_paths=patterns)
    assert restored.round_changed == ["first.txt"]
    assert restored.ignored == result.ignored


def test_commit_worker_changes(wt: Worktree) -> None:
    from orch.worktree import _git_bytes

    contents = {"中文 space.txt": b"new\r\n", "bom.txt": b"\xef\xbb\xbfhello\n"}
    for name, data in contents.items():
        (wt.path / name).write_bytes(data)
    (wt.path / "delete.txt").unlink()
    (wt.path / "first.txt").write_bytes(b"validation\n")
    (wt.path / "output.OBJ").write_bytes(b"artifact")
    (wt.path / ORCH_TMP).mkdir()
    (wt.path / ORCH_TMP / "temp.txt").write_bytes(b"temporary")
    git(["add", "-A"], wt.path)
    sha = commit_all(wt, "worker", exclude={"first.txt"}, exclude_globs=["**/*.obj"],
                     author="Human <human@example.invalid>")
    names = git(["diff-tree", "--no-commit-id", "--name-only", "-r", sha], wt.path).splitlines()
    assert set(names) == {*contents, "delete.txt"}
    for name, data in contents.items():
        assert _git_bytes(["show", f"{sha}:{name}"], wt.path, {0}) == data
        assert (wt.path / name).read_bytes() == data
    assert git(["show", "-s", "--format=%an", sha], wt.path).strip() == "Human"


def test_commit_tree_preserves_index_and_files(wt: Worktree) -> None:
    root = wt.path
    git(["config", "core.autocrlf", "true"], root)
    git(["mv", "first.txt", "renamed file.txt"], root)
    (root / "delete.txt").unlink()
    (root / ".gitignore").write_bytes(b"staged\n")
    (root / "output.OBJ").write_bytes(b"artifact")
    git(["add", "-A"], root)
    (root / ".gitignore").write_bytes(b"*.ignored\r\n*.log\r\n")
    (root / "new file.txt").write_bytes(b"first\r\nsecond\r\n")
    (root / "validation.txt").write_bytes(b"output")
    index = Path(git(["rev-parse", "--absolute-git-dir"], root).strip()) / "index"
    staged = index.read_bytes()
    files = {p: p.read_bytes() for p in root.iterdir() if p.is_file()}
    tree = commit_tree(wt, exclude={"validation.txt"}, exclude_globs=["**/*.obj"])
    assert index.read_bytes() == staged
    assert {p: p.read_bytes() for p in root.iterdir() if p.is_file()} == files
    commit = commit_all(wt, "worker", exclude={"validation.txt"}, exclude_globs=["**/*.obj"])
    assert tree == git(["rev-parse", f"{commit}^{{tree}}"], root).strip()
    assert set(git(["ls-tree", "--name-only", tree], root).splitlines()) == {
        ".gitignore", "renamed file.txt", "new file.txt",
    }


def test_commit_empty_and_chunks(wt: Worktree) -> None:
    with pytest.raises(WorktreeError, match="nothing to commit"):
        commit_all(wt, "empty", exclude=set(), exclude_globs=[])
    for i in range(205):
        (wt.path / f"new {i}.txt").write_bytes(b"new\n")
    sha = commit_all(wt, "many", exclude=set(), exclude_globs=[])
    assert len(git(["diff-tree", "--no-commit-id", "--name-only", "-r", sha], wt.path).splitlines()) == 205


@pytest.mark.parametrize("method", ["merge-commit", "squash", "ff-only", "rebase"])
def test_detached_result(wt: Worktree, method: str) -> None:
    (wt.path / "first.txt").write_bytes(b"demo")
    commit = commit_all(wt, "demo", exclude=set(), exclude_globs=[])
    if method == "rebase":
        git(["commit", "--allow-empty", "-m", "advance"], wt.repo)
    pre = git(["rev-parse", "main"], wt.repo).strip()
    result = merge_detached(wt.repo, pre, commit, method=method, message="task")
    assert not git(["branch", "--show-current"], wt.repo)
    assert git(["rev-parse", "main"], wt.repo).strip() == pre
    assert git(["rev-parse", wt.branch], wt.repo).strip() == commit
    assert git(["rev-parse", "HEAD"], wt.repo).strip() == result
    assert git(["show", "HEAD:first.txt"], wt.repo) == "demo"
    git(["merge-base", "--is-ancestor", pre, result], wt.repo)


def test_detached_ff_refuses_divergence(wt: Worktree) -> None:
    (wt.path / "first.txt").write_bytes(b"demo")
    commit = commit_all(wt, "demo", exclude=set(), exclude_globs=[])
    git(["commit", "--allow-empty", "-m", "advance"], wt.repo)
    pre = git(["rev-parse", "main"], wt.repo).strip()
    with pytest.raises(WorktreeError, match="new commits"):
        merge_detached(wt.repo, pre, commit, method="ff-only", message="task")
    assert git(["rev-parse", "main"], wt.repo).strip() == pre
