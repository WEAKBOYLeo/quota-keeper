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
from quota_keeper.state import RunLock, StateStore, check_throttle, check_token_budget
from quota_keeper.warmup import build_translation_prompt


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
            self.assertIn("Output exactly 24 lines", agy_fake.warmup_calls[0][1])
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

    def test_moving_full_reset_supersedes_stale_active_deadline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(
                general=GeneralConfig(allow_unbounded_warmups=True),
                codex=CodexConfig(enabled=False),
            )
            pool = PoolQuota("gemini", [])
            agy = FakeAdapter("antigravity", ProviderReport("antigravity", True, self.now, pools=[pool]))
            runner = QuotaRunner(cfg, Path(td) / "state.json", antigravity_provider=agy)

            def poll(elapsed: int, remaining: int, *, force: bool = False):
                now = self.now + elapsed
                pool.windows = [WindowStatus("5h", 18_000, 1, 0, now + remaining, remaining)]
                return runner.run_check(now=now, force=force)

            self.assertEqual(poll(0, 16_140).warmups, [])
            unconfirmed = poll(300, 17_997)
            self.assertEqual(pool.windows[0].idle_reason, "reset_time_unconfirmed")
            self.assertEqual(unconfirmed.warmups, [])

            confirmed = poll(600, 17_997)
            self.assertTrue(confirmed.warmups[0].triggered, confirmed.warmups[0].skipped_reason)
            still_idle = poll(900, 17_997, force=True)
            self.assertEqual(still_idle.warmups[0].skipped_reason, "awaiting_reset_confirmation")
            self.assertEqual([name for name, _ in agy.warmup_calls], ["gemini"])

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
            self.assertIn("Output exactly 480 lines", agy.warmup_calls[0][1])
            self.assertEqual(codex.warmup_calls, [])

    def test_every_pool_uses_the_same_translation_for_the_same_tier(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            def report(provider: str, *pools: str) -> ProviderReport:
                return ProviderReport(provider, True, self.now, pools=[
                    PoolQuota(pool, [WindowStatus("5h", 18000, 1, 0, 0, 0)])
                    for pool in pools
                ])

            cfg = AppConfig(general=GeneralConfig(allow_unbounded_warmups=True),
                            codex=CodexConfig(warmup_tier="medium"),
                            antigravity=AntigravityConfig(warmup_tiers={"gemini": "medium", "3p": "medium"}))
            codex = FakeAdapter("codex", report("codex", "codex"))
            agy = FakeAdapter("antigravity", report("antigravity", "gemini", "3p"))
            result = QuotaRunner(cfg, Path(td) / "state.json", codex, agy).run_check(now=self.now)

            prompt = build_translation_prompt("medium")
            self.assertIn("English public transport notices into natural Simplified Chinese", prompt)
            self.assertIn("Output exactly 120 lines", prompt)
            self.assertEqual(codex.warmup_calls, [("codex", prompt)])
            self.assertEqual(agy.warmup_calls, [("gemini", prompt), ("3p", prompt)])
            self.assertEqual([r.target_output_tokens for r in result.warmups], [5000, 5000, 5000])

    def test_budgets_are_independent_and_unknown_usage_holds_only_the_request_pool(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            cfg = AppConfig(general=GeneralConfig(allow_unbounded_warmups=True))
            def idle_provider(name: str, pool: str) -> FakeAdapter:
                return FakeAdapter(name, ProviderReport(name, True, self.now, pools=[
                    PoolQuota(pool, [WindowStatus("5h", 18000, 1, 0, 0, 0)]),
                ]))

            codex = idle_provider("codex", "codex")
            codex.tokens_used = 22_000
            third_party = idle_provider("antigravity", "3p")
            third_party.tokens_used = None
            runner = QuotaRunner(cfg, state_path, codex, third_party)
            first = runner.run_check(now=self.now)
            self.assertTrue(all(result.triggered for result in first.warmups))

            gemini = idle_provider("antigravity", "gemini")
            restarted = QuotaRunner(cfg, state_path, codex, gemini)
            second = restarted.run_check(provider_filter="antigravity", now=self.now + 300)
            self.assertTrue(second.warmups[0].triggered)
            entries = StateStore(state_path).load(strict=True)["token_usage"]
            self.assertEqual({entry["pool_key"]: entry["tokens"] for entry in entries}, {
                "codex:codex": 22_000, "antigravity:3p": 100_000, "antigravity:gemini": 1_000,
            })
            self.assertIn("5h token budget", check_token_budget(entries, "antigravity:3p", self.now + 300, 31_000))
            self.assertIn("weekly token budget", check_token_budget(entries, "antigravity:3p", self.now + 36_000, 31_000))
            self.assertIsNone(check_token_budget(entries, "antigravity:3p", self.now + 604_800, 31_000))

    def test_legacy_unattributed_usage_still_counts_toward_budgets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td) / "state.json")
            legacy = store.empty_state()
            legacy["token_usage"] = [{"timestamp": self.now, "tokens": 34_546}]
            store.save(legacy)
            entries = store.load(strict=True)["token_usage"]
            self.assertIn("5h token budget", check_token_budget(entries, "antigravity:gemini", self.now, 31_000))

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
            self.assertEqual(state["token_usage"][0]["pool_key"], "codex:codex")
            self.assertEqual(state["windows"]["codex:codex:5h"]["attempted_output_tokens"], 1_000)


if __name__ == "__main__":
    unittest.main()
