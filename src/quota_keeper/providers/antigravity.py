"""Antigravity CLI (`agy`) quota query and warm-up adapter."""

from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import select
import shlex
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from typing import Any

from quota_keeper.config import WINDOW_SECONDS, AntigravityConfig, find_binary
from quota_keeper.models import PoolQuota, ProviderReport, WarmupResult, WindowStatus

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_MODEL_LINE_RE = re.compile(r"^([a-z0-9][a-z0-9._-]+)(?:\t|\s{2,})\S")
_SENSITIVE_KEYS = frozenset({"email", "accountid", "account_id", "token", "access_token", "refresh_token"})
_SSH_ENV_KEYS = ("SSH_CLIENT", "SSH_CONNECTION", "SSH_TTY")
_LOGIN_PROMPT_RE = re.compile(
    r"\b(?:not (?:signed|logged) in|please (?:sign|log) in|authentication required)\b", re.IGNORECASE,
)

_GEMINI_MODEL_PREFERENCES = (
    re.compile(r"^gemini-.*flash.*-low$"),
    re.compile(r"^gemini-.*argon.*-low$"),
    re.compile(r"^gemini-.*-low$"),
    re.compile(r"^gemini-.*flash"),
    re.compile(r"^gemini-"),
)

_THIRD_PARTY_MODEL_PREFERENCES = (
    re.compile(r"^claude-sonnet-.*-low$"),
    re.compile(r"^claude-.*-low$"),
    re.compile(r"^gpt-oss-"),
    re.compile(r"^(?:claude-|gpt-)"),
)


