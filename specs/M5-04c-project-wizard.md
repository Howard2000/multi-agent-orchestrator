# M5-04c: add-project wizard (existing repo or new empty repo), CLI `orch project add|new`

Read first: `specs/_conventions.md`, `DESIGN.md` §4, §7.1 (Settings bullet), §12 (planning dir layout), then `src/orch/config.py` (`Project`, project parsing, `planning_tasks_dir`), `src/orch/tui/config_doc.py`, `src/orch/tui/settings.py`, `src/orch/doctor.py` (`run_doctor` signature), `src/orch/worktree.py` (`git`, `verify_branch_name`, `verify_base_branch`), and the `doctor` / parser parts of `src/orch/cli.py`. Read nothing else unless you need a signature.

## Convention change for this task
Move `ConfigDoc` (and `git_status` / `commit`) from `src/orch/tui/config_doc.py` to `src/orch/config_doc.py` so the CLI can use it; import `ruamel.yaml` **lazily inside it**. If `ruamel.yaml` is missing, the CLI project commands fail with `orch project needs the optional dependency: pip install "orch[tui]"` (exit 2); nothing else in the CLI may import it. Keep `src/orch/tui/config_doc.py` as a thin re-export so existing imports keep working. (The reviewer updates `specs/_conventions.md` accordingly.)

## 1. Detection (new `src/orch/project_setup.py`, no Textual)
- `inspect_repo(path) -> RepoInfo{root, is_git, branches: [str], current: str | None, default_branch: str | None, dirty: bool}` — `default_branch` = current branch, else `main`, else `master`, else the first branch.
- `detect_build(root) -> list[BuildGuess]` ranked, each `{system, build: {cmd, cwd, timeout_min, error_parser} | None, tests: [{name, cmd, cwd, timeout_sec}], note}`:
  - `*.sln` in the root or one level down → MSBuild: `cmd` uses the newest `MSBuild.exe` found via `vswhere.exe` (`%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe -latest -requires Microsoft.Component.MSBuild -find MSBuild\**\Bin\MSBuild.exe`) when available, else `msbuild`; `"<sln>" /p:Configuration=Debug /p:Platform=x64 /m /v:minimal /nologo`; `error_parser: msbuild`; no tests (note: "add a smoke test").
  - `CMakeLists.txt` → configure + build in one command. Config commands run without a shell (`runner.split_command` uses `shlex`, so `&&` is not interpreted); wrap explicitly: on Windows `cmd /c "cmake -S . -B build && cmake --build build"`, elsewhere `sh -c "cmake -S . -B build && cmake --build build"`; test `ctest --test-dir build --output-on-failure`.
  - `pyproject.toml` → no build; test `uv run pytest -q` when `uv.lock` exists, else `python -m pytest -q`.
  - `package.json` → test `npm test` (`pnpm test` if `pnpm-lock.yaml`, `yarn test` if `yarn.lock`); build `npm run build` only if a `build` script exists.
  - `Cargo.toml` → build `cargo build`, test `cargo test`. `go.mod` → build `go build ./...`, test `go test ./...`.
  - Nothing found → one guess `{system: "none", build: None, tests: []}`.
- `default_worktree_root(repo) -> Path` = `<repo parent>/.orch-wt`.
- `project_snippet(name, repo, base, guess, **overrides) -> dict` — the mapping that goes under `projects.<name>` (repo, base_branch, worktree_root, isolation `worktree`, sandbox `workspace-write`, validation `auto`, build/tests from the guess, `standing_rules: rules/<name>.md`), omitting keys equal to loader defaults.
- `scaffold_planning(config_path, name) -> list[Path]`: in the config's planning dir create (only if missing) `tasks/<name>/`, `progress/<name>/`, `plans/<name>.yaml` (`project: <name>`, empty `milestones: []`, `tasks: []`), `rules/<name>.md` (a short generic standing-rules template: coding conventions placeholder, files never to touch, how to run tests). Never overwrite existing files.
- `create_empty_repo(parent, name, branch="main") -> Path`: refuse if the target exists and is non-empty; `git init -b <branch>`; write `README.md` (`# <name>`) and a minimal `.gitignore` (`.orch-tmp/`, `build/`, `.venv/`, `node_modules/`); commit "Initial commit" — if git has no `user.name`/`user.email`, fail with a clear hint (do not invent an identity).

