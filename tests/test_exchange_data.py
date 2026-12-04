from __future__ import annotations

import asyncio
import time
import unittest
from unittest.mock import AsyncMock

from app.exchange import ExchangeHub


class ExchangeDataTests(unittest.TestCase):
    def test_delta_fallback_uses_contract_units_and_percent_funding(self) -> None:
        async def scenario():
            hub = ExchangeHub()
            hub.binance_ticker = AsyncMock(return_value={})
            hub.binance_depth = AsyncMock(return_value={})
            hub.binance_futures_context = AsyncMock(return_value={"funding": None, "funding_interval_h": 8})
            hub.delta_ticker = AsyncMock(return_value={
                "timestamp": int(time.time() * 1_000_000), "mark_price": "50000",
                "turnover_usd": "200000", "contract_value": "0.001", "funding_rate": "0.01",
            })
            hub._get = AsyncMock(return_value={"result": {
                "buy": [{"price": 49999, "size": 10}], "sell": [{"price": 50001, "size": 10}],
            }})
            try:
                return await hub.market_snapshot("BTC")
            finally:
                await hub.close()

        market = asyncio.run(scenario())
        self.assertFalse(market["sources"]["binance_futures"])
        self.assertAlmostEqual(market["depth_usd"], 1000)
        self.assertAlmostEqual(market["funding"], 0.0001)
        self.assertIsNone(market["delta_basis_bps"])

    def test_binance_klines_fetches_pages_beyond_api_limit(self) -> None:
        async def scenario() -> list[dict]:
            hub = ExchangeHub()
            interval_ms = 900_000
            raw_rows = [
                [
                    index * interval_ms, "1", "2", "0.5", "1.5", "10",
                    (index + 1) * interval_ms - 1, "15", 2, "5", "7", "0",
                ]
                for index in range(1205)
            ]

            async def fetch(_path: str, params: dict) -> list[list]:
                page_limit = int(params["limit"])
                end_time = params.get("endTime")
                eligible = [
                    row for row in raw_rows
                    if end_time is None or int(row[0]) <= int(end_time)
                ]
                return eligible[-page_limit:]

            hub._binance = AsyncMock(side_effect=fetch)
            try:
                return await hub.binance_klines("BTCUSDT", "15m", 1205)
            finally:
                await hub.close()

        candles = asyncio.run(scenario())

        self.assertEqual(len(candles), 1205)
        self.assertEqual(candles[0]["t"], 0)
        self.assertEqual(candles[-1]["t"], 1204 * 900)
        self.assertEqual([c["t"] for c in candles], sorted(c["t"] for c in candles))

    def test_candle_feed_excludes_the_current_incomplete_bar(self) -> None:
        async def scenario() -> list[dict]:
            hub = ExchangeHub()
            now = int(time.time())
            completed = [
                {
                    "t": now - 2000 - index * 900,
                    "o": 1,
                    "h": 2,
                    "l": 0.5,
                    "c": 1.5,
                    "v": 10,
                }
                for index in range(55)
            ]
            incomplete = {
                "t": now - 100,
                "o": 1,
                "h": 2,
                "l": 0.5,
                "c": 1.5,
                "v": 10,
            }
            hub.binance_klines = AsyncMock(return_value=completed + [incomplete])
            hub.delta_candles = AsyncMock()
            try:
                candles, source = await hub.candles("BTC", "15m", 100)
                self.assertEqual(source, "binance")
                charts = await asyncio.gather(
                    hub.chart_candles("BTC", "15m", 80),
                    hub.chart_candles("BTC", "15m", 100),
                )
                for bars, venue in charts:
                    self.assertEqual(venue, "binance")
                    self.assertEqual(bars[-1], incomplete)
                self.assertEqual(hub.binance_klines.await_count, 2)
                return candles
            finally:
                await hub.close()

        candles = asyncio.run(scenario())

        self.assertEqual(len(candles), 55)
        self.assertTrue(all(candle["t"] + 900 <= int(time.time()) for candle in candles))


if __name__ == "__main__":
    unittest.main()
