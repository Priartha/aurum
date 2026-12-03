from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.engine import Engine
from app.broker import BrokerError


class ExecutionGuardTests(unittest.TestCase):
    def test_non_actionable_setups_cannot_be_manually_executed(self) -> None:
        with self.assertRaisesRegex(BrokerError, "not actionable"):
            Engine._validate_opportunity({
                "actionable": False,
                "blockers": ["score", "net EV"],
            })

    def test_expired_setups_cannot_be_manually_executed(self) -> None:
        expired = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        with self.assertRaisesRegex(BrokerError, "expired"):
            Engine._validate_opportunity({
                "actionable": True,
                "valid_until": expired,
            })

    def test_research_requests_the_requested_historical_window(self) -> None:
        async def scenario() -> AsyncMock:
            engine = Engine.__new__(Engine)
            engine.hub = SimpleNamespace(
                candles=AsyncMock(side_effect=lambda symbol, tf, limit: ([{"c": 1.0}] * limit, "binance"))
            )
            engine.broadcast = AsyncMock()
            with patch("app.engine.research.discover", return_value=[]), \
                    patch("app.engine.db.save_research"), \
                    patch("app.engine.db.add_event"):
                await engine.run_historical_research(365)
            return engine.hub.candles

        calls = asyncio.run(scenario()).await_args_list
        requested = {(call.args[1], call.args[2]) for call in calls}

        self.assertEqual(requested, {("15m", 35_040), ("1h", 8_760)})


if __name__ == "__main__":
    unittest.main()
