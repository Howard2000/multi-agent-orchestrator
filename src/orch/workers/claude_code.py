"""Experimental headless Claude Code adapter and defensive stream-json parser."""

from collections.abc import Callable
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import threading

from orch.config import PLANNER_DISALLOWED_TOOLS, ClaudeCodeConfig, PlannerConfig, Profile
from orch.proc import ProcResult, run_streaming
from orch.quota import claude_failure
from orch.workers import WorkerTurn, _version, merge_env


class ClaudeCodeError(Exception):
    """A Claude Code turn's artifacts could not be read or written."""


def result_errors(event: dict) -> list[str]:
    """Do not treat text in a successful result as a diagnostic."""
    subtype = event.get("subtype", "success")
    if not event.get("is_error") and subtype == "success":
        return []
    reported = event.get("errors")
    errors = ([text for text in reported if isinstance(text, str) and text]
              if isinstance(reported, list) else [])
    detail = event.get("result")
    if isinstance(detail, str) and detail and detail not in errors:
        errors.append(detail)
    return errors or [f"Claude Code result: {subtype}"]


@dataclass
class EventParser:
    session_id: str | None = None
    final_message: str = ""
    tokens_in: int = 0
    tokens_cached_in: int = 0
    tokens_out: int = 0
    cost_usd: float | None = None
    errors: list[str] = field(default_factory=list)
    result_seen: bool = False

    def feed(self, line: str) -> list[dict]:
        try:
            event = json.loads(line.lstrip("\ufeff"))
        except (ValueError, RecursionError):
            return []
        if not isinstance(event, dict):
            return []
        kind = event.get("type")
        events: list[dict] = []
        if (kind == "system" and event.get("subtype") == "init") or kind == "result":
            session = event.get("session_id")
            if isinstance(session, str) and session:
                self.session_id = session
                events.append({"kind": "session", "session": session})
        if kind == "assistant":
            message = event.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list):
                return []
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    events.append({"kind": "message", "text": block["text"]})
                elif block.get("type") == "tool_use":
                    inputs = block.get("input")
                    if not isinstance(inputs, dict):
                        continue
                    if block.get("name") == "Bash" and isinstance(inputs.get("command"), str):
                        events.append({"kind": "command", "cmd": inputs["command"], "exit": None})
                    elif (block.get("name") in ("Edit", "Write", "MultiEdit")
                          and isinstance(inputs.get("file_path"), str)):
                        events.append({"kind": "file_change", "paths": [inputs["file_path"]]})
        elif kind == "result" and (isinstance(event.get("subtype"), str) or event.get("is_error") is True):
            self.result_seen = True
            result = event.get("result")
            self.final_message = result if isinstance(result, str) else ""
            usage = event.get("usage")
            usage = usage if isinstance(usage, dict) else {}

            def count(key: str) -> int:
                value = usage.get(key, 0)
                return value if type(value) is int and value >= 0 else 0

            self.tokens_cached_in = count("cache_read_input_tokens")
            self.tokens_in = (count("input_tokens") + self.tokens_cached_in
                              + count("cache_creation_input_tokens"))
            self.tokens_out = count("output_tokens")
            cost = event.get("total_cost_usd")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
                try:
                    self.cost_usd = float(cost) if math.isfinite(cost) else None
                except OverflowError:
                    self.cost_usd = None
            events.append({"kind": "usage", "tokens_in": self.tokens_in,
                           "tokens_cached_in": self.tokens_cached_in,
                           "tokens_out": self.tokens_out, "tokens_reasoning_out": 0,
                           "cost_usd": self.cost_usd})
            for error in result_errors(event):
                self.errors.append(error)
                events.append({"kind": "error", "msg": error})
        # User tool_result errors are normal tool feedback, not failed turns.
        # Unknown events are ignored for compatibility with newer CLI versions.
        return events


