"""Invoke Codex workers and normalize their version-dependent JSONL events."""

from collections.abc import Callable, Iterable
from codecs import getincrementaldecoder
from dataclasses import dataclass, field
from datetime import date, datetime
import json
import tempfile
from pathlib import Path
import re
import threading

from orch.config import (
    CodexConfig, Profile, _DEFAULT_SANDBOX_ERROR_PATTERNS, _DEFAULT_UNAVAILABLE_PATTERNS,
)
from orch.events import usage_delta
from orch.proc import ProcResult, run_streaming
from orch.quota import BUILTIN_QUOTA_PATTERNS, match_quota, parse_reset
from orch.workers import WorkerTurn, _earlier_logs, _open_attempt_log, _version, merge_env


class CodexError(Exception):
    """A Codex turn's artifacts could not be read or written."""


CodexTurn = WorkerTurn


_SESSION_ID = re.compile(r"[0-9A-Za-z][0-9A-Za-z-]*")
_session_files: dict[tuple[Path, str], Path] = {}
_session_files_lock = threading.Lock()


def session_file(home: Path, session: str, around: Iterable[datetime]) -> Path | None:
    """Find a Codex rollout near the local dates of its session events."""
    if _SESSION_ID.fullmatch(session) is None:
        return None
    key = home, session
    with _session_files_lock:
        cached = _session_files.get(key)
        if cached is not None:
            try:
                if cached.is_file():
                    return cached
            except OSError:
                pass
            del _session_files[key]

    try:
        days = [(ts.astimezone().date() if ts.tzinfo is not None else ts.date()).toordinal() for ts in around]
    except (OSError, OverflowError, ValueError):
        return None
    if not days:
        days = [date.today().toordinal()]
    last = min(date.max.toordinal(), max(days) + 1)
    first = max(1, min(days) - 1, last - 9)
    for ordinal in range(first, last + 1):
        day = date.fromordinal(ordinal)
        directory = home / "sessions" / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}"
        try:
            for path in sorted(directory.glob(f"rollout-*-{session}.jsonl")):
                if path.is_file():
                    with _session_files_lock:
                        _session_files[key] = path
                    return path
        except OSError:
            continue
    return None


_SHELL_WRAPPER = re.compile(
    r'^"?[A-Za-z]:\\\\?(?:[^"]*\\\\?)*(?:powershell|pwsh)(?:\.exe)?"?\s+(?:-NoProfile\s+)?-Command\s+(.+)$',
    re.IGNORECASE | re.DOTALL)


def display_command(cmd: str) -> str:
    """The command the worker meant, without its PowerShell launcher and JSON-style escaping.

    Codex on Windows records e.g. `"C:\\\\WINDOWS\\\\...\\\\powershell.exe" -Command "rg -n \\"x\\" src"`.
    Used by every view of `agent_event` commands (API activity summaries, TUI log).
    """
    match = _SHELL_WRAPPER.match(cmd.strip())
    if not match:
        return cmd
    inner = match.group(1).strip()
    if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in "\"'":
        quote, inner = inner[0], inner[1:-1]
        if quote == '"':
            inner = inner.replace('\\"', '"')
    return inner.replace("\\\\", "\\")


def _decode_event(line: str) -> dict | None:
    try:
        event = json.loads(line.lstrip("\ufeff"))
    except (ValueError, RecursionError):
        return None
    return event if isinstance(event, dict) and isinstance(event.get("type"), str) else None


def _usage(usage: dict) -> dict[str, int]:
    counts = {}
    for target, source in (
        ("tokens_in", "input_tokens"),
        ("tokens_cached_in", "cached_input_tokens"),
        ("tokens_out", "output_tokens"),
        ("tokens_reasoning_out", "reasoning_output_tokens"),
    ):
        value = usage.get(source, 0)
        counts[target] = value if type(value) is int and value >= 0 else 0
    return counts


def _prior_session_usage(out_dir: Path, session: str, before: tuple[int, int]) -> dict[str, int]:
    """Find the last completed total, skipping interrupted attempts and other threads."""
    for path in _earlier_logs(out_dir, "codex", before):
        total = None
        thread = None
        try:
            with path.open(encoding="utf-8-sig", errors="replace") as stream:
                for line in stream:
                    event = _decode_event(line)
                    if event is None:
                        continue
                    if event["type"] == "thread.started":
                        thread = event.get("thread_id")
                        if thread != session:
                            break
                    elif event["type"] == "turn.completed" and isinstance(event.get("usage"), dict):
                        total = _usage(event["usage"])
        except OSError:
            continue
        if thread == session and total is not None:
            return total
    return {}


