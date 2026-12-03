"""Unit tests for config discovery and Codex/Antigravity providers."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quota_keeper.config import AntigravityConfig, CodexConfig, find_binary, load_config
from quota_keeper.providers.antigravity import (
    AntigravityProvider,
    parse_models_output,
    parse_statusline_payload,
    select_model_for_pool,
)
from quota_keeper.providers.codex import CodexProvider, parse_rate_limits_payload


def _write_executable(path: Path, content: str) -> str:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


class ConfigDiscoveryTests(unittest.TestCase):
    def test_find_binary_prefers_configured_and_env_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin = _write_executable(td_path / "agy", "#!/bin/sh\nexit 0\n")
            self.assertEqual(find_binary("antigravity", fake_bin), str(Path(fake_bin).resolve()))
            self.assertIsNone(find_binary("antigravity", str(td_path / "missing")))

            with mock.patch.dict(os.environ, {"QUOTA_KEEPER_AGY_BIN": fake_bin}, clear=False):
                self.assertEqual(find_binary("antigravity", ""), str(Path(fake_bin).resolve()))

    def test_load_config_reads_toml_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.toml"
            cfg_path.write_text(
                '[general]\ninterval_minutes = 10\ncooldown_seconds = 1200\n'
                'allow_unbounded_warmups = true\n'
                '[codex.warmup_windows]\n5h = false\nweekly = true\n'
                '[antigravity]\npools = ["gemini"]\n'
                '[antigravity.pool_models]\ngemini = "gemini-3.8-flash-low"\n'
                '[antigravity.warmup_windows.gemini]\n5h = true\nweekly = false\n'
                '[antigravity.warmup_windows.3p]\n5h = false\nweekly = true\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path, require_exists=True)
            self.assertEqual(cfg.general.interval_minutes, 10)
            self.assertEqual(cfg.general.cooldown_seconds, 1200)
            self.assertEqual(cfg.antigravity.pools, ["gemini"])
            self.assertEqual(cfg.antigravity.pool_models["gemini"], "gemini-3.8-flash-low")
            self.assertTrue(cfg.general.allow_unbounded_warmups)
            self.assertEqual(cfg.codex.warmup_windows, {"5h": False, "weekly": True})
            self.assertEqual(cfg.antigravity.warmup_windows, {
                "gemini": {"5h": True, "weekly": False}, "3p": {"5h": False, "weekly": True},
            })


class CodexProviderTests(unittest.TestCase):
    def test_parse_rate_limits_payload_and_redact(self) -> None:
        now = 1_800_000_000
        payload = {
            "accountId": "acct-secret-123",
            "rateLimits": {
                "limitId": "codex",
                "planType": "plus",
                "primary": {"usedPercent": 0, "windowDurationMins": 300, "resetsAt": None},
                "secondary": {"usedPercent": 23, "windowDurationMins": 10080, "resetsAt": now + 500000},
            },
            "rateLimitsByLimitId": {
                "codex": {
                    "limitId": "codex",
                    "planType": "plus",
                    "primary": {"usedPercent": 0, "windowDurationMins": 300, "resetsAt": None},
                    "secondary": {"usedPercent": 23, "windowDurationMins": 10080, "resetsAt": now + 500000},
                }
            },
        }
        pools = parse_rate_limits_payload(payload, now, ["codex"])
        self.assertEqual(len(pools), 1)
        self.assertEqual(pools[0].pool, "codex")
        self.assertEqual(pools[0].plan_type, "plus")
        self.assertEqual(pools[0].windows[0].name, "5h")
        self.assertEqual(pools[0].windows[0].remaining_fraction, 1.0)
        self.assertIsNone(pools[0].windows[0].resets_at)
        self.assertEqual(pools[0].windows[1].name, "weekly")
        self.assertAlmostEqual(pools[0].windows[1].remaining_fraction, 0.77)

    def test_codex_query_via_fake_app_server_redacts_account_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_codex = _write_executable(
                Path(td) / "codex",
                f"""#!{sys.executable}
import json, sys
if sys.argv[1:3] == ["app-server", "--listen"]:
    for line in sys.stdin:
        msg = json.loads(line)
        mid = msg.get("id")
        method = msg.get("method")
        if method == "initialize":
            print(json.dumps({{"jsonrpc": "2.0", "id": mid, "result": {{"server": "fake"}}}}), flush=True)
        elif method == "account/rateLimits/read":
            print(json.dumps({{"jsonrpc": "2.0", "method": "unrelated/notification", "params": {{}}}}), flush=True)
            print(json.dumps({{
                "jsonrpc": "2.0",
                "id": mid,
                "result": {{
                    "accountId": "secret-account-id",
                    "rateLimits": {{
                        "limitId": "codex",
                        "planType": "plus",
                        "primary": {{"usedPercent": 5, "windowDurationMins": 300, "resetsAt": 1800010000}},
                        "secondary": {{"usedPercent": 10, "windowDurationMins": 10080, "resetsAt": 1800500000}}
                    }}
                }}
            }}), flush=True)
            break
