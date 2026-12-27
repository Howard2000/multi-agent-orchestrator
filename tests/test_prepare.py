import json
from pathlib import Path

import pytest

from orch import prepare, runner
from orch.config import PrepareSpec
from orch.worktree import Worktree, create_worktree, git, snapshot
from test_pipeline import PipelineEnv, pipeline_env


@pytest.fixture
def checkout(pipeline_env: PipelineEnv) -> Worktree:
    project = pipeline_env.config.project("demo")
    return create_worktree(project.repo, project.worktree_root, "demo", "main")


def test_digest(tmp_path: Path) -> None:
    entry = PrepareSpec("{python} demo.py", inputs=["demo.lock"])
    path = tmp_path / "demo.lock"
    missing = prepare.digest([entry], tmp_path)
    path.touch()
    empty = prepare.digest([entry], tmp_path)
    path.write_bytes(b"\x00\xff")
    binary = prepare.digest([entry], tmp_path)
    entry.cmd += " --install"
    assert len({missing, empty, binary, prepare.digest([entry], tmp_path)}) == 4


def test_mixture_is_per_entry_and_bound_to_all_result_inputs(checkout: Worktree) -> None:
    wt = checkout
    entry = PrepareSpec("{python} demo.py", inputs=["answer.txt", "demo.lock"])
    (wt.path / "answer.txt").write_bytes(b"accepted edit")
    git(["commit", "-am", "edit"], wt.path)
    task = git(["rev-parse", "HEAD"], wt.path).strip()
    git(["mv", "answer.txt", "demo.lock"], wt.repo)
    git(["commit", "-m", "rename"], wt.repo)
    pre = git(["rev-parse", "HEAD"], wt.repo).strip()
    git(["merge", "--no-edit", task], wt.repo)
    assert not prepare.merge_mixtures([entry], wt, pre, task, pre)
    assert not prepare.merge_mixtures([entry], wt, pre, task, task)
    first, = prepare.merge_mixtures([entry], wt, pre, task, "HEAD")
    assert "demo.lock" in first[1]
    (wt.repo / "answer.txt").write_bytes(b"new input")
    git(["add", "answer.txt"], wt.repo)
    git(["commit", "-m", "add input"], wt.repo)
    second, = prepare.merge_mixtures([entry], wt, pre, task, "HEAD")
    assert first[0] != second[0]


def test_stamp_and_interruption(checkout: Worktree, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wt = checkout
    log = tmp_path / "prepare.log"
    entries = [PrepareSpec('{python} -c "print(1)"', inputs=["answer.txt"])]
    stamp = prepare.stamp_path(wt.path)
    assert not stamp.is_relative_to(wt.path)
    assert prepare.run(entries, wt, log, task=True).ok
    assert stamp.is_file() and not snapshot(wt).files

    def interrupt(*args: object, **kwargs: object) -> None:
        assert not stamp.exists()
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "run_check", interrupt)
    cached = prepare.run(entries, wt, log, task=True)
    assert cached.ok and cached.steps == []
    entries.append(PrepareSpec('{python} -c "print(2)"'))
    with pytest.raises(KeyboardInterrupt):
        prepare.run(entries, wt, log, task=True)
    assert not stamp.exists()


@pytest.mark.parametrize("name", ["answer.txt", "new.txt", "ignored.txt"])
def test_install_outputs(checkout: Worktree, tmp_path: Path, name: str) -> None:
    wt = checkout
    with (wt.repo / ".git/info/exclude").open("a", encoding="utf-8") as excludes:
        excludes.write("\nignored.txt\n")
    script = tmp_path / "install.py"
    script.write_text(f"from pathlib import Path\nPath('{name}').write_bytes(b'new')\n", encoding="utf-8")
    command = f'{{python}} "{script}"'
    entries = [PrepareSpec(command), PrepareSpec('{python} -c "print(2)"')]
    result = prepare.run(entries, wt, tmp_path / "prepare.log")
    assert prepare.stamp_path(wt.path).exists() == result.ok
    assert not prepare.interruption_path(wt.path).exists()
    if name == "ignored.txt":
        assert result.ok and len(result.steps) == 2
    else:
        assert not result.ok and len(result.steps) == 1 and name in result.error


def test_ignored_input_added_by_worker(checkout: Worktree, tmp_path: Path) -> None:
    wt = checkout
    (wt.path / ".gitignore").write_text("demo.lock\n", encoding="utf-8")
    (wt.path / "demo.lock").write_bytes(b"added")
    entries = [PrepareSpec('{python} -c "print(1)"', inputs=["demo.lock"])]
    result = prepare.run(entries, wt, tmp_path / "prepare.log", task=True)
    assert result.blocked and result.changed_inputs == ["demo.lock"] and not result.steps


