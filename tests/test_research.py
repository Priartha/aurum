from __future__ import annotations

import unittest
from unittest.mock import patch

from app import research


class ResearchTests(unittest.TestCase):
    def test_candidate_payload_serializes_non_python_trade_returns(self) -> None:
        import json
        import numpy as np

        with patch("app.research._simulate", return_value=[np.float64(0.4)] * 25):
            rows = research.discover([{}] * 400, "BTC", "1h")
        self.assertTrue(rows)
        json.dumps(rows, allow_nan=False)

    def test_timeout_trade_is_marked_to_market_instead_of_dropped(self) -> None:
        candles = []
        for index in range(160):
            close = 111.0 if index > 130 else 110.0 if index == 130 else 100.0
            open_ = 111.0 if index > 130 else close
            candles.append({
                "o": open_,
                "h": max(close, open_) + 0.01,
                "l": min(close, open_) - 0.01,
                "c": close,
            })

        result = research._simulate(
            candles,
            side="long",
            ema_fast=10,
            ema_slow=50,
            rsi_value=55,
            atr_stop=1.0,
            rr_target=1.5,
        )

        self.assertEqual(len(result), 1)
        self.assertAlmostEqual(result[0], 0.0)

    def test_discovery_ignores_out_of_sample_results_below_minimum_sample(self) -> None:
        def fake_simulate(candles: list[dict], **_kwargs: object) -> list[float]:
            count = research.MIN_TRAIN_TRADES if len(candles) >= 70 else research.MIN_TEST_TRADES - 1
            return [0.2] * count

        with patch("app.research._simulate", side_effect=fake_simulate):
            result = research.discover([{"c": 1}] * 100, "BTC", "15m")

        self.assertEqual(result, [])


if __name__ == "__main__":
    unittest.main()