@dataclass
class EventParser:
    session_id: str | None = None
    tokens_in: int = 0
    tokens_cached_in: int = 0
    tokens_out: int = 0
    tokens_reasoning_out: int = 0
    last_agent_message: str | None = None
    errors: list[str] = field(default_factory=list)
    turn_failed: bool = False
    unavailable_patterns: tuple[re.Pattern[str], ...] = field(default_factory=lambda: tuple(
        re.compile(pattern, re.IGNORECASE) for pattern in _DEFAULT_UNAVAILABLE_PATTERNS
    ))
    unavailable_streak: int = 0
    last_unavailable_message: str | None = None
    sandbox_error_patterns: tuple[re.Pattern[str], ...] = field(default_factory=lambda: tuple(
        re.compile(pattern, re.IGNORECASE) for pattern in _DEFAULT_SANDBOX_ERROR_PATTERNS
    ))
    sandbox_error: str | None = None
    quota_patterns: tuple[re.Pattern[str], ...] = field(default_factory=lambda: tuple(
        re.compile(pattern, re.IGNORECASE) for pattern in BUILTIN_QUOTA_PATTERNS
    ))
    quota_streak: int = 0
    last_quota_message: str | None = None
    resume_session: str | None = None
    prior_usage: dict[str, int] = field(default_factory=dict)

    def detect_sandbox_error(self, message: str) -> bool:
        if self.sandbox_error is not None:
            return False
        for pattern in self.sandbox_error_patterns:
            if match := pattern.search(message):
                start = message.rfind("\n", 0, match.start()) + 1
                end = message.find("\n", match.end())
                self.sandbox_error = message[start:end if end != -1 else len(message)].rstrip("\r")
                return True
        return False

    def _error(self, message: object, *, failure: bool = False) -> dict | None:
        if not isinstance(message, str) or not message:
            if not failure:
                return None
            message = "Codex turn failed"
        sandbox_error = self.detect_sandbox_error(message)
        if not sandbox_error and not failure and "unrecognized configuration setting" in message.casefold():
            return None
        self.errors.append(message)
        if match_quota(message, self.quota_patterns):
            self.quota_streak += 1
            self.last_quota_message = message
            self.unavailable_streak = 0
        else:
            self.quota_streak = 0
            if any(pattern.search(message) for pattern in self.unavailable_patterns):
                self.unavailable_streak += 1
                self.last_unavailable_message = message
            else:
                self.unavailable_streak = 0
        return {"kind": "error", "msg": message}

    def feed(self, line: str) -> dict | None:
        """Ignore malformed data; usage events contain this turn's token counts."""
        event = self._parse(line)
        if event is not None and event["kind"] in {"command", "file_change", "message", "usage"}:
            self.unavailable_streak = 0
            self.quota_streak = 0
        return event

    def _parse(self, line: str) -> dict | None:
        event = _decode_event(line)
        if event is None:
            return None
        kind = event["type"]
        if kind in ("item.started", "item.updated"):
            return None
        if kind == "thread.started":
            session = event.get("thread_id")
            if not isinstance(session, str) or not session:
                return None
            self.session_id = session
            return {"kind": "session", "session": session}
        if kind == "turn.completed":
            usage = event.get("usage")
            if not isinstance(usage, dict):
                return None
            counts = _usage(usage)
            if self.prior_usage and self.session_id == self.resume_session:
                counts = usage_delta(counts, self.prior_usage)
            # Each completion replaces the previous snapshot in this attempt.
            for key, count in counts.items():
                setattr(self, key, count)
            return {"kind": "usage", **counts}
        if kind in ("turn.failed", "error"):
            failure = kind == "turn.failed"
            self.turn_failed |= failure
            error = event.get("error")
            message = (error.get("message") if isinstance(error, dict)
                       else error if isinstance(error, str) else event.get("message"))
            return self._error(message, failure=failure)
        if kind == "item.completed":
            item = event.get("item")
            if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                return None
            kind = item["type"]
            if kind == "error":
                return self._error(item.get("message"))
            if kind == "agent_message":
                message = item.get("text")
                if not isinstance(message, str):
                    return None
                self.last_agent_message = message
                return {"kind": "message", "text": message}
            if kind == "command_execution":
                command = item.get("command")
                if not isinstance(command, str):
                    return None
                code = item.get("exit_code")
                return {"kind": "command", "cmd": command,
                        "exit": code if type(code) is int else None}
            if kind == "file_change":
                changes = item.get("changes")
                if not isinstance(changes, list):
                    return None
                return {"kind": "file_change", "paths": [
                    change["path"] for change in changes
                    if isinstance(change, dict) and isinstance(change.get("path"), str)
                ]}
        return {"kind": "other", "raw_type": kind}


