from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from unittest.mock import patch

import pytest

from orch.quota import BUILTIN_QUOTA_PATTERNS, WorkerBlock, block_worker, clear_worker, match_quota, parse_reset
from orch.config import QuotaLimits
from orch.quota import QuotaWindow, RemainingQuota, quota_pause, worker_block, worker_blocks
from orch.workers import check_worker_quota, configured_worker
from test_pipeline import PipelineEnv, pipeline_env


LOCAL = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 10, 14, tzinfo=LOCAL)


@pytest.mark.parametrize("message", [
    "You've hit your usage limit. Try again at 3:05 PM.",
    "Error code: usage_limit_reached",
    "Error code: usage_not_included",
    "Error code: insufficient_quota",
    "You exceeded your current quota. Check billing details.",
    "You exceeded your quota.",
    "Quota-exceeded for this project",
    "Project quota exhausted",
    "RESOURCE_EXHAUSTED: per-user quota reached",
    "Rate limit reached for your organization",
    "Error code: rate_limit_exceeded",
    "Rate limited, retry later",
    "Too many requests from this project",
    "HTTP status 429",
    "额度已用完", "配额已耗尽", "达到限额", "接口限流", "请求过于频繁", "账户余额不足",
])
def test_match_quota(message: str) -> None:
    patterns = [re.compile(pattern, re.I) for pattern in BUILTIN_QUOTA_PATTERNS]
    assert match_quota(message, patterns)


@pytest.mark.parametrize("message", ["file not found", "Selected model is at capacity", "error 14290"])
def test_non_quota_errors(message: str) -> None:
    patterns = [re.compile(pattern, re.I) for pattern in BUILTIN_QUOTA_PATTERNS]
    assert not match_quota(message, patterns)


@pytest.mark.parametrize(("message", "delta"), [
    ("try again in 2 days 3 hours 15 minutes", timedelta(days=2, hours=3, minutes=15)),
    ("in 1h 30m", timedelta(hours=1, minutes=30)),
    ("in 45s", timedelta(seconds=45)),
    ("in 450ms", timedelta(milliseconds=450)),
    ("in 5 min", timedelta(minutes=5)),
    ("retry after 30 seconds", timedelta(seconds=30)),
    ("Retry-After: 120", timedelta(seconds=120)),
    ('"retry_after": 120', timedelta(seconds=120)),
    ('"resets_in_seconds": 3600', timedelta(hours=1)),
    ("resets in 5 hours", timedelta(hours=5)),
    ("3小时20分钟后", timedelta(hours=3, minutes=20)),
    ("30分钟后", timedelta(minutes=30)),
    ("45秒后", timedelta(seconds=45)),
])
def test_relative_reset(message: str, delta: timedelta) -> None:
    assert parse_reset(message, NOW) == NOW + delta


@pytest.mark.parametrize(("message", "expected"), [
    ("Resets 2026-12-11T15:05:00Z", datetime(2026, 12, 11, 23, 5, tzinfo=LOCAL)),
    ("Resets 2026-12-11T15:05:00+02:00", datetime(2026, 12, 11, 21, 5, tzinfo=LOCAL)),
    ("Resets 2026-12-11T15:05:00", datetime(2026, 12, 11, 15, 5, tzinfo=LOCAL)),
    ('"resets_at": 1765432100', None),
    (f'"resets_at": {int((NOW + timedelta(hours=1)).timestamp())}', NOW + timedelta(hours=1)),
    ("try again at 3:05 PM", NOW.replace(hour=15, minute=5)),
    ("try again at 15:05", NOW.replace(hour=15, minute=5)),
    ("在 15:05 后", NOW.replace(hour=15, minute=5)),
    ("try again at 3:05 AM", NOW.replace(day=11, hour=3, minute=5)),
    ("at Dec 11th, 2026 3:05 PM", NOW.replace(day=11, hour=15, minute=5)),
    ("Dec 11, 3:05 PM", NOW.replace(day=11, hour=15, minute=5)),
    ("Dec 9, 3:05 PM", None),
    ("2026-12-09T15:05:00Z", None),
    ("Retry-After: 0", None),
    ("Resets in 2 elephants", None),
    ("garbage", None),
])
def test_absolute_reset(message: str, expected: datetime | None) -> None:
    assert parse_reset(message, NOW) == expected


@pytest.mark.parametrize(("message", "expected"), [
    ('{"created": "2026-12-10T05:00:00Z", "message": "Rate limit reached, try again in 20s"}',
     NOW + timedelta(seconds=20)),
    ("2026-12-10T05:00:00Z; try again in 20s or at 2026-12-11T15:05:00Z",
     datetime(2026, 12, 11, 15, 5, tzinfo=timezone.utc)),
    ("2026-02-30T00:00:00Z; reset 2026-12-11T15:05:00Z",
     datetime(2026, 12, 11, 15, 5, tzinfo=timezone.utc)),
    ("Retry-After: 99999999999999999999; Retry-After: 30", NOW + timedelta(seconds=30)),
])
def test_first_future_reset_candidate(message: str, expected: datetime) -> None:
    assert parse_reset(message, NOW) == expected


def test_past_creation_timestamp_with_retry_hint() -> None:
    now = NOW.replace(hour=18)  # 10:00 UTC
    message = '{"created": "2026-12-10T09:00:00Z", "message": "Rate limit reached, try again in 20s"}'
    assert parse_reset(message, now) == now + timedelta(seconds=20)


