"""The remembered real-order form is display text only and never blocks trading."""

import json
import os
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from firomm import trade_drafts
from firomm.model import TRADING_VENUES
from firomm.trade_form import LIMITS, field_names
from firomm.trading import MODES


class TradeDraftTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.profile / trade_drafts.NAME

    def write(self, exchanges, version=1):
        self.path.write_text(json.dumps({"version": version, "exchanges": exchanges}), "utf8")

    def test_every_strategy_round_trips_in_one_owner_only_file(self):
        drafts = {
            venue: {
                "mode": MODES[-1],
                "modes": {mode: dict.fromkeys(field_names(mode), "1.25") for mode in MODES},
                "limits": dict.fromkeys(LIMITS, "40"),
            }
            for venue in TRADING_VENUES
        }
        self.assertEqual(trade_drafts.load(self.profile), {})
        self.assertTrue(trade_drafts.save(self.profile, drafts))
        self.assertEqual(trade_drafts.load(self.profile), drafts)
        self.assertEqual([p.name for p in self.profile.iterdir()], [trade_drafts.NAME])
        self.assertEqual(json.loads(self.path.read_bytes())["version"], 1)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        smaller = {"MEXC": {"mode": "Buyback", "modes": {}, "limits": {}}}
        self.assertTrue(trade_drafts.save(self.profile, smaller))
        self.assertEqual(trade_drafts.load(self.profile), smaller)

    def test_only_known_names_with_plain_numbers_are_loaded(self):
        self.write(
            {
                "MEXC": {
                    "mode": "Market sell",
                    "modes": {
                        "Limit buy": {
                            "total": "10",
                            "limit": "1e5",
                            "minutes": "1..5",
                            "fee_pct": "-0.2",
                            "clip": "4",
                            "key": "abc",
                        },
                        "Market sell": {"total": "10"},
                        "Buyback": {"total": ".", "minutes": 5},
                        "Limit sell": ["total"],
                    },
                    "limits": {"min_firo": " 0", "max_firo": "9" * 29, "daily_usdt": "50", "x": "1"},
                    "secret": "value",
                },
                "NonKYC": "Buyback",
                "Kraken": {"mode": "Buyback"},
            }
        )
        self.assertEqual(
            trade_drafts.load(self.profile),
            {
                "MEXC": {
                    "mode": "",
                    "modes": {"Limit buy": {"total": "10"}, "Buyback": {}, "Limit sell": {}},
                    "limits": {"daily_usdt": "50"},
                }
            },
        )

    def test_a_risk_level_and_its_amount_are_kept_only_where_levels_exist(self):
        blank = trade_drafts.blank()
        chosen = {"NonKYC": {**blank, "mode": MODES[-1], "level": "Balanced", "depth_usdt": "25"}}
        self.assertTrue(trade_drafts.save(self.profile, chosen))
        self.assertEqual(trade_drafts.load(self.profile), chosen)
        self.write(
            {
                "NonKYC": {"level": "Reckless", "depth_usdt": "1e3"},
                "MEXC": {"level": ["Balanced"], "depth_usdt": "300"},
                "Biconomy": {"level": "Balanced", "depth_usdt": "25"},
            }
        )
        expected = {"NonKYC": blank, "MEXC": {**blank, "depth_usdt": "300"}, "Biconomy": blank}
        self.assertEqual(trade_drafts.load(self.profile), expected)

    def test_an_unusable_file_is_ignored(self):
        for content in (b"", b"{not json", b"[]", b"null", b"\xff\xfe", b"[" * 100_000):
            with self.subTest(content=content[:8]):
                self.path.write_bytes(content)
                self.assertEqual(trade_drafts.load(self.profile), {})
        for version in (0, 2, "1", None):
            with self.subTest(version=version):
                self.write({"MEXC": {"mode": "Buyback"}}, version)
                self.assertEqual(trade_drafts.load(self.profile), {})
        self.write({"MEXC": {"mode": "Buyback", "limits": {"min_firo": "1"}, "pad": "0" * 70_000}})
        self.assertEqual(trade_drafts.load(self.profile), {})
        self.assertEqual(trade_drafts.load(self.profile / "missing"), {})

    def test_a_failed_save_keeps_the_previous_file_and_reports_it(self):
        first = {"MEXC": {"mode": "Buyback", "modes": {}, "limits": {"min_firo": "1"}}}
        self.assertTrue(trade_drafts.save(self.profile, first))
        with patch.object(trade_drafts.os, "replace", side_effect=OSError("disk full")):
            self.assertFalse(trade_drafts.save(self.profile, {}))
        self.assertEqual(trade_drafts.load(self.profile), first)
        self.assertEqual([p.name for p in self.profile.iterdir()], [trade_drafts.NAME])
        self.assertFalse(trade_drafts.save(self.profile / "missing", first))

    def test_exclusive_create_failure_leaves_the_other_file_alone(self):
        nonce = bytes(8)
        existing = self.profile / f".firomm-drafts-{nonce.hex()}.tmp"
        existing.write_bytes(b"other writer")
        with patch.object(trade_drafts.os, "urandom", return_value=nonce):
            self.assertFalse(trade_drafts.save(self.profile, {}))
        self.assertEqual(existing.read_bytes(), b"other writer")

    @unittest.skipIf(os.name == "nt", "Symbolic links need extra rights on Windows.")
    def test_a_linked_file_is_neither_read_nor_replaced(self):
        target = self.profile / "elsewhere.json"
        target.write_text(json.dumps({"version": 1, "exchanges": {"MEXC": {"mode": "Buyback"}}}))
        before = target.read_bytes()
        self.path.symlink_to(target)
        self.assertEqual(trade_drafts.load(self.profile), {})
        self.assertFalse(trade_drafts.save(self.profile, {"MEXC": {"mode": "Limit buy"}}))
        self.assertEqual(target.read_bytes(), before)
        self.assertTrue(self.path.is_symlink())
