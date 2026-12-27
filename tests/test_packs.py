from dataclasses import replace
import hashlib
from pathlib import Path

import pytest

from orch.config import CheckSpec, Config
from orch.open_issues import CarriedIssue
from orch.packs import MAX_FIXED_BYTES, PackError, review_pack
from orch.pipeline import build_report
from orch.states import State
from orch.store import TaskRecord, TaskStore
from orch.taskspec import parse_task
from orch.worktree import Worktree, diff_files, git, in_place
from test_pipeline import PipelineEnv, pipeline_env
from test_worktree import init_repo


Review = tuple[Config, TaskRecord, Worktree]


@pytest.fixture
def review(pipeline_env: PipelineEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Review:
    root = tmp_path / "review"
    root.mkdir()
    wt = in_place(init_repo(root, monkeypatch))
    config = pipeline_env.config
    config.project("demo").repo = wt.repo
    spec = root / "demo.md"
    spec.write_text(
        "---\nid: T1\nproject: demo\ntitle: Example\nacceptance:\n"
        "  - check: lint\n  - 'check: unit'\n---\n\nKeep this text verbatim.  \n",
        encoding="utf-8",
    )
    record = pipeline_env.store.create(parse_task(spec), "quick")
    record.update(state=State.AWAITING_REVIEW.value, round=1, worktree=str(wt.path),
                  base_commit=wt.base_commit, branch=wt.branch)
    return config, record, wt


def test_files_hint_evidence(review: Review) -> None:
    config, record, wt = review
    paths = ["first.txt", "src/sub/demo.py", "tests/unit/demo.py", "src-extra/demo.py"]
    for name in paths:
        path = wt.path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"changed\n")
    assert "Outside the files hint" not in review_pack(config, record, wt).text
    task = record.dir / "task.md"
    text = task.read_text(encoding="utf-8")
    task.write_text(text.replace("title: Example", "title: Example\nfiles_hint: [first.txt, src, 'tests/**/*.py']"),
                    encoding="utf-8")
    config.planner = replace(config.planner, max_diff_kb=0)
    evidence = review_pack(config, record, wt).text.split("## Evidence")[1].split("## Diff")[0]
    assert "Outside the files hint" in evidence and "Does the task need" in evidence
    assert "- src-extra/demo.py" in evidence
    assert all(name not in evidence for name in paths[:-1])


def test_raw_line_endings_in_evidence(review: Review) -> None:
    config, record, wt = review
    (wt.path / "first.txt").write_bytes(b"original\r\n")
    (wt.path / "delete.txt").write_bytes(b"different\n")
    (wt.path / "new.txt").write_bytes(b"added\r\n")
    pack = review_pack(config, record, wt)
    evidence, patch = pack.text.split("## Evidence")[1].split("## Diff")
    assert "Line endings changed" in evidence and "- first.txt" in evidence
    assert "delete.txt" not in evidence and "new.txt" not in evidence
    assert "-original\n+original\n" in patch and "\r\n" not in patch


def test_flaky_and_unrequested_evidence(review: Review) -> None:
    config, record, wt = review
    config.project("demo").checks = [CheckSpec("lint", "lint"), CheckSpec("unit", "unit", run="requested"),
                                     CheckSpec("balance", "balance", run="requested")]
    record.events.append("check", round=1, name="unit", ok=True, exit=0, flaky=True, attempts=2,
                         first_failure={"exit": 3, "log_path": "first.log", "issues": [
                             {"file": "demo.py", "code": "E1", "msg": "unstable assertion"}]})
    text = review_pack(config, record, wt).text
    assert "Check unit: passed (flaky)" in text and "Acceptance check unit: passed (flaky)" in text
    assert "First failure: exit=3" in text and "first.log" in text and "unstable assertion" in text
    assert "Check balance: not requested" in text and "check: balance" in text
    assert "Check unit: not requested" not in text and "Check lint: not requested" not in text