## 2. CLI (`cli.py`)
- `orch project add NAME --repo PATH [--base BRANCH] [--worktree-root DIR] [--build-system SYSTEM|auto] [--build CMD] [--test NAME=CMD ...] [--no-scaffold] [--doctor quick|full|none] [--yes] [--json]`.
- `orch project new NAME --path PARENT_DIR [--branch main] [same options except --repo]` = `create_empty_repo` then `add`.
- Both: validate the name (`^[A-Za-z0-9][A-Za-z0-9._-]*$`, not already configured), the base branch (`verify_base_branch`), print the YAML snippet and the planning files to be created, ask for confirmation unless `--yes` (non-TTY without `--yes` → refuse, like approve), then write with `ConfigDoc` (validate before save; backup as in Settings), scaffold, and run doctor (`quick` = `build=False`, default `quick`), printing its table. Exit codes: 0 ok, 2 invalid input / validation error, 3 doctor reported failures (config still saved).
- Claude may run these (they are L1-equivalent local edits), so they must never execute build/test commands themselves other than through doctor.

## 3. TUI wizard (`tui/wizard.py`, launched from Settings)
- Settings view in the `All` tab shows `+ Add project` (also key `n` there). The wizard is a modal screen with steps and Back/Next:
  1. **Source**: `Existing repository` (path input with validation as you type: exists, is a git work tree) or `New empty repository` (parent dir, name, initial branch; shows the resulting path).
  2. **Project**: name (validated, defaults to the folder name), base branch (Select from `inspect_repo().branches`, default `default_branch`; for a new repo the initial branch), worktree root (default).
  3. **Build & tests**: detected guesses as choices (ranked; `none` last) prefilled into editable fields: build cmd/cwd/timeout/error_parser, tests list (add/remove/edit), plus the guess `note`.
  4. **Sandbox & validation**: sandbox (warning on danger-full-access), validation mode, max_parallel_tasks, exclusive_tests, forbidden_paths, max_changed_files.
  5. **Review**: the YAML diff of `orch.yaml` and the planning files to be created; Save.
  6. **Doctor**: runs quick doctor automatically (option to run full); shows the result table like Settings › Doctor; Finish switches to the new project's tab.
- For a new empty repository the repo is created only when the user presses Save in step 5 (Back/Cancel before that leaves nothing on disk).
- Uses the same `project_setup` functions as the CLI.

## 4. Tests
- `inspect_repo` on temp repos (branches, current, dirty, non-git dir).
- `detect_build` fixtures for each system (empty files suffice; MSBuild with and without a fake `vswhere.exe` on PATH via monkeypatch), ranking when several markers exist, `none` fallback.
- `project_snippet` omits defaults; `scaffold_planning` creates missing files and never overwrites; `create_empty_repo` (refuses non-empty target; fails cleanly without git identity using an isolated `GIT_CONFIG_GLOBAL`/`HOME`).
- CLI `project add` / `project new` end-to-end against a temp config (comments preserved, validation errors exit 2, `--yes` required on non-TTY, doctor monkeypatched → exit 3 on failure), `ConfigDoc` re-export still importable from `orch.tui.config_doc`; CLI works without importing textual.
- TUI pilot: wizard for an existing repo (detects pyproject → pytest), for a new repo (nothing created until Save; created after), validation blocks Next on a bad name/path, Review shows the diff, doctor step shows results (monkeypatched), Finish selects the new project tab.

## Files
create `src/orch/config_doc.py`, `src/orch/project_setup.py`, `src/orch/tui/wizard.py`, `tests/test_project_setup.py`, `tests/test_tui_wizard.py`; modify `src/orch/tui/config_doc.py` (re-export), `src/orch/tui/settings.py`, `src/orch/tui/app.py`, `src/orch/cli.py`, existing tests only where imports moved. Do not edit `pyproject.toml`, `specs/`, `DESIGN.md`.
