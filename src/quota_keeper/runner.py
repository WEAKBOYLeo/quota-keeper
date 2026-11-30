"""Orchestration runner for querying quotas, detecting idle windows, and warming up."""

from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from quota_keeper.config import AppConfig, get_lock_path, get_log_path
from quota_keeper.detector import annotate_pool_windows
from quota_keeper.models import PoolQuota, ProviderReport, RunSummary, WarmupResult
from quota_keeper.providers.antigravity import AntigravityProvider
from quota_keeper.providers.codex import CodexProvider
from quota_keeper.state import (
    RunLock,
    StateStore,
    check_throttle,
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
            report = adapter.query(now=ts)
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

            state = self.store.load()
            prev_windows = state.get("windows", {})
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

                report = adapter.query(now=ts)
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
                    if not dry_run:
                        for w in pool_quota.windows:
                            win_key = f"{report.provider}:{pool_quota.pool}:{w.name}"
                            state.setdefault("windows", {})[win_key] = {
                                "resets_at": w.resets_at,
                                "checked_at": report.checked_at,
                                "remaining_fraction": w.remaining_fraction,
                            }

                reports.append(report)

                for pool_quota in report.pools:
                    if not pool_quota.has_idle_window:
                        continue

                    if not pcfg.warmup_enabled:
                        warmups.append(
                            WarmupResult(
                                provider=report.provider,
                                pool=pool_quota.pool,
                                triggered=False,
                                ok=True,
                                skipped_reason="warmup_disabled",
                            )
                        )
                        continue

                    pool_key = f"{report.provider}:{pool_quota.pool}"
                    pool_state = state.get("pools", {}).get(pool_key, {})
                    if not force:
                        throttle_reason = check_throttle(
                            pool_state=pool_state,
                            now=ts,
                            cooldown_seconds=self.config.general.cooldown_seconds,
                            failure_backoff_base=self.config.general.failure_backoff_base_seconds,
                            failure_backoff_max=self.config.general.failure_backoff_max_seconds,
                        )
                        if throttle_reason:
                            warmups.append(
                                WarmupResult(
                                    provider=report.provider,
                                    pool=pool_quota.pool,
                                    triggered=False,
                                    ok=True,
                                    skipped_reason=throttle_reason,
                                )
                            )
                            continue

                    if dry_run:
                        preview_model, preview_err = self._preview_model(
                            report.provider, adapter, pool_quota.pool
                        )
                        warmups.append(
                            WarmupResult(
                                provider=report.provider,
                                pool=pool_quota.pool,
                                triggered=False,
                                ok=preview_err is None,
                                skipped_reason="dry_run",
                                model=preview_model,
                                detail=(
                                    f"would run warm-up with model {preview_model}"
                                    if preview_model and preview_err is None
                                    else None
                                ),
                                error=preview_err,
                            )
                        )
                        continue

                    result = adapter.warmup(pool_quota.pool, self.config.general.warmup_prompt)
                    warmups.append(result)
                    record_warmup_result(state, report.provider, pool_quota.pool, result, ts)
                    status_label = "ok" if result.ok else f"failed: {result.error}"
                    _append_log(
                        log_path,
                        f"{report.provider}:{pool_quota.pool}: warmup model={result.model} {status_label}",
                    )

            if not dry_run:
                self.store.save(state)
                if not warmups and all(r.ok for r in reports):
                    _append_log(log_path, "check complete: all tracked pools active")

        return RunSummary(timestamp=ts, dry_run=dry_run, reports=reports, warmups=warmups)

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