def test_first_review_and_author_opt_in(review: Review) -> None:
    config, record, wt = review
    rules = record.dir / "rules.md"
    rules.write_text("\ufeffKeep café names.", encoding="utf-8")
    config.project("demo").standing_rules = rules
    instructions = record.dir / "instructions.md"
    instructions.write_text("Look for regressions.", encoding="utf-8")
    config.planner = replace(config.planner, instructions=instructions)
    final = record.round_path(1, "final.md")
    final.parent.mkdir(exist_ok=True)
    final.write_text("\ufeffMy final message.", encoding="utf-8")
    record.events.append("check", round=1, name="lint", ok=True, exit=0, timed_out=False, error_count=0)
    record.events.append("check", round=1, name="unit", ok=False, exit=7, timed_out=True, error_count=3)
    record.events.append("audit", round=1, violations=[], ignored=["out.txt"])
    record.events.append("state", round=1, to="awaiting_review")

    pack = review_pack(config, record, wt)
    assert list(pack.sections) == ["instructions", "task", "rules", "evidence", "diff"]
    assert [line for line in pack.text.splitlines() if line.startswith("## ")] == [
        "## Instructions", "## Task", "## Rules", "## Evidence", "## Diff",
    ]
    assert "you may only read files" in pack.text and str(wt.path) in pack.text
    assert "Review rounds used: 0 /" in pack.text and '"verdict":' in pack.text
    assert (record.dir / "task.md").read_text(encoding="utf-8-sig") in pack.text
    assert pack.text.index("Keep café names.") < pack.text.index("Look for regressions.")
    assert "\ufeff" not in pack.text
    assert "Check lint: passed, exit=0, timed_out=False, errors=0" in pack.text
    assert "Check unit: failed, exit=7, timed_out=True, errors=3" in pack.text
    assert "Audit: no violations, ignored 1 validation outputs" in pack.text
    assert "over_budget=False" in pack.text and "No changes." in pack.text
    report = build_report(record, wt)
    for result in ("Acceptance check lint: passed", "Acceptance check unit: failed"):
        assert result in pack.text and result in report
    assert not pack.author_included and "withheld" in pack.text
    assert "My final message." not in pack.text
    full = review_pack(config, record, wt, include_author=True)
    assert list(full.sections)[-2:] == ["author", "diff"]
    assert full.author_included and "withheld" not in full.text
    assert "Author's own statement (not verified)" in full.text and "My final message." in full.text
    assert record.events.read({"pack"})[-1]["author_included"] is True


def test_carried_issues_and_unfinished_targets(review: Review) -> None:
    config, record, wt = review
    record.events.append("pack", role="worker", carried=[{"from": "A", "for": "T1", "text": "Check parser."}])
    path = config.project("demo").plan_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "project: demo\nmilestones:\n- {id: M, title: Release}\n- {id: N, title: Later}\ntasks:\n"
        "- {id: T1, milestone: M, title: Under review}\n"
        "- {id: T2, milestone: M, title: Parser tests}\n"
        "- {id: T3, milestone: M, title: Already merged}\n"
        "- {id: T4, milestone: N, title: Other milestone}\n", encoding="utf-8")
    merged = TaskStore(config.server.data_dir).create(replace(record.spec(), id="T3", source=None), "quick")
    merged.update(state=State.MERGED.value)
    pack = review_pack(config, record, wt)
    assert list(pack.sections) == ["instructions", "task", "evidence", "carried issues", "diff"]
    instructions, rest = pack.text.split("## Task")
    assert '"open_issues"' in instructions and "decisions and reasons" in instructions
    assert "T2: Parser tests" in instructions
    assert all(title not in instructions for title in ("Under review", "Already merged", "Other milestone"))
    assert "## Carried issues" in rest and "From A" in rest and "Check parser." in rest
    assert "handled or no longer applies" in rest
    assert review_pack(config, record, wt) == pack


