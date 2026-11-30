"""Unit tests for state persistence, locking, cooldowns, and runner."""

from __future__ import annotations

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
        self.tokens_used: int | None = 1_000

    def query(self, now: int | None = None) -> ProviderReport:
        if now is not None:
            self._report.checked_at = now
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
            tokens_used=self.tokens_used,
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
                general=GeneralConfig(cooldown_seconds=900, allow_unbounded_warmups=True),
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
            self.assertEqual([pool for pool, _ in agy_fake.warmup_calls], ["3p"])
            self.assertIn("1,000 output tokens", agy_fake.warmup_calls[0][1])
            self.assertEqual(len(real.warmups), 1)
            self.assertTrue(real.warmups[0].triggered)
            self.assertTrue(real.warmups[0].ok)
            self.assertTrue(state_path.exists())

            # 3. Subsequent run 300s later hits cooldown
            second = runner.run_check(dry_run=False, now=self.now + 300)
            self.assertEqual(len(agy_fake.warmup_calls), 1)
            self.assertIn("cooldown", second.warmups[0].skipped_reason or "")

            # 4. --force bypasses cooldown but the same idle window cannot repeat.
            forced = runner.run_check(dry_run=False, force=True, now=self.now + 300)
            self.assertEqual(len(agy_fake.warmup_calls), 1)
            self.assertEqual(forced.warmups[0].skipped_reason, "awaiting_reset_confirmation")

            def poll_short_window(now: int, resets_at: int, fraction: float):
                agy_report.pools[1].windows[0] = WindowStatus(
                    "5h", 18000, fraction, (1 - fraction) * 100, resets_at, resets_at - now,
                )
                return QuotaRunner(cfg, state_path, codex_fake, agy_fake).run_check(now=now)

            # The weekly latch survives a new process and only the observed active 5h
            # window can rearm. A transient reset value before its deadline is ignored.
            poll_short_window(self.now + 600, self.now + 18000, 0.99)
            poll_short_window(self.now + 1200, 0, 1)
            self.assertEqual(len(agy_fake.warmup_calls), 1)
            poll_short_window(self.now + 18000, 0, 1)
            self.assertEqual(len(agy_fake.warmup_calls), 2)

    def test_window_switches_and_selected_tier(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            def window(name: str) -> WindowStatus:
                duration = {"5h": 18000, "weekly": 604800}[name]
                return WindowStatus(name, duration, 1, 0, 0, 0)

            cfg = AppConfig(
                codex=CodexConfig(warmup_windows={"5h": False}),
                antigravity=AntigravityConfig(
                    warmup_windows={"gemini": {"weekly": False}, "3p": {"5h": False}},
                    warmup_tiers={"gemini": "medium", "3p": "high"},
                ),
            )
            codex = FakeAdapter("codex", ProviderReport("codex", True, self.now, pools=[
                PoolQuota("codex", [window("5h")]),
            ]))
            agy = FakeAdapter("antigravity", ProviderReport("antigravity", True, self.now, pools=[
                PoolQuota("gemini", [window("weekly")]),
                PoolQuota("3p", [window("5h"), window("weekly")]),
            ]))
            runner = QuotaRunner(cfg, Path(td) / "state.json", codex, agy)
            strict = runner.run_check(force=True, now=self.now)
            self.assertEqual([r.skipped_reason for r in strict.warmups], [
                "window_warmup_disabled", "window_warmup_disabled", "provider_has_no_hard_token_cap",
            ])
            self.assertEqual(agy.warmup_calls, [])

            cfg.general.allow_unbounded_warmups = True
            result = runner.run_check(now=self.now)
            self.assertEqual(result.warmups[-1].target_output_tokens, 20_000)
            self.assertEqual([pool for pool, _ in agy.warmup_calls], ["3p"])
            self.assertIn("20,000 output tokens", agy.warmup_calls[0][1])
            self.assertEqual(codex.warmup_calls, [])

    def test_budgets_are_shared_across_providers_and_survive_unknown_usage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            cfg = AppConfig(general=GeneralConfig(allow_unbounded_warmups=True))
            def idle_provider(name: str, pool: str) -> FakeAdapter:
                return FakeAdapter(name, ProviderReport(name, True, self.now, pools=[
                    PoolQuota(pool, [WindowStatus("5h", 18000, 1, 0, 0, 0)]),
                ]))

            codex = idle_provider("codex", "codex")
            codex.tokens_used = 22_000
            agy = idle_provider("antigravity", "gemini")
            runner = QuotaRunner(cfg, state_path, codex, agy)
            first = runner.run_check(force=True, now=self.now)
            self.assertIn("5h token budget", first.warmups[-1].skipped_reason)
            self.assertEqual(agy.warmup_calls, [])

            agy.tokens_used = None
            second = runner.run_check(force=True, now=self.now + 18_000)
            self.assertTrue(second.warmups[-1].triggered)
            restarted = QuotaRunner(cfg, state_path, codex, idle_provider("antigravity", "3p"))
            third = restarted.run_check(force=True, now=self.now + 36_000)
            self.assertIn("weekly token budget", third.warmups[-1].skipped_reason)
            fourth = restarted.run_check(force=True, now=self.now + 18_000 + 604_800)
            self.assertTrue(fourth.warmups[-1].triggered)

    def test_interrupted_request_keeps_budget_and_duplicate_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            cfg = AppConfig(
                general=GeneralConfig(allow_unbounded_warmups=True),
                antigravity=AntigravityConfig(enabled=False),
            )
            class InterruptedAdapter(FakeAdapter):
                def warmup(self, pool: str, prompt: str) -> WarmupResult:
                    raise KeyboardInterrupt

            report = ProviderReport("codex", True, self.now, pools=[
                PoolQuota("codex", [WindowStatus("5h", 18000, 1, 0, 0, 0)]),
            ])
            runner = QuotaRunner(cfg, state_path, InterruptedAdapter("codex", report))
            with self.assertRaises(KeyboardInterrupt):
                runner.run_check(now=self.now)
            state = StateStore(state_path).load(strict=True)
            self.assertEqual(state["token_usage"][0]["tokens"], 100_000)
            self.assertEqual(state["windows"]["codex:codex:5h"]["attempted_output_tokens"], 1)


if __name__ == "__main__":
    unittest.main()
