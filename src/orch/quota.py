"""Recognize quota errors, parse reset hints, and persist worker pauses."""

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import time
from typing import Literal
from urllib.parse import quote

from orch.config import QuotaLimits
from orch.locks import LockError, file_write_lock, read_text_with_retry


BUILTIN_QUOTA_PATTERNS: tuple[str, ...] = (
    r"usage limit", r"usage_limit_reached", r"usage_not_included",
    r"insufficient_quota", r"exceeded your (?:current )?quota",
    r"quota[ _-]?(?:exceeded|exhausted)", r"resource[ _-]?exhausted",
    r"rate[ _-]?limit", r"too many requests", r"\b429\b",
    r"额度|配额|限额|限流|请求过于频繁|余额不足",
)


def match_quota(message: str, patterns: Sequence[re.Pattern[str]]) -> bool:
    return any(pattern.search(message) for pattern in patterns)


FailureKind = Literal["quota", "unavailable", "other"]

_CLAUDE_PERMANENT = re.compile(
    r"authentication[ _-]?(?:error|failed|required)|\bunauthorized\b|invalid api[ _-]?key"
    r"|not logged in|^\s*usage:\s*claude\b|\bunknown option\b", re.I | re.M,
)
_CLAUDE_UNAVAILABLE = re.compile(
    r"overloaded|\b(?:529|50[0234])\b|connection (?:was )?(?:reset|refused|timed out)"
    r"|network (?:is )?unreachable|\b(?:ECONNRESET|ECONNREFUSED|ETIMEDOUT|ENETUNREACH"
    r"|ENOTFOUND|EAI_AGAIN|EHOSTUNREACH)\b", re.I,
)


def claude_failure(errors: Sequence[str], stderr: Path, *, encoding: str = "utf-8",
                   quota_patterns: Sequence[str] = (), unavailable_patterns: Sequence[str] = ()
                   ) -> tuple[FailureKind, datetime | None, str]:
    """Classify diagnostics only after a Claude call has failed."""
    try:
        diagnostic = stderr.read_text(encoding=encoding, errors="replace").strip()
    except OSError:
        diagnostic = ""
    diagnostics = list(filter(None, [*errors, diagnostic]))
    message = "\n".join(diagnostics)
    if _CLAUDE_PERMANENT.search(message):
        return "other", None, message
    patterns = [re.compile(p, re.I) for p in (*BUILTIN_QUOTA_PATTERNS, *quota_patterns)]
    if any(match_quota(text, patterns) for text in diagnostics):
        return "quota", parse_reset(message, datetime.now().astimezone()), message
    if _CLAUDE_UNAVAILABLE.search(message) or any(
        re.search(p, text, re.I) for text in diagnostics for p in unavailable_patterns
    ):
        return "unavailable", None, message
    return "other", None, message


_UNITS = {
    "days": ("days?", "d", "天"),
    "hours": ("hours?", "hrs?", "h", "小时"),
    "minutes": ("minutes?", "mins?", "m", "分钟"),
    "seconds": ("seconds?", "secs?", "s", "秒"),
    "milliseconds": ("milliseconds?", "msecs?", "ms", "毫秒"),
}
_ENGLISH_UNITS = "|".join(unit for units in _UNITS.values() for unit in units[:-1])
_CHINESE_UNITS = "|".join(units[-1] for units in _UNITS.values())
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)\s*(" + _ENGLISH_UNITS + r"|" + _CHINESE_UNITS + r")(?![a-z])", re.I)
_DURATION = re.compile(
    r"\b(?:(?:try again|resets?|retry)\s+in|retry\s+after|in)\s+"
    r"((?:\d+(?:\.\d+)?\s*(?:" + _ENGLISH_UNITS + r")(?![a-z])(?:\s*,?\s*(?:and\s+)?)?)+)"
    r"|((?:\d+(?:\.\d+)?\s*(?:" + _CHINESE_UNITS + r")\s*)+)[后後]", re.I,
)
_SECONDS = re.compile(r'\b(?:retry-after|retry_after|resets_in_seconds)\b["\']?\s*:\s*["\']?(\d+(?:\.\d+)?)', re.I)
_EPOCH = re.compile(r'\bresets_at\b["\']?\s*:\s*["\']?(\d{10})(?![\d.])', re.I)
_ISO = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?(?![\d:])", re.I)
_CLOCK = r"(\d{1,2}):(\d{2})(?:\s*([AP]M)\b)?(?![\d:])"
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December")
_MONTH_NUMBERS = {name.casefold(): number for number, month in enumerate(_MONTHS, 1)
                  for name in (month, month[:3])}
