"""Command-line interface for quota-keeper."""

from __future__ import annotations

import argparse
import json
import math
import shlex
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from quota_keeper import __version__
from quota_keeper.config import (
    AppConfig,
    WARMUP_POOLS,
    find_binary,
    get_config_path,
    get_log_path,
    get_state_path,
    load_config,
    write_default_config,
)
from quota_keeper.detector import FULL_QUOTA_ATTEMPTED, FULL_QUOTA_READY
from quota_keeper.models import RunSummary, WindowStatus
from quota_keeper.providers.antigravity import AntigravityProvider, select_model_for_pool
from quota_keeper.providers.codex import CodexProvider
from quota_keeper.runner import QuotaRunner
from quota_keeper.scheduler import (
    detect_backend,
    install_schedule,
    render_cron_line,
    render_launchd_plist,
    render_systemd_units,
    resolve_exec_command,
    status_schedule,
    uninstall_schedule,
)
from quota_keeper.state import NEXT_REFRESH, TOKEN_LIMITS
from quota_keeper.warmup import STANDARD_INPUT_TOKENS, STANDARD_OUTPUT_TOKENS, STANDARD_TIER


_SKIP_MESSAGES = {
    "provider_has_no_hard_token_cap": "strict mode: this CLI has no hard token cap",
    "awaiting_reset_confirmation": "waiting to observe a running reset timer",
    "previous_reset_deadline_pending": "the last observed reset deadline is still in the future",
    "window_warmup_disabled": "no idle window has warm-up enabled",
    "warmup_disabled": "warm-up is disabled for this provider",
    "pool_quota_exhausted": "a quota window for this pool is exhausted",
    "pool_quota_unavailable": "no quota window for this pool is available",
    "unsupported_warmup_pool": "this pool is available for monitoring only",
}


def _format_duration(seconds: int) -> str:
    if seconds <= 0:
        return "0m"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if mins or not parts:
        parts.append(f"{mins}m")
    return " ".join(parts)


def _format_reset(window: WindowStatus, now: int) -> str:
    if window.resets_at is None:
        return "unset"
    if window.resets_at <= 0:
        return "epoch 0 (not started)"
    dt_str = datetime.fromtimestamp(window.resets_at).astimezone().strftime("%Y-%m-%d %H:%M")
    delta = window.reset_in_seconds if window.reset_in_seconds is not None else (window.resets_at - now)
    if delta <= 0:
        return f"{dt_str} (expired)"
    return f"{dt_str} (in {_format_duration(delta)})"


def _format_state(window: WindowStatus) -> str:
    if window.disabled:
        return "DISABLED"
    if window.idle_reason == FULL_QUOTA_READY:
        return "READY (FULL)"
    if window.idle_reason == FULL_QUOTA_ATTEMPTED:
        return "ATTEMPTED (FULL)"
    if window.idle:
        return f"IDLE (FULL: {window.idle_reason})"
    if window.idle_reason:
        return f"UNKNOWN ({window.idle_reason})"
    return "ACTIVE"


