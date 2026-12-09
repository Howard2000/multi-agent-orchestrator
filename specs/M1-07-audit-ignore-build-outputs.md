# M1-07: audit must not blame the worker for build/test outputs

Read first: `specs/_conventions.md`, `src/orch/pipeline.py`, `src/orch/worktree.py` (snapshot, audit).

## Bug (found in the real end-to-end run)
The orchestrator runs build and tests inside the worktree. Their outputs (e.g. `__pycache__/*.pyc` from a Python build, `.obj`/`.exe` from MSBuild when not gitignored) show up in the next round's `snapshot()` as untracked changes. `audit()` then counts them in `changed`, so round 2 failed with "Changed 4 files; maximum is 3" although the worker only touched `calc.py`.

## Required change
Files created or modified **by the orchestrator's own validation steps** are excluded from auditing for the rest of the task.

1. `worktree.audit(before, after, forbidden_paths, max_changed_files, ignore: set[str] = frozenset())`: paths in `ignore` are dropped from `changed`, `round_changed`, `forbidden` and the `too_many` count. Add `ignored: list[str]` (sorted, only those actually present in before/after) to `AuditResult`. Default keeps current behaviour.
2. `pipeline.run_task`: keep a set `validation_outputs`. Take `snapshot(wt)` immediately before the build step (or before tests if there is no build) and again after the last validation step of the round; every path whose hash differs between those two snapshots (added, modified, deleted) is added to `validation_outputs`. Pass `ignore=validation_outputs` to every `audit()` call. Persist the set in meta as a sorted list `validation_outputs` (so a later resume/review can reuse it).
3. If the worker later edits a path that is in `validation_outputs`, it is still ignored — acceptable for M1; note it in a code comment.
4. `build_report`: in the audit line, append `ignored N validation outputs` when N > 0.

## Tests
- worktree: audit with `ignore` drops paths from all lists and the count; `ignored` populated.
- pipeline (fake codex + `{python}` build that writes an untracked file such as `out/artifact.bin`, and fails on round 1, passes on round 2): with `max_changed_files=1` and the worker changing exactly one file, the task reaches `awaiting_review` **without** `reason=audit_violation`; the audit events of round 2 list the artifact under `ignored`; meta `validation_outputs` contains it.
- existing tests keep passing.

Only touch: `src/orch/worktree.py`, `src/orch/pipeline.py`, `tests/test_worktree.py`, `tests/test_pipeline.py` (and `tests/fake_codex.py` if needed).