def build_args(
    codex: CodexConfig, profile: Profile, *, sandbox: str, final_path: Path,
    cwd: Path, resume_session: str | None = None,
) -> list[str]:
    args = [str(codex.wrapper), "exec"]
    if resume_session is not None:
        args.append("resume")
    args.extend(codex.common_args)
    args.extend(["-m", profile.model, "-c", f"model_reasoning_effort={profile.effort}",
                 "-c", f"sandbox_mode={sandbox}", "-o", str(final_path)])
    args.extend(["--cd", str(cwd)] if resume_session is None else [resume_session])
    args.append("-")
    return args


class _TurnAbort(threading.Event):
    """Combine the turn's internal stop signal with the caller's abort."""

    def __init__(self, caller: threading.Event | None, poll_stderr: Callable[[], bool]) -> None:
        super().__init__()
        self.caller = caller
        self.poll_stderr = poll_stderr
        self.user_aborted = False

    def is_set(self) -> bool:
        self.user_aborted |= self.caller is not None and self.caller.is_set()
        if not self.user_aborted and not super().is_set() and self.poll_stderr():
            self.set()
        return self.user_aborted or super().is_set()

    def stopped_internally(self) -> bool:
        return super().is_set()


def run_turn(
    codex: CodexConfig, profile: Profile, prompt: str, *, cwd: Path, sandbox: str,
    out_dir: Path, round: int, resume_session: str | None = None,
    timeout_s: float | None = None, on_event: Callable[[dict], None] | None = None,
    abort: threading.Event | None = None, env: dict[str, str] | None = None,
    on_spawn: Callable[[int], None] | None = None,
) -> WorkerTurn:
    if not codex.prompt_via_stdin:
        raise ValueError("codex.prompt_via_stdin must be true; argument prompts are unsupported")
    out_dir = out_dir.resolve()
    final_path = out_dir / f"r{round}.final.md"
    stderr_path = out_dir / f"r{round}.codex.stderr.txt"
    builtins = BUILTIN_QUOTA_PATTERNS if codex.quota_builtin_patterns else ()
    parser = EventParser(
        resume_session=resume_session,
        quota_patterns=tuple(re.compile(pattern, re.IGNORECASE)
                             for pattern in (*builtins, *codex.quota_patterns)),
        unavailable_patterns=tuple(re.compile(pattern, re.IGNORECASE)
                                   for pattern in codex.unavailable_patterns),
        sandbox_error_patterns=tuple(re.compile(pattern, re.IGNORECASE)
                                     for pattern in codex.sandbox_error_patterns),
    )
    stderr_decoder = getincrementaldecoder(codex.encoding)(errors="replace")
    stderr_offset = 0
    stderr_partial = ""

    def poll_stderr(*, final: bool = False) -> bool:
        nonlocal stderr_offset, stderr_partial
        if not parser.sandbox_error_patterns or parser.sandbox_error is not None:
            return False
        # The process runner redirects stderr directly to disk. Read only the bytes
        # appended since the previous poll and keep any incomplete line for next time.
        try:
            with stderr_path.open("rb") as stream:
                stream.seek(stderr_offset)
                chunk = stream.read()
                stderr_offset = stream.tell()
        except FileNotFoundError:
            return False
        lines = (stderr_partial + stderr_decoder.decode(chunk, final=final)).splitlines(keepends=True)
        stderr_partial = ""
        if not final and lines and not lines[-1].endswith(("\n", "\r")):
            stderr_partial = lines.pop()
        for line in lines:
            message = line.rstrip("\r\n").lstrip("\ufeff")
            if parser.detect_sandbox_error(message):
                parser.errors.append(message)
                return True
        return False

    turn_abort = _TurnAbort(abort, poll_stderr)
    quota_abort_message: str | None = None
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        # Retrying a round must not return a previous invocation's final message.
        final_path.unlink(missing_ok=True)
        log, attempt = _open_attempt_log(out_dir, round, "codex")
        with log:
            if resume_session is not None:
                parser.prior_usage = _prior_session_usage(out_dir, resume_session, (round, attempt))

            def stdout_line(line: str) -> None:
                nonlocal quota_abort_message
                log.write(line)
                log.flush()
                event = parser.feed(line)
                if not turn_abort.stopped_internally():
                    if parser.sandbox_error is not None or parser.unavailable_streak >= codex.unavailable_after:
                        turn_abort.set()
                    elif parser.quota_streak >= codex.quota_after:
                        quota_abort_message = parser.last_quota_message
                        turn_abort.set()
                if event is not None and on_event is not None:
                    on_event(event)

            result = run_streaming(
                build_args(codex, profile, sandbox=sandbox, final_path=final_path,
                           cwd=cwd.resolve(), resume_session=resume_session),
                cwd=cwd, stdin_text=prompt, encoding=codex.encoding,
                timeout_s=timeout_s, on_spawn=on_spawn, on_stdout_line=stdout_line,
                stderr_path=stderr_path, abort=turn_abort,
                env=merge_env(codex.env, env),
            )
        poll_stderr(final=True)
        try:
            final_message = final_path.read_text(encoding="utf-8").lstrip("\ufeff")
        except FileNotFoundError:
            final_message = ""
    except (OSError, UnicodeError) as exc:
        raise CodexError(f"{out_dir} (round {round}): {exc}") from exc
    aborted = turn_abort.user_aborted or (abort is not None and abort.is_set())
    sandbox_broken = parser.sandbox_error is not None and not aborted
    quota_message = None
    if not sandbox_broken and not aborted and not result.timed_out:
        quota_message = quota_abort_message
        if quota_message is None and (result.exit_code != 0 or parser.turn_failed) and parser.quota_streak:
            quota_message = parser.last_quota_message
    quota = quota_message is not None
    unavailable = (turn_abort.stopped_internally() and not quota and not sandbox_broken
                   and not aborted and not result.timed_out)
    return CodexTurn(
        session_id=parser.session_id, exit_code=result.exit_code,
        final_message=final_message, tokens_in=parser.tokens_in,
        tokens_cached_in=parser.tokens_cached_in, tokens_out=parser.tokens_out,
        tokens_reasoning_out=parser.tokens_reasoning_out, duration_s=result.duration_s,
        timed_out=result.timed_out, aborted=aborted, errors=parser.errors,
        unavailable=unavailable,
        unavailable_message=parser.last_unavailable_message if unavailable else None,
        sandbox_broken=sandbox_broken,
        sandbox_error=parser.sandbox_error if sandbox_broken else None,
        quota=quota, quota_message=quota_message,
        quota_reset_at=parse_reset(quota_message, datetime.now().astimezone()) if quota_message else None,
        ok=(result.exit_code == 0 and not result.timed_out and not aborted
            and not quota and not unavailable and not sandbox_broken and not parser.turn_failed),
    )


