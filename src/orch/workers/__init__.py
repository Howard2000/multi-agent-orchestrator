"""Worker-neutral turn results and adapter selection."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path
import re
import subprocess
import threading
from typing import Mapping, Protocol, TextIO

from orch.config import AntigravityConfig, ClaudeCodeConfig, CodexConfig, Config, ConfigError, Profile
from orch.proc import ProcResult


@dataclass
class WorkerTurn:
    """Token counts cover this turn only. Adapters convert session totals to per-turn counts."""

    session_id: str | None
    exit_code: int | None
    final_message: str
    tokens_in: int
    tokens_cached_in: int
    tokens_out: int
    tokens_reasoning_out: int
    duration_s: float
    timed_out: bool
    aborted: bool
    errors: list[str]
    ok: bool
    # Appended with a default to preserve existing CodexTurn constructors.
    cost_usd: float | None = None
    unavailable: bool = False
    unavailable_message: str | None = None
    sandbox_broken: bool = False
    sandbox_error: str | None = None
    quota: bool = False
    quota_message: str | None = None
    quota_reset_at: datetime | None = None


def _open_attempt_log(out_dir: Path, round: int, worker: str) -> tuple[TextIO, int]:
    """Keep earlier attempts available as baselines when a round is retried."""
    attempt = 1
    while True:
        suffix = "" if attempt == 1 else f".{attempt}"
        path = out_dir / f"r{round}{suffix}.{worker}.jsonl"
        try:
            return path.open("x", encoding="utf-8", newline=""), attempt
        except FileExistsError:
            attempt += 1


def _earlier_logs(out_dir: Path, worker: str, before: tuple[int, int]) -> Iterator[Path]:
    """Yield logs by descending round and attempt number."""
    pattern = re.compile(rf"r(\d+)(?:\.(\d+))?\.{re.escape(worker)}\.jsonl")
    candidates = []
    for path in out_dir.glob(f"r*.{worker}.jsonl"):
        if match := pattern.fullmatch(path.name):
            attempt = (int(match[1]), int(match[2] or 1))
            if attempt < before:
                candidates.append((attempt, path))
    for _, path in sorted(candidates, reverse=True):
        yield path


class Worker(Protocol):
    name: str
    type: str

    def run_turn(
        self, profile: Profile, prompt: str, *, cwd: Path, sandbox: str,
        out_dir: Path, round: int, resume_session: str | None = None,
        timeout_s: float | None = None, on_event: Callable[[dict], None] | None = None,
        abort: threading.Event | None = None, env: dict[str, str] | None = None,
        on_spawn: Callable[[int], None] | None = None,
    ) -> WorkerTurn: ...

    def version(self) -> str | None: ...

    def supports_read_only(self) -> bool: ...

    def reports_cost(self) -> bool: ...

    def supports_sandbox_exec(self) -> bool: ...

    def sandbox_exec(
        self, args: list[str], *, cwd: Path, sandbox: str, env: dict[str, str] | None,
        timeout_s: float | None, log_path: Path, abort: threading.Event | None = None,
        on_spawn: Callable[[int], None] | None = None,
    ) -> ProcResult: ...


def get_worker(config: Config, profile: Profile) -> Worker:
    from orch.workers.antigravity import AntigravityWorker
    from orch.workers.claude_code import ClaudeCodeWorker
    from orch.workers.codex import CodexWorker

    try:
        worker = config.workers[profile.worker]
    except KeyError as exc:
        raise ConfigError(f"{config.path}: profiles.{profile.name}.worker "
                          f"references unknown worker {profile.worker!r}") from exc
    if isinstance(worker, CodexConfig):
        return CodexWorker(worker)
    if isinstance(worker, ClaudeCodeConfig):
        return ClaudeCodeWorker(worker)
    if isinstance(worker, AntigravityConfig):
        return AntigravityWorker(worker)
    raise ConfigError(f"{config.path}: workers.{profile.worker} has an unsupported config")


def merge_env(*layers: Mapping[str, str] | None) -> dict[str, str] | None:
    """Overlay worker-specific environment layers onto the inherited environment."""
    if not any(layer for layer in layers):
        return None
    result = dict(os.environ)
    if os.name != "nt":
        for layer in layers:
            if layer:
                result.update(layer)
        return result
    names = {name.casefold(): name for name in result}
    for layer in layers:
        if not layer:
            continue
        for name, value in layer.items():
            if previous := names.get(name.casefold()):
                result.pop(previous, None)
            result[name] = value
            names[name.casefold()] = name
    return result


def _version(executable: str, encoding: str, env: Mapping[str, str] | None = None) -> str | None:
    try:
        result = subprocess.run([executable, "--version"], capture_output=True,
                                encoding=encoding, errors="replace", timeout=5,
                                env=merge_env(env))
    except (OSError, subprocess.SubprocessError, LookupError):
        return None
    lines = result.stdout.strip().splitlines()
    return lines[0].strip() if result.returncode == 0 and lines else None
