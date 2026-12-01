"""Pure window idle/full detection logic."""

from __future__ import annotations

from typing import Any

from quota_keeper.config import WINDOW_SECONDS, GeneralConfig
from quota_keeper.models import PoolQuota, WindowStatus

GEMINI_5H_KEY = "antigravity:gemini:5h"
FULL_QUOTA_READY = "full_quota_ready"
FULL_QUOTA_ATTEMPTED = "full_quota_attempted"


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

    if window.remaining_fraction is None:
        return (False, "remaining_fraction_unknown")
    if window.remaining_fraction < full_remaining_threshold:
        return (False, None)

    if window.window_seconds <= 0:
        return (False, "window_duration_unknown")

    if window.resets_at is None:
        if (window.reset_in_seconds or 0) > 0:
            return (False, "reset_time_unconfirmed")
        return (True, "reset_time_unset")

    if window.resets_at <= 0:
        return (True, "reset_time_epoch_zero")

    if window.resets_at <= now:
        return (True, "reset_time_expired")

    remaining_secs = window.resets_at - now
    tolerance = tolerance_weekly if window.window_seconds >= 86400 else tolerance_5h
    tolerance = min(tolerance, window.window_seconds // 2)
    if remaining_secs < window.window_seconds - tolerance:
        return (False, None)
    if remaining_secs > window.window_seconds + tolerance:
        return (False, "reset_time_unconfirmed")

    # A timer at its full duration may have just started. Verify whether its
    # deadline stays fixed or moves forward with the time of each observation.
    if prev_resets_at is not None and prev_checked_at is not None:
        elapsed = now - prev_checked_at
        if elapsed >= 5:
            jitter = min(5, elapsed // 3)
            shift = window.resets_at - prev_resets_at
            if abs(shift) <= jitter:
                return (False, None)
            previous_remaining = prev_resets_at - prev_checked_at
            if (
                abs(previous_remaining - window.window_seconds) <= tolerance
                and abs(shift - elapsed) <= jitter
            ):
                return (True, "reset_time_full_window")

    return (False, "reset_time_unconfirmed")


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
        if win_key == GEMINI_5H_KEY and window.window_seconds == WINDOW_SECONDS["5h"]:
            window.idle = False
            window.idle_reason = None
            if not window.disabled:
                if window.remaining_fraction is None:
                    window.idle_reason = "remaining_fraction_unknown"
                elif window.remaining_fraction == 1.0:
                    window.idle = not prev.get("attempted_output_tokens", 0)
                    window.idle_reason = FULL_QUOTA_READY if window.idle else FULL_QUOTA_ATTEMPTED
            continue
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
