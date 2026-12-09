# M5-04b: TUI Settings — edit global and project configuration, run doctor

Read first: `specs/_conventions.md`, `DESIGN.md` §4, §7.1 (bullets "配置编辑" and "权限分级"), then `src/orch/config.py` (whole file: dataclasses, `parse_config`, `load_config`, `expand_env`), `src/orch/doctor.py` (`run_doctor`, `DoctorReport`, `Check` — signatures and result shape only), `src/orch/server_state.py` (`read_state`), and the whole of `src/orch/tui/` plus `tests/test_tui.py`. Read nothing else unless you need a signature.

## Convention exceptions for this task
- `ruamel.yaml` (>= 0.18, installed in the venv) is allowed **only inside `src/orch/tui/`**, like `textual` (optional extra `orch[tui]`; the reviewer edits `pyproject.toml`). Do not use it anywhere else.

## Goal
A fourth view tab `Settings` where the user edits `orch.yaml` without losing its comments, sees exactly what will change, cannot save an invalid file, and can run `orch doctor` for a project. Build/test commands in the config are executed by the orchestrator, so **config writes happen only inside the TUI process — never add an HTTP route for them** (add a test that the server has no settings/config write route).

## 1. Config document layer (new `src/orch/tui/config_doc.py`, no Textual imports)
- `ConfigDoc.load(path) -> ConfigDoc`: read bytes, remember `sha256`, encoding (UTF-8, with or without BOM) and newline style (CRLF/LF); parse with `ruamel.yaml` round-trip mode (`YAML(typ="rt")`, `preserve_quotes=True`, keep width so long lines are not re-wrapped).
- Typed getters/setters by path (e.g. `("limits", "max_parallel_workers")`, `("projects", "cpp-app", "build", "cmd")`, `("profiles", "default", "model")`) that create missing mappings on set and delete keys when set to the default/`None` only if the key was absent originally (never silently drop a key the user wrote).
- `render() -> str`: dump back with the original newline style and BOM; untouched regions must be byte-identical (test: load + render without edits == original bytes for a fixture full of comments, flow mappings `{ model: x, effort: y }`, folded `>-` scalars, quoted strings and non-ASCII comments).
- `validate(text) -> list[str]`: run the real loader on the rendered text (write to a temp file **next to** the config so relative paths resolve the same; delete it afterwards) and return `ConfigError` messages (empty = valid).
- `diff(text) -> str`: unified diff original vs rendered.
- `save(text, *, backup_dir)`: refuse with a clear error if the file's sha256 changed since load ("changed on disk — reload"); copy the original to `backup_dir/orch.yaml.<UTC timestamp>` (keep the newest 20); write atomically (temp in the same dir + replace).
- `git_status(path) -> {repo, dirty: bool} | None` (None when not in a git work tree) and `commit(path, message)`: stage and commit **only that file** (`git add -- <file>`; `git commit -m <message> -- <file>`), using `git.exe` via `orch.worktree.git` or `subprocess` with UTF-8.