def test_unreadable_plan_does_not_block_review(review: Review) -> None:
    config, record, wt = review
    path = config.project("demo").plan_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff")
    pack = review_pack(config, record, wt)
    assert "None listed" in pack.text and pack.path.is_file()


def test_rework_evidence_and_comments(review: Review) -> None:
    config, record, wt = review
    previous = record.dir / "comments.md"
    previous.write_text("\ufeffPlease fix the edge case.", encoding="utf-8")
    record.update(round=3, review_rounds=1, review_comments_path=str(previous))
    record.events.append("check", round=1, name="lint", ok=False, exit=42)
    record.events.append("check", round=2, name="unit", ok=False, exit=43)
    record.events.append("check", round=2, name="old_success", ok=True)
    record.events.append("audit", round=2, violations=["old violation"])
    record.events.append("audit", round=3, check="sandbox_preflight", ok=True)
    record.events.append("audit", round=3, warning="kill_by_name", cmd="example command")
    record.events.append("audit", round=3, violations=["Forbidden paths changed: demo.txt"], ignored=[])
    record.events.append("state", round=3, to="awaiting_review", reason="superseded")
    record.events.append("state", round=3, to="awaiting_review", reason="audit_violation", over_budget=True)
    pack = review_pack(config, record, wt)
    assert list(pack.sections) == ["instructions", "task", "evidence", "previous comments", "diff"]
    assert "Review rounds used: 1 /" in pack.text
    assert "## Previous comments\n\nPlease fix the edge case." in pack.text
    assert "No checks ran." in pack.text and "Forbidden paths changed: demo.txt" in pack.text
    assert "kill_by_name" in pack.text and "example command" in pack.text
    assert "reason=audit_violation, over_budget=True" in pack.text
    assert "- Earlier rounds: 2. Failed checks: lint, unit." in pack.text.splitlines()
    for name in ("lint", "unit"):
        assert f"Acceptance check {name}: not run" in pack.text
    for stale in ("exit=42", "exit=43", "old_success", "old violation", "sandbox_preflight", "superseded"):
        assert stale not in pack.text


def test_pack_delivery_and_reuse(review: Review) -> None:
    config, record, wt = review
    first = review_pack(config, record, wt)
    assert review_pack(config, record, wt) == first
    assert first.path == record.dir / "packs/r1.review.1.md"
    assert list(first.path.parent.iterdir()) == [first.path]
    data = first.path.read_bytes()
    assert data == first.text.encode("utf-8") and b"\r\n" not in data
    event, = record.events.read({"pack"})
    assert event["round"] == 1 and event["role"] == "reviewer"
    assert event["path"] == "packs/r1.review.1.md" and event["sha256"] == hashlib.sha256(data).hexdigest()
    assert event["sections"] == first.sections and sum(first.sections.values()) == len(data)
    assert event["omitted"] == [] and event["author_included"] is False

    changed = wt.path / "demo.txt"
    changed.write_bytes(b"new content\n")
    second = review_pack(config, record, wt)
    assert second.path.name == "r1.review.2.md" and "+new content" in second.text
    assert first.path.read_bytes() == data
    assert len(record.events.read({"pack"})) == 2
    changed.unlink()
    third = review_pack(config, record, wt)
    assert third.text == first.text and third.path.name == "r1.review.3.md"
    third.path.unlink()
    assert review_pack(config, record, wt) == third
    assert len(record.events.read({"pack"})) == 4


def test_skips_only_the_oversize_file(review: Review) -> None:
    config, record, wt = review
    config.planner = replace(config.planner, max_diff_kb=1)
    for name, content in (("a", "first\n"), ("b big", "é" * 900), ("c", "last\n")):
        (wt.path / f"{name}.txt").write_bytes(content.encode("utf-8"))
    first, large, last = diff_files(wt)
    pack = review_pack(config, record, wt)
    assert (first + last).decode("utf-8") in pack.text
    assert "é" * 10 not in pack.text and large.split(b"\n")[0].decode("utf-8") not in pack.text
    assert pack.omitted == ["b big.txt"]
    assert f"b big.txt ({len(large)} bytes)" in pack.text and "Open these files in the worktree" in pack.text
    assert record.events.read({"pack"})[-1]["omitted"] == pack.omitted
    assert pack.text.index("b big.txt") < pack.text.index("diff --git")