def test_base_attributes_come_from_task_branch(checkout: Worktree, tmp_path: Path) -> None:
    # The same LF blob checks out differently on the main and task branches.
    (checkout.repo / ".gitattributes").write_bytes(b"demo.lock text eol=lf\n")
    (checkout.path / ".gitattributes").write_bytes(b"demo.lock text eol=crlf\n")
    for root in (checkout.repo, checkout.path):
        (root / "demo.lock").write_bytes(b"demo\n")
        git(["add", ".gitattributes", "demo.lock"], root)
        git(["commit", "-m", "Set branch-specific line endings"], root)
    wt = create_worktree(checkout.repo, tmp_path / "tasks", "toy", checkout.branch)
    assert (wt.path / "demo.lock").read_bytes() == b"demo\r\n"
    entries = [PrepareSpec('{python} -c "print(1)"', inputs=["demo.lock"])]
    result = prepare.run(entries, wt, tmp_path / "prepare.log", task=True)
    assert result.ok and not result.changed_inputs and len(result.steps) == 1


@pytest.mark.parametrize(("name", "fix"), [
    ("new.txt", "remove"), ("new.txt", "ignore"), ("answer.txt", "restore"), ("answer.txt", "edit"),
])
def test_retry_preserves_and_reports_stray_outputs(checkout: Worktree, tmp_path: Path, name: str, fix: str) -> None:
    wt = checkout
    path = wt.path / name
    original = path.read_bytes() if path.exists() else None
    script = tmp_path / "prepare.py"
    script.write_text(f"from pathlib import Path\nPath('{name}').write_bytes(b'stray')\n", encoding="utf-8")
    entries = [PrepareSpec(f'{{python}} "{script}"', inputs=["answer.txt"])]
    log = tmp_path / "prepare.log"
    # The untracked-file guard must also work without the task permission gate.
    task = fix != "remove"
    first = prepare.run(entries, wt, log, task=task)
    assert not first.ok and name in first.error
    retry = prepare.run(entries, wt, log, task=task)
    assert not retry.ok and retry.error == first.error and not retry.steps
    assert path.read_bytes() == b"stray" and not prepare.stamp_path(wt.path).exists()

    if fix == "remove":
        path.unlink()
    elif fix == "ignore":
        with (wt.repo / ".git/info/exclude").open("a", encoding="utf-8") as excludes:
            excludes.write("\nnew.txt\n")
    elif fix == "restore":
        assert original is not None
        path.write_bytes(original)
    else:
        path.write_bytes(b"worker edits")
        blocked = prepare.run(entries, wt, log, task=True)
        assert blocked.blocked and blocked.changed_inputs == [name]
        assert path.read_bytes() == b"worker edits"
        assert original is not None
        path.write_bytes(original)

    entries[0].cmd = '{python} -c "print(1)"'
    fixed = prepare.run(entries, wt, log, task=task)
    assert fixed.ok and len(fixed.steps) == 1 and prepare.stamp_path(wt.path).exists()
    if fix == "ignore":
        assert path.read_bytes() == b"stray"


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("removed", [False, True])
def test_killed_install_before_reuse(checkout: Worktree, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                     changed: bool, removed: bool) -> None:
    wt = checkout
    log = tmp_path / "demo.log"
    entries = [PrepareSpec('{python} -c "print(1)"')]
    stamp = prepare.stamp_path(wt.path)
    pending = prepare.interruption_path(wt.path)
    assert pending.parent == stamp.parent and not pending.is_relative_to(wt.path)
    answer = wt.path / "answer.txt"
    original = answer.read_bytes()
    answer.write_bytes(b"task edit")
    before = snapshot(wt)

    def interrupt(*args: object, **kwargs: object) -> None:
        saved = json.loads(pending.read_text(encoding="utf-8"))
        assert saved["head"] == before.head and saved["files"] == before.files
        if changed:
            answer.write_bytes(original)
            (wt.path / "protected.txt").write_bytes(b"changed")
            (wt.path / "demo.txt").write_bytes(b"new")
            git(["commit", "--allow-empty", "-m", "demo"], wt.path)
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "run_check", interrupt)
    with pytest.raises(KeyboardInterrupt):
        prepare.run(entries, wt, log, task=True)
    assert pending.is_file()
    stamp.write_text(json.dumps({"digest": prepare.digest(entries, wt.path)}), encoding="utf-8")
    for _ in range(2):
        result = prepare.run([] if removed else entries, wt, log, task=True)
        assert result.ok != changed and not result.steps
        assert pending.exists() == changed
        if changed:
            assert sorted(result.interrupted) == ["HEAD", "answer.txt", "demo.txt", "protected.txt"]
            assert all(name in result.error for name in result.interrupted)
