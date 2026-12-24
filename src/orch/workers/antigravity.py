"""Headless Antigravity CLI (`agy`) worker adapter and stream-json parser."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
import json
from pathlib import Path
import re
import threading

from orch.config import AntigravityConfig, Profile, _DEFAULT_UNAVAILABLE_PATTERNS
from orch.proc import ProcResult, run_streaming
from orch.quota import BUILTIN_QUOTA_PATTERNS, match_quota, parse_reset
from orch.workers import WorkerTurn, _version, merge_env


class AntigravityError(Exception):
    """An Antigravity turn's artifacts could not be read or written."""


_FILE_CHANGE_TOOLS = frozenset({
    "write_to_file",
    "write_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "sed_file",
    "notebook_edit",
})
_PATH_KEYS = ("Path", "TargetFile", "file_path", "path")
_LOG_NAME_RE = re.compile(r"^r(\d+)(?:\.(\d+))?\.agy\.jsonl$")


def _nonneg_int(usage: dict, key: str) -> int:
    value = usage.get(key, 0)
    return value if type(value) is int and value >= 0 else 0


def _prior_session_usage(
    out_dir: Path, session_id: str, *, before: tuple[int, int],
) -> tuple[int, int, int, int]:
    """Return the latest cumulative result.usage for the session before this attempt."""
    candidates: list[tuple[tuple[int, int], Path]] = []
    for path in out_dir.glob("r*.agy.jsonl"):
        if match := _LOG_NAME_RE.fullmatch(path.name):
            attempt = (int(match.group(1)), int(match.group(2) or 1))
            if attempt < before:
                candidates.append((attempt, path))
    for _, path in sorted(candidates, reverse=True):
        try:
            lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            try:
                event = json.loads(line.lstrip("\ufeff"))
            except (ValueError, RecursionError):
                continue
            if not isinstance(event, dict) or event.get("event") != "result":
                continue
            res = event.get("result")
            if not isinstance(res, dict):
                continue
            cid = res.get("conversation_id") or event.get("conversation_id")
            if cid != session_id:
                continue
            usage = res.get("usage")
            if isinstance(usage, dict):
                return (
                    _nonneg_int(usage, "input_tokens"),
                    _nonneg_int(usage, "cache_read_tokens"),
                    _nonneg_int(usage, "output_tokens"),
                    _nonneg_int(usage, "thinking_tokens"),
                )
    return (0, 0, 0, 0)


