# M1-04: build/test runner

Read first: `specs/_conventions.md`, `DESIGN.md` §3.3 and §4 (`build`/`tests`), existing `src/orch/config.py` (BuildSpec, TestSpec, PassIf) and `src/orch/proc.py` (run_streaming, kill_tree).

The orchestrator runs build and test commands itself, **outside** the Codex sandbox. Commands come only from config (whitelist), never from an agent.

## Files
- create `src/orch/runner.py`
- create `tests/test_runner.py`, `tests/data/msbuild_sample.log`

## 1. Command execution

```python
def split_command(cmd: str, cwd: Path) -> list[str]
```
- Expand placeholders first: `{python}` → `sys.executable`, `{worktree}` → the worktree path (passed in by callers via `cwd`'s worktree; see signatures below — implement as `expand(cmd, worktree)` then split).
- Split with `shlex.split(cmd, posix=False)` and strip one pair of surrounding double quotes from each token.
- If the first token is a relative path containing `/` or `\`, resolve it against `cwd` to an absolute, normalised Windows path (cmd.exe/CreateProcess do not handle `../Build/x64/App.exe`). Bare names (`python`, `git`) are left alone.
- No shell: no pipes/redirection support (by design).
- Run via `proc.run_streaming`, stdout and stderr both captured into the log (stderr may go to a separate file next to it — your choice, but log_forbid must see both).
- For builds with `error_parser == "msbuild"`, set env `VSLANG=1033` (forces English MSBuild/cl output; the machine is Chinese-locale) and `MSBUILDDISABLENODEREUSE=1` (resident MSBuild nodes would otherwise outlive the build and keep pipes open). Decode output as UTF-8 with `errors="replace"`.
- If `ProcResult.pipe_left_open` is True, still return a result (it only means a stray process held the pipe).

## 2. MSBuild parsing

```python
@dataclass(frozen=True)
class Issue:
    severity: str            # "error" | "warning"
    file: str                # path relative to worktree (forward slashes) when under it, else as printed; tool name (e.g. "LINK") when no location
    line: int | None; col: int | None
    code: str                # e.g. C2065, LNK1104, MSB3073
    msg: str                 # without the trailing " [....vcxproj]" project suffix
    def key(self) -> tuple   # dedupe key: (severity, file.lower(), line, code, msg)
    def baseline_key(self) -> str   # f"{file.lower()}|{code}|{msg}" (no line: lines shift between edits)

def parse_msbuild(output: str, worktree: Path | None = None) -> list[Issue]   # deduped, in first-seen order
def format_issues(issues: list[Issue]) -> str     # one per line: "file(line,col): error CODE: msg" (omit missing parts)
```
Must handle (see `tests/data/msbuild_sample.log`, which you create with at least these lines plus noise):
```
  Engine.cpp
D:\.orch-wt\T-0007\src\engine\Engine.cpp(812,5): error C2065: 'foo': undeclared identifier [D:\.orch-wt\T-0007\Code\Build\Engine.vcxproj]
D:\.orch-wt\T-0007\src\engine\Engine.cpp(812,5): error C2065: 'foo': undeclared identifier [D:\.orch-wt\T-0007\Code\Build\Engine.vcxproj]
  3>D:\.orch-wt\T-0007\src\engine\Engine.h(10): warning C4244: 'argument': conversion from 'double' to 'int', possible loss of data [D:\.orch-wt\T-0007\Code\Build\Engine.vcxproj]
Engine.obj : error LNK2019: unresolved external symbol "void __cdecl bar(void)" (?bar@@YAXXZ) referenced in function main [D:\.orch-wt\T-0007\Code\Build\App.vcxproj]
LINK : fatal error LNK1104: cannot open file 'D:\.orch-wt\T-0007\Code\Build\x64\Debug\App.exe' [D:\.orch-wt\T-0007\Code\Build\App.vcxproj]
C:\Program Files\Microsoft Visual Studio\18\Community\MSBuild\Microsoft\VC\v170\Microsoft.CppCommon.targets(254,5): error MSB8066: Custom build exited with code 1. [D:\.orch-wt\T-0007\Code\Build\App.vcxproj]
```
(`fatal error` → severity "error"; optional `N>` node prefix; paths may contain spaces; `Engine.obj : error ...` → file "Engine.obj", no line.)

## 3. Build

```python
@dataclass
class BuildResult:
    ok: bool; exit_code: int | None; timed_out: bool; aborted: bool; duration_s: float
    errors: list[Issue]; warnings: list[Issue]
    new_warnings: list[Issue]       # warnings whose baseline_key is not in the baseline
    baseline_missing: bool          # baseline configured but file absent → new_warnings = [] and this flag set
    log_path: Path

def run_build(build: BuildSpec, worktree: Path, log_path: Path, *, abort: threading.Event | None = None) -> BuildResult
def write_warning_baseline(warnings: list[Issue], path: Path) -> None   # sorted unique baseline_key lines, UTF-8
```
- cwd = `worktree / build.cwd`; timeout = `build.timeout_min * 60`; baseline path = `worktree / build.warning_baseline` if relative.
- `error_parser == "none"`: no parsing; errors = [] even on failure (callers then use the log tail).
- `ok` = exit 0 and not timed_out/aborted and no errors.
- Warnings never make a build fail in M1.
- Also provide `log_tail(path: Path, lines: int = 40) -> str` (used for prompts when there is no parser).

## 4. Tests

```python
@dataclass
class TestResult:
    name: str; ok: bool; exit_code: int | None; timed_out: bool; aborted: bool; duration_s: float
    crashed: bool                   # no_crash and process ended (not timeout) with non-zero exit
    forbidden_hits: list[str]       # log_forbid substrings found in stdout+stderr
    log_path: Path

def run_test(test: TestSpec, worktree: Path, log_path: Path, *, abort: threading.Event | None = None) -> TestResult
def run_tests(tests: list[TestSpec], worktree: Path, out_dir: Path, round: int, *, abort=None, stop_on_fail: bool = True) -> list[TestResult]
    # logs at out_dir / f"r{round}.test.{name}.log"
```
- cwd = `worktree / test.cwd`; timeout = `test.timeout_sec`.
- Timeout: `ok` = `test.timeout_is_pass and not forbidden_hits` (timeout = "ran to completion"); otherwise fail.
- Non-timeout: `ok` = not crashed and not forbidden_hits and (exit_code == 0 or not pass_if.no_crash).
- Aborted → ok False.

## 5. Tests (pytest, no MSBuild needed)
- parse_msbuild on the sample: exact issues, dedupe, relative paths, LNK/no-location, MSB with spaces in path, warning severity
- format_issues output
- split_command: quoted exe with spaces, relative exe resolved against cwd, `{python}` placeholder
- run_build with a fake build: `{python} -c "..."` printing the sample and exiting 1 → errors parsed, ok False; exit 0 + only warnings → ok True; baseline present/absent/missing-file behaviour; timeout via sleep
- run_test: pass, non-zero exit (crash), forbidden substring (incl. Chinese "崩溃" printed to stderr), timeout counted as pass / as fail when timeout_is_pass False