def format_summary_table(summary: RunSummary) -> str:
    lines: list[str] = []
    if summary.lock_skipped:
        return "Skipped: another quota-keeper check is already running."

    rows: list[tuple[str, str, str, str, str, str]] = []
    errors: list[str] = []

    for report in summary.reports:
        if not report.ok:
            errors.append(f"{report.provider}: {report.error}")
            continue
        for pool in report.pools:
            for win in pool.windows:
                percent = win.remaining_percent
                if percent is not None:
                    remaining = f"{percent:.2f}%"
                elif win.remaining_amount is not None:
                    remaining = f"{win.remaining_amount:g} (amount)"
                else:
                    remaining = "unknown"
                rows.append(
                    (
                        report.provider,
                        pool.pool,
                        win.name,
                        remaining,
                        _format_reset(win, report.checked_at),
                        _format_state(win),
                    )
                )

    headers = ("PROVIDER", "POOL", "WINDOW", "REMAINING", "RESETS AT", "STATE")
    widths = [len(h) for h in headers]
    for row in rows:
        for i, col in enumerate(row):
            widths[i] = max(widths[i], len(col))

    def fmt_row(cols: tuple[str, ...]) -> str:
        return "  ".join(col.ljust(widths[i]) for i, col in enumerate(cols))

    if rows:
        lines.append(fmt_row(headers))
        lines.append("  ".join("-" * w for w in widths))
        for row in rows:
            lines.append(fmt_row(row))

    if errors:
        if lines:
            lines.append("")
        lines.append("Errors:")
        for err in errors:
            lines.append(f"  - {err}")

    if summary.warmups:
        if lines:
            lines.append("")
        label = "Warm-up plan (dry-run):" if summary.dry_run else "Warm-up actions:"
        lines.append(label)
        for w in summary.warmups:
            target = f" [target {w.target_output_tokens:,} output tokens]" if w.target_output_tokens else ""
            if w.target_input_tokens is not None:
                target += f" [about {w.target_input_tokens:,} prompt tokens]"
            usage = f" [{w.tokens_used:,} tokens counted toward budget]" if w.tokens_used is not None else ""
            if w.token_usage:
                usage += " [" + ", ".join(
                    f"{w.token_usage[key]:,} {label}" for key, label in (
                        ("input_tokens", "input"), ("output_tokens", "output"),
                        ("thinking_tokens", "thinking"), ("cache_read_tokens", "cache read"),
                        ("reasoning_output_tokens", "reasoning output"), ("cached_input_tokens", "cached input"),
                    ) if key in w.token_usage
                ) + "]"
            if w.skipped_reason:
                reason = _SKIP_MESSAGES.get(w.skipped_reason, w.skipped_reason)
                description = ", ".join(part for part in (w.model, w.detail) if part)
                extra = f" ({description})" if description else ""
                err_txt = f" [error: {w.error}]" if w.error else ""
                lines.append(
                    f"  - {w.provider}:{w.pool} -> skipped: {reason}{target}{extra}{err_txt}"
                )
            elif w.ok:
                lines.append(
                    f"  - {w.provider}:{w.pool} -> request completed with {w.model} in "
                    f"{w.duration_seconds:.2f}s ({w.detail}){target}{usage}"
                )
            else:
                extra = f" ({w.detail})" if w.detail else ""
                lines.append(f"  - {w.provider}:{w.pool} -> FAILED ({w.model}): {w.error}{target}{usage}{extra}")
    elif not lines:
        lines.append("No quota windows matched.")
    elif not summary.dry_run and not errors:
        lines.append("")
        lines.append("No eligible idle quota windows found.")

    return "\n".join(lines)


def _show_config(cfg: AppConfig, state_path: Path, *, as_json: bool) -> None:
    pools = []
    for provider, pool in (("codex", "codex"), ("antigravity", "gemini"), ("antigravity", "3p")):
        pcfg = cfg.codex if provider == "codex" else cfg.antigravity
        pools.append({
            "provider": provider,
            "pool": pool,
            "provider_enabled": pcfg.enabled,
            "provider_warmup_enabled": pcfg.warmup_enabled,
            "warmup_windows": cfg.pool_window_switches(provider, pool),
            "tier": STANDARD_TIER,
            "target_output_tokens": STANDARD_OUTPUT_TOKENS,
            "target_input_tokens": STANDARD_INPUT_TOKENS,
        })

    config_path = cfg.config_path or get_config_path()
    log_path = get_log_path(cfg, state_path)
    has_config = config_path.is_file()
    allow_unbounded = cfg.general.allow_unbounded_warmups
    if as_json:
        print(json.dumps({
            "config_path": str(config_path),
            "config_exists": has_config,
            "state_path": str(state_path),
            "log_path": str(log_path),
            "interval_minutes": cfg.general.interval_minutes,
            "recheck_interval_minutes": cfg.general.recheck_interval_minutes,
            "allow_unbounded_warmups": allow_unbounded,
            "token_limits": TOKEN_LIMITS,
            "token_limit_scope": "pool",
            "pools": pools,
        }, indent=2))
        return

    print(f"Config: {config_path}" + ("" if has_config else " (using built-in defaults)"))
    print(f"State:  {state_path}")
    print(f"Check history: {log_path}")
    print(f"Schedule: every {cfg.general.interval_minutes}m on the clock, recheck every {cfg.general.recheck_interval_minutes}m after warm-up")
    mode = "estimate before sending, account for usage afterward" if allow_unbounded else "strict, warm-ups blocked"
    print(f"Warm-up policy: {mode}")
    print(
        f"Warm-up task: {STANDARD_TIER} (about {STANDARD_INPUT_TOKENS} prompt tokens, "
        f"{STANDARD_OUTPUT_TOKENS} target output tokens)"
    )
    print(f"Token budgets per pool: {TOKEN_LIMITS['5h']:,} per 5 hours, {TOKEN_LIMITS['weekly']:,} per week")
    for entry in pools:
        label = f"{entry['provider']}:{entry['pool']}"
        windows = ", ".join(f"{window}={'on' if enabled else 'off'}" for window, enabled in entry["warmup_windows"].items())
        if not entry["provider_enabled"]:
            windows = f"provider disabled ({windows})"
        elif not entry["provider_warmup_enabled"]:
            windows = f"provider warm-up disabled ({windows})"
        print(f"  {label:<20} {windows}")