@dataclass
class EventParser:
    prior_usage: tuple[int, int, int, int] = (0, 0, 0, 0)
    unavailable_patterns: tuple[re.Pattern[str], ...] = field(default_factory=lambda: tuple(
        re.compile(pattern, re.IGNORECASE) for pattern in _DEFAULT_UNAVAILABLE_PATTERNS
    ))
    quota_patterns: tuple[re.Pattern[str], ...] = field(default_factory=lambda: tuple(
        re.compile(pattern, re.IGNORECASE) for pattern in BUILTIN_QUOTA_PATTERNS
    ))
    session_id: str | None = None
    final_message: str = ""
    tokens_in: int = 0
    tokens_cached_in: int = 0
    tokens_out: int = 0
    tokens_reasoning_out: int = 0
    errors: list[str] = field(default_factory=list)
    result_seen: bool = False
    unavailable: bool = False
    unavailable_message: str | None = None
    quota: bool = False
    quota_message: str | None = None
    quota_reset_at: datetime | None = None
    _step_usages: dict[int, tuple[int, int, int, int]] = field(default_factory=dict)
    _step_texts: dict[int, list[str]] = field(default_factory=dict)

    def _capture_session(self, candidate: object, events: list[dict]) -> None:
        if isinstance(candidate, str) and candidate and candidate != self.session_id:
            self.session_id = candidate
            events.append({"kind": "session", "session": candidate})

    def feed(self, line: str) -> list[dict]:
        try:
            event = json.loads(line.lstrip("\ufeff"))
        except (ValueError, RecursionError):
            return []
        if not isinstance(event, dict):
            return []
        kind = event.get("event")
        events: list[dict] = []
        self._capture_session(event.get("conversation_id"), events)

        if kind == "step_update":
            step = event.get("step_update")
            if not isinstance(step, dict):
                return events
            self._capture_session(step.get("conversation_id"), events)
            step_index = step.get("step_index")
            step_type = step.get("step_type")
            state = step.get("state")

            if step_type == "agent_response" and type(step_index) is int:
                delta = step.get("text_delta")
                if isinstance(delta, str) and delta:
                    self._step_texts.setdefault(step_index, []).append(delta)
                if state == "DONE":
                    text = "".join(self._step_texts.pop(step_index, ())).strip()
                    if text:
                        events.append({"kind": "message", "text": text})
            elif step_type == "tool" and state == "DONE":
                tool_info = step.get("tool_info")
                if isinstance(tool_info, dict):
                    tool_name = step.get("tool_name")
                    if not isinstance(tool_name, str) or not tool_name:
                        tool_name = tool_info.get("name")
                    params = tool_info.get("parameters")
                    params = params if isinstance(params, dict) else {}
                    if tool_name == "run_command" and isinstance(params.get("CommandLine"), str):
                        exit_code = 1 if tool_info.get("error") else 0
                        events.append({"kind": "command", "cmd": params["CommandLine"], "exit": exit_code})
                    elif tool_name in _FILE_CHANGE_TOOLS:
                        for path_key in _PATH_KEYS:
                            path = params.get(path_key)
                            if isinstance(path, str) and path:
                                events.append({"kind": "file_change", "paths": [path]})
                                break

            if state == "DONE" and type(step_index) is int:
                usage = step.get("usage")
                if isinstance(usage, dict):
                    self._step_usages[step_index] = (
                        _nonneg_int(usage, "input_tokens"),
                        _nonneg_int(usage, "cache_read_tokens"),
                        _nonneg_int(usage, "output_tokens"),
                        _nonneg_int(usage, "thinking_tokens"),
                    )

        elif kind == "result":
            res = event.get("result")
            if not isinstance(res, dict):
                return events
            self.result_seen = True
            self._capture_session(res.get("conversation_id"), events)
            response = res.get("response")
            self.final_message = response if isinstance(response, str) else ""

            if self._step_usages:
                non_cached = sum(item[0] for item in self._step_usages.values())
                cache_read = sum(item[1] for item in self._step_usages.values())
                output = sum(item[2] for item in self._step_usages.values())
                thinking = sum(item[3] for item in self._step_usages.values())
            else:
                usage = res.get("usage")
                usage = usage if isinstance(usage, dict) else {}
                p_in, p_cache, p_out, p_think = self.prior_usage
                non_cached = max(0, _nonneg_int(usage, "input_tokens") - p_in)
                cache_read = max(0, _nonneg_int(usage, "cache_read_tokens") - p_cache)
                output = max(0, _nonneg_int(usage, "output_tokens") - p_out)
                thinking = max(0, _nonneg_int(usage, "thinking_tokens") - p_think)

            # pipeline.py computes billable = tokens_in - tokens_cached_in + tokens_out.
            self.tokens_cached_in = cache_read
            self.tokens_in = non_cached + cache_read
            self.tokens_out = output
            self.tokens_reasoning_out = thinking
            events.append({
                "kind": "usage",
                "tokens_in": self.tokens_in,
                "tokens_cached_in": self.tokens_cached_in,
                "tokens_out": self.tokens_out,
                "tokens_reasoning_out": self.tokens_reasoning_out,
            })

            status = res.get("status")
            if status != "SUCCESS":
                raw_error = res.get("error")
                message = (raw_error if isinstance(raw_error, str) and raw_error
                           else (self.final_message or f"Antigravity result: {status}"))
                self.errors.append(message)
                events.append({"kind": "error", "msg": message})
                if match_quota(message, self.quota_patterns):
                    self.quota = True
                    self.quota_message = message
                    self.quota_reset_at = parse_reset(message, datetime.now().astimezone())
                elif any(pattern.search(message) for pattern in self.unavailable_patterns):
                    self.unavailable = True
                    self.unavailable_message = message

        return events


def build_args(
    config: AntigravityConfig, profile: Profile, resume_session: str | None = None,
    *, sandbox: str = "workspace-write",
) -> list[str]:
    effective_mode = "plan" if sandbox == "read-only" else config.mode
    use_sandbox = (
        True if sandbox == "read-only"
        else False if sandbox == "danger-full-access"
        else config.sandbox
    )
    args = [
        config.executable,
        "--input-format", "stream-json",
        "--output-format", "stream-json",
    ]
    if effective_mode != "plan":
        # agy ignores --mode plan when slash command expansion is disabled.
        args.append("--disable-slash-commands")
    args.extend([
        "--mode", effective_mode,
        "--model", profile.model,
        "--effort", profile.effort,
    ])
    if use_sandbox:
        args.append("--sandbox")
    args.extend(config.common_args)
    if resume_session is not None:
        args.extend(["--conversation", resume_session])
    return args


