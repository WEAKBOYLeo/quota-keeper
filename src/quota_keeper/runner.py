"""Orchestration runner for querying quotas, detecting idle windows, and warming up."""

from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from quota_keeper.config import (
    ANTIGRAVITY_OUTPUT_TOKENS,
    WINDOW_SECONDS,
    AppConfig,
    get_lock_path,
    get_log_path,
)
from quota_keeper.detector import annotate_pool_windows
from quota_keeper.models import PoolQuota, ProviderReport, RunSummary, WarmupResult
from quota_keeper.providers.antigravity import AntigravityProvider
from quota_keeper.providers.codex import CodexProvider
from quota_keeper.state import (
    RunLock,
    StateStore,
    UNKNOWN_REQUEST_TOKENS,
    check_throttle,
    check_token_budget,
    record_warmup_result,
)


class ProviderAdapter(Protocol):
    name: str

    def query(self, now: int | None = None) -> ProviderReport: ...

    def warmup(self, pool: str, prompt: str) -> WarmupResult: ...


def _append_log(log_path: Path, message: str) -> None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        with log_path.open("a", encoding="utf-8") as f:
            f.write(f"[{stamp}] {message}\n")
    except OSError:
        pass


class QuotaRunner:
    """Coordinates status checks, idle detection, locking, cooldowns, and warm-ups."""

    def __init__(
        self,
        config: AppConfig,
        state_path: Path,
        codex_provider: ProviderAdapter | None = None,
        antigravity_provider: ProviderAdapter | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self.state_path = state_path
        self.store = StateStore(state_path)
        self.codex = codex_provider or CodexProvider(config.codex)
        self.antigravity = antigravity_provider or AntigravityProvider(config.antigravity)
        self.logger = logger or logging.getLogger("quota_keeper")

    def _selected_providers(
        self, provider_filter: str | None
    ) -> list[tuple[str, ProviderAdapter, Any]]:
        entries: list[tuple[str, ProviderAdapter, Any]] = [
            ("codex", self.codex, self.config.codex),
            ("antigravity", self.antigravity, self.config.antigravity),
        ]
        if provider_filter and provider_filter != "all":
            return [e for e in entries if e[0] == provider_filter]
        return [e for e in entries if e[2].enabled]

    @staticmethod
    def _filter_pools(pools: list[PoolQuota], pool_filter: str | None) -> list[PoolQuota]:
        if not pool_filter:
            return pools
        return [p for p in pools if p.pool == pool_filter]

    def run_status(
        self,
        provider_filter: str | None = None,
        pool_filter: str | None = None,
        now: int | None = None,
    ) -> RunSummary:
        ts = int(time.time()) if now is None else now
        state = self.store.load()
        prev_windows = state.get("windows", {})
        reports: list[ProviderReport] = []

        for name, adapter, pcfg in self._selected_providers(provider_filter):
            if provider_filter and provider_filter != "all" and not pcfg.enabled:
                reports.append(
                    ProviderReport(
                        provider=name,
                        ok=False,
                        checked_at=ts,
                        error=f"Provider `{name}` is disabled in config.",
                    )
                )
                continue
            report = adapter.query(now=now)
            if report.ok:
                report.pools = self._filter_pools(report.pools, pool_filter)
                for pool_quota in report.pools:
                    annotate_pool_windows(
                        provider=report.provider,
                        pool_quota=pool_quota,
                        now=report.checked_at,
                        general=self.config.general,
                        prev_windows=prev_windows,
                    )
            reports.append(report)

        return RunSummary(timestamp=ts, dry_run=True, reports=reports, warmups=[])

    def run_check(
        self,
        dry_run: bool = False,
        force: bool = False,
        provider_filter: str | None = None,
        pool_filter: str | None = None,
        now: int | None = None,
    ) -> RunSummary:
        ts = int(time.time()) if now is None else now
        log_path = get_log_path(self.config, self.state_path)

        with RunLock(get_lock_path(self.state_path)) as lock:
            if not lock.acquired:
                self.logger.info("Another quota-keeper check is running; skipping.")
                return RunSummary(timestamp=ts, dry_run=dry_run, lock_skipped=True)

            try:
                state = self.store.load(strict=True)
            except ValueError as exc:
                return RunSummary(ts, dry_run, reports=[ProviderReport("state", False, ts, error=str(exc))])
            prev_windows = state.get("windows", {})
            state["windows"] = dict(prev_windows)
            state["token_usage"] = [
                entry for entry in state["token_usage"]
                if entry["timestamp"] > ts - WINDOW_SECONDS["weekly"]
            ]
            reports: list[ProviderReport] = []
            warmups: list[WarmupResult] = []

            for name, adapter, pcfg in self._selected_providers(provider_filter):
                if provider_filter and provider_filter != "all" and not pcfg.enabled:
                    reports.append(
                        ProviderReport(
                            provider=name,
                            ok=False,
                            checked_at=ts,
                            error=f"Provider `{name}` is disabled in config.",
                        )
                    )
                    continue

                report = adapter.query(now=now)
                if not report.ok:
                    reports.append(report)
                    if not dry_run:
                        _append_log(log_path, f"{name}: query error: {report.error}")
                    continue

                report.pools = self._filter_pools(report.pools, pool_filter)
                for pool_quota in report.pools:
                    annotate_pool_windows(
                        provider=report.provider,
                        pool_quota=pool_quota,
                        now=report.checked_at,
                        general=self.config.general,
                        prev_windows=prev_windows,
                    )
                    pool_key = f"{report.provider}:{pool_quota.pool}"
                    for w in pool_quota.windows:
                        win_key = f"{pool_key}:{w.name}"
                        observation = {
                            "resets_at": w.resets_at,
                            "checked_at": report.checked_at,
                            "remaining_fraction": w.remaining_fraction,
                        }
                        active_timer = (
                            not w.disabled and not w.idle and w.idle_reason is None
                            and w.resets_at is not None and w.resets_at > report.checked_at
                        )
                        prior = prev_windows.get(win_key, {})
                        if active_timer:
                            observation["active_resets_at"] = w.resets_at
                        else:
                            for field in ("active_resets_at", "attempted_output_tokens"):
                                if field in prior:
                                    observation[field] = prior[field]
                        state["windows"][win_key] = observation

                reports.append(report)

                for pool_quota in report.pools:
                    if not pool_quota.has_idle_window:
                        continue
                    result = self._warmup_pool(adapter, name, pcfg, pool_quota, state, dry_run, force, now)
                    warmups.append(result)
                    if not dry_run and not result.skipped_reason:
                        status_label = "ok" if result.ok else f"failed: {result.error}"
                        _append_log(
                            log_path,
                            f"{name}:{pool_quota.pool}: warmup model={result.model} "
                            f"tokens={result.tokens_used} {status_label}",
                        )

            if not dry_run:
                self.store.save(state)
                if not warmups and all(r.ok for r in reports):
                    _append_log(log_path, "check complete: all tracked pools active")

        return RunSummary(timestamp=ts, dry_run=dry_run, reports=reports, warmups=warmups)

    def _warmup_pool(
        self, adapter: ProviderAdapter, name: str, pcfg: Any, quota: PoolQuota,
        state: dict[str, Any], dry_run: bool, force: bool, now: int | None,
    ) -> WarmupResult:
        pool = quota.pool
        key = f"{name}:{pool}"
        general = self.config.general
        result = WarmupResult(name, pool, triggered=False, ok=True)
        if not pcfg.warmup_enabled:
            result.skipped_reason = "warmup_disabled"
            return result
        if name == "codex" and pool == "codex":
            target = None
            prompt = general.warmup_prompt
            estimate = 16_000
        elif name == "antigravity" and pool in {"gemini", "3p"}:
            tier = self.config.antigravity.warmup_tiers.get(pool, "low")
            target = ANTIGRAVITY_OUTPUT_TOKENS[tier]
            sections = {"low": 5, "medium": 15, "high": 45}[tier]
            prompt = (
                f"Write a standalone guide to the ecosystems of rivers, about {target:,} output "
                f"tokens long. Write {sections} numbered sections with explanations and examples. "
                "Write the guide itself in one response, using text only and no tools, files, "
                "code execution, or delegation. Stop after the guide."
            )
            estimate = 30_000 + target
        else:
            result.skipped_reason = "unsupported_warmup_pool"
            return result
        result.target_output_tokens = target
        switches = self.config.pool_window_switches(name, pool)
        targets = {
            f"{key}:{w.name}": state["windows"][f"{key}:{w.name}"]
            for w in quota.windows
            if w.idle and WINDOW_SECONDS.get(w.name) == w.window_seconds and switches[w.name]
        }
        if not targets:
            result.skipped_reason = "window_warmup_disabled"
            return result
        if any(not w.disabled and (w.remaining_fraction == 0 or w.remaining_amount == 0) for w in quota.windows):
            result.skipped_reason = "pool_quota_exhausted"
            return result
        if not general.allow_unbounded_warmups:
            result.skipped_reason = "provider_has_no_hard_token_cap"
            return result

        started_at = int(time.time()) if now is None else now
        targets = {
            k: w for k, w in targets.items()
            if (w.get("active_resets_at") or 0) <= started_at
        }
        if not targets:
            result.skipped_reason = "previous_reset_deadline_pending"
            return result
        if not force:
            result.skipped_reason = check_throttle(
                state["pools"].get(key, {}), started_at, general.cooldown_seconds,
                general.failure_backoff_base_seconds, general.failure_backoff_max_seconds,
            )
            if result.skipped_reason:
                return result

        attempt_size = target or 1
        if all(window.get("attempted_output_tokens", 0) >= attempt_size for window in targets.values()):
            result.skipped_reason = "awaiting_reset_confirmation"
            return result
        entries = state["token_usage"]
        result.skipped_reason = check_token_budget(entries, started_at, estimate)
        if result.skipped_reason:
            return result

        if dry_run:
            result.model, result.error = self._preview_model(name, adapter, pool)
            result.ok = result.error is None
            result.skipped_reason = "dry_run"
            if result.ok:
                result.detail = f"estimated budget {estimate:,} tokens"
                entries.append({"timestamp": started_at, "tokens": estimate})
            return result

        affected = {
            f"{key}:{w.name}": state["windows"][f"{key}:{w.name}"]
            for w in quota.windows
            if not w.disabled and WINDOW_SECONDS.get(w.name) == w.window_seconds
            and (w.idle or w.idle_reason == "reset_time_unconfirmed")
        }
        previous_attempts = {k: w.get("attempted_output_tokens", 0) for k, w in affected.items()}
        for window in affected.values():
            window["attempted_output_tokens"] = max(attempt_size, window.get("attempted_output_tokens", 0))
        # Persist the attempt and uncertainty before launching. A crash before the
        # final measurement leaves both the duplicate guard and the hold in place.
        entry = {
            "timestamp": started_at + pcfg.warmup_timeout_seconds + 45,
            "tokens": UNKNOWN_REQUEST_TOKENS,
        }
        entries.append(entry)
        self.store.save(state)
        result = adapter.warmup(pool, prompt)
        result.target_output_tokens = target
        finished_at = int(time.time()) if now is None else now
        if not result.triggered:
            entries.pop()
            for k, window in affected.items():
                window["attempted_output_tokens"] = previous_attempts[k]
        else:
            entry["timestamp"] = finished_at
            if result.tokens_used is None:
                detail = "token usage unavailable, weekly budget held"
                result.detail = f"{result.detail}, {detail}" if result.detail else detail
            else:
                entry["tokens"] = result.tokens_used
                overrun = check_token_budget(entries, started_at)
                if overrun:
                    result.ok = False
                    result.error = f"Warm-up exceeded the {overrun}"
        record_warmup_result(state, name, pool, result, finished_at)
        self.store.save(state)
        return result

    def _preview_model(
        self, provider_name: str, adapter: Any, pool: str
    ) -> tuple[str | None, str | None]:
        if provider_name == "codex":
            return (self.config.codex.model.strip() or "default", None)
        if hasattr(adapter, "resolve_model"):
            try:
                return (adapter.resolve_model(pool), None)
            except Exception as exc:
                return (None, str(exc))
        return (None, None)
