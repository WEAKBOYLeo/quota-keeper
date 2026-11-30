"""Configuration, XDG paths, and CLI binary auto-discovery."""

from __future__ import annotations

import os
import shutil
import tomllib
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path
from typing import Any

from quota_keeper.warmup import OUTPUT_TOKENS

WINDOW_SECONDS = {"5h": 18_000, "weekly": 604_800}

_CONFIG_TEMPLATE = """\
# quota-keeper configuration file
# Default location: ~/.config/quota-keeper/config.toml

[general]
# Polling interval used by `quota-keeper watch` and `quota-keeper schedule install`.
interval_minutes = 5

# Minimum seconds between successful warm-up triggers for the same provider/pool.
# Prevents repeated triggers while server-side quota caches or rounded percentages settle.
cooldown_seconds = 900

# Exponential backoff bounds when a warm-up command fails.
failure_backoff_base_seconds = 300
failure_backoff_max_seconds = 3600

# A window is treated as "full" when remaining_fraction >= this threshold.
full_remaining_threshold = 0.999

# Tolerance (seconds) when comparing reset countdown against full window duration.
# E.g. 5h (18000s) window with 60s tolerance treats >= 17940s remaining as full/rolling.
full_window_tolerance_seconds = 60
full_weekly_tolerance_seconds = 300

# The current provider CLIs cannot cap total tokens before generation.
# Enable only if you accept per-request overrun risk with local budget accounting.
allow_unbounded_warmups = false

# Optional log file path; empty defaults to ~/.local/state/quota-keeper/quota-keeper.log
log_file = ""

[codex]
enabled = {codex_enabled}
# Optional explicit path to `codex`; empty enables auto-discovery.
binary = ""
query_timeout_seconds = 20
warmup_enabled = true
warmup_timeout_seconds = 90
# Translation tier: low = 1,000, medium = 5,000, high = 20,000 target output tokens.
warmup_tier = "low"
# Optional model slug (e.g., "gpt-5.6-luna"); empty uses Codex default.
model = ""
# Rate-limit buckets to track (use ["*"] to track all returned limit IDs).
limit_ids = ["codex"]
extra_exec_args = []

[codex.warmup_windows]
5h = true
weekly = true

[antigravity]
enabled = {antigravity_enabled}
# Optional explicit path to `agy`; empty enables auto-discovery.
binary = ""
query_timeout_seconds = 20
warmup_enabled = true
warmup_timeout_seconds = 600
# Clean up the temporary warm-up conversation afterwards via `agy conversations clean`.
cleanup_conversation = true
# Quota pools to monitor and warm up.
pools = ["gemini", "3p"]

[antigravity.pool_models]
# Optional explicit model slugs per pool; empty auto-picks the lightest available model.
gemini = ""
3p = ""

[antigravity.warmup_windows.gemini]
5h = true
weekly = true

[antigravity.warmup_windows.3p]
5h = true
weekly = true

[antigravity.warmup_tiers]
# low = 1,000, medium = 5,000, high = 20,000 target output tokens.
gemini = "low"
3p = "low"
"""
DEFAULT_CONFIG_TOML = _CONFIG_TEMPLATE.format(codex_enabled="true", antigravity_enabled="true")


@dataclass
class GeneralConfig:
    interval_minutes: int = 5
    cooldown_seconds: int = 900
    failure_backoff_base_seconds: int = 300
    failure_backoff_max_seconds: int = 3600
    full_remaining_threshold: float = 0.999
    full_window_tolerance_seconds: int = 60
    full_weekly_tolerance_seconds: int = 300
    allow_unbounded_warmups: bool = False
    log_file: str = ""


@dataclass
class CodexConfig:
    enabled: bool = True
    binary: str = ""
    query_timeout_seconds: int = 20
    warmup_enabled: bool = True
    warmup_timeout_seconds: int = 90
    model: str = ""
    limit_ids: list[str] = field(default_factory=lambda: ["codex"])
    extra_exec_args: list[str] = field(default_factory=list)
    warmup_windows: dict[str, bool] = field(default_factory=dict)
    warmup_tier: str = "low"


@dataclass
class AntigravityConfig:
    enabled: bool = True
    binary: str = ""
    query_timeout_seconds: int = 20
    warmup_enabled: bool = True
    warmup_timeout_seconds: int = 600
    cleanup_conversation: bool = True
    pools: list[str] = field(default_factory=lambda: ["gemini", "3p"])
    pool_models: dict[str, str] = field(
        default_factory=lambda: {"gemini": "", "3p": ""}
    )
    warmup_windows: dict[str, dict[str, bool]] = field(default_factory=dict)
    warmup_tiers: dict[str, str] = field(default_factory=dict)


@dataclass
class AppConfig:
    general: GeneralConfig = field(default_factory=GeneralConfig)
    codex: CodexConfig = field(default_factory=CodexConfig)
    antigravity: AntigravityConfig = field(default_factory=AntigravityConfig)
    config_path: Path | None = None

    def pool_window_switches(self, provider: str, pool: str) -> dict[str, bool]:
        if provider == "codex":
            overrides = self.codex.warmup_windows
        else:
            overrides = self.antigravity.warmup_windows.get(pool, {})
        return {name: overrides.get(name, True) for name in WINDOW_SECONDS}

    def pool_warmup_tier(self, provider: str, pool: str) -> str:
        if provider == "codex":
            return self.codex.warmup_tier
        return self.antigravity.warmup_tiers.get(pool, "low")