""",
            )
            provider = CodexProvider(CodexConfig(), binary_override=fake_codex)
            report = provider.query(now=1800000000)
            self.assertTrue(report.ok, report.error)
            self.assertEqual(report.pools[0].windows[0].used_percent, 5.0)
            self.assertEqual(report.raw["accountId"], "<redacted>")

    def test_codex_warmup_invokes_ephemeral_readonly_exec(self) -> None:
        provider = CodexProvider(CodexConfig(), binary_override="/usr/bin/codex")
        event = {"type": "turn.completed", "usage": {
            "input_tokens": 9000, "cached_input_tokens": 8000, "output_tokens": 100,
            "reasoning_output_tokens": 50,
        }}
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=json.dumps(event), stderr="")
        with mock.patch("quota_keeper.providers.codex.subprocess.run", return_value=completed) as run_mock:
            res = provider.warmup("codex", "Reply with OK only.")
        self.assertTrue(res.ok)
        self.assertTrue(res.triggered)
        self.assertEqual(res.tokens_used, 9100)
        self.assertEqual(res.token_usage, event["usage"])
        cmd = run_mock.call_args.args[0]
        self.assertIn("--ephemeral", cmd)
        self.assertIn("--skip-git-repo-check", cmd)
        self.assertIn("read-only", cmd)
        self.assertEqual(cmd[cmd.index("-m") + 1], "gpt-6-luna")


class AntigravityProviderTests(unittest.TestCase):
    def test_missing_percentages_and_countdown_only_are_preserved(self) -> None:
        now = 1_800_000_000
        payload = {"quota": {
            "3p-5h": {"remaining_amount": 5},
            "3p-weekly": {"remaining_fraction": 1, "reset_in_seconds": 400_000},
        }}
        short, long = parse_statusline_payload(payload, now, ["3p"])[0].windows
        self.assertIsNone(short.remaining_fraction)
        self.assertEqual(short.remaining_amount, 5)
        self.assertEqual(long.resets_at, now + 400_000)
        codex = parse_rate_limits_payload({"rateLimits": {"primary": {}}}, now, ["codex"])
        self.assertIsNone(codex[0].windows[0].remaining_fraction)

    def test_parse_statusline_payload(self) -> None:
        now = 1_800_000_000
        payload = {
            "email": "secret@example.com",
            "plan_tier": "Pro",
            "quota": {
                "3p-5h": {
                    "remaining_fraction": 1,
                    "reset_time": "1970-01-01T00:00:00Z",
                    "reset_in_seconds": 0,
                },
                "3p-weekly": {
                    "remaining_fraction": 1,
                    "reset_time": "1970-01-01T00:00:00Z",
                    "reset_in_seconds": 0,
                },
                "gemini-5h": {
                    "remaining_fraction": 0.91,
                    "reset_time": "2026-11-30T06:22:33Z",
                    "reset_in_seconds": 17400,
                },
                "gemini-weekly": {
                    "remaining_fraction": 0.22,
                    "reset_time": "2026-12-03T07:55:31Z",
                    "reset_in_seconds": 282000,
                },
            },
        }
        pools = parse_statusline_payload(payload, now, ["gemini", "3p"])
        self.assertEqual([p.pool for p in pools], ["gemini", "3p"])
        self.assertEqual(pools[0].plan_type, "Pro")
        self.assertEqual([w.name for w in pools[0].windows], ["5h", "weekly"])
        self.assertEqual(pools[1].windows[0].resets_at, 0)
        self.assertEqual(pools[1].windows[0].reset_in_seconds, 0)

    def test_parse_models_output_and_selection_never_crosses_pools(self) -> None:
        raw_out = (
            "\r\x1b[32m⠋ Fetching available models...\x1b[0m\r"
            "gemini-4-neon-high             Gemini 4 Neon (High)\n"
            "gemini-3.8-flash-low\tGemini 3.8 Flash (Low)\n"
            "claude-sonnet-5-5-low\tClaude Sonnet 5.5 (Low)\n"
            "gpt-oss-120b-medium            GPT-OSS 120B (Medium)\n"
        )
        slugs = parse_models_output(raw_out)
        self.assertEqual(
            slugs,
            [
                "gemini-4-neon-high",
                "gemini-3.8-flash-low",
                "claude-sonnet-5-5-low",
                "gpt-oss-120b-medium",
            ],
        )
        self.assertEqual(select_model_for_pool("gemini", slugs, {}), "gemini-3.8-flash-low")
        self.assertEqual(select_model_for_pool("3p", slugs, {}), "claude-sonnet-5-5-low")

        # Crucial safety invariant: 3p must NEVER fall back to gemini-* models
        with self.assertRaises(RuntimeError):
            select_model_for_pool("3p", ["gemini-4-neon-low", "gemini-pro-orchestrator"], {})

    def test_antigravity_pty_query_and_auth_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_agy = _write_executable(
                Path(td) / "agy",
                f"""#!{sys.executable}
