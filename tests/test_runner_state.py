"""Unit tests for state persistence, locking, cooldowns, and runner."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quota_keeper.config import AntigravityConfig, AppConfig, CodexConfig, GeneralConfig
from quota_keeper.models import PoolQuota, ProviderReport, WarmupResult, WindowStatus
from quota_keeper.runner import QuotaRunner
from quota_keeper.state import RunLock, StateStore, check_throttle


class FakeAdapter:
    def __init__(self, name: str, report: ProviderReport, model_map: dict[str, str] | None = None) -> None:
        self.name = name
        self._report = report
        self._model_map = model_map or {}
        self.warmup_calls: list[tuple[str, str]] = []
        self.warmup_ok = True

    def query(self, now: int | None = None) -> ProviderReport:
        return self._report

    def resolve_model(self, pool: str) -> str:
        return self._model_map.get(pool, "default-model")

    def warmup(self, pool: str, prompt: str) -> WarmupResult:
        self.warmup_calls.append((pool, prompt))
        return WarmupResult(
            provider=self.name,
            pool=pool,
            triggered=True,
            ok=self.warmup_ok,
            model=self.resolve_model(pool),
            duration_seconds=0.5,
            detail="ok" if self.warmup_ok else None,
            error=None if self.warmup_ok else "simulated failure",
        )


class StateAndRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 1_800_000_000

    def test_state_store_permissions_and_throttle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state" / "state.json"
            store = StateStore(state_path)
            data = store.load()
            data["pools"]["codex:codex"] = {"last_warmup_at": self.now - 100, "last_warmup_ok": True}
            store.save(data)
            mode = state_path.stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)

            loaded = store.load()
            reason = check_throttle(loaded["pools"]["codex:codex"], self.now, 900, 300, 3600)
            self.assertEqual(reason, "cooldown (800s remaining)")

            fail_state = {"consecutive_failures": 2, "last_failure_at": self.now - 100}
            # 2 failures -> base * 2^(2-1) = 600s -> 500s left
            fail_reason = check_throttle(fail_state, self.now, 900, 300, 3600)
            self.assertEqual(fail_reason, "backoff (500s remaining)")

    def test_run_lock_blocks_overlapping_runs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "run.lock"
            with RunLock(lock_path) as lock1:
                self.assertTrue(lock1.acquired)
                with RunLock(lock_path) as lock2:
                    self.assertFalse(lock2.acquired)
            with RunLock(lock_path) as lock3:
                self.assertTrue(lock3.acquired)

    def test_runner_triggers_once_per_idle_pool_and_respects_cooldown_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            cfg = AppConfig(
                general=GeneralConfig(cooldown_seconds=900),
                codex=CodexConfig(enabled=True),
                antigravity=AntigravityConfig(enabled=True),
            )
            codex_report = ProviderReport(
                provider="codex",
                ok=True,
                checked_at=self.now,
                pools=[
                    PoolQuota(
                        pool="codex",
                        windows=[
                            WindowStatus("5h", 18000, 0.99, 1.0, self.now + 10000, 10000),
                            WindowStatus("weekly", 604800, 0.77, 23.0, self.now + 500000, 500000),
                        ],
                    )
                ],
            )
            # Both 5h and weekly in `3p` are epoch 0; runner must trigger AT MOST ONCE for `3p`.
            agy_report = ProviderReport(
                provider="antigravity",
                ok=True,
                checked_at=self.now,
                pools=[
                    PoolQuota(
                        pool="gemini",
                        windows=[
                            WindowStatus("5h", 18000, 0.9, 10.0, self.now + 15000, 15000),
                        ],
                    ),
                    PoolQuota(
                        pool="3p",
                        windows=[
                            WindowStatus("5h", 18000, 1.0, 0.0, 0, 0),
                            WindowStatus("weekly", 604800, 1.0, 0.0, 0, 0),
                        ],
                    ),
                ],
            )
            codex_fake = FakeAdapter("codex", codex_report)
            agy_fake = FakeAdapter("antigravity", agy_report, {"3p": "claude-sonnet-5-5-low"})
            runner = QuotaRunner(cfg, state_path, codex_fake, agy_fake)

            # 1. Dry-run makes zero warm-up calls and does not persist state.json
            dry = runner.run_check(dry_run=True, now=self.now)
            self.assertEqual(len(agy_fake.warmup_calls), 0)
            self.assertEqual(len(codex_fake.warmup_calls), 0)
            self.assertFalse(state_path.exists())
            self.assertEqual(len(dry.warmups), 1)
            self.assertEqual(dry.warmups[0].skipped_reason, "dry_run")
            self.assertEqual(dry.warmups[0].model, "claude-sonnet-5-5-low")

            # 2. Real run triggers 3p once
            real = runner.run_check(dry_run=False, now=self.now)
            self.assertEqual(agy_fake.warmup_calls, [("3p", cfg.general.warmup_prompt)])
            self.assertEqual(len(real.warmups), 1)
            self.assertTrue(real.warmups[0].triggered)
            self.assertTrue(real.warmups[0].ok)
            self.assertTrue(state_path.exists())

            # 3. Subsequent run 300s later hits cooldown
            second = runner.run_check(dry_run=False, now=self.now + 300)
            self.assertEqual(len(agy_fake.warmup_calls), 1)
            self.assertIn("cooldown", second.warmups[0].skipped_reason or "")

            # 4. --force bypasses cooldown
            forced = runner.run_check(dry_run=False, force=True, now=self.now + 300)
            self.assertEqual(len(agy_fake.warmup_calls), 2)
            self.assertTrue(forced.warmups[0].triggered)


if __name__ == "__main__":
    unittest.main()