class _SignInRequired(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Antigravity CLI is not signed in. Run `agy` once interactively to authenticate.")


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _redact(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: ("<redacted>" if str(k).lower() in _SENSITIVE_KEYS and v not in (None, "") else _redact(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_redact(item) for item in obj]
    return obj


def _parse_window_seconds(label: str) -> int:
    lower = label.lower()
    if lower in WINDOW_SECONDS:
        return WINDOW_SECONDS[lower]
    m = re.match(r"^(\d+)([hdm])$", lower)
    if m:
        num = int(m.group(1))
        unit = m.group(2)
        if unit == "h":
            return num * 3600
        if unit == "d":
            return num * 86400
        if unit == "m":
            return num * 60
    return 0


def _parse_iso_epoch(raw_time: Any) -> int | None:
    if raw_time in (None, ""):
        return None
    if not isinstance(raw_time, str):
        raise ValueError("Antigravity quota returned an invalid reset_time")
    normalized = raw_time.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    epoch = int(dt.timestamp())
    return 0 if epoch <= 0 else epoch


def parse_statusline_payload(
    payload: dict[str, Any],
    now: int,
    configured_pools: list[str],
) -> list[PoolQuota]:
    """Parse Antigravity `statusLine` JSON payload into `PoolQuota` objects."""
    quota = payload.get("quota")
    if not isinstance(quota, dict) or not quota:
        raise ValueError("Antigravity statusLine payload contained no `quota` buckets.")

    plan_tier = str(payload["plan_tier"]) if payload.get("plan_tier") else None
    grouped: dict[str, list[WindowStatus]] = {}

    for bucket_id, entry in quota.items():
        if not isinstance(entry, dict):
            continue
        if "-" in bucket_id:
            pool_name, window_label = bucket_id.rsplit("-", 1)
        else:
            pool_name, window_label = bucket_id, "default"

        window_seconds = _parse_window_seconds(window_label)
        raw_fraction = entry.get("remaining_fraction")
        remaining_fraction = float(raw_fraction) if type(raw_fraction) in (int, float) else None
        if remaining_fraction is not None and not 0 <= remaining_fraction <= 1:
            remaining_fraction = None
        raw_amount = entry.get("remaining_amount")
        remaining_amount = float(raw_amount) if type(raw_amount) in (int, float) else None
        if remaining_amount is not None and (not isfinite(remaining_amount) or remaining_amount < 0):
            remaining_amount = None

        used_percent = (
            round((1.0 - remaining_fraction) * 100.0, 2)
            if remaining_fraction is not None else None
        )
        resets_at = _parse_iso_epoch(entry.get("reset_time"))
        raw_reset_in = entry.get("reset_in_seconds")
        if resets_at is not None and resets_at > 0:
            reset_in_seconds = resets_at - now
        elif raw_reset_in is not None:
            reset_in_seconds = int(raw_reset_in)
            if reset_in_seconds > 0:
                resets_at = now + reset_in_seconds
        else:
            reset_in_seconds = None

        grouped.setdefault(pool_name, []).append(
            WindowStatus(
                name=window_label,
                window_seconds=window_seconds,
                remaining_fraction=remaining_fraction,
                used_percent=used_percent,
                resets_at=resets_at,
                reset_in_seconds=reset_in_seconds,
                disabled=bool(entry.get("disabled", False)),
                remaining_amount=remaining_amount,
            )
        )

    if not grouped:
        raise ValueError("Antigravity statusLine `quota` contained no valid window objects.")

    if "*" in configured_pools or not configured_pools:
        pool_names = list(grouped.keys())
    else:
        pool_names = [p for p in dict.fromkeys(configured_pools) if p in grouped]

    if not pool_names:
        available = ", ".join(sorted(grouped.keys()))
        raise ValueError(
            f"Configured Antigravity pools {configured_pools!r} not found (available: {available})."
        )

    result: list[PoolQuota] = []
    for pool_name in pool_names:
        windows = sorted(grouped[pool_name], key=lambda w: (w.window_seconds, w.name))
        result.append(PoolQuota(pool=pool_name, windows=windows, plan_type=plan_tier))
    return result


def parse_models_output(output: str) -> list[str]:
    """Parse `agy models` stdout into a list of model slugs."""
    slugs: list[str] = []
    seen: set[str] = set()
    for raw_line in output.splitlines():
        segment = raw_line.rsplit("\r", 1)[-1]
        clean = strip_ansi(segment).strip()
        if not clean:
            continue
        match = _MODEL_LINE_RE.match(clean)
        if match:
            slug = match.group(1)
            if slug not in seen:
                seen.add(slug)
                slugs.append(slug)
    return slugs


def select_model_for_pool(
    pool: str,
    available_models: list[str],
    configured_pool_models: dict[str, str],
) -> str:
    """Resolve the model slug to use for warming up `pool`."""
    explicit = configured_pool_models.get(pool, "").strip()
    if explicit:
        if (pool == "gemini" and not explicit.startswith("gemini-")) or (
            pool == "3p" and explicit.startswith(("gemini-", "orchestrator"))
        ):
            raise RuntimeError(f"Configured model {explicit!r} does not match quota pool {pool!r}.")
        return explicit

    if pool == "gemini":
        patterns = _GEMINI_MODEL_PREFERENCES
    elif pool == "3p":
        patterns = _THIRD_PARTY_MODEL_PREFERENCES
    else:
        raise RuntimeError(
            f"No model configured in [antigravity.pool_models] for pool {pool!r}."
        )

    for pattern in patterns:
        for slug in available_models:
            if pattern.search(slug):
                return slug

    if pool == "3p":
        raise RuntimeError(
            "No third-party (non-Gemini) model found via `agy models` for pool `3p`; "
            "refusing to fall back to a Gemini model."
        )
    raise RuntimeError(f"No matching model found via `agy models` for pool {pool!r}.")


def _build_hook_script(payload_path: str) -> str:
    return (
        "import json, os, sys\n"
        f"out_path = {payload_path!r}\n"
        "tmp_path = out_path + '.tmp'\n"
        "raw = sys.stdin.read().strip()\n"
        "if raw:\n"
        "    try:\n"
        "        data = json.loads(raw)\n"
        "        q = data.get('quota')\n"
        "        if isinstance(q, dict) and q:\n"
        "            with open(tmp_path, 'w', encoding='utf-8') as f:\n"
        "                json.dump(data, f)\n"
        "            os.replace(tmp_path, out_path)\n"
        "    except Exception:\n"
        "        pass\n"
        "sys.stdout.write('ok\\n')\n"
    )


class AntigravityProvider:
    """Adapter for querying and warming up Antigravity CLI (`agy`) quotas."""

    name = "antigravity"

    def __init__(self, config: AntigravityConfig, binary_override: str | None = None) -> None:
        self.config = config
        self.binary_override = binary_override
        self._use_local_login = False

    def resolve_binary(self) -> str | None:
        if self.binary_override:
            return self.binary_override
        return find_binary("antigravity", self.config.binary)

    def _cli_env(self, *, local_login: bool = False) -> dict[str, str]:
        env = os.environ.copy()
        if local_login or self._use_local_login:
            for name in _SSH_ENV_KEYS:
                env.pop(name, None)
        return env

    def _query_statusline(self, binary: str) -> dict[str, Any]:
        try:
            return self._capture_statusline_payload(binary, self._cli_env())
        except _SignInRequired:
            if self._use_local_login or not any(os.environ.get(name) for name in _SSH_ENV_KEYS):
                raise
            # agy can select a different login in SSH. Keep using the local
            # login for this provider only if the retry returns quota data.
            payload = self._capture_statusline_payload(binary, self._cli_env(local_login=True))
            self._use_local_login = True
            return payload

    def _capture_statusline_payload(self, binary: str, env: dict[str, str]) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="qk-agy-") as td:
            os.chmod(td, 0o700)
            payload_path = os.path.join(td, "payload.json")
            hook_path = os.path.join(td, "hook.py")
            with open(hook_path, "w", encoding="utf-8") as f:
                f.write(_build_hook_script(payload_path))
            os.chmod(hook_path, 0o700)

            hook_cmd = f"{shlex.quote(sys.executable)} {shlex.quote(hook_path)}"
            settings_json = json.dumps({"statusLine": {"type": "command", "command": hook_cmd}})

            master_fd, slave_fd = pty.openpty()
            proc: subprocess.Popen[bytes] | None = None
            captured_chunks: list[bytes] = []
            try:
                fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
                env["TERM"] = "xterm-256color"
                proc = subprocess.Popen(
                    [binary, "--settings", settings_json],
                    stdin=slave_fd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    cwd=td,
                    env=env,
                    start_new_session=True,
                )
            finally:
                try:
                    os.close(slave_fd)
                except OSError:
                    pass

            try:
                deadline = time.monotonic() + self.config.query_timeout_seconds
                found_at: float | None = None
                while True:
                    now_mono = time.monotonic()
                    if found_at is not None and (now_mono - found_at) >= 0.3:
                        break
                    if now_mono >= deadline:
                        break

                    wait_time = 0.1 if found_at is not None else min(0.2, max(0.05, deadline - now_mono))
                    ready, _, _ = select.select([master_fd], [], [], wait_time)
                    chunk = b""
                    if ready:
                        try:
                            chunk = os.read(master_fd, 65536)
                        except OSError:
                            chunk = b""
                        if not chunk:
                            if os.path.exists(payload_path):
                                break
                            if proc.poll() is not None:
                                break
                        else:
                            captured_chunks.append(chunk)
                            if len(captured_chunks) > 32:
                                captured_chunks = captured_chunks[-16:]

                    if found_at is None:
                        if os.path.exists(payload_path):
                            found_at = time.monotonic()
                        elif chunk:
                            tail = strip_ansi(b"".join(captured_chunks[-2:]).decode("utf-8", errors="replace"))
                            if _LOGIN_PROMPT_RE.search(tail):
                                raise _SignInRequired()

                if os.path.exists(payload_path):
                    with open(payload_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict):
                        return data

                pty_text = strip_ansi(b"".join(captured_chunks).decode("utf-8", errors="replace"))
                lower = pty_text.lower()
                if _LOGIN_PROMPT_RE.search(pty_text) or any(
                    cue in lower
                    for cue in ("sign in", "please log in", "authentication required", "authenticate")
                ):
                    raise _SignInRequired()
                snippet = " ".join(pty_text.split())[-240:]
                if snippet:
                    raise TimeoutError(
                        f"Timed out waiting for Antigravity statusLine quota after "
                        f"{self.config.query_timeout_seconds}s ({snippet})."
                    )
                raise TimeoutError(
                    f"Timed out waiting for Antigravity statusLine quota after "
                    f"{self.config.query_timeout_seconds}s."
                )
            finally:
                if proc is not None and proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                            proc.wait(timeout=1)
                        except OSError:
                            pass
                try:
                    os.close(master_fd)
                except OSError:
                    pass

    def query(self, now: int | None = None) -> ProviderReport:
        checked_at = int(time.time()) if now is None else now
        binary = self.resolve_binary()
        if not binary:
            return ProviderReport(
                provider=self.name,
                ok=False,
                checked_at=checked_at,
                binary=None,
                error="Antigravity CLI (`agy`) not found in PATH or standard locations.",
            )

        try:
            payload = self._query_statusline(binary)
            checked_at = int(time.time()) if now is None else now
            pools = parse_statusline_payload(payload, checked_at, self.config.pools)
            return ProviderReport(
                provider=self.name,
                ok=True,
                checked_at=checked_at,
                binary=binary,
                pools=pools,
                raw=_redact(payload),
            )
        except Exception as exc:
            return ProviderReport(
                provider=self.name,
                ok=False,
                checked_at=checked_at,
                binary=binary,
                error=str(exc),
            )

    def list_models(self) -> list[str]:
        binary = self.resolve_binary()
        if not binary:
            raise RuntimeError("Antigravity CLI (`agy`) not found.")
        proc = subprocess.run(
            [binary, "models"],
            env=self._cli_env(),
            capture_output=True,
            text=True,
            timeout=15,
        )
        combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
        slugs = parse_models_output(combined)
        if slugs:
            return slugs
        clean = strip_ansi(combined).strip()
        if "sign in" in clean.lower():
            raise RuntimeError(
                "Antigravity CLI is not signed in. Run `agy` once interactively to authenticate."
            )
        raise RuntimeError(f"Failed to list Antigravity models: {clean[-240:] or proc.returncode}")

    def resolve_model(self, pool: str) -> str:
        models = [] if self.config.pool_models.get(pool, "").strip() else self.list_models()
        return select_model_for_pool(pool, models, self.config.pool_models)

    def _cleanup_conversation(self, binary: str, conversation_id: str) -> str | None:
        try:
            proc = subprocess.run(
                [binary, "conversations", "clean", "--yes", conversation_id],
                env=self._cli_env(),
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode != 0:
                msg = (proc.stderr or proc.stdout).strip()
                return f"cleanup warning: {msg[-160:] or proc.returncode}"
            return None
        except Exception as exc:
            return f"cleanup warning: {exc}"

    def warmup(self, pool: str, prompt: str) -> WarmupResult:
        t0 = time.monotonic()
        binary = self.resolve_binary()
        if not binary:
            return WarmupResult(
                provider=self.name,
                pool=pool,
                triggered=False,
                ok=False,
                error="Antigravity CLI (`agy`) not found.",
            )

        try:
            model = self.resolve_model(pool)
        except Exception as exc:
            return WarmupResult(
                provider=self.name,
                pool=pool,
                triggered=False,
                ok=False,
                duration_seconds=round(time.monotonic() - t0, 2),
                error=str(exc),
            )

        try:
            with tempfile.TemporaryDirectory(prefix="qk-agy-warm-") as td:
                cmd = [
                    binary,
                    "-p",
                    prompt,
                    "--output-format",
                    "json",
                    "--disable-slash-commands",
                    "--settings",
                    '{"useG1Credits":false,"toolPermission":"strict"}',
                    "--print-timeout",
                    f"{self.config.warmup_timeout_seconds}s",
                    "--model",
                    model,
                ]
                proc = subprocess.run(
                    cmd,
                    cwd=td,
                    env=self._cli_env(),
                    capture_output=True,
                    text=True,
                    timeout=self.config.warmup_timeout_seconds + 10,
                )
        except subprocess.TimeoutExpired:
            return WarmupResult(
                provider=self.name,
                pool=pool,
                triggered=True,
                ok=False,
                model=model,
                duration_seconds=round(time.monotonic() - t0, 2),
                error=f"Antigravity warm-up timed out after {self.config.warmup_timeout_seconds}s.",
            )
        except OSError as exc:
            return WarmupResult(
                provider=self.name,
                pool=pool,
                triggered=False,
                ok=False,
                model=model,
                duration_seconds=round(time.monotonic() - t0, 2),
                error=f"Failed to launch Antigravity CLI: {exc}",
            )

        duration = round(time.monotonic() - t0, 2)
        parsed = _parse_headless_json(proc.stdout)
        finished_reason = parsed.get("finished_reason") if parsed else None
        ended_early = finished_reason in ("print_timeout", "interrupted", "error")
        if proc.returncode == 0 and parsed and parsed.get("status") == "SUCCESS" and not ended_early:
            tokens_used, token_usage = _headless_token_usage(parsed)
            conv_id = str(parsed.get("conversation_id") or "")
            notes = ["agy -p completed"]
            if conv_id and self.config.cleanup_conversation:
                warn = self._cleanup_conversation(binary, conv_id)
                if warn:
                    notes.append(warn)
                else:
                    notes.append("cleaned conversation")
            return WarmupResult(
                provider=self.name,
                pool=pool,
                triggered=True,
                ok=True,
                model=model,
                duration_seconds=duration,
                detail="; ".join(notes),
                tokens_used=tokens_used,
                token_usage=token_usage,
            )

        err = ""
        if parsed and (parsed.get("error") or parsed.get("finished_reason")):
            err = str(parsed.get("error") or parsed["finished_reason"])
        else:
            err = f"agy -p did not return a successful JSON result (exit {proc.returncode})"
        return WarmupResult(
            provider=self.name,
            pool=pool,
            triggered=True,
            ok=False,
            model=model,
            duration_seconds=duration,
            error=err,
        )


def _headless_token_usage(parsed: dict[str, Any]) -> tuple[int | None, dict[str, int] | None]:
    usage = parsed.get("usage")
    if not isinstance(usage, dict):
        return None, None
    counts = {key: usage.get(key) for key in ("total_tokens", "input_tokens", "output_tokens")}
    counts.update({key: usage.get(key, 0) for key in ("thinking_tokens", "cache_read_tokens")})
    if any(type(count) is not int or count < 0 for count in counts.values()):
        return None, None
    # Headless totals exclude cache reads and thinking tokens.
    subtotal = max(counts["total_tokens"], counts["input_tokens"] + counts["output_tokens"])
    total = subtotal + counts["cache_read_tokens"] + counts["thinking_tokens"]
    return total or None, counts


def _parse_headless_json(stdout: str) -> dict[str, Any] | None:
    text = stdout.strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None
