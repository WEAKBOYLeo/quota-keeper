"""Scheduler management for systemd --user (Linux), launchd (macOS), and cron."""

from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

SYSTEMD_SERVICE_NAME = "quota-keeper.service"
SYSTEMD_TIMER_NAME = "quota-keeper.timer"
LAUNCHD_LABEL = "io.github.quota-keeper"


def detect_backend(preferred: str = "auto") -> str:
    if preferred != "auto":
        return preferred
    if sys.platform.startswith("linux"):
        return "systemd"
    if sys.platform == "darwin":
        return "launchd"
    return "cron"


def _portable_path(path: Path, home: Path | None = None) -> str:
    home_dir = (home or Path.home()).expanduser()
    expanded = path.expanduser()
    try:
        rel = expanded.relative_to(home_dir)
        return f"%h/{rel.as_posix()}"
    except ValueError:
        pass
    try:
        rel = expanded.resolve().relative_to(home_dir.resolve())
        return f"%h/{rel.as_posix()}"
    except ValueError:
        return str(expanded)


def resolve_exec_command(
    config_path: Path | None = None,
    state_path: Path | None = None,
    *,
    portable_home: bool = False,
) -> list[str]:
    """Resolve the command list used by background schedulers."""
    which_bin = shutil.which("quota-keeper")
    local_bin = Path.home() / ".local" / "bin" / "quota-keeper"
    if which_bin:
        base = [
            _portable_path(Path(which_bin)) if portable_home else which_bin
        ]
    elif local_bin.is_file():
        base = ["%h/.local/bin/quota-keeper" if portable_home else str(local_bin)]
    else:
        base = [sys.executable, "-m", "quota_keeper.cli"]

    if config_path is not None:
        base.extend(["--config", str(config_path)])
    if state_path is not None:
        base.extend(["--state", str(state_path)])
    return base


def render_systemd_units(exec_cmd: list[str], interval_minutes: int) -> tuple[str, str]:
    """Return `(service_text, timer_text)` for `systemd --user`."""
    interval = max(1, int(interval_minutes))
    exec_line = shlex.join([*exec_cmd, "check", "--scheduled-interval", str(interval)])
    service_text = (
        "[Unit]\n"
        "Description=Quota Keeper - check Antigravity and Codex quotas\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        'Environment="PATH=%h/.local/bin:%h/.gemini/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"\n'
        f"ExecStart={exec_line}\n"
    )
    timer_text = (
        "[Unit]\n"
        "Description=Check whether Quota Keeper is due each minute\n\n"
        "[Timer]\n"
        "OnCalendar=*-*-* *:*:00\n"
        "AccuracySec=1s\n"
        "Persistent=true\n"
        f"Unit={SYSTEMD_SERVICE_NAME}\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return (service_text, timer_text)


def render_launchd_plist(
    exec_cmd: list[str], interval_minutes: int, log_dir: Path
) -> str:
    """Return XML plist contents for macOS `launchd`."""
    interval = max(1, int(interval_minutes))
    args = [*exec_cmd, "check", "--scheduled-interval", str(interval)]
    args_xml = "\n".join(f"        <string>{_xml_escape(part)}</string>" for part in args)
    minutes_xml = "\n".join(f"        <dict><key>Minute</key><integer>{minute}</integer></dict>" for minute in range(60))
    stdout_log = _xml_escape(str(log_dir / "launchd.out.log"))
    stderr_log = _xml_escape(str(log_dir / "launchd.err.log"))
    home = Path.home()
    path_env = f"{home}/.local/bin:{home}/.gemini/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n'
        "<dict>\n"
        "    <key>Label</key>\n"
        f"    <string>{LAUNCHD_LABEL}</string>\n"
        "    <key>ProgramArguments</key>\n"
        "    <array>\n"
        f"{args_xml}\n"
        "    </array>\n"
        "    <key>EnvironmentVariables</key>\n"
        "    <dict>\n"
        "        <key>PATH</key>\n"
        f"        <string>{_xml_escape(path_env)}</string>\n"
        "    </dict>\n"
        "    <key>StartCalendarInterval</key>\n"
        "    <array>\n"
        f"{minutes_xml}\n"
        "    </array>\n"
        "    <key>StandardOutPath</key>\n"
        f"    <string>{stdout_log}</string>\n"
        "    <key>StandardErrorPath</key>\n"
        f"    <string>{stderr_log}</string>\n"
        "</dict>\n"
        "</plist>\n"
    )


def render_cron_line(exec_cmd: list[str], interval_minutes: int, log_path: Path) -> str:
    interval = max(1, int(interval_minutes))
    cmd = shlex.join([*exec_cmd, "check", "--scheduled-interval", str(interval)])
    output = shlex.quote(str(log_path.with_suffix(".cron.log")))
    return f"* * * * * PATH=$HOME/.local/bin:$HOME/.gemini/bin:/usr/local/bin:/usr/bin:/bin {cmd} >> {output} 2>&1"


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def systemd_paths() -> tuple[Path, Path]:
    base = Path.home() / ".config" / "systemd" / "user"
    return (base / SYSTEMD_SERVICE_NAME, base / SYSTEMD_TIMER_NAME)