def _run_doctor(cfg: AppConfig, state_path: Path) -> dict[str, Any]:
    py_ok = sys.version_info >= (3, 11)
    checks: dict[str, Any] = {
        "python": {
            "ok": py_ok,
            "version": sys.version.split()[0],
        },
        "config": {
            "path": str(cfg.config_path or get_config_path()),
            "exists": bool(cfg.config_path and cfg.config_path.exists()),
        },
        "state": {
            "path": str(state_path),
            "exists": state_path.exists(),
        },
        "providers": {},
        "scheduler": status_schedule("auto"),
    }

    now = int(time.time())
    if cfg.codex.enabled:
        codex_bin = find_binary("codex", cfg.codex.binary)
        codex_info: dict[str, Any] = {"enabled": True, "binary": codex_bin, "ok": False}
        if codex_bin:
            rep = CodexProvider(cfg.codex, binary_override=codex_bin).query(now=now)
            codex_info["ok"] = rep.ok
            codex_info["pools"] = [p.pool for p in rep.pools]
            if rep.error:
                codex_info["error"] = rep.error
        else:
            codex_info["error"] = "codex binary not found"
        checks["providers"]["codex"] = codex_info
    else:
        checks["providers"]["codex"] = {"enabled": False, "ok": True}

    if cfg.antigravity.enabled:
        agy_bin = find_binary("antigravity", cfg.antigravity.binary)
        agy_info: dict[str, Any] = {"enabled": True, "binary": agy_bin, "ok": False}
        if agy_bin:
            provider = AntigravityProvider(cfg.antigravity, binary_override=agy_bin)
            rep = provider.query(now=now)
            agy_info["ok"] = rep.ok
            agy_info["pools"] = [p.pool for p in rep.pools]
            if rep.error:
                agy_info["error"] = rep.error
            try:
                models = provider.list_models()
                agy_info["models_count"] = len(models)
                agy_info["resolved_models"] = {}
                for pool_name in cfg.antigravity.pools:
                    try:
                        agy_info["resolved_models"][pool_name] = select_model_for_pool(
                            pool_name, models, cfg.antigravity.pool_models,
                        )
                    except Exception as exc:
                        agy_info["resolved_models"][pool_name] = f"error: {exc}"
            except Exception as exc:
                agy_info["models_error"] = str(exc)
        else:
            agy_info["error"] = "agy binary not found"
        checks["providers"]["antigravity"] = agy_info
    else:
        checks["providers"]["antigravity"] = {"enabled": False, "ok": True}

    overall_ok = py_ok and all(
        info.get("ok", False) for info in checks["providers"].values()
    )
    checks["ok"] = overall_ok
    return checks


