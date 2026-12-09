# M3-03: `orch setup-claude` — install the orch-workflow skill and guard rails into a target project

Read first: `specs/_conventions.md`, `DESIGN.md` §8, then `src/orch/cli.py` (argument parsing, `_default_config_path`, `load_config` usage), `src/orch/config.py` (project lookup only), `.claude/hooks/deny_orch_approve.py`, `tests/test_hook_deny_approve.py`, and the skill template `src/orch/assets/skills/orch-workflow/SKILL.md`. Read nothing else unless you need a signature.

## Goal
A Claude Code session opened in a target project (e.g. some repo at `D:/proj`) should know how to delegate work through orch, be allowed to run orch commands, and be blocked from the human-only approve subcommand — without hand-copying files. One command sets this up.

## 1. Move the hook logic into the package
- New module `src/orch/claude_hook.py`: move `PATTERN` and `main()` from `.claude/hooks/deny_orch_approve.py` unchanged in behaviour; add `if __name__ == "__main__": sys.exit(main())`. So it runs as `python -m orch.claude_hook`.
- `.claude/hooks/deny_orch_approve.py` becomes a thin shim: `from orch.claude_hook import PATTERN, main` + the same `__main__` guard (keep the module docstring short). Existing `tests/test_hook_deny_approve.py` must keep passing unchanged; add a test that runs `[sys.executable, "-m", "orch.claude_hook"]` via subprocess with a JSON payload on stdin and checks exit codes 2 (blocked) / 0 (allowed).

## 2. New module `src/orch/claude_setup.py`
```python
@dataclass
class SetupResult:
    skill_path: Path
    settings_path: Path
    added_allow: list[str]
    added_deny: list[str]
    hook_added: bool

class SetupError(Exception): ...

def orch_command_prefix(config_path: Path) -> str
def render_skill(project: str, orch_cmd: str, tasks_dir: Path) -> str
def setup_claude(target: Path, project: str, config_path: Path, *, tasks_dir: Path | None = None,
                 shared: bool = False, dry_run: bool = False) -> SetupResult
```
- `orch_command_prefix`: `uv run --project <orch_root> orch --config <config_path>` where `orch_root = Path(orch.__file__).resolve().parents[2]` and both paths are absolute, resolved, **forward slashes** (`Path.as_posix()`), quoted with `"` only if they contain a space.
- `render_skill`: read the template with `importlib.resources.files("orch") / "assets/skills/orch-workflow/SKILL.md"` (utf-8, tolerate BOM); replace `{{PROJECT}}`, `{{ORCH}}`, `{{TASKS_DIR}}` (tasks_dir as posix). If any `{{` remains → SetupError naming the placeholder.
- `setup_claude`:
  - `target` must be an existing directory → else SetupError. `project` must exist in the loaded config (caller passes the name; the CLI validates via the config object — see §3).
  - `tasks_dir` default: `<config_path.parent>/tasks/<project>`.
  - Skill: write `<target>/.claude/skills/orch-workflow/SKILL.md` (create dirs; overwrite — it is generated; utf-8, no BOM, `\n` newlines).
  - Settings file: `<target>/.claude/settings.local.json`, or `settings.json` when `shared=True`. Read existing JSON if present (utf-8-sig); invalid JSON → SetupError (never overwrite a file we cannot parse). Merge, preserving every existing key and entry and their order:
    - `permissions.allow` += `Bash(<prefix> *)`, `PowerShell(<prefix> *)`
    - `permissions.deny` += the eight generic approve-deny patterns currently in `scripts/claude-settings.proposed.json` (copy the list into the module as a constant).
    - `hooks.PreToolUse` += one entry `{"matcher": "Bash|PowerShell", "hooks": [{"type": "command", "command": "\"<sys.executable as posix>\" -m orch.claude_hook"}]}` — skip if any existing PreToolUse hook command already contains `orch.claude_hook` or `deny_orch_approve`.
    - Only append entries not already present (exact string match) → re-running is idempotent; report only what was newly added.
    - Write with `json.dumps(..., ensure_ascii=False, indent=2) + "\n"`, utf-8 no BOM.
  - `dry_run=True`: compute and return the result, write nothing.

## 3. CLI: `orch setup-claude TARGET --project NAME [--tasks-dir DIR] [--shared] [--dry-run]`
- Uses the already-loaded config; unknown project → exit 2 listing known projects. The config path passed to `setup_claude` is the one actually used (`args.config` / `ORCH_CONFIG` / `_default_config_path()`), resolved.
- Prints: skill path, settings path, added allow/deny entries, whether the hook was added, and the tasks dir; with `--dry-run` prefix the output with `DRY RUN`. Also print the rendered command prefix so the user can verify it.
- SetupError → exit 2 with the message.

## 4. Tests (`tests/test_claude_setup.py`, plus the hook subprocess test)
- render_skill: all placeholders replaced; the result has valid frontmatter (`name: orch-workflow`) and contains the project name and prefix; leftover placeholder → SetupError (monkeypatch the template reader or test a helper that takes template text).
- orch_command_prefix: absolute, forward slashes, includes `--config`; path with a space gets quoted.
- setup_claude on a temp target: creates skill + settings.local.json; `shared=True` writes settings.json; existing settings with unrelated allow entries, other hooks and extra top-level keys are preserved in order; re-run adds nothing (`added_* == []`, `hook_added is False`) and the file is byte-identical; existing `deny_orch_approve` hook is detected; invalid JSON → SetupError and file untouched; BOM-prefixed existing JSON is read; `dry_run` writes nothing; missing target → SetupError.
- CLI: unknown project → 2; success path prints paths (use a temp config like the other CLI tests).

## Files
create `src/orch/claude_hook.py`, `src/orch/claude_setup.py`, `tests/test_claude_setup.py`; modify `.claude/hooks/deny_orch_approve.py`, `src/orch/cli.py`, `tests/test_hook_deny_approve.py` (add the subprocess test only). Do **not** edit `src/orch/assets/skills/orch-workflow/SKILL.md`. Make sure the asset ships in the package (uv_build includes non-Python files under `src/orch/`; verify `importlib.resources` finds it in tests).
