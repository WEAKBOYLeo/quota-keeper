"""Orchestration runner for querying quotas, detecting idle windows, and warming up."""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol
from uuid import uuid4

from quota_keeper.config import (
    WARMUP_POOLS,
    WINDOW_SECONDS,
    AppConfig,
    get_lock_path,
    get_log_path,
)
from quota_keeper.detector import GEMINI_5H_KEY, annotate_pool_windows
from quota_keeper.models import PoolQuota, ProviderReport, RunSummary, WarmupResult
from quota_keeper.providers.antigravity import AntigravityProvider
from quota_keeper.providers.codex import CodexProvider
from quota_keeper.state import (
    NEXT_REFRESH,
    RunLock,
    StateStore,
    UNKNOWN_REQUEST_TOKENS,
    check_throttle,
    check_token_budget,
    record_warmup_result,
)
from quota_keeper.warmup import (
    STANDARD_INPUT_TOKENS,
    STANDARD_OUTPUT_TOKENS,
    STANDARD_PROMPT,
    STANDARD_TIER,
)

_RECHECK_FIELDS = ("next_recheck_at", "warmup_requested_at")
RefreshTime = int | Literal["next"]


class ProviderAdapter(Protocol):
    name: str

    def query(self, now: int | None = None) -> ProviderReport: ...

    def warmup(self, pool: str, prompt: str) -> WarmupResult: ...