def _format_doctor(report: dict[str, Any]) -> str:
    lines = [
        f"quota-keeper {__version__} doctor",
        f"  Python:   {report['python']['version']} ({'OK' if report['python']['ok'] else 'UNSUPPORTED'})",
        f"  Config:   {report['config']['path']} ({'exists' if report['config']['exists'] else 'using built-in defaults'})",
        f"  State:    {report['state']['path']} ({'exists' if report['state']['exists'] else 'not created yet'})",
    ]
    for pname, info in report["providers"].items():
        label = f"{pname}:"
        if not info.get("enabled"):
            lines.append(f"  {label:<13}disabled")
            continue
        status = "OK" if info.get("ok") else f"ERROR ({info.get('error')})"
        lines.append(f"  {label:<13}{status} | bin={info.get('binary')}")
        if info.get("pools"):
            lines.append(f"            pools={', '.join(info['pools'])}")
        if info.get("resolved_models"):
            pairs = ", ".join(f"{k}={v}" for k, v in info["resolved_models"].items())
            lines.append(f"            warm-up models: {pairs}")
        if info.get("models_error"):
            lines.append(f"            models error: {info['models_error']}")
    sched = report["scheduler"]
    lines.append(
        f"  Scheduler:{' '}{sched.get('backend')} (installed={sched.get('installed')}, active={sched.get('active', sched.get('loaded', 'n/a'))})"
    )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--config", help="Path to config TOML file")
    common.add_argument("--state", help="Path to state JSON file")
    common.add_argument("-v", "--verbose", action="store_true", help="Verbose output")

    parser = argparse.ArgumentParser(
        prog="quota-keeper",
        description="Monitor Antigravity and Codex quotas and start idle reset timers.",
        parents=[common],
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subparsers = parser.add_subparsers(dest="command", required=True)

    p_status = subparsers.add_parser(
        "status", parents=[common], help="Query current 5h/weekly quotas without triggering warm-ups"
    )
    p_status.add_argument(
        "--provider", choices=("all", "codex", "antigravity"), default="all"
    )
    p_status.add_argument("--pool", help="Filter to a specific pool (e.g. codex, gemini, 3p)")
    p_status.add_argument("--json", action="store_true", help="Print JSON output")

    p_check = subparsers.add_parser(
        "check", parents=[common], help="Check quotas and run eligible warm-ups if configured"
    )
    p_check.add_argument(
        "--provider", choices=("all", "codex", "antigravity"), default="all"
    )
    p_check.add_argument("--pool", help="Filter to a specific pool")
    p_check.add_argument("--dry-run", action="store_true", help="Detect idle windows without executing warm-ups")
    p_check.add_argument("--force", action="store_true", help="Bypass cooldown and failure backoff checks")
    p_check.add_argument("--json", action="store_true", help="Print JSON output")
    p_check.add_argument("--scheduled-interval", type=int, help=argparse.SUPPRESS)

    p_refresh = subparsers.add_parser(
        "refresh", parents=[common], help="Schedule one warm-up for a quota pool",
    )
    p_refresh.add_argument("mode", nargs="?", choices=(NEXT_REFRESH,), help="Wait for the next available 5h window")
    p_refresh.add_argument("--provider", choices=tuple(WARMUP_POOLS), required=True)
    p_refresh.add_argument("--pool", help="codex (default for Codex), gemini, or 3p")
    p_refresh.add_argument("--hours", type=float, help="Hours from now (e.g. 2.5)")

    p_watch = subparsers.add_parser(
        "watch", parents=[common], help="Poll quotas on the configured schedule"
    )
    p_watch.add_argument("--interval", type=int, help="Override the schedule with a fixed polling interval in seconds")
    p_watch.add_argument(
        "--provider", choices=("all", "codex", "antigravity"), default="all"
    )
    p_watch.add_argument("--pool", help="Filter to a specific pool")
    p_watch.add_argument("--dry-run", action="store_true", help="Detect without triggering warm-ups")
    p_watch.add_argument("--force", action="store_true", help="Bypass cooldown/backoff")
    p_watch.add_argument("--once", action="store_true", help="Run a single cycle and exit")

    p_init = subparsers.add_parser(
        "init", parents=[common], help="Write default configuration file"
    )
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config file")
    p_init.add_argument(
        "--provider", choices=("all", "codex", "antigravity"), default="all",
        help="Enable both providers or just one in the new config",
    )

    p_config = subparsers.add_parser(
        "config", parents=[common], help="Show config path, warm-up policy, and six window switches"
    )
    p_config.add_argument("--json", action="store_true", help="Print JSON output")

    p_doctor = subparsers.add_parser(
        "doctor", parents=[common], help="Verify binaries, auth status, model resolution, and scheduler"
    )
    p_doctor.add_argument("--json", action="store_true", help="Print JSON output")

    p_sched = subparsers.add_parser(
        "schedule", parents=[common], help="Manage background scheduling (systemd, launchd, cron)"
    )
    sched_sub = p_sched.add_subparsers(dest="schedule_action", required=True)

    for action_name, help_text in (
        ("install", "Install and enable background timer"),
        ("uninstall", "Disable and remove background timer"),
        ("status", "Show background timer status"),
        ("print", "Print generated unit/plist/cron configuration without installing"),
    ):
        sp = sched_sub.add_parser(action_name, parents=[common], help=help_text)
        sp.add_argument("--backend", choices=("auto", "systemd", "launchd", "cron"), default="auto")
        if action_name in ("install", "print"):
            sp.add_argument("--interval", type=int, help="Interval in minutes (default: from config)")
        if action_name == "status":
            sp.add_argument("--json", action="store_true", help="Print JSON output")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    config_override = getattr(args, "config", None)
    state_override = getattr(args, "state", None)
    verbose = bool(getattr(args, "verbose", False))

    if args.command == "init":
        try:
            written = write_default_config(config_override, force=args.force, provider=args.provider)
        except FileExistsError:
            print(f"Config already exists at {get_config_path(config_override)}. Edit it or use --force to replace it.", file=sys.stderr)
            return 1
        except OSError as exc:
            print(f"Error writing config: {exc}", file=sys.stderr)
            return 1
        print(f"Wrote default configuration to {written}")
        inspect_cmd = ["quota-keeper", "config"]
        if config_override is not None:
            inspect_cmd.extend(["--config", str(written)])
        print(f"Inspect settings with: {shlex.join(inspect_cmd)}")
        return 0

    try:
        cfg = load_config(config_override, require_exists=config_override is not None)
    except Exception as exc:
        print(f"Error loading config: {exc}", file=sys.stderr)
        return 1

    state_path = get_state_path(state_override)

    if args.command == "config":
        _show_config(cfg, state_path, as_json=args.json)
        return 0

    if args.command == "doctor":
        doc = _run_doctor(cfg, state_path)
        if args.json:
            print(json.dumps(doc, indent=2))
        else:
            print(_format_doctor(doc))
        return 0 if doc["ok"] else 1

    if args.command == "schedule":
        return _handle_schedule(args, cfg, config_override, state_override, state_path)

    runner = QuotaRunner(config=cfg, state_path=state_path)

    if args.command == "refresh":
        pool = args.pool or ("codex" if args.provider == "codex" else None)
        if pool not in WARMUP_POOLS[args.provider]:
            parser.error(f"refresh --provider {args.provider} requires a pool from: "
                         f"{', '.join(WARMUP_POOLS[args.provider])}")
        if (args.mode is None) == (args.hours is None):
            parser.error("refresh requires exactly one of 'next' or '--hours'")
        if args.mode == NEXT_REFRESH:
            due_at = NEXT_REFRESH
            when = "when the 5h window is next available"
        else:
            try:
                if not math.isfinite(args.hours) or args.hours <= 0:
                    raise ValueError
                due_at = math.ceil(time.time() + args.hours * 3600)
                stamp = datetime.fromtimestamp(due_at).astimezone().isoformat(sep=" ", timespec="seconds")
                when = f"at {stamp}"
            except (OverflowError, OSError, ValueError):
                parser.error("refresh --hours must be a positive number within the supported date range")
        try:
            replaced = runner.schedule_refresh(args.provider, pool, due_at)
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"Error scheduling refresh: {exc}", file=sys.stderr)
            return 1
        action = "Rescheduled" if replaced else "Scheduled"
        print(f"{action} one warm-up for {args.provider}:{pool} {when}.")
        return 0

    if args.command == "status":
        summary = runner.run_status(provider_filter=args.provider, pool_filter=args.pool)
        if args.json:
            print(json.dumps(summary.to_dict(include_raw=verbose), indent=2))
        else:
            print(format_summary_table(summary))
        return 0 if summary.ok else 1

    if args.command == "check":
        scheduled = args.scheduled_interval
        summary = runner.run_check(
            dry_run=args.dry_run,
            force=args.force,
            provider_filter=args.provider,
            pool_filter=args.pool,
            scheduled_interval=max(1, scheduled) if scheduled is not None else None,
        )
        if scheduled is not None and not (summary.reports or summary.warmups or summary.lock_skipped):
            return 0
        if args.json:
            print(json.dumps(summary.to_dict(include_raw=verbose), indent=2))
        else:
            print(format_summary_table(summary))
        return 0 if summary.ok else 1

    if args.command == "watch":
        scheduled = cfg.general.interval_minutes if args.interval is None and not args.once else None
        try:
            while True:
                summary = runner.run_check(
                    dry_run=args.dry_run,
                    force=args.force,
                    provider_filter=args.provider,
                    pool_filter=args.pool,
                    scheduled_interval=scheduled,
                )
                if scheduled is None or summary.reports or summary.warmups or summary.lock_skipped:
                    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
                    print(f"=== [{stamp}] ===")
                    print(format_summary_table(summary))
                    sys.stdout.flush()
                if args.once:
                    return 0 if summary.ok else 1
                time.sleep(60 - time.time() % 60 if scheduled is not None else max(5, args.interval))
        except KeyboardInterrupt:
            print("\nStopped.")
            return 0

    return 1


