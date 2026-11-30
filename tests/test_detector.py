"""Unit tests for quota_keeper.detector."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quota_keeper.config import GeneralConfig
from quota_keeper.detector import annotate_pool_windows, evaluate_window_idle
from quota_keeper.models import PoolQuota, WindowStatus


class DetectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 1_800_000_000

    def _window(
        self,
        *,
        name: str = "5h",
        window_seconds: int = 18000,
        remaining_fraction: float = 1.0,
        resets_at: int | None = None,
        reset_in_seconds: int | None = None,
        disabled: bool = False,
    ) -> WindowStatus:
        return WindowStatus(
            name=name,
            window_seconds=window_seconds,
            remaining_fraction=remaining_fraction,
            used_percent=round((1.0 - remaining_fraction) * 100.0, 2),
            resets_at=resets_at,
            reset_in_seconds=reset_in_seconds,
            disabled=disabled,
        )

    def test_disabled_window_is_never_idle(self) -> None:
        w = self._window(remaining_fraction=1.0, resets_at=None, disabled=True)
        idle, reason = evaluate_window_idle(w, self.now, 0.999, 60, 300)
        self.assertFalse(idle)
        self.assertIsNone(reason)

    def test_consumed_window_is_active(self) -> None:
        w = self._window(remaining_fraction=0.95, resets_at=self.now + 17000, reset_in_seconds=17000)
        idle, reason = evaluate_window_idle(w, self.now, 0.999, 60, 300)
        self.assertFalse(idle)
        self.assertIsNone(reason)

    def test_full_window_unset_reset_is_idle(self) -> None:
        w = self._window(remaining_fraction=1.0, resets_at=None)
        idle, reason = evaluate_window_idle(w, self.now, 0.999, 60, 300)
        self.assertTrue(idle)
        self.assertEqual(reason, "reset_time_unset")

    def test_full_window_epoch_zero_is_idle(self) -> None:
        w = self._window(remaining_fraction=1.0, resets_at=0, reset_in_seconds=0)
        idle, reason = evaluate_window_idle(w, self.now, 0.999, 60, 300)
        self.assertTrue(idle)
        self.assertEqual(reason, "reset_time_epoch_zero")

    def test_full_window_expired_reset_is_idle(self) -> None:
        w = self._window(remaining_fraction=1.0, resets_at=self.now - 10, reset_in_seconds=-10)
        idle, reason = evaluate_window_idle(w, self.now, 0.999, 60, 300)
        self.assertTrue(idle)
        self.assertEqual(reason, "reset_time_expired")

    def test_future_deadline_takes_precedence_over_stale_zero_countdown(self) -> None:
        w = self._window(remaining_fraction=1.0, resets_at=self.now + 100, reset_in_seconds=0)
        idle, reason = evaluate_window_idle(w, self.now, 0.999, 60, 300)
        self.assertFalse(idle)
        self.assertIsNone(reason)

    def test_rolling_full_window_requires_two_consistent_observations(self) -> None:
        w = self._window(
            remaining_fraction=1.0,
            resets_at=self.now + 17990,
            reset_in_seconds=17990,
        )
        # First observation
        idle, reason = evaluate_window_idle(w, self.now, 0.999, 60, 300)
        self.assertFalse(idle)
        self.assertEqual(reason, "reset_time_unconfirmed")

        # Subsequent observation 300s later where resets_at drifted forward with now
        idle2, reason2 = evaluate_window_idle(
            w,
            self.now,
            0.999,
            60,
            300,
            prev_resets_at=(self.now - 300) + 17990,
            prev_checked_at=self.now - 300,
        )
        self.assertTrue(idle2)
        self.assertEqual(reason2, "reset_time_full_window")

    def test_pinned_clock_guard_suppresses_false_trigger(self) -> None:
        # User already ran a tiny task so resets_at is pinned, even though remaining_fraction rounds to 1.0
        pinned_reset = self.now + 17960
        w = self._window(
            remaining_fraction=1.0,
            resets_at=pinned_reset,
            reset_in_seconds=17960,
        )
        idle, reason = evaluate_window_idle(
            w,
            self.now,
            0.999,
            60,
            300,
            prev_resets_at=pinned_reset,
            prev_checked_at=self.now - 30,
        )
        self.assertFalse(idle)
        self.assertIsNone(reason)

    def test_weekly_window_uses_weekly_tolerance(self) -> None:
        w = self._window(
            name="weekly",
            window_seconds=604800,
            remaining_fraction=1.0,
            resets_at=self.now + 604550,
            reset_in_seconds=604550,
        )
        idle, reason = evaluate_window_idle(
            w, self.now, 0.999, 60, 300,
            prev_resets_at=w.resets_at - 300, prev_checked_at=self.now - 300,
        )
        self.assertTrue(idle)
        self.assertEqual(reason, "reset_time_full_window")

    def test_active_countdown_is_not_idle(self) -> None:
        w = self._window(
            remaining_fraction=1.0,
            resets_at=self.now + 10000,
            reset_in_seconds=10000,
        )
        idle, reason = evaluate_window_idle(w, self.now, 0.999, 60, 300)
        self.assertFalse(idle)
        self.assertIsNone(reason)

    def test_annotate_pool_windows_updates_flags(self) -> None:
        pool = PoolQuota(
            pool="3p",
            windows=[
                self._window(name="5h", resets_at=0, reset_in_seconds=0),
                self._window(name="weekly", window_seconds=604800, remaining_fraction=0.5, resets_at=self.now + 500000, reset_in_seconds=500000),
            ],
        )
        annotate_pool_windows("antigravity", pool, self.now, GeneralConfig())
        self.assertTrue(pool.windows[0].idle)
        self.assertEqual(pool.windows[0].idle_reason, "reset_time_epoch_zero")
        self.assertFalse(pool.windows[1].idle)
        self.assertTrue(pool.has_idle_window)


if __name__ == "__main__":
    unittest.main()