def _local_time(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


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

    def _log(self, path: Path, event: str, event_at: int, **fields: Any) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as stream:
                record = {"event": event, "time": _local_time(event_at), **fields}
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as exc:
            self.logger.warning("Cannot write check history %s: %s", path, exc)

    def _next_recheck_at(self, timestamp: int) -> int:
        return (timestamp // 60 + self.config.general.recheck_interval_minutes) * 60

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

    def schedule_refresh(self, provider: str, pool: str, due_at: RefreshTime) -> bool:
        """Store one pending request per pool. Return whether it replaced a request."""
        if pool not in WARMUP_POOLS.get(provider, ()):
            raise ValueError(f"Unsupported warm-up pool: {provider}:{pool}")
        pcfg = self.config.codex if provider == "codex" else self.config.antigravity
        pools = self.config.codex.limit_ids if provider == "codex" else self.config.antigravity.pools
        if not pcfg.enabled or not pcfg.warmup_enabled or (pool not in pools and "*" not in pools):
            raise ValueError(f"Warm-up is disabled for {provider}:{pool} in config.")
        if not self.config.general.allow_unbounded_warmups:
            raise ValueError("Set general.allow_unbounded_warmups = true to schedule a warm-up.")

        key = f"{provider}:{pool}"
        with RunLock(get_lock_path(self.state_path)) as lock:
            if not lock.acquired:
                raise RuntimeError("Another quota-keeper check is running. Try again after it finishes.")
            state = self.store.load(strict=True)
            replaced = key in state["refreshes"]
            state["refreshes"][key] = due_at
            self.store.save(state)
            self._log(
                get_log_path(self.config, self.state_path), "refresh_scheduled", int(time.time()),
                provider=provider, pool=pool, due_at=None if due_at == NEXT_REFRESH else due_at,
                mode="next" if due_at == NEXT_REFRESH else "hours", replaced=replaced,
            )
            return replaced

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
        scheduled_interval: int | None = None,
    ) -> RunSummary:
        ts = int(time.time()) if now is None else now
        log_path = get_log_path(self.config, self.state_path)
        minute = datetime.fromtimestamp(ts).astimezone()
        regular = scheduled_interval is None or (minute.hour * 60 + minute.minute) % scheduled_interval == 0

        with RunLock(get_lock_path(self.state_path)) as lock:
            if not lock.acquired:
                self.logger.info("Another quota-keeper check is running; skipping.")
                if not dry_run:
                    self._log(log_path, "check_skipped", ts, reason="lock_held")
                return RunSummary(timestamp=ts, dry_run=dry_run, lock_skipped=True)

            try:
                state = self.store.load(strict=True)
            except ValueError as exc:
                if not dry_run:
                    self._log(log_path, "check_failed", ts, error=str(exc))
                return RunSummary(ts, dry_run, reports=[ProviderReport("state", False, ts, error=str(exc))])
            prev_windows = state.get("windows", {})
            state["windows"] = dict(prev_windows)
            providers = self._selected_providers(provider_filter)
            enabled = {name for name, _, config in providers if config.enabled and config.warmup_enabled}
            due_refreshes: dict[str, RefreshTime] = {}
            if scheduled_interval is not None and not dry_run:
                for key, due_at in state["refreshes"].items():
                    provider, pool = key.split(":")
                    if provider_filter not in (None, "all", provider) or pool_filter not in (None, pool):
                        continue
                    if due_at == NEXT_REFRESH:
                        win_key = f"{key}:5h"
                        deadline = None
                        if win_key != GEMINI_5H_KEY:
                            deadline = prev_windows.get(win_key, {}).get("active_resets_at")
                        if regular or (deadline is not None and deadline <= ts):
                            due_refreshes[key] = due_at
                    elif due_at <= ts:
                        due_refreshes[key] = due_at
            refresh_providers = {key.split(":")[0] for key in due_refreshes}
            pending_pools: set[str] = set()
            due_rechecks: set[str] = set()
            if scheduled_interval is not None:
                for key, previous in prev_windows.items():
                    if key == GEMINI_5H_KEY or "next_recheck_at" not in previous:
                        continue
                    provider, pool, window = key.split(":")
                    if provider not in enabled or (pool_filter and pool != pool_filter):
                        continue
                    if not self.config.pool_window_switches(provider, pool).get(window, False):
                        continue
                    pending_pools.add(f"{provider}:{pool}")
                    if previous["next_recheck_at"] <= ts:
                        due_rechecks.add(key)
                        state["windows"][key] = {**previous, "next_recheck_at": self._next_recheck_at(ts)}
            if not regular and not due_rechecks and not due_refreshes:
                return RunSummary(ts, dry_run)

            due_pools = {key.rsplit(":", 1)[0] for key in due_rechecks}
            due_providers = {key.split(":", 1)[0] for key in due_pools}
            run_id = uuid4().hex
            cycle = "manual" if scheduled_interval is None else "regular" if regular else "refresh" if due_refreshes else "recheck"
            if not dry_run:
                self._log(log_path, "check_started", ts, run_id=run_id, cycle=cycle, due_rechecks=sorted(due_rechecks))
            state["token_usage"] = [
                entry for entry in state["token_usage"]
                if entry["timestamp"] > ts - WINDOW_SECONDS["weekly"]
            ]
            reports: list[ProviderReport] = []
            warmups: list[WarmupResult] = []
            rechecks: list[dict[str, Any]] = []

            for name, adapter, pcfg in providers:
                if name not in due_providers and name not in refresh_providers:
                    pool_names = [pool_filter] if pool_filter else pcfg.limit_ids if name == "codex" else pcfg.pools
                    if not regular or (pool_names and all(f"{name}:{pool}" in pending_pools for pool in pool_names)):
                        continue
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
                    continue

                report.pools = [
                    pool for pool in self._filter_pools(report.pools, pool_filter)
                    if f"{name}:{pool.pool}" in due_refreshes or f"{name}:{pool.pool}" in due_pools
                    or (regular and f"{name}:{pool.pool}" not in pending_pools)
                ]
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
                        prior = state["windows"].get(win_key, {})
                        if win_key == GEMINI_5H_KEY and w.window_seconds == WINDOW_SECONDS["5h"]:
                            # Only observed quota use rearms a full-window warm-up.
                            if (
                                (w.disabled or w.remaining_fraction in (None, 1.0))
                                and "attempted_output_tokens" in prior
                            ):
                                observation["attempted_output_tokens"] = prior["attempted_output_tokens"]
                            state["windows"][win_key] = observation
                            continue
                        active_timer = (
                            not w.disabled and not w.idle and w.idle_reason is None
                            and w.resets_at is not None and w.resets_at > report.checked_at
                        )
                        recheck_enabled = not w.disabled and self.config.pool_window_switches(name, pool_quota.pool).get(w.name)
                        if active_timer:
                            observation["active_resets_at"] = w.resets_at
                        else:
                            # A confirmed moving full-window deadline supersedes the last fixed deadline.
                            if w.idle_reason != "reset_time_full_window" and "active_resets_at" in prior:
                                observation["active_resets_at"] = prior["active_resets_at"]
                            if "attempted_output_tokens" in prior:
                                observation["attempted_output_tokens"] = prior["attempted_output_tokens"]
                            if recheck_enabled:
                                observation.update({k: prior[k] for k in _RECHECK_FIELDS if k in prior})
                        if "warmup_requested_at" in prior:
                            outcome = (
                                "countdown_started" if active_timer else "disabled" if not recheck_enabled
                                else "still_idle" if w.idle else "unconfirmed"
                            )
                            rechecks.append({
                                "window": win_key, "outcome": outcome,
                                "warmup_requested_at": prior["warmup_requested_at"],
                                "next_recheck_at": observation.get("next_recheck_at"),
                            })
                        state["windows"][win_key] = observation

                reports.append(report)

                for pool_quota in report.pools:
                    key = f"{name}:{pool_quota.pool}"
                    refresh = due_refreshes.pop(key, None)
                    if refresh == NEXT_REFRESH:
                        last_deadline = state["windows"].get(f"{key}:5h", {}).get("active_resets_at") or 0
                        short_window_idle = any(
                            w.name == "5h" and w.window_seconds == WINDOW_SECONDS["5h"] and w.idle
                            for w in pool_quota.windows
                        )
                        if not short_window_idle or last_deadline > report.checked_at:
                            refresh = None
                    auto_due = key in due_pools or (regular and key not in pending_pools)
                    if refresh is None and not (auto_due and pool_quota.has_idle_window):
                        continue
                    if refresh is not None:
                        # Consume the job before attempting an external request. A later
                        # scheduler tick must never replay an interrupted one-shot.
                        del state["refreshes"][key]
                        self.store.save(state)
                    result = self._warmup_pool(
                        adapter, name, pcfg, pool_quota, state, dry_run, force, now, due_rechecks, log_path, run_id,
                        refresh=refresh,
                    )
                    if refresh is not None:
                        self._log(log_path, "refresh_finished", int(time.time()) if now is None else now,
                                  run_id=run_id, due_at=None if refresh == NEXT_REFRESH else refresh,
                                  mode="next" if refresh == NEXT_REFRESH else "hours", **result.to_dict())
                    warmups.append(result)

            for key, due_at in due_refreshes.items():
                if due_at == NEXT_REFRESH:
                    # No usable observation yet. Keep waiting for the 5h window.
                    continue
                name, pool = key.split(":")
                error = next((report.error for report in reports if report.provider == name and not report.ok), None)
                result = WarmupResult(name, pool, triggered=False, ok=False,
                                      error=error or "Scheduled quota pool is unavailable.")
                del state["refreshes"][key]
                self.store.save(state)
                self._log(log_path, "refresh_finished", int(time.time()) if now is None else now,
                          run_id=run_id, due_at=due_at, **result.to_dict())
                warmups.append(result)

            summary = RunSummary(ts, dry_run, reports=reports, warmups=warmups)
            if not dry_run:
                self.store.save(state)
                self._log(
                    log_path, "check_finished", int(time.time()) if now is None else now,
                    run_id=run_id, cycle=cycle, rechecks=rechecks, **summary.to_dict(),
                )
            return summary

    def _warmup_pool(
        self, adapter: ProviderAdapter, name: str, pcfg: Any, quota: PoolQuota,
        state: dict[str, Any], dry_run: bool, force: bool, now: int | None,
        due_rechecks: set[str], log_path: Path, run_id: str,
        *, refresh: RefreshTime | None = None,
    ) -> WarmupResult:
        pool = quota.pool
        key = f"{name}:{pool}"
        general = self.config.general
        one_shot = refresh is not None
        result = WarmupResult(name, pool, triggered=False, ok=True,
                              target_windows=["5h"] if refresh == NEXT_REFRESH else [])
        if not pcfg.warmup_enabled:
            result.skipped_reason = "warmup_disabled"
            return result
        if pool not in WARMUP_POOLS.get(name, ()):
            result.skipped_reason = "unsupported_warmup_pool"
            return result
        target = STANDARD_OUTPUT_TOKENS
        estimate = (16_000 if name == "codex" else 30_000) + target
        result.tier = STANDARD_TIER
        result.target_output_tokens = target
        result.target_input_tokens = STANDARD_INPUT_TOKENS
        switches = self.config.pool_window_switches(name, pool)
        targets = {
            f"{key}:{w.name}": state["windows"][f"{key}:{w.name}"]
            for w in quota.windows
            if not one_shot and w.idle and WINDOW_SECONDS.get(w.name) == w.window_seconds and switches[w.name]
        }
        if not one_shot and not targets:
            result.skipped_reason = "window_warmup_disabled"
            return result
        if one_shot and not any(not w.disabled for w in quota.windows):
            result.skipped_reason = "pool_quota_unavailable"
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
        if not one_shot and not targets:
            result.skipped_reason = "previous_reset_deadline_pending"
            return result
        if not one_shot:
            result.target_windows = [key.rsplit(":", 1)[1] for key in targets]
        # Only rechecks on schedule may replace a request whose target is still observably idle.
        result.retry = bool(targets.keys() & due_rechecks)
        if not force:
            result.skipped_reason = check_throttle(
                state["pools"].get(key, {}), started_at, 0 if result.retry else general.cooldown_seconds,
                general.failure_backoff_base_seconds, general.failure_backoff_max_seconds,
            )
            if result.skipped_reason:
                return result

        if targets and not result.retry and all(window.get("attempted_output_tokens", 0) >= target for window in targets.values()):
            result.skipped_reason = "awaiting_reset_confirmation"
            return result
        entries = state["token_usage"]
        result.skipped_reason = check_token_budget(entries, key, started_at, estimate)
        if result.skipped_reason:
            return result

        if dry_run:
            result.model, result.error = self._preview_model(name, adapter, pool)
            result.ok = result.error is None
            result.skipped_reason = "dry_run"
            if result.ok:
                result.detail = f"estimated budget {estimate:,} tokens"
                entries.append({"pool_key": key, "timestamp": started_at, "tokens": estimate})
            return result

        affected = {
            f"{key}:{w.name}": state["windows"][f"{key}:{w.name}"]
            for w in quota.windows
            if not w.disabled and WINDOW_SECONDS.get(w.name) == w.window_seconds
            and (w.idle or w.idle_reason == "reset_time_unconfirmed")
        }
        previous_attempts = {k: w.get("attempted_output_tokens", 0) for k, w in affected.items()}
        for window in affected.values():
            window["attempted_output_tokens"] = max(target, window.get("attempted_output_tokens", 0))
        # Persist the attempt and uncertainty before launching. A crash before the
        # final measurement leaves both the duplicate guard and the hold in place.
        entry = {
            "pool_key": key,
            "timestamp": started_at + pcfg.warmup_timeout_seconds + 45,
            "tokens": UNKNOWN_REQUEST_TOKENS,
        }
        entries.append(entry)
        self.store.save(state)
        result.requested_at = started_at
        self._log(log_path, "warmup_started", started_at, run_id=run_id, estimated_total_tokens=estimate, **result.to_dict())
        request = adapter.warmup(pool, STANDARD_PROMPT)
        request.tier = result.tier
        request.target_input_tokens = result.target_input_tokens
        request.target_output_tokens = result.target_output_tokens
        request.target_windows = result.target_windows
        request.retry = result.retry
        request.requested_at = started_at
        result = request
        finished_at = int(time.time()) if now is None else now
        if not result.triggered:
            entries.pop()
            for k, window in affected.items():
                window["attempted_output_tokens"] = previous_attempts[k]
        else:
            entry["timestamp"] = finished_at
            if one_shot:
                for window in affected.values():
                    for field in _RECHECK_FIELDS:
                        window.pop(field, None)
            for win_key, window in targets.items():
                if win_key == GEMINI_5H_KEY:
                    continue
                window["warmup_requested_at"] = started_at
                window["next_recheck_at"] = finished_at + self.config.general.recheck_interval_minutes * 60
            if result.tokens_used is None:
                detail = "token usage unavailable, weekly budget held for this pool"
                result.detail = f"{result.detail}, {detail}" if result.detail else detail
            else:
                entry["tokens"] = result.tokens_used
                overrun = check_token_budget(entries, key, started_at)
                if overrun:
                    result.ok = False
                    result.error = f"Warm-up exceeded the {overrun}"
        record_warmup_result(state, name, pool, result, finished_at)
        self.store.save(state)
        self._log(log_path, "warmup_finished", finished_at, run_id=run_id, **result.to_dict())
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