_MONTH_DATE = re.compile(
    r"\b(" + "|".join(_MONTH_NUMBERS) + r")\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+"
    r"(?:(\d{4}),?\s+)?" + _CLOCK, re.I,
)
_TIME = re.compile(r"(?:\bat\s+|在\s*)" + _CLOCK, re.I)


def _clock(hour: str, minute: str, marker: str | None) -> tuple[int, int]:
    value = int(hour)
    if marker:
        if not 1 <= value <= 12:
            raise ValueError("invalid 12-hour time")
        value = value % 12 + (12 if marker.casefold() == "pm" else 0)
    return value, int(minute)


def _reset_candidate(match: re.Match[str], now: datetime) -> datetime:
    if match.re is _ISO:
        reset = datetime.fromisoformat(match[0].upper())
        return reset if reset.tzinfo else reset.replace(tzinfo=now.tzinfo)
    if match.re is _EPOCH:
        return datetime.fromtimestamp(int(match[1]), tz=now.tzinfo)
    if match.re is _MONTH_DATE:
        month, day, year, hour, minute, marker = match.groups()
        clock_hour, clock_minute = _clock(hour, minute, marker)
        reset = now.replace(year=int(year) if year else now.year,
                            month=_MONTH_NUMBERS[month.casefold()], day=int(day),
                            hour=clock_hour, minute=clock_minute, second=0, microsecond=0)
        if year is None and now - reset > timedelta(days=7):
            reset = reset.replace(year=now.year + 1)
        return reset
    if match.re is _TIME:
        clock_hour, clock_minute = _clock(*match.groups())
        reset = now.replace(hour=clock_hour, minute=clock_minute, second=0, microsecond=0)
        return reset if reset > now else reset + timedelta(days=1)
    if match.re is _SECONDS:
        return now + timedelta(seconds=float(match[1]))

    delta = timedelta()
    for quantity, unit in _DURATION_PART.findall(match[1] or match[2]):
        for name, aliases in _UNITS.items():
            if any(re.fullmatch(alias, unit, re.I) for alias in aliases):
                delta += timedelta(**{name: float(quantity)})
                break
    return now + delta


def parse_reset(message: str, now: datetime) -> datetime | None:
    """Return the first future reset in format priority order."""
    for pattern in (_ISO, _EPOCH, _MONTH_DATE, _TIME, _SECONDS, _DURATION):
        for match in pattern.finditer(message):
            try:
                reset = _reset_candidate(match, now)
            except (ValueError, OverflowError, OSError):
                continue
            if reset > now:
                return reset
    return None


@dataclass(frozen=True)
class QuotaWindow:
    name: str
    used_percent: float | None
    duration_mins: int | None
    resets_at: datetime | None


@dataclass(frozen=True)
class Credits:
    has_credits: bool | None
    unlimited: bool | None
    balance: str | None


@dataclass(frozen=True)
class RemainingQuota:
    windows: tuple[QuotaWindow, ...]
    credits: Credits | None = None


@dataclass(frozen=True)
class QuotaPause:
    reset_at: datetime
    message: str


