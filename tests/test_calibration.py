import unittest
from unittest.mock import patch

from app import calibration


def _candle(o, h, l, c):
    return {"t": 0, "o": o, "h": h, "l": l, "c": c, "v": 1.0}


class CalibrationQueryTests(unittest.TestCase):
    def payload(self, cells=None, sessions=None):
        return {
            "window_days": 120,
            "cells": cells or {},
            "sessions": sessions or {},
        }

    def cell(self, **overrides):
        row = {
            "n": 200,
            "win_rate": 55.0,
            "net_expectancy_r": 0.12,
            "edge_low_r": 0.05,
            "avg_cost_r": 0.10,
        }
        row.update(overrides)
        return row

    def test_missing_table_returns_model_probability(self):
        with patch.object(calibration, "load", return_value={}):
            self.assertIsNone(calibration.cell("BTC", "15m", "breakout", "long"))
            self.assertAlmostEqual(calibration.blend_net_expectancy(None, 0.12), 0.12)
            self.assertEqual(calibration.size_multiplier(None), 1.0)
            self.assertEqual(calibration.score_adjustment(None), 0.0)
            self.assertFalse(calibration.blocks(None))

    def test_exact_cell_beats_pooled_fallback(self):
        cells = {
            "BTC|15m|breakout|long": self.cell(n=150),
            "BTC|15m|*|*": self.cell(n=500, edge_low_r=-0.9),
        }
        with patch.object(calibration, "load", return_value=self.payload(cells)):
            row = calibration.cell("BTC", "15m", "breakout", "long")
            self.assertEqual(row["n"], 150)

    def test_small_cell_is_ignored(self):
        cells = {
            "BTC|15m|breakout|long": self.cell(n=5),
            "BTC|15m|*|*": self.cell(n=400, net_expectancy_r=0.02),
        }
        with patch.object(calibration, "load", return_value=self.payload(cells)):
            row = calibration.cell("BTC", "15m", "breakout", "long")
            self.assertEqual(row["n"], 400)

    def test_noisy_exact_cell_defers_to_the_pool(self):
        cells = {
            "BTC|15m|breakout|long": self.cell(n=30, net_expectancy_r=0.6),
            "BTC|15m|*|*": self.cell(n=900, net_expectancy_r=-0.2),
        }
        with patch.object(calibration, "load", return_value=self.payload(cells)):
            row = calibration.cell("BTC", "15m", "breakout", "long")
            self.assertEqual(row["n"], 900)

    def test_net_expectancy_is_shrunk_toward_the_model(self):
        row = self.cell(n=40, net_expectancy_r=-0.60)
        blended = calibration.blend_net_expectancy(row, 0.10)
        self.assertLess(blended, 0.10)
        self.assertGreater(blended, -0.60)

    def test_probability_uses_measured_tp1_rate_with_sample_shrinkage(self):
        row = self.cell(n=900, tp1_rate=80.0)
        probability = calibration.blend_probability(row, 0.50)
        self.assertGreater(probability, 0.70)
        self.assertLessEqual(probability, 0.75)

    def test_size_and_score_tiers_follow_the_lower_bound(self):
        good = self.cell(edge_low_r=0.20)
        neutral = self.cell(edge_low_r=0.0)
        bad = self.cell(edge_low_r=-0.30)
        self.assertGreater(calibration.size_multiplier(good), calibration.size_multiplier(neutral))
        self.assertGreater(calibration.size_multiplier(neutral), calibration.size_multiplier(bad))
        self.assertGreater(calibration.score_adjustment(good), 0)
        self.assertLess(calibration.score_adjustment(bad), 0)

    def test_hard_veto_needs_a_large_negative_sample(self):
        self.assertFalse(calibration.blocks(self.cell(n=80, edge_low_r=-0.5)))
        self.assertTrue(calibration.blocks(self.cell(n=200, edge_low_r=-0.5)))
        self.assertFalse(calibration.blocks(self.cell(n=200, edge_low_r=-0.05)))

    def test_summary_reports_calibrated_cells(self):
        cells = {
            "BTC|15m|breakout|long": self.cell(n=100, net_expectancy_r=0.2),
            "BTC|15m|breakout|short": self.cell(n=10, net_expectancy_r=-0.2),
        }
        payload = self.payload(cells)
        payload.update({"generated_at": "2026-01-01T00:00:00+00:00", "replay_trades": 110})
        with patch.object(calibration, "load", return_value=payload):
            summary = calibration.summary()
        self.assertTrue(summary["available"])
        self.assertEqual(summary["calibrated_cells"], 1)
        self.assertEqual(summary["positive_cells"], 1)


