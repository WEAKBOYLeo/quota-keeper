"""Data models for quota-keeper."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class WindowStatus:
    """Represents a single rate-limit or quota window (e.g., 5h or weekly)."""

    name: str
    window_seconds: int
    remaining_fraction: float | None
    used_percent: float | None
    resets_at: int | None
    reset_in_seconds: int | None
    disabled: bool = False
    idle: bool = False
    idle_reason: str | None = None
    remaining_amount: float | None = None

    @property
    def remaining_percent(self) -> float | None:
        if self.remaining_fraction is None:
            return None
        return round(self.remaining_fraction * 100.0, 2)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["remaining_percent"] = self.remaining_percent
        return data


@dataclass
class PoolQuota:
    """Represents a logical quota pool (e.g., codex, gemini, 3p)."""

    pool: str
    windows: list[WindowStatus] = field(default_factory=list)
    plan_type: str | None = None

    @property
    def has_idle_window(self) -> bool:
        return any(w.idle for w in self.windows)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pool": self.pool,
            "plan_type": self.plan_type,
            "has_idle_window": self.has_idle_window,
            "windows": [w.to_dict() for w in self.windows],
        }


@dataclass
class ProviderReport:
    """Result of querying a CLI provider for quota status."""

    provider: str
    ok: bool
    checked_at: int
    binary: str | None = None
    pools: list[PoolQuota] = field(default_factory=list)
    error: str | None = None
    raw: dict[str, Any] | None = None

    def to_dict(self, include_raw: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "provider": self.provider,
            "ok": self.ok,
            "checked_at": self.checked_at,
            "binary": self.binary,
            "pools": [p.to_dict() for p in self.pools],
            "error": self.error,
        }
        if include_raw and self.raw is not None:
            data["raw"] = self.raw
        return data


@dataclass
class WarmupResult:
    """Result of evaluating or triggering a minimal warm-up task for one pool."""

    provider: str
    pool: str
    triggered: bool
    ok: bool
    skipped_reason: str | None = None
    model: str | None = None
    duration_seconds: float = 0.0
    detail: str | None = None
    error: str | None = None
    target_output_tokens: int | None = None
    tokens_used: int | None = None
    token_usage: dict[str, int] | None = None
    tier: str | None = None
    target_input_tokens: int | None = None
    target_windows: list[str] = field(default_factory=list)
    retry: bool = False
    requested_at: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RunSummary:
    """Aggregate result of a `status` or `check` invocation."""

    timestamp: int
    dry_run: bool
    reports: list[ProviderReport] = field(default_factory=list)
    warmups: list[WarmupResult] = field(default_factory=list)
    lock_skipped: bool = False

    @property
    def ok(self) -> bool:
        if self.lock_skipped:
            return True
        if any(not r.ok for r in self.reports):
            return False
        if any(not w.ok for w in self.warmups):
            return False
        return True

    def to_dict(self, include_raw: bool = False) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "dry_run": self.dry_run,
            "lock_skipped": self.lock_skipped,
            "ok": self.ok,
            "reports": [r.to_dict(include_raw=include_raw) for r in self.reports],
            "warmups": [w.to_dict() for w in self.warmups],
        }