def test_omitted_names_for_rename_deletion_and_untracked_file(review: Review) -> None:
    config, record, wt = review
    git(["mv", "first.txt", "renamed file.txt"], wt.path)
    (wt.path / "delete.txt").unlink()
    (wt.path / "new file.txt").write_bytes(b"new\n")
    config.planner = replace(config.planner, max_diff_kb=0)
    pack = review_pack(config, record, wt)
    assert set(pack.omitted) == {"diff --git a/first.txt b/renamed file.txt", "delete.txt", "new file.txt"}
    assert "rename from" not in pack.text and "+new" not in pack.text


def test_fixed_sections_never_truncated(review: Review) -> None:
    config, record, wt = review
    rules = record.dir / "rules.md"
    rules.write_text("é" * (MAX_FIXED_BYTES // 2), encoding="utf-8")
    config.project("demo").standing_rules = rules
    before = record.events.read()
    with pytest.raises(PackError, match=r"instructions=\d+, task=\d+, rules=\d+, evidence=\d+"):
        review_pack(config, record, wt)
    assert not (record.dir / "packs").exists()
    assert record.events.read() == before and record.state == State.AWAITING_REVIEW


def test_dependency_evidence(review: Review) -> None:
    config, record, wt = review
    record.update(round=2)
    original = review_pack(config, record, wt).text
    record.events.append("human", round=1, action="reopen", by="cli")
    assert review_pack(config, record, wt).text == original
    record.events.append("human", round=1, action="accept_dependencies", by="demo",
                         inputs=["demo.lock"], digest="abc")
    text = review_pack(config, record, wt).text
    evidence = text.split("## Evidence")[1].split("## Diff")[0]
    assert "demo.lock accepted by demo" in evidence


def test_interrupted_prepare_evidence(review: Review) -> None:
    config, record, wt = review
    record.update(round=3)
    record.events.append("error", round=1, reason="prepare_interrupted",
                         paths=["demo.txt", "answer.txt", "HEAD"], message="Interrupted preparation")
    evidence = review_pack(config, record, wt).text.split("## Evidence")[1].split("## Diff")[0]
    assert "prepare_interrupted" in evidence and "round 1" in evidence
    assert "demo.txt, answer.txt, HEAD" in evidence


@pytest.mark.parametrize("remaining", [40000, 1024, 1])
def test_carried_section_fits_remaining_budget(review: Review, remaining: int) -> None:
    config, record, wt = review
    first = review_pack(config, record, wt)
    size = sum(n for name, n in first.sections.items() if name != "diff")
    path = record.dir / "task.md"
    with path.open("a", encoding="utf-8") as stream:
        stream.write("x" * (MAX_FIXED_BYTES - size - remaining))
    issues = [CarriedIssue("A", "T1", "é" * 2000, f"A#{n}") for n in range(1, 21)]
    record.events.append("pack", role="worker", carried=[i.as_event() for i in issues])
    pack = review_pack(config, record, wt)
    assert sum(n for name, n in pack.sections.items() if name != "diff") <= MAX_FIXED_BYTES
    assert pack.sections.get("carried issues", 0) <= min(40960, remaining)
    assert "not_applicable" in pack.text and "means open" in pack.text
    full = record.dir / "carried.md"
    assert "A#20" in full.read_text(encoding="utf-8")
    assert "carried.md" in pack.text and "issues omitted" in pack.text
    if remaining > 1:
        assert str(full) in pack.text
    else:
        assert "20 issues omitted" in pack.text
    assert sum(pack.sections.values()) == len(pack.text.encode("utf-8"))
    if remaining > 10000:
        assert "A#1 " in pack.text and "A#20 " not in pack.text