class ReplayPlanTests(unittest.TestCase):
    def plan(self, candles, **overrides):
        args = dict(
            entry_index=1,
            side="long",
            price=100.0,
            atr=1.0,
            support=None,
            resistance=None,
            hold_bars=8,
            setup="breakout",
            spread_bps=0.0,
            fee_bps=0.0,
            slip_bps=0.0,
        )
        args.update(overrides)
        return calibration._simulate_plan(candles, **args)

    def test_target_hit_pays_one_and_a_half_r(self):
        candles = [
            _candle(100, 100, 100, 100),
            _candle(100, 103, 99.5, 102),
            _candle(102, 102, 102, 102),
        ]
        result = self.plan(candles)
        self.assertEqual(result["gross_r"], 1.5)
        self.assertEqual(result["net_r"], 1.5)
        self.assertTrue(result["tp2"])

    def test_stop_hit_loses_one_r(self):
        candles = [
            _candle(100, 100, 100, 100),
            _candle(100, 100.2, 98.5, 98.6),
        ]
        result = self.plan(candles)
        self.assertEqual(result["gross_r"], -1.0)
        self.assertTrue(result["stop"])

    def test_three_r_runner_only_pays_on_remaining_half(self):
        candles = [_candle(100, 100, 100, 100), _candle(100, 104, 100, 103)]
        self.assertEqual(self.plan(candles, tp2_r=3)["gross_r"], 2.0)

    def test_cost_floor_and_adverse_risk_gap(self):
        candles = [_candle(100, 100, 100, 100), _candle(100, 100, 100, 100)]
        costs = dict(atr=0.01, fee_bps=5, slip_bps=2, spread_bps=1)
        self.assertAlmostEqual(self.plan(candles, **costs)["cost_r"], 0.25)
        candles[1] = _candle(99.8, 100, 99.8, 100)
        self.assertIsNone(self.plan(candles, **costs))

    def test_first_target_then_breakeven_banks_half(self):
        candles = [
            _candle(100, 100, 100, 100),
            _candle(100, 101.2, 100.1, 101.0),
            _candle(101, 101, 99.9, 100.2),
        ]
        result = self.plan(candles)
        self.assertEqual(result["gross_r"], 0.5)
        self.assertTrue(result["tp1"])
        self.assertFalse(result["tp2"])

    def test_trailing_stop_locks_in_profit_after_tp1(self):
        candles = [
            _candle(100, 100, 100, 100),
            _candle(100, 101.8, 100.1, 101.7),
            _candle(101.5, 101.6, 100.3, 100.4),
        ]
        result = self.plan(candles)
        self.assertTrue(result["tp1"])
        self.assertAlmostEqual(result["gross_r"], 0.7, places=6)

    def test_trailing_can_be_disabled(self):
        candles = [
            _candle(100, 100, 100, 100),
            _candle(100, 101.8, 100.1, 101.7),
            _candle(101.5, 101.6, 99.9, 100.0),
        ]
        result = self.plan(candles, trail_atr_mult=None)
        self.assertEqual(result["gross_r"], 0.5)

    def test_costs_are_deducted_in_r(self):
        candles = [
            _candle(100, 100, 100, 100),
            _candle(100, 103, 99.5, 102),
        ]
        result = self.plan(candles, fee_bps=5.0, slip_bps=2.0, spread_bps=1.0)
        # 2*5 + 2*2 + 1 = 15 bps on a 1% stop = 0.15R
        self.assertAlmostEqual(result["cost_r"], 0.15, places=6)
        self.assertAlmostEqual(result["net_r"], 1.35, places=6)

    def test_timeout_marks_the_open_trade(self):
        candles = [
            _candle(100, 100, 100, 100),
            _candle(100, 100.6, 99.6, 100.5),
            _candle(100.5, 100.7, 100.2, 100.6),
        ]
        result = self.plan(candles, hold_bars=3)
        self.assertTrue(result["timeout"])
        self.assertAlmostEqual(result["gross_r"], 0.6, places=6)