class AntigravityWorker:
    type = "antigravity"

    def __init__(self, config: AntigravityConfig) -> None:
        self.config = config
        self.name = config.name

    def run_turn(
        self, profile: Profile, prompt: str, *, cwd: Path, sandbox: str,
        out_dir: Path, round: int, resume_session: str | None = None,
        timeout_s: float | None = None, on_event: Callable[[dict], None] | None = None,
        abort: threading.Event | None = None, env: dict[str, str] | None = None,
        on_spawn: Callable[[int], None] | None = None,
    ) -> WorkerTurn:
        out_dir = out_dir.resolve()
        final_path = out_dir / f"r{round}.final.md"
        log_path = out_dir / f"r{round}.agy.jsonl"
        builtins = BUILTIN_QUOTA_PATTERNS if self.config.quota_builtin_patterns else ()
        parser = EventParser(
            unavailable_patterns=tuple(
                re.compile(pattern, re.IGNORECASE) for pattern in self.config.unavailable_patterns
            ),
            quota_patterns=tuple(
                re.compile(pattern, re.IGNORECASE) for pattern in (*builtins, *self.config.quota_patterns)
            ),
        )
        stdin_payload = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            attempt = 1
            while True:
                try:
                    log = log_path.open("x", encoding="utf-8", newline="")
                    break
                except FileExistsError:
                    attempt += 1
                    log_path = out_dir / f"r{round}.{attempt}.agy.jsonl"
            with log:
                final_path.unlink(missing_ok=True)
                if resume_session is not None:
                    parser.prior_usage = _prior_session_usage(out_dir, resume_session, before=(round, attempt))

                def stdout_line(line: str) -> None:
                    log.write(line)
                    log.flush()
                    for event in parser.feed(line):
                        if on_event is not None:
                            on_event(event)

                result = run_streaming(
                    build_args(self.config, profile, resume_session, sandbox=sandbox), cwd=cwd,
                    stdin_text=stdin_payload, encoding=self.config.encoding, timeout_s=timeout_s,
                    on_spawn=on_spawn, on_stdout_line=stdout_line,
                    stderr_path=out_dir / f"r{round}.agy.stderr.txt",
                    abort=abort, env=merge_env(self.config.env, env),
                )
            final_path.write_text(parser.final_message, encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise AntigravityError(f"{out_dir} (round {round}): {exc}") from exc
        if not parser.result_seen and not result.timed_out and not result.aborted:
            parser.errors.append("Antigravity CLI exited without a result event")
        return WorkerTurn(
            session_id=parser.session_id,
            exit_code=result.exit_code,
            final_message=parser.final_message,
            tokens_in=parser.tokens_in,
            tokens_cached_in=parser.tokens_cached_in,
            tokens_out=parser.tokens_out,
            tokens_reasoning_out=parser.tokens_reasoning_out,
            duration_s=result.duration_s,
            timed_out=result.timed_out,
            aborted=result.aborted,
            errors=parser.errors,
            unavailable=parser.unavailable,
            unavailable_message=parser.unavailable_message,
            sandbox_broken=False,
            quota=parser.quota,
            quota_message=parser.quota_message,
            quota_reset_at=parser.quota_reset_at,
            ok=(result.exit_code == 0 and not result.timed_out and not result.aborted
                and parser.result_seen and not parser.errors
                and not parser.quota and not parser.unavailable),
        )

    def version(self) -> str | None:
        return _version(self.config.executable, self.config.encoding, self.config.env)

    def supports_read_only(self) -> bool:
        return False

    def reports_cost(self) -> bool:
        return False

    def supports_sandbox_exec(self) -> bool:
        return False

    def sandbox_exec(
        self, args: list[str], *, cwd: Path, sandbox: str, env: dict[str, str] | None,
        timeout_s: float | None, log_path: Path, abort: threading.Event | None = None,
        on_spawn: Callable[[int], None] | None = None,
    ) -> ProcResult:
        raise NotImplementedError("Antigravity CLI does not support sandbox_exec")
