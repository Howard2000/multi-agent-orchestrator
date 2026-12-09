# M1-03: Codex worker invocation

Read first: `specs/_conventions.md`, `DESIGN.md` §0 and §6, existing `src/orch/config.py` (CodexConfig, Profile).

## Files
- create `src/orch/codex.py`, `src/orch/proc.py`
- create `tests/fake_codex.py`, `tests/test_codex.py`

## Facts about the real CLI (measured, codex-cli 0.167.0)
- Invoked through a `.cmd` wrapper which forwards `%*`. cmd re-parses arguments, so **the prompt is always written to stdin** (UTF-8, no BOM) and the last argument is `-`.
- New turn: `<wrapper> exec <common_args> -m <model> -c model_reasoning_effort=<e> -c sandbox_mode=<s> -o <final.md> --cd <dir> -`
- Resume: `<wrapper> exec resume <common_args> -m <model> -c model_reasoning_effort=<e> -c sandbox_mode=<s> -o <final.md> <session_id> -` (resume does not accept `-s`; always use `-c sandbox_mode=`). Run the process with `cwd=<dir>` in both cases.
- `--json` (in common_args) prints JSONL on stdout, e.g.
  ```
  {"type":"thread.started","thread_id":"01a1af8a-c8ce-7b92-bba7-b69da1a60aab"}
  {"type":"item.completed","item":{"id":"item_0","type":"error","message":"Codex is ignoring 1 unrecognized configuration setting. ..."}}
  {"type":"turn.started"}
  {"type":"item.completed","item":{"id":"item_2","type":"agent_message","text":"ONE."}}
  {"type":"turn.completed","usage":{"input_tokens":10905,"cached_input_tokens":0,"cache_write_input_tokens":0,"output_tokens":6,"reasoning_output_tokens":0}}
  ```
  Other item types seen in practice: `command_execution` (fields like `command`, `exit_code`, `status`), `file_change` (`changes: [{path, kind}]`), `reasoning`. There may also be `item.started`/`item.updated`, `turn.failed` (`error.message`) and top-level `error`. **Format changes between versions: parse defensively, never crash on unknown or malformed lines.**
- The "unrecognized configuration setting" error items are harmless warnings and must not count as errors.

## 1. `proc.py` (shared with the build/test runner later)

```python
@dataclass
class ProcResult: exit_code: int | None; timed_out: bool; aborted: bool; duration_s: float

def kill_tree(pid: int) -> None          # psutil: kill all descendants then the process; ignore NoSuchProcess
def run_streaming(args: list[str], *, cwd: Path, stdin_text: str | None, encoding: str = "utf-8",
                  timeout_s: float | None, on_stdout_line: Callable[[str], None] | None = None,
                  stderr_path: Path | None = None, abort: threading.Event | None = None,
                  env: dict | None = None) -> ProcResult
```
- `subprocess.Popen` with an argument list (no `shell=True`), stdin/stdout pipes, stdout decoded with `encoding`, `errors="replace"`, line by line in a reader thread; stderr written to `stderr_path` (or discarded).
- stdin text is written then closed (encode explicitly, no BOM).
- On timeout or when `abort` is set (poll every ~0.2 s): `kill_tree`, mark `timed_out`/`aborted`, `exit_code` = whatever the process returned or None.

## 2. `codex.py`

```python
@dataclass
class CodexTurn:
    session_id: str | None
    exit_code: int | None
    final_message: str            # content of the -o file ('' if absent)
    tokens_in: int; tokens_cached_in: int; tokens_out: int; tokens_reasoning_out: int
    duration_s: float
    timed_out: bool; aborted: bool
    errors: list[str]             # real errors (turn.failed, error items/events), excluding config warnings
    ok: bool                      # exit_code == 0 and not timed_out/aborted and no turn.failed

class EventParser:
    session_id: str | None; usage totals (summed over all turn.completed); last_agent_message: str | None; errors: list[str]
    def feed(self, line: str) -> dict | None
        # returns a normalised event for monitoring or None (blank/malformed/uninteresting):
        # {"kind": "session", "session": id} | {"kind": "message", "text"} | {"kind": "command", "cmd", "exit"}
        # | {"kind": "file_change", "paths": [...]} | {"kind": "usage", ...} | {"kind": "error", "msg"} | {"kind": "other", "raw_type"}
        # only emit command/file_change on item.completed (not started/updated)

def build_args(codex: CodexConfig, profile: Profile, *, sandbox: str, final_path: Path,
               cwd: Path, resume_session: str | None = None) -> list[str]

def run_turn(codex: CodexConfig, profile: Profile, prompt: str, *, cwd: Path, sandbox: str,
             out_dir: Path, round: int, resume_session: str | None = None,
             timeout_s: float | None = None, on_event: Callable[[dict], None] | None = None,
             abort: threading.Event | None = None) -> CodexTurn
```
- `build_args` returns `[str(codex.wrapper), ...]` exactly in the order shown above; `codex.common_args` inserted right after `exec` / `exec resume`.
- `run_turn` writes raw stdout lines to `out_dir/r<round>.codex.jsonl`, stderr to `out_dir/r<round>.codex.stderr.txt`, final message to `out_dir/r<round>.final.md` (via `-o`); feeds every line to an `EventParser`, calling `on_event` for each non-None normalised event. If `prompt_via_stdin` is false raise ValueError (unsupported, by design).
- `.cmd`/`.bat` wrappers: Python's `Popen` handles them via cmd.exe when given a list; do not add `shell=True`.

## 3. Test double `tests/fake_codex.py`
A Python script that mimics the CLI: parses the argument list (`exec`, optional `resume <sid>`, `-m`, `-c k=v`, `-o`, `--cd`, trailing `-`), reads the whole stdin as UTF-8, then according to env `FAKE_CODEX_MODE`:
- `ok` (default): prints thread.started (new uuid, or the resume sid), one config-warning error item, turn.started, a command_execution item.completed, an agent_message echoing the first 40 chars of the prompt, turn.completed with usage; writes the message to `-o`; exit 0.
- `fail`: prints thread.started then `turn.failed`; exit 1.
- `hang`: prints thread.started, then sleeps 60 s (and spawns a child `python -c "import time; time.sleep(60)"` to test tree kill).
- `garbage`: prints non-JSON lines and a truncated JSON line mixed with an `ok` sequence.
It also writes the received argv and stdin to `$FAKE_CODEX_LOG` (JSON) if set, so tests can assert on them.
Tests create a `fake.cmd` in `tmp_path` containing `@"<sys.executable>" "<path to fake_codex.py>" %*` and use it as `CodexConfig.wrapper`.

## 4. Tests (minimum)
- build_args new vs resume exact lists
- run_turn ok: session id, summed usage, final_message, errors empty, ok True, jsonl file written, on_event received command + message; prompt containing `& | < > "` and Chinese arrives intact on stdin (check FAKE_CODEX_LOG)
- resume passes sid and returns it
- fail → ok False, errors contains the turn.failed message
- hang with timeout_s=2 → timed_out True, finishes in < 10 s, spawned child is dead (psutil)
- abort event set from another thread → aborted True
- garbage lines tolerated
- EventParser unit tests incl. unknown type → kind other, item.started ignored