def get_config_path(override: str | Path | None = None) -> Path:
    if override is not None:
        return Path(override).expanduser()
    env_val = os.environ.get("QUOTA_KEEPER_CONFIG")
    if env_val:
        return Path(env_val).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "quota-keeper" / "config.toml"


def get_state_path(override: str | Path | None = None) -> Path:
    if override is not None:
        return Path(override).expanduser()
    env_val = os.environ.get("QUOTA_KEEPER_STATE")
    if env_val:
        return Path(env_val).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "quota-keeper" / "state.json"


def get_lock_path(state_path: Path) -> Path:
    return state_path.parent / "run.lock"


def get_log_path(cfg: AppConfig, state_path: Path) -> Path:
    env_val = os.environ.get("QUOTA_KEEPER_LOG")
    if env_val:
        return Path(env_val).expanduser()
    if cfg.general.log_file:
        return Path(cfg.general.log_file).expanduser()
    return state_path.parent / "quota-keeper.log"


def _is_executable_file(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _resolve_candidate(candidate: str) -> str | None:
    if not candidate:
        return None
    expanded = Path(candidate).expanduser()
    if "/" in candidate or os.sep in candidate:
        if _is_executable_file(expanded):
            return str(expanded.resolve())
        return None
    found = shutil.which(candidate)
    if found:
        return found
    if _is_executable_file(expanded):
        return str(expanded.resolve())
    return None


_PROVIDER_ENV_VARS: dict[str, tuple[str, ...]] = {
    "antigravity": ("QUOTA_KEEPER_AGY_BIN", "AGY_BIN"),
    "codex": ("QUOTA_KEEPER_CODEX_BIN", "CODEX_BIN"),
}

_PROVIDER_BIN_NAMES: dict[str, str] = {
    "antigravity": "agy",
    "codex": "codex",
}

_PROVIDER_FALLBACK_PATHS: dict[str, tuple[str, ...]] = {
    "antigravity": (
        "~/.local/bin/agy",
        "~/.gemini/bin/agy",
        "/usr/local/bin/agy",
        "/opt/homebrew/bin/agy",
    ),
    "codex": (
        "~/.local/bin/codex",
        "~/.codex/packages/standalone/current/bin/codex",
        "/usr/local/bin/codex",
        "/opt/homebrew/bin/codex",
    ),
}


def find_binary(provider: str, configured_binary: str = "") -> str | None:
    """Discover the CLI binary for `provider` across config, env, PATH, and standard paths."""
    if configured_binary.strip():
        return _resolve_candidate(configured_binary.strip())

    for env_name in _PROVIDER_ENV_VARS.get(provider, ()):
        env_val = os.environ.get(env_name, "").strip()
        if env_val:
            resolved = _resolve_candidate(env_val)
            if resolved:
                return resolved

    bin_name = _PROVIDER_BIN_NAMES.get(provider, provider)
    on_path = shutil.which(bin_name)
    if on_path:
        return on_path

    for raw_path in _PROVIDER_FALLBACK_PATHS.get(provider, ()):
        candidate = Path(raw_path).expanduser()
        if _is_executable_file(candidate):
            return str(candidate)

    return None


def _coerce_general(raw: dict[str, Any]) -> GeneralConfig:
    defaults = GeneralConfig()
    threshold = float(raw.get("full_remaining_threshold", defaults.full_remaining_threshold))
    if not isfinite(threshold) or not 0 < threshold <= 1:
        raise ValueError("full_remaining_threshold must be greater than 0 and at most 1")
    allow_unbounded = raw.get("allow_unbounded_warmups", defaults.allow_unbounded_warmups)
    if not isinstance(allow_unbounded, bool):
        raise ValueError("general.allow_unbounded_warmups must be a boolean")
    return GeneralConfig(
        interval_minutes=max(1, int(raw.get("interval_minutes", defaults.interval_minutes))),
        cooldown_seconds=max(0, int(raw.get("cooldown_seconds", defaults.cooldown_seconds))),
        failure_backoff_base_seconds=max(
            1, int(raw.get("failure_backoff_base_seconds", defaults.failure_backoff_base_seconds))
        ),
        failure_backoff_max_seconds=max(
            1, int(raw.get("failure_backoff_max_seconds", defaults.failure_backoff_max_seconds))
        ),
        full_remaining_threshold=threshold,
        full_window_tolerance_seconds=max(
            0, int(raw.get("full_window_tolerance_seconds", defaults.full_window_tolerance_seconds))
        ),
        full_weekly_tolerance_seconds=max(
            0, int(raw.get("full_weekly_tolerance_seconds", defaults.full_weekly_tolerance_seconds))
        ),
        allow_unbounded_warmups=allow_unbounded,
        log_file=str(raw.get("log_file", defaults.log_file)),
    )


def _window_switches(raw: Any, path: str) -> dict[str, bool]:
    if not isinstance(raw, dict) or any(
        k not in WINDOW_SECONDS or not isinstance(v, bool) for k, v in raw.items()
    ):
        raise ValueError(f"{path} must contain only boolean 5h and weekly switches")
    return raw


def _coerce_codex(raw: dict[str, Any]) -> CodexConfig:
    defaults = CodexConfig()
    limit_ids = raw.get("limit_ids", defaults.limit_ids)
    extra_args = raw.get("extra_exec_args", defaults.extra_exec_args)
    tier = raw.get("warmup_tier", defaults.warmup_tier)
    if not isinstance(tier, str) or tier not in OUTPUT_TOKENS:
        raise ValueError("codex.warmup_tier must be low, medium or high")
    return CodexConfig(
        enabled=bool(raw.get("enabled", defaults.enabled)),
        binary=str(raw.get("binary", defaults.binary)),
        query_timeout_seconds=max(
            1, int(raw.get("query_timeout_seconds", defaults.query_timeout_seconds))
        ),
        warmup_enabled=bool(raw.get("warmup_enabled", defaults.warmup_enabled)),
        warmup_timeout_seconds=max(
            1, int(raw.get("warmup_timeout_seconds", defaults.warmup_timeout_seconds))
        ),
        model=str(raw.get("model", defaults.model)),
        limit_ids=[str(x) for x in limit_ids] if isinstance(limit_ids, list) else defaults.limit_ids,
        extra_exec_args=(
            [str(x) for x in extra_args] if isinstance(extra_args, list) else defaults.extra_exec_args
        ),
        warmup_windows=_window_switches(raw.get("warmup_windows", {}), "codex.warmup_windows"),
        warmup_tier=tier,
    )


def _coerce_antigravity(raw: dict[str, Any]) -> AntigravityConfig:
    defaults = AntigravityConfig()
    pools = raw.get("pools", defaults.pools)
    raw_pool_models = raw.get("pool_models", {})
    pool_models = dict(defaults.pool_models)
    if isinstance(raw_pool_models, dict):
        for k, v in raw_pool_models.items():
            pool_models[str(k)] = str(v)
    windows = raw.get("warmup_windows", {})
    if not isinstance(windows, dict) or windows.keys() - {"gemini", "3p"}:
        raise ValueError("antigravity.warmup_windows must contain only gemini and 3p tables")
    tiers = raw.get("warmup_tiers", {})
    if not isinstance(tiers, dict) or any(
        k not in {"gemini", "3p"} or not isinstance(v, str) or v not in OUTPUT_TOKENS
        for k, v in tiers.items()
    ):
        raise ValueError("antigravity.warmup_tiers must specify low, medium or high for gemini or 3p")
    return AntigravityConfig(
        enabled=bool(raw.get("enabled", defaults.enabled)),
        binary=str(raw.get("binary", defaults.binary)),
        query_timeout_seconds=max(
            1, int(raw.get("query_timeout_seconds", defaults.query_timeout_seconds))
        ),
        warmup_enabled=bool(raw.get("warmup_enabled", defaults.warmup_enabled)),
        warmup_timeout_seconds=max(
            1, int(raw.get("warmup_timeout_seconds", defaults.warmup_timeout_seconds))
        ),
        cleanup_conversation=bool(raw.get("cleanup_conversation", defaults.cleanup_conversation)),
        pools=[str(x) for x in pools] if isinstance(pools, list) else defaults.pools,
        pool_models=pool_models,
        warmup_windows={
            pool: _window_switches(switches, f"antigravity.warmup_windows.{pool}")
            for pool, switches in windows.items()
        },
        warmup_tiers=tiers,
    )


def load_config(path: str | Path | None = None, *, require_exists: bool = False) -> AppConfig:
    """Load TOML config from `path` (or default XDG path), falling back to defaults if absent."""
    resolved = get_config_path(path)
    if not resolved.exists():
        if require_exists:
            raise FileNotFoundError(f"Config file not found: {resolved}")
        return AppConfig(config_path=resolved)

    with resolved.open("rb") as f:
        data = tomllib.load(f)

    return AppConfig(
        general=_coerce_general(data.get("general", {})),
        codex=_coerce_codex(data.get("codex", {})),
        antigravity=_coerce_antigravity(data.get("antigravity", {})),
        config_path=resolved,
    )


def write_default_config(
    path: str | Path | None = None, *, force: bool = False, provider: str = "all"
) -> Path:
    """Write a starter config enabling the selected provider or both providers."""
    if provider not in {"all", "codex", "antigravity"}:
        raise ValueError(f"Unknown provider: {provider}")
    target = get_config_path(path)
    content = DEFAULT_CONFIG_TOML
    if provider != "all":
        content = _CONFIG_TEMPLATE.format(
            codex_enabled="true" if provider == "codex" else "false",
            antigravity_enabled="true" if provider == "antigravity" else "false",
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w" if force else "x", encoding="utf-8") as f:
        f.write(content)
    return target