@pytest.mark.parametrize(("message", "expected"), [
    ("Jan 2, 3:05 PM", datetime(2027, 1, 2, 15, 5, tzinfo=LOCAL)),
    ("Dec 29, 3:05 PM", None),
    ("Jan 2, 2026 3:05 PM", None),
    ("Dec 23, 2:00 PM", None),
    ("Dec 23, 1:59 PM", datetime(2027, 12, 23, 13, 59, tzinfo=LOCAL)),
])
def test_month_date_year_rollover(message: str, expected: datetime | None) -> None:
    assert parse_reset(message, NOW.replace(day=30)) == expected


@pytest.mark.parametrize("short,long,limits,allow,expected", [
    (100, 42, QuotaLimits(), False, "primary"),
    (100, 100, QuotaLimits(), False, "secondary"),
    (100, 100, QuotaLimits(), True, None),
    (85, 51, QuotaLimits(85, 52), True, "primary"),
    (85, 51, QuotaLimits(86, 51), False, "secondary"),
    (85, 51, QuotaLimits(86, 52), False, None),
    (100, 100, QuotaLimits(95, 100), True, "primary"),
])
def test_quota_pause(short: int, long: int, limits: QuotaLimits, allow: bool, expected: str | None) -> None:
    first, last = NOW + timedelta(hours=1), NOW + timedelta(days=4)
    quota = RemainingQuota((QuotaWindow("secondary", long, 1440, last),
                            QuotaWindow("primary", short, 1439, first)))
    pause = quota_pause(quota, NOW, use_credits=allow, limits=limits)
    if expected is None:
        assert pause is None
    else:
        assert pause and pause.reset_at == (first if expected == "primary" else last)
        assert expected in pause.message and "credits are not used" in pause.message.lower()
        assert f"{short if expected == 'primary' else long}%" in pause.message


def test_expired_and_unknown_quota() -> None:
    assert quota_pause(None, NOW) is None
    assert quota_pause(RemainingQuota(()), NOW) is None
    assert quota_pause(RemainingQuota((
        QuotaWindow("primary", 100, 300, NOW - timedelta(minutes=2)),
        QuotaWindow("secondary", 100, 300, NOW),
        QuotaWindow("primary", 100, None, None),
        QuotaWindow("secondary", None, 300, NOW + timedelta(hours=1)),
    )), NOW) is None


@pytest.mark.parametrize("readback", ["missing", "extended", "later"])
def test_full_window_survives_readback(pipeline_env: PipelineEnv, readback: str) -> None:
    config = pipeline_env.config
    worker = configured_worker(config.codex)
    reset = NOW + timedelta(hours=1)
    quota = RemainingQuota((QuotaWindow("primary", 100, 300, reset),))
    until = reset + timedelta(seconds=config.limits.quota_margin_s)
    later = WorkerBlock(worker.name, until + timedelta(hours=1), "other window", "T2")
    if readback == "extended":
        # The writer sees a later deadline even when the reader cannot.
        until = block_worker(config.server.data_dir, later.worker, later.until, later.message, later.task)
    result = later if readback == "later" else None
    with patch.object(worker, "remaining_quota", return_value=quota), \
            patch("orch.workers.worker_block", side_effect=[None, result]):
        block = check_worker_quota(config, worker, "T1", lambda: NOW, None)
    if readback == "later":
        assert block == later
    else:
        assert block and block.until == until and block.task == "T1"
        assert block.worker == worker.name and "primary" in block.message


def test_worker_block_retries_permission_error(tmp_path: Path) -> None:
    until = NOW + timedelta(minutes=30)
    block_worker(tmp_path, "codex", until, "Rate limited", "T1")
    path = tmp_path / "workers" / "codex.quota.json"
    contents = path.read_text(encoding="utf-8")
    with patch.object(Path, "read_text", side_effect=[PermissionError(), contents]):
        assert worker_block(tmp_path, "codex", NOW) == WorkerBlock("codex", until, "Rate limited", "T1")


def test_worker_blocks(tmp_path: Path) -> None:
    until = NOW + timedelta(minutes=30)
    assert block_worker(tmp_path, "codex", until, "额度已用完", "T1") == until
    assert worker_block(tmp_path, "codex", NOW) == WorkerBlock("codex", until, "额度已用完", "T1")
    assert block_worker(tmp_path, "codex", NOW, "shorter", "T2") == until
    later = until + timedelta(hours=1)
    assert block_worker(tmp_path, "codex", later, "extended", "T2") == later
    assert not clear_worker(tmp_path, "codex", expired_at=until)
    assert worker_blocks(tmp_path, NOW) == [WorkerBlock("codex", later, "extended", "T2")]
    assert worker_block(tmp_path, "codex", later) is None
    assert worker_blocks(tmp_path, later) == []
    path = tmp_path / "workers" / "codex.quota.json"
    assert path.exists()
    path.write_text("{corrupt", encoding="utf-8")
    assert worker_block(tmp_path, "codex", NOW) is None
    assert worker_blocks(tmp_path, NOW) == []
    assert clear_worker(tmp_path, "codex")
    assert not clear_worker(tmp_path, "codex")
