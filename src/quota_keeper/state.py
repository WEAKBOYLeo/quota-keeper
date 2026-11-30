"""Run locking, atomic state persistence, and cooldown/backoff tracking."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from quota_keeper.models import WarmupResult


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
        return {"version": 1, "pools": {}, "windows": {}}

    def load(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return self.empty_state()
        try:
            raw = self.state_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError):
            return self.empty_state()
        if not isinstance(data, dict):
            return self.empty_state()
        pools = data.get("pools")
        windows = data.get("windows")
        return {
            "version": int(data.get("version", 1)),
            "pools": dict(pools) if isinstance(pools, dict) else {},
            "windows": dict(windows) if isinstance(windows, dict) else {},
        }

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
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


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
        delay = min(failure_backoff_max, failure_backoff_base * (2 ** (failures - 1)))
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