def quota_pause(quota: RemainingQuota | None, now: datetime, *, use_credits: bool = False,
                limits: QuotaLimits | None = None) -> QuotaPause | None:
    """Choose the last reset among full windows. In-flight checks use the defaults."""
    if quota is None:
        return None
    limits = limits or QuotaLimits()
    pause = None
    for window in quota.windows:
        used, reset = window.used_percent, window.resets_at
        if used is None or reset is None or reset <= now:
            continue
        minutes = window.duration_mins
        # A missing length still allows enforcement at 100%.
        limit = 100 if minutes is None else limits.short if minutes < 1440 else limits.long
        if used < limit or (use_credits and limit == 100):
            continue
        if pause is None or reset > pause.reset_at:
            length = f" ({minutes} min)" if minutes is not None else ""
            pause = QuotaPause(reset, f"{window.name} window{length} at {used}% used. Credits are not used.")
    return pause


@dataclass(frozen=True)
class WorkerBlock:
    worker: str
    until: datetime
    message: str
    task: str


_SUFFIX = ".quota.json"


def _block_path(data_dir: Path, worker: str) -> Path:
    name = quote(worker, safe="")
    if name.split(".", 1)[0].upper() in {
        "CON", "PRN", "AUX", "NUL", *(f"{prefix}{i}" for prefix in ("COM", "LPT") for i in range(1, 10))
    }:
        name = f"%{ord(name[0]):02X}{name[1:]}"
    return data_dir / "workers" / f"{name}{_SUFFIX}"


@contextmanager
def _write_lock(path: Path) -> Iterator[None]:
    """Serialize read-modify-write operations across drivers."""
    try:
        with file_write_lock(path.with_suffix(".lock")):
            yield
    except LockError as exc:
        raise OSError(str(exc)) from exc


def _update_file(operation: Callable[[], None]) -> None:
    # A reader can briefly prevent replacement or deletion on Windows.
    for attempt in range(20):
        try:
            operation()
            return
        except PermissionError:
            if os.name != "nt" or attempt == 19:
                raise
            time.sleep(0.05)


def _read_block(path: Path) -> WorkerBlock | None:
    try:
        fields = json.loads(read_text_with_retry(path))
        worker, until, message, task = (fields[key] for key in ("worker", "until", "message", "task"))
        if not all(isinstance(value, str) for value in (worker, until, message, task)):
            return None
        reset = datetime.fromisoformat(until)
        if reset.utcoffset() is not None:
            return WorkerBlock(worker, reset, message, task)
    except (OSError, UnicodeError, ValueError, KeyError, TypeError, RecursionError):
        pass
    return None


def block_worker(data_dir: Path, worker: str, until: datetime, message: str, task: str) -> datetime:
    path = _block_path(data_dir, worker)
    with _write_lock(path):
        current = _read_block(path)
        if current is not None and current.until >= until:
            return current.until
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                json.dump({"worker": worker, "until": until.isoformat(), "message": message,
                           "task": task, "ts": datetime.now().astimezone().isoformat()},
                          stream, ensure_ascii=False)
                stream.close()
                _update_file(lambda: os.replace(temporary, path))
            finally:
                stream.close()
                temporary.unlink(missing_ok=True)
    return until


def worker_block(data_dir: Path, worker: str, now: datetime) -> WorkerBlock | None:
    block = _read_block(_block_path(data_dir, worker))
    return block if block is not None and block.until > now else None


def clear_worker(data_dir: Path, worker: str, *, expired_at: datetime | None = None) -> bool:
    """Remove a block, optionally only if its recorded deadline has passed."""
    path = _block_path(data_dir, worker)
    if not path.exists():
        return False
    with _write_lock(path):
        if expired_at is not None:
            block = _read_block(path)
            if block is None or block.until > expired_at:
                return False
        try:
            _update_file(path.unlink)
        except FileNotFoundError:
            return False
    return True


def worker_blocks(data_dir: Path, now: datetime) -> list[WorkerBlock]:
    try:
        paths = sorted((data_dir / "workers").glob(f"*{_SUFFIX}"))
    except OSError:
        return []
    return [block for path in paths if (block := _read_block(path)) is not None and block.until > now]
