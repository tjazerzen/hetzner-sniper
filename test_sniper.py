#!/usr/bin/env python3
"""Minimal tests for sniper helpers (no API token, no network)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest

import sniper


class TestPickAvailable(unittest.TestCase):
    def test_priority_order(self):
        payload = [
            {
                "name": "cax41",
                "locations": [
                    {"name": "nbg1", "available": False},
                    {"name": "fsn1", "available": True},
                    {"name": "hel1", "available": True},
                ],
            },
            {
                "name": "cx53",
                "locations": [{"name": "nbg1", "available": True}],
            },
        ]
        pairs, avail = sniper.pick_available(payload, ["cax41", "cx53"], ["nbg1", "fsn1", "hel1"])
        self.assertEqual(pairs, [("cax41", "fsn1"), ("cax41", "hel1"), ("cx53", "nbg1")])
        self.assertFalse(avail[("cax41", "nbg1")])


class TestPriceFilter(unittest.TestCase):
    def test_max_hourly(self):
        payload = [
            {
                "name": "cax41",
                "prices": [
                    {"location": "fsn1", "price_hourly": {"net": "0.0300"}},
                    {"location": "hel1", "price_hourly": {"net": "0.0900"}},
                ],
            }
        ]
        kept = sniper.filter_by_max_price(
            [("cax41", "fsn1"), ("cax41", "hel1")], payload, 0.05
        )
        self.assertEqual(kept, [("cax41", "fsn1")])


class TestRedact(unittest.TestCase):
    def test_redacts_token(self):
        token = "abc123secretTOKEN"
        text = sniper.redact(f"Authorization: Bearer {token} failed", token)
        self.assertNotIn(token, text)
        self.assertIn("[REDACTED]", text)


class TestConfig(unittest.TestCase):
    def test_dry_run_without_token(self):
        cfg = sniper.load_config(
            [
                "--dry-run",
                "--name",
                "unit-test-box",
                "--ssh-key",
                "laptop",
                "--server-types",
                "cax41,cx53",
                "--phase2-types",
                "cx53",
                "--locations",
                "nbg1,fsn1",
                "--max-hourly-eur",
                "1.5",
                "--dir",
                tempfile.mkdtemp(prefix="sniper-test-"),
            ]
        )
        self.assertTrue(cfg.dry_run)
        self.assertEqual(cfg.token, "")
        self.assertEqual(cfg.server_types, ["cax41", "cx53"])
        self.assertEqual(cfg.ssh_keys, ["laptop"])
        self.assertEqual(cfg.max_hourly_eur, 1.5)

    def test_rejects_bad_hostname(self):
        with self.assertRaises(SystemExit):
            sniper.load_config(
                ["--dry-run", "--name", "bad_name", "--ssh-key", "k", "--server-types", "cax41"]
            )


class TestCLI(unittest.TestCase):
    def test_self_test_exit_zero(self):
        env = os.environ.copy()
        env.pop("HETZNER_API_TOKEN", None)
        proc = subprocess.run(
            [sys.executable, "sniper.py", "--self-test"],
            cwd=os.path.dirname(os.path.abspath(__file__)) or ".",
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_dry_run_config_dump(self):
        env = os.environ.copy()
        env.pop("HETZNER_API_TOKEN", None)
        with tempfile.TemporaryDirectory() as td:
            proc = subprocess.run(
                [
                    sys.executable,
                    "sniper.py",
                    "--dry-run",
                    "--name",
                    "demo-server",
                    "--ssh-key",
                    "my-key",
                    "--server-types",
                    "cax41",
                    "--dir",
                    td,
                ],
                cwd=os.path.dirname(os.path.abspath(__file__)) or ".",
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["dry_run"])
        self.assertEqual(data["name"], "demo-server")


if __name__ == "__main__":
    unittest.main()
