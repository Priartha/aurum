from __future__ import annotations

import unittest

import numpy as np

from app.indicators import compute_all


class IndicatorTests(unittest.TestCase):
    def test_stochastic_signal_line_is_available_after_warmup(self) -> None:
        candles = []
        for index in range(80):
            close = 100 + index * 0.25 + (index % 4) * 0.1
            candles.append({
                "o": close - 0.1,
                "h": close + 0.4,
                "l": close - 0.4,
                "c": close,
                "v": 10 + index,
            })

        result = compute_all(candles)

        self.assertTrue(np.isfinite(result["stoch_d"]))


if __name__ == "__main__":
    unittest.main()
