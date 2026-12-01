"""Run locking, atomic state persistence, and cooldown/backoff tracking."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from quota_keeper.config import WARMUP_POOLS, WINDOW_SECONDS
from quota_keeper.models import WarmupResult

TOKEN_LIMITS = {"5h": 50_000, "weekly": 100_000}
# A request without a final measurement holds the entire weekly budget.
UNKNOWN_REQUEST_TOKENS = TOKEN_LIMITS["weekly"]
NEXT_REFRESH = "next"
_REFRESH_KEYS = {f"{provider}:{pool}" for provider, pools in WARMUP_POOLS.items() for pool in pools}


class RunLock:
    """Non-blocking exclusive `flock` guard preventing overlapping check runs."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self.acquired = False
        self._fd: int | None = None

    def __enter__(self) -> RunLock:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            self.acquired = False
            self._fd = None
            return self
        except Exception:
            os.close(fd)
            raise
        self._fd = fd
        self.acquired = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None
        self.acquired = False


class StateStore:
    """Atomic JSON state persistence (`0600`) for cooldowns and window tracking."""

    def __init__(self, state_path: Path) -> None:
        self.state_path = state_path

    @staticmethod
    def empty_state() -> dict[str, Any]:
        return {"version": 1, "pools": {}, "windows": {}, "token_usage": [], "refreshes": {}}

    def load(self, *, strict: bool = False) -> dict[str, Any]:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version", 1) != 1:
                raise ValueError("unsupported state format")
            entries = data.get("token_usage", [])
            if not isinstance(entries, list) or any(
                not isinstance(entry, dict)
                or type(entry.get("tokens")) is not int or entry["tokens"] <= 0
                or type(entry.get("timestamp")) is not int or entry["timestamp"] <= 0
                or ("pool_key" in entry and (not isinstance(entry["pool_key"], str) or not entry["pool_key"]))
                for entry in entries
            ):
                raise ValueError("invalid token usage ledger")
            for key in ("pools", "windows"):
                values = data.setdefault(key, {})
                if not isinstance(values, dict) or any(not isinstance(v, dict) for v in values.values()):
                    raise ValueError(f"invalid {key} state")
            for key, window in data["windows"].items():
                if "next_recheck_at" in window and (
                    key.count(":") != 2
                    or any(type(window.get(field)) is not int or window[field] <= 0
                           for field in ("next_recheck_at", "warmup_requested_at"))
                ):
                    raise ValueError("invalid warm-up recheck state")
            refreshes = data.setdefault("refreshes", {})
            if not isinstance(refreshes, dict) or any(
                key not in _REFRESH_KEYS
                or (due_at != NEXT_REFRESH and (type(due_at) is not int or due_at <= 0))
                for key, due_at in refreshes.items()
            ):
                raise ValueError("invalid scheduled refresh state")
            data["token_usage"] = entries
            return data
        except FileNotFoundError:
            return self.empty_state()
        except (OSError, ValueError) as exc:
            if strict:
                raise ValueError(f"Cannot read warm-up state {self.state_path}: {exc}") from exc
            return self.empty_state()

    def save(self, state: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.state_path.parent, 0o700)
        except OSError:
            pass
        fd, tmp_name = tempfile.mkstemp(
            prefix=".state-", suffix=".tmp", dir=str(self.state_path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=2, sort_keys=True)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, self.state_path)
            dir_fd = os.open(self.state_path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            except OSError as exc:
                if exc.errno not in {errno.EINVAL, errno.ENOTSUP}:
                    raise
            finally:
                os.close(dir_fd)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


def check_token_budget(entries: list[dict[str, Any]], pool_key: str, now: int, needed: int = 0) -> str | None:
    """Check both rolling budgets for a pool, retaining unattributed legacy spend."""
    pool_entries = [entry for entry in entries if entry.get("pool_key") in (None, pool_key)]
    for name, limit in TOKEN_LIMITS.items():
        cutoff = now - WINDOW_SECONDS[name]
        spent = sum(entry["tokens"] for entry in pool_entries if entry["timestamp"] > cutoff)
        if spent + needed > limit:
            return f"{name} token budget ({spent:,} used + {needed:,} requested / {limit:,})"
    return None


def check_throttle(
    pool_state: dict[str, Any],
    now: int,
    cooldown_seconds: int,
    failure_backoff_base: int,
    failure_backoff_max: int,
) -> str | None:
    """Return a skip reason if cooldown or failure backoff is active, else `None`."""
    failures = int(pool_state.get("consecutive_failures") or 0)
    last_failure_at = pool_state.get("last_failure_at")
    if failures > 0 and last_failure_at is not None:
        exponent = min(failures - 1, failure_backoff_max.bit_length())
        delay = min(failure_backoff_max, failure_backoff_base * (2 ** exponent))
        elapsed = now - int(last_failure_at)
        if elapsed < delay:
            return f"backoff ({delay - elapsed}s remaining)"

    last_warmup_at = pool_state.get("last_warmup_at")
    last_warmup_ok = pool_state.get("last_warmup_ok")
    if last_warmup_ok and last_warmup_at is not None and cooldown_seconds > 0:
        elapsed = now - int(last_warmup_at)
        if elapsed < cooldown_seconds:
            return f"cooldown ({cooldown_seconds - elapsed}s remaining)"

    return None


def record_warmup_result(
    state: dict[str, Any],
    provider: str,
    pool: str,
    result: WarmupResult,
    now: int,
) -> None:
    """Update persisted pool metadata after a warm-up attempt."""
    pools = state.setdefault("pools", {})
    key = f"{provider}:{pool}"
    prev = dict(pools.get(key, {}))
    if result.ok:
        prev.update(
            {
                "last_warmup_at": now,
                "last_warmup_ok": True,
                "last_warmup_model": result.model,
                "last_warmup_detail": result.detail,
                "consecutive_failures": 0,
                "last_failure_at": None,
                "last_error": None,
            }
        )
    else:
        prev_failures = int(prev.get("consecutive_failures") or 0)
        prev.update(
            {
                "last_warmup_ok": False,
                "last_warmup_model": result.model,
                "consecutive_failures": prev_failures + 1,
                "last_failure_at": now,
                "last_error": result.error,
            }
        )
    pools[key] = prev
