"""Codex CLI (`codex`) quota query and warm-up adapter."""

from __future__ import annotations

import json
import os
import select
import subprocess
import tempfile
import time
from typing import Any

from quota_keeper import __version__
from quota_keeper.config import CodexConfig, find_binary
from quota_keeper.models import PoolQuota, ProviderReport, WarmupResult, WindowStatus

_SENSITIVE_KEYS = frozenset({"accountid", "account_id", "email", "token", "access_token", "refresh_token"})


def _redact(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: ("<redacted>" if str(k).lower() in _SENSITIVE_KEYS and v not in (None, "") else _redact(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_redact(item) for item in obj]
    return obj


def _format_window_name(window_mins: int, default_name: str) -> str:
    if window_mins == 300:
        return "5h"
    if window_mins == 10080:
        return "weekly"
    if window_mins > 0 and window_mins % 1440 == 0:
        return f"{window_mins // 1440}d"
    if window_mins > 0 and window_mins % 60 == 0:
        return f"{window_mins // 60}h"
    if window_mins > 0:
        return f"{window_mins}m"
    return default_name


def _parse_window(
    raw_win: dict[str, Any],
    default_mins: int,
    default_name: str,
    now: int,
) -> WindowStatus:
    raw_mins = raw_win.get("windowDurationMins")
    window_mins = int(raw_mins) if raw_mins is not None else default_mins
    window_seconds = max(60, window_mins * 60)
    raw_used = raw_win.get("usedPercent")
    used_percent = float(raw_used) if type(raw_used) in (int, float) else None
    if used_percent is not None and not 0 <= used_percent <= 100:
        used_percent = None
    remaining_fraction = 1.0 - used_percent / 100.0 if used_percent is not None else None
    resets_at_raw = raw_win.get("resetsAt")
    resets_at = int(resets_at_raw) if resets_at_raw is not None else None
    reset_in_seconds = (resets_at - now) if resets_at is not None else None
    return WindowStatus(
        name=_format_window_name(window_mins, default_name),
        window_seconds=window_seconds,
        remaining_fraction=remaining_fraction,
        used_percent=round(used_percent, 2) if used_percent is not None else None,
        resets_at=resets_at,
        reset_in_seconds=reset_in_seconds,
        disabled=False,
    )


def parse_rate_limits_payload(
    result: dict[str, Any],
    now: int,
    limit_ids: list[str],
) -> list[PoolQuota]:
    """Parse `account/rateLimits/read` JSON-RPC result into `PoolQuota` objects."""
    by_id = result.get("rateLimitsByLimitId")
    if isinstance(by_id, dict) and by_id:
        buckets: dict[str, dict[str, Any]] = {
            str(k): v for k, v in by_id.items() if isinstance(v, dict)
        }
    elif isinstance(result.get("rateLimits"), dict):
        rl = result["rateLimits"]
        lid = str(rl.get("limitId") or "codex")
        buckets = {lid: rl}
    else:
        buckets = {}

    if not buckets:
        raise ValueError("Codex app-server returned no rateLimits data.")

    if "*" in limit_ids:
        selected_keys = list(buckets.keys())
    else:
        selected_keys = [k for k in dict.fromkeys(limit_ids) if k in buckets]
        if not selected_keys and len(buckets) == 1 and limit_ids == ["codex"]:
            selected_keys = list(buckets.keys())

    if not selected_keys:
        available = ", ".join(sorted(buckets.keys()))
        raise ValueError(
            f"Configured Codex limit_ids {limit_ids!r} not found (available: {available})."
        )

    pools: list[PoolQuota] = []
    for key in selected_keys:
        bucket = buckets[key]
        windows: list[WindowStatus] = []
        primary = bucket.get("primary")
        if isinstance(primary, dict):
            windows.append(_parse_window(primary, 300, "5h", now))
        secondary = bucket.get("secondary")
        if isinstance(secondary, dict):
            windows.append(_parse_window(secondary, 10080, "weekly", now))
        pools.append(
            PoolQuota(
                pool=key,
                windows=windows,
                plan_type=str(bucket["planType"]) if bucket.get("planType") else None,
            )
        )
    return pools


def _read_rpc_response(
    stdout_fd: int,
    target_id: int,
    deadline: float,
    buf: bytearray,
) -> dict[str, Any]:
    while True:
        while b"\n" in buf:
            idx = buf.index(b"\n")
            raw_line = bytes(buf[:idx]).decode("utf-8", errors="replace").strip()
            del buf[: idx + 1]
            if not raw_line:
                continue
            try:
                msg = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and msg.get("id") == target_id:
                if "error" in msg and msg["error"] is not None:
                    err = msg["error"]
                    err_msg = err.get("message") if isinstance(err, dict) else str(err)
                    raise RuntimeError(f"Codex RPC error: {err_msg}")
                return msg

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Timed out waiting for Codex RPC response id={target_id}.")
        ready, _, _ = select.select([stdout_fd], [], [], min(0.5, remaining))
        if not ready:
            continue
        chunk = os.read(stdout_fd, 65536)
        if not chunk:
            raise EOFError("Codex app-server closed stdout before responding.")
        buf.extend(chunk)


class CodexProvider:
    """Adapter for querying and warming up OpenAI Codex CLI quotas."""

    name = "codex"

    def __init__(self, config: CodexConfig, binary_override: str | None = None) -> None:
        self.config = config
        self.binary_override = binary_override

    def resolve_binary(self) -> str | None:
        if self.binary_override:
            return self.binary_override
        return find_binary("codex", self.config.binary)

    def query(self, now: int | None = None) -> ProviderReport:
        checked_at = int(time.time()) if now is None else now
        binary = self.resolve_binary()
        if not binary:
            return ProviderReport(
                provider=self.name,
                ok=False,
                checked_at=checked_at,
                binary=None,
                error="Codex CLI (`codex`) not found in PATH or standard locations.",
            )

        proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.Popen(
                [binary, "app-server", "--listen", "stdio://"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            assert proc.stdin is not None and proc.stdout is not None
            deadline = time.monotonic() + self.config.query_timeout_seconds
            buf = bytearray()

            def send(obj: dict[str, Any]) -> None:
                payload = (json.dumps(obj) + "\n").encode("utf-8")
                assert proc is not None and proc.stdin is not None
                proc.stdin.write(payload)
                proc.stdin.flush()

            send(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"clientInfo": {"name": "quota-keeper", "version": __version__}},
                }
            )
            _read_rpc_response(proc.stdout.fileno(), 1, deadline, buf)
            send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
            send({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}})
            resp = _read_rpc_response(proc.stdout.fileno(), 2, deadline, buf)

            result = resp.get("result")
            if not isinstance(result, dict):
                raise RuntimeError("Codex app-server returned an unexpected response payload.")

            checked_at = int(time.time()) if now is None else now
            pools = parse_rate_limits_payload(result, checked_at, self.config.limit_ids)
            return ProviderReport(
                provider=self.name,
                ok=True,
                checked_at=checked_at,
                binary=binary,
                pools=pools,
                raw=_redact(result),
            )
        except Exception as exc:
            stderr_tail = ""
            if proc is not None and proc.stderr is not None:
                try:
                    proc.terminate()
                    _, err_bytes = proc.communicate(timeout=2)
                    stderr_tail = err_bytes.decode("utf-8", errors="replace").strip()[-400:]
                except Exception:
                    pass
            msg = str(exc)
            if stderr_tail and stderr_tail not in msg:
                msg = f"{msg} ({stderr_tail})"
            return ProviderReport(
                provider=self.name,
                ok=False,
                checked_at=checked_at,
                binary=binary,
                error=msg,
            )
        finally:
            if proc is not None:
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except Exception:
                            pass
                if proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=3)
                    except Exception:
                        try:
                            proc.kill()
                            proc.wait(timeout=1)
                        except Exception:
                            pass

    def warmup(self, pool: str, prompt: str) -> WarmupResult:
        t0 = time.monotonic()
        binary = self.resolve_binary()
        if not binary:
            return WarmupResult(
                provider=self.name,
                pool=pool,
                triggered=False,
                ok=False,
                error="Codex CLI (`codex`) not found.",
            )

        model_label = self.config.model.strip() or None
        try:
            with tempfile.TemporaryDirectory(prefix="qk-codex-warm-") as td:
                cmd = [
                    binary,
                    "exec",
                    "--ephemeral",
                    "--skip-git-repo-check",
                    "-s",
                    "read-only",
                    "-C",
                    td,
                    "--json",
                ]
                if model_label:
                    cmd.extend(["-m", model_label])
                if self.config.extra_exec_args:
                    cmd.extend(self.config.extra_exec_args)
                cmd.append(prompt)

                proc = subprocess.run(
                    cmd,
                    cwd=td,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=self.config.warmup_timeout_seconds,
                )
        except subprocess.TimeoutExpired:
            return WarmupResult(
                provider=self.name,
                pool=pool,
                triggered=True,
                ok=False,
                model=model_label or "default",
                duration_seconds=round(time.monotonic() - t0, 2),
                error=f"Codex warm-up timed out after {self.config.warmup_timeout_seconds}s.",
            )
        except OSError as exc:
            return WarmupResult(
                provider=self.name,
                pool=pool,
                triggered=False,
                ok=False,
                model=model_label or "default",
                duration_seconds=round(time.monotonic() - t0, 2),
                error=f"Failed to launch Codex CLI: {exc}",
            )

        duration = round(time.monotonic() - t0, 2)
        events = _exec_events(proc.stdout)
        completed = [event for event in events if event.get("type") == "turn.completed"]
        usage = _exec_token_usage(completed) if proc.returncode == 0 else None
        if proc.returncode == 0 and completed:
            return WarmupResult(
                provider=self.name,
                pool=pool,
                triggered=True,
                ok=True,
                model=model_label or "default",
                duration_seconds=duration,
                detail="codex exec completed",
                # Cached input and reasoning output are already included in these counts.
                tokens_used=(usage["input_tokens"] + usage["output_tokens"] or None) if usage else None,
                token_usage=usage,
            )

        err_msg = _extract_exec_error(events, proc.stderr, proc.returncode)
        return WarmupResult(
            provider=self.name,
            pool=pool,
            triggered=True,
            ok=False,
            model=model_label or "default",
            duration_seconds=duration,
            error=err_msg,
        )


def _exec_events(stdout: str) -> list[dict[str, Any]]:
    events = []
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(ev, dict):
            events.append(ev)
    return events


def _exec_token_usage(completed: list[dict[str, Any]]) -> dict[str, int] | None:
    required = ("input_tokens", "output_tokens")
    optional = ("cached_input_tokens", "reasoning_output_tokens")
    totals = dict.fromkeys((*required, *optional), 0)
    missing: set[str] = set()
    for event in completed:
        usage = event.get("usage")
        if not isinstance(usage, dict):
            return None
        for key in totals:
            count = usage.get(key)
            if type(count) is int and count >= 0:
                totals[key] += count
            elif key in required:
                return None
            else:
                missing.add(key)
    return {key: count for key, count in totals.items() if key not in missing} if completed else None


def _extract_exec_error(events: list[dict[str, Any]], stderr: str, returncode: int) -> str:
    for ev in reversed(events):
        if ev.get("type") == "error" and ev.get("message"):
            return str(ev["message"])
        err = ev.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
    tail = stderr.strip()
    if tail:
        return f"codex exec failed (exit {returncode}): {tail[-300:]}"
    return f"codex exec did not complete a turn (exit {returncode})"