def build_args(config: ClaudeCodeConfig, profile: Profile,
               resume_session: str | None = None, *, sandbox: str = "workspace-write") -> list[str]:
    # Effort is recorded by the pipeline; Claude Code has no stable effort flag.
    args = [config.executable, "-p", "--output-format", "stream-json", "--verbose"]
    if profile.model is not None:
        args.extend(["--model", profile.model])
    if sandbox == "read-only":
        args.extend([*config.common_args, "--permission-mode", "default",
                     "--allowedTools", "Read", "Grep", "Glob",
                     "--disallowedTools", *PLANNER_DISALLOWED_TOOLS])
    else:
        args.extend(["--permission-mode", config.permission_mode, *config.common_args])
    if resume_session is not None:
        args.extend(["--resume", resume_session])
    return args


class ClaudeCodeWorker:
    type = "claude-code"

    def __init__(self, config: ClaudeCodeConfig) -> None:
        self.config = config
        self.name = config.name
        self.planner = PlannerConfig()

    def run_turn(
        self, profile: Profile, prompt: str, *, cwd: Path, sandbox: str,
        out_dir: Path, round: int, resume_session: str | None = None,
        timeout_s: float | None = None, on_event: Callable[[dict], None] | None = None,
        abort: threading.Event | None = None, env: dict[str, str] | None = None,
        on_spawn: Callable[[int], None] | None = None,
    ) -> WorkerTurn:
        out_dir = out_dir.resolve()
        final_path = out_dir / f"r{round}.final.md"
        parser = EventParser()
        stderr = out_dir / f"r{round}.claude.stderr.txt"
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            final_path.unlink(missing_ok=True)
            with (out_dir / f"r{round}.claude.jsonl").open("w", encoding="utf-8", newline="") as log:
                def stdout_line(line: str) -> None:
                    log.write(line)
                    log.flush()
                    for event in parser.feed(line):
                        if on_event is not None:
                            on_event(event)

                result = run_streaming(
                    build_args(self.config, profile, resume_session, sandbox=sandbox), cwd=cwd,
                    stdin_text=prompt, encoding=self.config.encoding, timeout_s=timeout_s,
                    on_spawn=on_spawn, on_stdout_line=stdout_line, stderr_path=stderr,
                    abort=abort, env=merge_env(self.config.env, env),
                )
            final_path.write_text(parser.final_message, encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ClaudeCodeError(f"{out_dir} (round {round}): {exc}") from exc
        if not parser.result_seen and not result.timed_out and not result.aborted:
            parser.errors.append("Claude Code exited without a result event")
        kind, reset, message = "other", None, ""
        if not result.timed_out and not result.aborted and (result.exit_code != 0 or parser.errors):
            kind, reset, message = claude_failure(
                parser.errors, stderr, encoding=self.config.encoding,
                quota_patterns=self.planner.quota_patterns, unavailable_patterns=self.planner.unavailable_patterns,
            )
        return WorkerTurn(
            session_id=parser.session_id, exit_code=result.exit_code,
            final_message=parser.final_message, tokens_in=parser.tokens_in,
            tokens_cached_in=parser.tokens_cached_in, tokens_out=parser.tokens_out,
            tokens_reasoning_out=0, cost_usd=parser.cost_usd, duration_s=result.duration_s,
            timed_out=result.timed_out, aborted=result.aborted, errors=parser.errors,
            unavailable=kind == "unavailable", unavailable_message=message if kind == "unavailable" else None,
            quota=kind == "quota", quota_message=message if kind == "quota" else None, quota_reset_at=reset,
            sandbox_broken=False,
            ok=(result.exit_code == 0 and not result.timed_out and not result.aborted
                and parser.result_seen and not parser.errors),
        )

    def remaining_quota(self, *, abort: threading.Event | None = None) -> None:
        return None

    def version(self) -> str | None:
        return _version(self.config.executable, self.config.encoding, self.config.env)

    def supports_read_only(self) -> bool:
        return True

    def reports_cost(self) -> bool:
        return True

    def supports_sandbox_exec(self) -> bool:
        return False

    def sandbox_exec(
        self, args: list[str], *, cwd: Path, sandbox: str, env: dict[str, str] | None,
        timeout_s: float | None, log_path: Path, abort: threading.Event | None = None,
        on_spawn: Callable[[int], None] | None = None,
    ) -> ProcResult:
        raise NotImplementedError("Claude Code does not support sandbox_exec")
