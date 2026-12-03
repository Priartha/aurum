import asyncio
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from app.broker import BrokerError
from app.engine import Engine
from app.live_delta import LiveDeltaError


class KillAllTests(unittest.TestCase):
    def make_engine(self, terminate_error: Exception | None = None) -> Engine:
        engine = Engine.__new__(Engine)
        engine._kill_switch_active = False
        engine._kill_switch_generation = 0
        engine._trade_operation_lock = asyncio.Lock()
        engine.live_delta = SimpleNamespace(
            api_key="test-key",
            api_secret="test-secret",
            terminate_all=AsyncMock(
                side_effect=terminate_error,
            ) if terminate_error else AsyncMock(return_value={}),
            disable_entries=Mock(),
        )
        engine.broker = SimpleNamespace(
            close_trade=AsyncMock(return_value={"id": "paper-1", "status": "closed"}),
            open_trade=AsyncMock(return_value={"id": "paper-open"}),
        )
        engine.markets = {"BTC": {"price": 50000, "ts": datetime.now(timezone.utc).isoformat()}}
        engine._after_close = AsyncMock()
        engine.broadcast = AsyncMock()
        return engine

    def test_kill_all_closes_delta_and_paper_and_disables_automation(self) -> None:
        async def scenario() -> tuple[dict, Engine, Mock]:
            engine = self.make_engine()
            settings = Mock()
            with patch("app.engine.db.set_settings", settings), \
                    patch("app.engine.db.get_open_trades", return_value=[
                        {"id": "paper-1", "symbol": "BTC"},
                    ]), \
                    patch("app.engine.db.add_event") as add_event:
                result = await engine.kill_all()
            return result, engine, add_event

        result, engine, add_event = asyncio.run(scenario())
        self.assertTrue(result["delta_closed"])
        self.assertEqual(result["paper_closed"], 1)
        self.assertEqual(result["execution_mode"], "paper")
        self.assertFalse(result["auto_trade"])
        engine.live_delta.terminate_all.assert_awaited_once()
        engine.broker.close_trade.assert_awaited_once_with(
            "paper-1", 50000.0, "kill all trades"
        )
        engine._after_close.assert_awaited_once()
        self.assertFalse(engine._kill_switch_active)
        add_event.assert_called_once()

    def test_delta_failure_still_closes_paper_and_reports_incomplete_kill_all(self) -> None:
        async def scenario() -> tuple[Engine, Mock]:
            engine = self.make_engine(LiveDeltaError("exchange close failed"))
            with patch("app.engine.db.set_settings"), \
                    patch("app.engine.db.get_open_trades", return_value=[
                        {"id": "paper-1", "symbol": "BTC"},
                    ]), \
                    patch("app.engine.db.add_event") as add_event:
                with self.assertRaisesRegex(BrokerError, "Kill-all incomplete"):
                    await engine.kill_all()
            return engine, add_event

        engine, add_event = asyncio.run(scenario())
        engine.live_delta.disable_entries.assert_called_once()
        engine.broker.close_trade.assert_awaited_once()
        self.assertFalse(engine._kill_switch_active)
        add_event.assert_called_once()

    def test_kill_all_rejects_a_manual_open_queued_before_it(self) -> None:
        async def scenario() -> Engine:
            engine = self.make_engine()
            engine.opportunities = [{"id": "opp-1", "symbol": "BTC"}]
            with patch("app.engine.db.set_settings"), \
                    patch("app.engine.db.get_open_trades", return_value=[]), \
                    patch("app.engine.db.add_event"):
                await engine._trade_operation_lock.acquire()
                open_task = asyncio.create_task(engine.manual_open("opp-1"))
                await asyncio.sleep(0)
                kill_task = asyncio.create_task(engine.kill_all())
                await asyncio.sleep(0)
                engine._trade_operation_lock.release()
                with self.assertRaisesRegex(BrokerError, "Kill-all is in progress"):
                    await open_task
                await kill_task
            return engine

        engine = asyncio.run(scenario())
        engine.broker.open_trade.assert_not_awaited()
        self.assertFalse(engine._kill_switch_active)


if __name__ == "__main__":
    unittest.main()