import json, subprocess, sys, time
args = sys.argv[1:]
settings = json.loads(args[args.index("--settings") + 1])
cmd = settings["statusLine"]["command"]
print("You are currently not signed in.", flush=True)
time.sleep(0.2)
payload = {{
    "email": "user@example.com",
    "plan_tier": "Pro",
    "quota": {{
        "3p-5h": {{"remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z", "reset_in_seconds": 0}},
        "gemini-5h": {{"remaining_fraction": 0.9, "reset_time": "2026-11-30T06:22:33Z", "reset_in_seconds": 17000}}
    }}
}}
subprocess.run(cmd, shell=True, input=json.dumps(payload), text=True, check=True)
time.sleep(2)
""",
            )
            provider = AntigravityProvider(AntigravityConfig(query_timeout_seconds=8), binary_override=fake_agy)
            report = provider.query(now=1800000000)
            self.assertTrue(report.ok, report.error)
            self.assertEqual(report.raw["email"], "<redacted>")
            self.assertEqual([p.pool for p in report.pools], ["gemini", "3p"])

            unauth_agy = _write_executable(
                Path(td) / "agy-unauth",
                "#!/bin/sh\necho 'Please sign in to continue.'\nsleep 0.2\n",
            )
            provider2 = AntigravityProvider(
                AntigravityConfig(query_timeout_seconds=2), binary_override=unauth_agy
            )
            report2 = provider2.query(now=1800000000)
            self.assertFalse(report2.ok)
            self.assertIn("not signed in", report2.error)

    def test_antigravity_ssh_query_reuses_working_login_for_model_list(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_agy = _write_executable(
                Path(td) / "agy",
                f"""#!{sys.executable}
import json, os, subprocess, sys
ssh_keys = ("SSH_CLIENT", "SSH_CONNECTION", "SSH_TTY")
in_ssh = any(os.environ.get(key) for key in ssh_keys)
if in_ssh != (os.environ["TEST_SSH_LOGIN"] == "available"):
    print("You are not signed in. Use the login menu to continue.")
    sys.exit(1)
if sys.argv[1:] == ["models"]:
    print("gemini-3.8-flash-low  Gemini Flash")
    sys.exit(0)
settings = json.loads(sys.argv[2])
quota = {{"gemini-5h": {{"remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z"}}}}
subprocess.run(settings["statusLine"]["command"], shell=True, input=json.dumps({{"quota": quota}}), text=True, check=True)
""",
            )
            env = {key: "test" for key in ("SSH_CLIENT", "SSH_CONNECTION", "SSH_TTY")}
            for ssh_login in ("available", "unavailable"):
                with self.subTest(ssh_login=ssh_login), mock.patch.dict(os.environ, {**env, "TEST_SSH_LOGIN": ssh_login}):
                    provider = AntigravityProvider(AntigravityConfig(query_timeout_seconds=3), binary_override=fake_agy)
                    report = provider.query(now=1_800_000_000)
                    self.assertTrue(report.ok, report.error)
                    self.assertEqual([pool.pool for pool in report.pools], ["gemini"])
                    self.assertEqual(provider.list_models(), ["gemini-3.8-flash-low"])

    def test_antigravity_warmup_and_cleanup(self) -> None:
        cfg = AntigravityConfig(pool_models={"gemini": "gemini-3.8-flash-low", "3p": "claude-sonnet-5-5-low"})
        provider = AntigravityProvider(cfg, binary_override="/usr/bin/agy")
        headless_out = json.dumps({
            "status": "SUCCESS", "conversation_id": "conv-123", "response": "OK",
            "usage": {"input_tokens": 10200, "output_tokens": 400, "thinking_tokens": 200,
                      "cache_read_tokens": 5000, "total_tokens": 10600},
        })
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "-p" in cmd:
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=headless_out, stderr="")
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="Cleaned", stderr="")

        with mock.patch("quota_keeper.providers.antigravity.subprocess.run", side_effect=fake_run):
            res = provider.warmup("3p", "Reply with OK only.")

        self.assertTrue(res.ok)
        self.assertEqual(res.model, "claude-sonnet-5-5-low")
        self.assertEqual(res.tokens_used, 15800)
        self.assertEqual(res.token_usage, {
            "input_tokens": 10_200, "output_tokens": 400, "thinking_tokens": 200,
            "cache_read_tokens": 5_000, "total_tokens": 10_600,
        })
        self.assertIn("cleaned conversation", res.detail or "")
        self.assertEqual(len(calls), 2)
        self.assertIn("--disable-slash-commands", calls[0])
        self.assertEqual(calls[1][1:], ["conversations", "clean", "--yes", "conv-123"])


if __name__ == "__main__":
    unittest.main()