class ScannerIntegrationTests(unittest.TestCase):
    def payload(self, cells=None, sessions=None):
        return {"window_days": 120, "cells": cells or {}, "sessions": sessions or {}}

    def cell(self, **overrides):
        row = {
            "n": 200,
            "win_rate": 55.0,
            "net_expectancy_r": 0.12,
            "edge_low_r": 0.05,
            "avg_cost_r": 0.10,
        }
        row.update(overrides)
        return row

    def analysis(self):
        return {
            "price": 100.5,
            "open": 100.2,
            "high": 100.6,
            "low": 100.1,
            "score": 40.0,
            "confidence": 70.0,
            "label": "Constructive",
            "candle_time": 1_700_000_000,
            "regime": "trend_up",
            "trend_score": 40.0,
            "momentum_score": 25.0,
            "flow_score": 20.0,
            "structure_score": 10.0,
            "derivatives_score": 0.0,
            "levels": {"support": 99.0, "resistance": 101.5},
            "indicators": {
                "atr": 1.0,
                "atr_pct": 0.4,
                "vol_z": 1.6,
                "adx": 31.0,
                "rsi": 60.0,
                "close": 100.5,
                "prev_close": 99.9,
                "ema20": 100.2,
                "ema50": 99.8,
                "bb_up": 101.0,
                "bb_low": 99.0,
                "donchian_up": 100.0,
                "prev_donchian_up": 100.0,
                "donchian_low": 98.0,
                "vwap": 100.1,
                "roc3": 0.8,
                "patterns": [],
            },
        }

    def build(self, timeframe="15m"):
        from app import scanner

        market = {
            "price": 100.5,
            "spread_bps": 1.0,
            "depth_usd": 2_000_000.0,
            "data_quality": {"score": 95.0},
            "funding": 0.0,
            "funding_interval_h": 8.0,
        }
        settings = {
            "_equity": 10_000,
            "risk_pct": 0.75,
            "min_score": 40,
            "leverage_cap": 5,
            "fee_bps": 5,
            "slippage_bps": 2,
            "max_spread_bps": 12,
            "min_depth_usd": 20_000,
        }
        return scanner.build_opportunities(
            "BTC", {timeframe: self.analysis()}, market, settings, {}, {}, {}
        )

    def test_missing_four_hour_validation_is_paper_only(self):
        with patch.object(calibration, "load", return_value=self.payload()):
            trial = self.build("4h")[0]
        self.assertEqual(trial["blockers"], ["4h validation"])
        self.assertTrue(trial["paper_trial"])
        self.assertFalse(trial["actionable"])
        key = f"BTC|4h|{trial['setup']}|{trial['side']}"
        with patch.object(calibration, "load", return_value={
                **self.payload(), "validation": {key: {"qualified": False}}}):
            rows = self.build("4h")
        self.assertFalse(any(row["paper_trial"] and row["setup"] == trial["setup"] for row in rows))

    def test_empirical_veto_marks_the_row_and_explains_it(self):
        cells = {"BTC|15m|*|*": self.cell(n=200, net_expectancy_r=-0.6, edge_low_r=-0.6)}
        with patch.object(calibration, "load", return_value=self.payload(cells)):
            opps = self.build()
        self.assertEqual(len(opps), 1)
        opp = opps[0]
        self.assertIn(opp["setup"], ("breakout", "momentum_burst"))
        self.assertIn("empirical edge", opp["blockers"])
        self.assertFalse(opp["actionable"])
        self.assertTrue(any("Empirical" in reason for reason in opp["reasons"]))
        self.assertLessEqual(opp["ev_r_net"], 0.05)

    def test_positive_empirical_cell_does_not_add_a_veto(self):
        cells = {"BTC|15m|*|*": self.cell(n=200, edge_low_r=0.25)}
        with patch.object(calibration, "load", return_value=self.payload(cells)):
            opps = self.build()
        opp = opps[0]
        self.assertNotIn("empirical edge", opp["blockers"])
        self.assertTrue(any("Empirical" in reason for reason in opp["reasons"]))


if __name__ == "__main__":
    unittest.main()