class CodexWorker:
    type = "codex"

    def __init__(self, config: CodexConfig) -> None:
        self.config = config
        self.name = config.name

    def run_turn(
        self, profile: Profile, prompt: str, *, cwd: Path, sandbox: str,
        out_dir: Path, round: int, resume_session: str | None = None,
        timeout_s: float | None = None, on_event: Callable[[dict], None] | None = None,
        abort: threading.Event | None = None, env: dict[str, str] | None = None,
        on_spawn: Callable[[int], None] | None = None,
    ) -> WorkerTurn:
        return run_turn(self.config, profile, prompt, cwd=cwd, sandbox=sandbox,
                        out_dir=out_dir, round=round, resume_session=resume_session,
                        timeout_s=timeout_s, on_event=on_event, abort=abort, env=env,
                        on_spawn=on_spawn)

    def version(self) -> str | None:
        return _version(str(self.config.wrapper), self.config.encoding, self.config.env)

    def supports_read_only(self) -> bool:
        return True

    def reports_cost(self) -> bool:
        return False

    def supports_sandbox_exec(self) -> bool:
        return True

    def sandbox_exec(
        self, args: list[str], *, cwd: Path, sandbox: str, env: dict[str, str] | None,
        timeout_s: float | None, log_path: Path, abort: threading.Event | None = None,
        on_spawn: Callable[[int], None] | None = None,
    ) -> ProcResult:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            # Keep stderr separate while streaming, then append it to the same log.
            # Two handles writing at independent offsets would corrupt the log.
            with tempfile.TemporaryDirectory(dir=log_path.parent) as temporary:
                stderr = Path(temporary) / "stderr.txt"
                with log_path.open("w", encoding="utf-8", newline="") as log:
                    try:
                        result = run_streaming(
                            [str(self.config.wrapper), "sandbox", "-c",
                             f"sandbox_mode={sandbox}", "--", *args],
                            cwd=cwd, stdin_text=None, encoding=self.config.encoding,
                            timeout_s=timeout_s, on_spawn=on_spawn, on_stdout_line=log.write,
                            stderr_path=stderr, abort=abort,
                            env=merge_env(self.config.env, env),
                        )
                    finally:
                        if stderr.exists():
                            log.write(stderr.read_text(encoding=self.config.encoding, errors="replace"))
            return result
        except (OSError, UnicodeError) as exc:
            raise CodexError(f"{log_path}: {exc}") from exc
