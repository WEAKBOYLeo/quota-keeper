"""Pure window idle/full detection logic."""

from __future__ import annotations

from typing import Any

from quota_keeper.config import GeneralConfig
from quota_keeper.models import PoolQuota, WindowStatus


def evaluate_window_idle(
    window: WindowStatus,
    now: int,
    full_remaining_threshold: float,
    tolerance_5h: int,
    tolerance_weekly: int,
    prev_resets_at: int | None = None,
    prev_checked_at: int | None = None,
) -> tuple[bool, str | None]:
    """Determine whether a quota window is full/unstarted and needs a warm-up task.

    Returns `(is_idle, reason)`.
    """
    if window.disabled:
        return (False, None)

    if window.remaining_fraction < full_remaining_threshold:
        return (False, None)

    if window.resets_at is None:
        return (True, "reset_time_unset")

    if window.resets_at <= 0:
        return (True, "reset_time_epoch_zero")

    if window.resets_at <= now:
        return (True, "reset_time_expired")

    remaining_secs = (
        window.reset_in_seconds
        if window.reset_in_seconds is not None
        else (window.resets_at - now)
    )
    if remaining_secs <= 0:
        return (True, "reset_in_zero")

    tolerance = tolerance_weekly if window.window_seconds >= 86400 else tolerance_5h
    if remaining_secs >= (window.window_seconds - tolerance):
        if (
            prev_resets_at is not None
            and prev_checked_at is not None
            and (now - prev_checked_at) >= 30
            and abs(window.resets_at - prev_resets_at) <= 5
        ):
            return (False, None)
        return (True, "reset_time_full_window")

    return (False, None)


def annotate_pool_windows(
    provider: str,
    pool_quota: PoolQuota,
    now: int,
    general: GeneralConfig,
    prev_windows: dict[str, dict[str, Any]] | None = None,
) -> PoolQuota:
    """Annotate every `WindowStatus` in `pool_quota` with `.idle` and `.idle_reason`."""
    prev_windows = prev_windows or {}
    for window in pool_quota.windows:
        win_key = f"{provider}:{pool_quota.pool}:{window.name}"
        prev = prev_windows.get(win_key, {})
        prev_resets_at = prev.get("resets_at")
        prev_checked_at = prev.get("checked_at")
        idle, reason = evaluate_window_idle(
            window=window,
            now=now,
            full_remaining_threshold=general.full_remaining_threshold,
            tolerance_5h=general.full_window_tolerance_seconds,
            tolerance_weekly=general.full_weekly_tolerance_seconds,
            prev_resets_at=int(prev_resets_at) if prev_resets_at is not None else None,
            prev_checked_at=int(prev_checked_at) if prev_checked_at is not None else None,
        )
        window.idle = idle
        window.idle_reason = reason
    return pool_quota