def launchd_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


def install_schedule(
    backend: str,
    interval_minutes: int,
    config_path: Path | None,
    state_path: Path | None,
    log_path: Path,
) -> dict[str, Any]:
    resolved_backend = detect_backend(backend)
    if resolved_backend == "systemd":
        exec_cmd = resolve_exec_command(config_path, state_path, portable_home=True)
        service_text, timer_text = render_systemd_units(exec_cmd, interval_minutes)
        service_file, timer_file = systemd_paths()
        service_file.parent.mkdir(parents=True, exist_ok=True)
        service_file.write_text(service_text, encoding="utf-8")
        timer_file.write_text(timer_text, encoding="utf-8")
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(
            ["systemctl", "--user", "enable", SYSTEMD_TIMER_NAME], check=True
        )
        subprocess.run(["systemctl", "--user", "restart", SYSTEMD_TIMER_NAME], check=True)
        return {
            "backend": "systemd",
            "interval_minutes": interval_minutes,
            "files": [str(service_file), str(timer_file)],
            "status": "enabled",
        }

    if resolved_backend == "launchd":
        exec_cmd = resolve_exec_command(config_path, state_path, portable_home=False)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        plist_text = render_launchd_plist(exec_cmd, interval_minutes, log_path.parent)
        plist_file = launchd_plist_path()
        plist_file.parent.mkdir(parents=True, exist_ok=True)
        plist_file.write_text(plist_text, encoding="utf-8")
        subprocess.run(["launchctl", "unload", str(plist_file)], check=False)
        subprocess.run(["launchctl", "load", "-w", str(plist_file)], check=True)
        return {
            "backend": "launchd",
            "interval_minutes": interval_minutes,
            "files": [str(plist_file)],
            "status": "enabled",
        }

    raise RuntimeError(
        "Automatic install is supported for `systemd` (Linux) and `launchd` (macOS). "
        "Use `quota-keeper schedule print` to copy a cron entry."
    )


def uninstall_schedule(backend: str) -> dict[str, Any]:
    resolved_backend = detect_backend(backend)
    removed: list[str] = []
    if resolved_backend == "systemd":
        subprocess.run(
            ["systemctl", "--user", "disable", "--now", SYSTEMD_TIMER_NAME],
            check=False,
            capture_output=True,
        )
        for path in systemd_paths():
            if path.exists():
                path.unlink()
                removed.append(str(path))
        subprocess.run(
            ["systemctl", "--user", "daemon-reload"], check=False, capture_output=True
        )
        return {"backend": "systemd", "removed": removed, "status": "removed"}

    if resolved_backend == "launchd":
        plist_file = launchd_plist_path()
        if plist_file.exists():
            subprocess.run(["launchctl", "unload", str(plist_file)], check=False)
            plist_file.unlink()
            removed.append(str(plist_file))
        return {"backend": "launchd", "removed": removed, "status": "removed"}

    raise RuntimeError(f"Uninstall not supported for backend {resolved_backend!r}.")


def status_schedule(backend: str) -> dict[str, Any]:
    resolved_backend = detect_backend(backend)
    if resolved_backend == "systemd":
        service_file, timer_file = systemd_paths()
        enabled_proc = subprocess.run(
            ["systemctl", "--user", "is-enabled", SYSTEMD_TIMER_NAME],
            capture_output=True,
            text=True,
        )
        active_proc = subprocess.run(
            ["systemctl", "--user", "is-active", SYSTEMD_TIMER_NAME],
            capture_output=True,
            text=True,
        )
        list_proc = subprocess.run(
            ["systemctl", "--user", "list-timers", SYSTEMD_TIMER_NAME, "--no-pager"],
            capture_output=True,
            text=True,
        )
        return {
            "backend": "systemd",
            "installed": service_file.exists() and timer_file.exists(),
            "service_file": str(service_file),
            "timer_file": str(timer_file),
            "enabled": enabled_proc.stdout.strip() or enabled_proc.stderr.strip(),
            "active": active_proc.stdout.strip() or active_proc.stderr.strip(),
            "timer_info": list_proc.stdout.strip(),
        }

    if resolved_backend == "launchd":
        plist_file = launchd_plist_path()
        list_proc = subprocess.run(
            ["launchctl", "list", LAUNCHD_LABEL],
            capture_output=True,
            text=True,
        )
        return {
            "backend": "launchd",
            "installed": plist_file.exists(),
            "plist_file": str(plist_file),
            "loaded": list_proc.returncode == 0,
            "detail": (list_proc.stdout or list_proc.stderr).strip(),
        }

    return {"backend": resolved_backend, "installed": False}