def _handle_schedule(
    args: argparse.Namespace,
    cfg: AppConfig,
    config_override: str | None,
    state_override: str | None,
    state_path: Path,
) -> int:
    cfg_arg = Path(config_override).expanduser() if config_override else None
    st_arg = Path(state_override).expanduser() if state_override else None
    log_path = get_log_path(cfg, state_path)
    action = args.schedule_action

    if action == "print":
        interval = args.interval or cfg.general.interval_minutes
        backend = detect_backend(args.backend)
        if backend == "systemd" or args.backend == "auto":
            svc, tmr = render_systemd_units(
                resolve_exec_command(cfg_arg, st_arg, portable_home=True), interval
            )
            print("# --- systemd user service (~/.config/systemd/user/quota-keeper.service) ---")
            print(svc.rstrip())
            print("\n# --- systemd user timer (~/.config/systemd/user/quota-keeper.timer) ---")
            print(tmr.rstrip())
            print()
        if backend == "launchd":
            plist = render_launchd_plist(
                resolve_exec_command(cfg_arg, st_arg, portable_home=False),
                interval,
                log_path.parent,
            )
            print("# --- launchd plist (~/Library/LaunchAgents/io.github.quota-keeper.plist) ---")
            print(plist.rstrip())
            print()
        cron = render_cron_line(
            resolve_exec_command(cfg_arg, st_arg, portable_home=False), interval, log_path
        )
        print("# --- cron fallback ---")
        print(cron)
        return 0

    if action == "install":
        interval = args.interval or cfg.general.interval_minutes
        try:
            res = install_schedule(args.backend, interval, cfg_arg, st_arg, log_path)
        except Exception as exc:
            print(f"Error installing schedule: {exc}", file=sys.stderr)
            return 1
        print(f"Installed {res['backend']} scheduler (regular checks every {res['interval_minutes']}m on the clock):")
        for f in res["files"]:
            print(f"  - {f}")
        return 0

    if action == "uninstall":
        try:
            res = uninstall_schedule(args.backend)
        except Exception as exc:
            print(f"Error uninstalling schedule: {exc}", file=sys.stderr)
            return 1
        print(f"Uninstalled {res['backend']} scheduler.")
        for f in res["removed"]:
            print(f"  - removed {f}")
        return 0

    if action == "status":
        st = status_schedule(args.backend)
        if getattr(args, "json", False):
            print(json.dumps(st, indent=2))
        else:
            for k, v in st.items():
                if v != "":
                    print(f"{k}: {v}")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
