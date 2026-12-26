# Conventions for all orchestrator tasks

You are implementing part of `orch`, a deterministic multi-agent orchestrator (design: `DESIGN.md`, read only the sections the task points to).

## Code
- Package lives in `src/orch/`, tests in `tests/`. Python >= 3.11 syntax (runtime is 3.14). Type hints everywhere; prefer `dataclasses`.
- Runtime dependencies allowed: stdlib, `pyyaml`, `psutil`; `textual` only inside `src/orch/tui/`; `ruamel.yaml` only inside `src/orch/tui/` and `src/orch/config_doc.py` (imported lazily there) (optional extra `orch[tui]`, never imported by other modules). Test dependencies: `pytest`, `pytest-xdist`. Do not add others.
- Windows is the primary platform. Use `pathlib`. Always pass `encoding="utf-8"` when reading/writing text; tolerate a UTF-8 BOM when reading.
- Raise module-specific exceptions (e.g. `ConfigError`) with messages that name the offending file/field.
- No network access in code or tests. Tests must not depend on Codex, MSBuild or the user's home directory; use `tmp_path` and fake scripts.
- Keep modules focused; no speculative features beyond the task spec.

## Process
- Only create/modify the files the task lists. Never edit `DESIGN.md`, `CLAUDE.md`, `specs/`, `pyproject.toml`, `uv.lock`.
- Do not run `git commit` or change git state.
- Token/time budget: the full suite takes several minutes. While iterating, run only the test files you touch (e.g. `... -m pytest -q --basetemp=.pytest-tmp-codex tests/test_x.py`); run the full suite **once** at the end. Read only the modules the task names; do not re-read files you already read.
- Run tests with exactly: `.venv\Scripts\python.exe -m pytest -q --basetemp=.pytest-tmp-codex` (the override matters: other temp dirs are not shared-accessible across the sandbox boundary). If that fails due to sandboxing, say so in your report; the reviewer will run them outside the sandbox.
- Finish with a short report: files changed, public API added, test result, any assumptions or open questions.
