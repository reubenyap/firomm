"""Real-order input validation runs before unlocking a key or contacting an exchange."""

import unittest
from decimal import Decimal as D

from firomm.execution import TradingError
from firomm.model import TRADING_VENUES
from firomm.trade_form import FIELDS, LIMITS, FieldError, field_names, parse_field, plan_values
from firomm.trading import MODES, Plan, suggest
from tests.test_trading import BOOK


class TradeFormTests(unittest.TestCase):
    def setUp(self):
        self.inputs = {
            "total": "10",
            "limit": "0.5",
            "minutes": "30",
            "fee_pct": "0.2",
            "clip": "5",
            "participation": "5",
            "lower": "0.45",
            "upper": "0.55",
            "width": "100",
            "min_firo": "0",
            "max_firo": "80",
            "daily_usdt": "50",
            "loss_usdt": "1",
        }

    def plan(self, mode="Two-sided range", venue="MEXC", **flags):
        return Plan(**plan_values(venue, mode, self.inputs, **flags))

    def test_all_venue_suggestions_round_trip_and_ignore_other_strategies(self):
        for venue in TRADING_VENUES:
            for mode in MODES:
                with self.subTest(venue=venue, mode=mode):
                    draft = suggest(venue, mode, BOOK)
                    self.inputs = dict.fromkeys(FIELDS, "irrelevant")
                    for key in field_names(mode):
                        self.inputs[key] = (
                            format(getattr(draft, key), "f")
                            if key not in ("minutes", "max_age")
                            else str(getattr(draft, key))
                        )
                    for key in LIMITS:
                        self.inputs[key] = format(getattr(draft.limits, key), "f")
                    # A switch is no field. The form carries it beside them.
                    self.assertEqual(self.plan(mode, venue, one_sided=draft.one_sided), draft)

    def test_decimal_precision_and_optional_quote_defaults(self):
        self.inputs.update(total=" 12.123456789012 ", max_age="", tolerance_bp=" ", target_firo="")
        plan = self.plan()
        self.assertEqual(plan.total, D("12.123456789012"))
        self.assertEqual((plan.max_age, plan.tolerance_bp, plan.target_firo), (180, D(10), None))
        self.inputs.update(minutes="1440", max_age="24", tolerance_bp="0", target_firo="10.5")
        plan = self.plan()
        self.assertEqual(
            (plan.minutes, plan.max_age, plan.tolerance_bp, plan.target_firo), (1440, 24, 0, D("10.5"))
        )
        self.assertEqual(plan.skew_bp, 0)
        self.inputs["skew_bp"] = "80"
        self.assertEqual(self.plan().skew_bp, 80)
        for change in ({"skew_bp": "80.1"}, {"target_firo": ""}):
            with self.subTest(change=change), self.assertRaises(FieldError) as error:
                plan_values("MEXC", "Two-sided range", {**self.inputs, **change})
            self.assertEqual(error.exception.field, "skew_bp")
        self.assertTrue(self.plan(one_sided=True).one_sided)
        self.assertFalse(self.plan("Liquidation", one_sided=True).one_sided)
        del self.inputs["skew_bp"], self.inputs["target_firo"]
        with self.assertRaises(FieldError) as error:
            self.plan(one_sided=True)
        self.assertEqual(error.exception.field, "target_firo")

    def test_invalid_numbers_have_a_field_and_never_echo_input(self):
        for text in ("", "-1", "1e2", "NaN", "1,2", "1.", "١", "1234567890123", "0.1234567890123"):
            with (
                self.subTest(text=text),
                self.assertRaisesRegex(FieldError, "Total FIRO per side") as error,
            ):
                parse_field("total", text, "Two-sided range")
            self.assertEqual(error.exception.field, "total")
        with self.assertRaises(FieldError) as error:
            parse_field("limit", "some-private-text", "Limit buy")
        self.assertNotIn("some-private-text", str(error.exception))
        self.assertIsInstance(error.exception, TradingError)

    def test_all_invalid_local_constraints_identify_affected_input(self):
        for key, value in (
            ("total", "0"),
            ("limit", "0"),
            ("minutes", "3.1"),
            ("minutes", "0"),
            ("minutes", "1441"),
            ("fee_pct", "0"),
            ("fee_pct", "1.001"),
            ("clip", "0"),
            ("clip", "11"),
            ("participation", "0"),
            ("participation", "10.1"),
            ("lower", "0"),
            ("upper", "0.45"),
            ("width", "20"),
            ("width", "10000"),
            ("max_age", "23"),
            ("max_age", "601"),
            ("tolerance_bp", "100.1"),
            ("target_firo", "0"),
            ("target_firo", "80"),
            ("min_firo", "-1"),
            ("max_firo", "0"),
            ("daily_usdt", ""),
            ("loss_usdt", "0"),
        ):
            with self.subTest(key=key, value=value):
                mode = "Limit buy" if key in ("limit", "total") else "Two-sided range"
                with self.assertRaises(FieldError) as error:
                    plan_values("MEXC", mode, {**self.inputs, key: value})
                self.assertEqual(error.exception.field, key)
        self.inputs.update(min_firo="50", max_firo="50")
        with self.assertRaisesRegex(FieldError, "Maximum FIRO held"):
            self.plan()

    def test_explicit_zero_is_only_an_automated_session_volume_setting(self):
        self.inputs["total"] = "0.00"
        for mode in MODES:
            with self.subTest(mode=mode):
                if mode.startswith("Limit"):
                    with self.assertRaises(FieldError):
                        self.plan(mode)
                else:
                    plan = self.plan(mode, fixed_size=True)
                    self.assertTrue(plan.unlimited)
                    self.assertEqual(plan.fixed_size, plan.paired)
                    self.assertEqual(plan.clip, 5)
        for name in ("clip", "daily_usdt", "loss_usdt", "minutes", "max_firo"):
            with self.subTest(name=name), self.assertRaises(FieldError):
                plan_values("NonKYC", "Two-sided range", {**self.inputs, name: "0"})

    def test_only_mexc_diagnostics_can_omit_limits_and_never_stream(self):
        self.assertTrue(self.plan(private_updates=True).private_updates)
        self.assertFalse(self.plan(venue="NonKYC", private_updates=True).private_updates)
        for name in LIMITS:
            del self.inputs[name]
        test = self.plan(test_order=True, private_updates=True)
        self.assertIsNone(test.limits)
        self.assertFalse(test.private_updates)
        with self.assertRaisesRegex(FieldError, "Minimum FIRO"):
            self.plan()
        with self.assertRaisesRegex(FieldError, "Minimum FIRO"):
            self.plan(venue="Biconomy", test_order=True)
        self.inputs["target_firo"] = "12"
        with self.assertRaisesRegex(FieldError, "Minimum FIRO"):
            self.plan(test_order=True)