## 2. Settings view (new `src/orch/tui/settings.py`; `app.py` wiring)
- View tab `Settings` after `Agents` (key `,`). The current project tab decides the scope: `All` → **Global**, a project tab → **Project <name>** (plus a link line to switch to Global).
- Left: section list; right: a form for the selected section. Field widgets: `Input` for text/paths/numbers (inline validation for ints ≥ 0/≥ 1 as the loader requires), `Select` for enums (`isolation`: worktree|in_place, `sandbox`: read-only|workspace-write|danger-full-access — show a red warning when danger-full-access is chosen, `validation`: auto|orchestrator|agent+verify, `error_parser`, `worker_temp`), `Switch` for booleans, a multi-line `TextArea` (one item per line) for string lists (`forbidden_paths`, `artifact_paths`, `common_args`, `tags`, `ladder`, `log_forbid`), a `TextArea` for commands (`build.cmd`, `tests[].cmd`).
- Global sections: **Workers** (each worker: type, wrapper, common_args, encoding, sandbox_preflight, sandbox_repair_hint), **Profiles** (table: name, model, effort, worker; add / edit / remove — removing a profile referenced by routing or a ladder is blocked with the reason), **Routing** (rules table tags → profile, default, escalate after fix rounds, ladder), **Limits** (every `Limits` field; `unavailable_backoff_s` as a comma list), **Server** (host, port, data_dir — note that changes apply after a server restart).
- Project sections: **Repository** (repo, base_branch, worktree_root, isolation, planning_dir), **Sandbox & validation** (sandbox, validation, worker_temp, exclusive_tests, max_parallel_tasks), **Guards** (forbidden_paths, max_changed_files, artifact_paths, standing_rules path — with an "open in editor" hint), **Build** (cmd, cwd, timeout_min, error_parser, warning_baseline), **Tests** (list with add / edit / remove; edit dialog for name, cmd, cwd, timeout_sec, timeout_is_pass, pass_if.no_crash, pass_if.log_forbid), **Doctor** (see §3).
- Editing keeps changes pending in the `ConfigDoc` (a `●` marks modified fields and sections). Bottom bar: `ctrl+s` review & save, `ctrl+z` discard all pending changes, and the validation state (`valid` / `<n> errors` — errors listed and the save disabled while invalid).
- **Save flow**: `ctrl+s` → modal with the unified diff (coloured) → Save / Cancel → `save()` → status line. After saving:
  - if a server is running (`read_state`): `Server uses the old config — press R to restart it` (`R` stops and starts the server via the existing CLI helpers).
  - if the config lives in a git work tree: `Planning repo: orch.yaml has uncommitted changes — press C to commit`. `C` opens a dialog with an editable message prefilled `orch settings: <changed paths, comma-separated, max 6>`; commits only the config file.
  - Auto-commit: a per-viewer switch in the Settings view footer ("commit after save"), stored in `tui-state.json`, **default off**; when on, the commit happens right after a successful save with the prefilled message.
- If the file changed on disk while editing: banner `orch.yaml changed on disk` with `reload` (discard pending) — never overwrite.

## 3. Doctor in the TUI
- In **Project › Doctor**: buttons `Run doctor` and `Run quick (no build)`. Runs `run_doctor(config, project, build=...)` in a worker thread with an abort event (`escape`/`Abort` button sets it). While it runs, show each check as it completes if `run_doctor` exposes progress; otherwise show a spinner and the elapsed time, then the full report table: check name, status (ok ✓ green / fail ✕ red / skip – dim), detail (wrapped; failures first expanded, including repair hints such as the sandbox write hint). Show the capabilities the run recorded (`sandbox_build`, `sandbox_tests`, `sandbox_write`) and the resulting `validation: auto` choice.
- Doctor always uses the **saved** config on disk; if there are pending edits, say so and offer to save first.

## 4. Tests (`tests/test_tui_settings.py`, `tests/test_tui.py`)
- `ConfigDoc`: byte-identical round trip for the comment-rich fixture (CRLF and LF variants, with BOM); setting a nested value changes only that line (assert the diff); setting a value in a flow mapping keeps flow style; list edits; validation returns loader errors for bad values (e.g. `max_parallel_workers: 0`, unknown profile in routing) and none for good ones; save refuses after an external change; backups rotate at 20; atomic write leaves no temp files; `git_status`/`commit` in a temp git repo commit only `orch.yaml` while another dirty file stays uncommitted.
- Pilot: Settings tab opens with Global for `All` and the project for a project tab; editing a field marks it; invalid input disables save with the error; `ctrl+s` shows the diff and saves; `R`/`C` hints appear (server state and git repo faked); auto-commit switch persists and commits on save; removing a referenced profile is blocked; doctor run with a monkeypatched `run_doctor` shows ok/fail/skip rows and the hint; abort sets the event.
- No HTTP route for config writes (server source/route test).
- Existing tests keep passing.

## Files
create `src/orch/tui/config_doc.py`, `src/orch/tui/settings.py`, `tests/test_tui_settings.py` (fixtures under `tests/data/` if useful); modify `src/orch/tui/app.py`, `src/orch/tui/view.py`, `src/orch/tui/dialogs.py`, `tests/test_tui.py`. Do not edit `pyproject.toml`.
