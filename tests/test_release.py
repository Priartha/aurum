import asyncio
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from app import config, db, paper_brain, scanner, sessions
from app.broker import BrokerError, PaperBroker
from app.engine import Engine
from app.live_delta import LiveDeltaBroker, LiveDeltaError
from app.main import app


class PaperLedgerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(config, "DB_PATH", Path(directory.name) / "account.db"))
        db.init_db()
        db.reset_account(10000)
        self.broker = PaperBroker()
        self.plan = {
            "id": "signal-a", "side": "long", "symbol": "BTC", "strategy": "breakout",
            "entry": 100, "stop": 95, "tp1": 105, "tp2": 110, "spread_bps": 1,
            "depth_usd": 900000, "data_quality_ok": True, "score": 95, "timeframe": "15m",
        }

    def test_engine_ownership_is_exclusive_and_released_on_shutdown(self):
        with db.engine_owner():
            with self.assertRaisesRegex(RuntimeError, "engine lock"):
                with db.engine_owner():
                    self.fail("A second engine acquired the same account")
        with db.engine_owner():
            self.assertEqual(db.get_account()["equity"], 10000)

    async def test_autopilot_can_fill_a_paper_trial_after_rejecting_the_first_candidate(self):
        engine = Engine.__new__(Engine)
        stamp = datetime.now(timezone.utc)
        trial = {**self.plan, "timeframe": "4h", "setup": "breakout", "actionable": False,
                 "paper_trial": True, "blockers": ["4h validation"], "win_prob": 70,
                 "valid_until": (stamp + timedelta(minutes=5)).isoformat()}
        engine.broker = self.broker
        engine.opportunities = [{**trial, "id": "stale", "symbol": "GOLD"}, trial]
        engine._kill_switch_active = False
        engine._trade_operation_lock = asyncio.Lock()
        engine._cooldowns = {}
        engine.composites = {}
        engine.markets = {"BTC": {"price": 100, "bid": 99.995, "ask": 100.005, "depth_usd": 900000,
                                  "data_quality": {"score": 90}, "ts": stamp.isoformat()}}
        engine.ready, engine.ready_at, engine.last_scan_ts = True, 0, time.time()
        engine.broadcast = AsyncMock()
        with self.assertRaisesRegex(BrokerError, "not actionable"):
            engine.execution_plan(trial)
        with self.assertRaisesRegex(BrokerError, "not actionable"):
            engine.execution_plan({**trial, "blockers": ["net EV", "4h validation"]}, paper=True)
        db.set_settings({"auto_trade": True, "execution_mode": "paper"})
        with patch("app.engine.calibration.cell", return_value=None):
            await engine.maybe_auto_trade()
            await engine.maybe_auto_trade()
        trade, = db.get_open_trades()
        self.assertEqual((trade["signal_id"], trade["source"]), ("signal-a", "paper_trial"))
        self.assertIn("brain_entry", trade["features"])
        self.assertLess(db.get_account()["equity"], 10000)

    def test_entry_expectancy_learns_from_closed_strategy_outcomes(self):
        self.assertEqual(paper_brain.entry_edge(.12, {}), .12)
        self.assertLess(paper_brain.entry_edge(.12, {"trades": 20, "sum_r": -10}), .05)

    async def test_brain_protects_then_exits_on_confirmed_reversal(self):
        db.set_settings({"auto_trade": True, "execution_mode": "paper"})
        trade = await self.broker.open_trade(self.plan, source="auto")
        now = int(time.time())
        opened = datetime.fromtimestamp(now - 3700, timezone.utc).isoformat()
        db.update_trade(trade["id"], opened_at=opened)
        frames = {"BTC": {"15m": {"candle_time": now - 901, "score": -25},
                          "1h": {"candle_time": now - 3601, "score": 10}}}
        markets = {"BTC": {"price": 104.2, "bid": 104.19, "ask": 104.21}}
        self.assertEqual(await self.broker.mark(markets, frames), [])
        self.assertEqual(db.get_trade(trade["id"])["stop"], trade["entry"])
        frames["BTC"]["15m"]["score"] = frames["BTC"]["1h"]["score"] = -45
        db.set_settings({"auto_trade": False})
        self.assertEqual(await self.broker.mark(markets, frames), [])
        db.set_settings({"auto_trade": True})
        closed, = await self.broker.mark(markets, frames)
        self.assertIn("Paper brain exit", closed["reason"])
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(db.get_strategies()[self.plan["strategy"]]["trades"], 1)

    async def test_brain_leaves_manual_positions_and_stale_signals_alone(self):
        db.set_settings({"auto_trade": True, "execution_mode": "paper"})
        trade = await self.broker.open_trade(self.plan, source="manual")
        now = int(time.time())
        opened = datetime.fromtimestamp(now - 7200, timezone.utc).isoformat()
        db.update_trade(trade["id"], opened_at=opened)
        frames = {"15m": {"candle_time": now - 901, "score": -80},
                  "1h": {"candle_time": now - 3601, "score": -80}}
        self.assertEqual(await self.broker.mark({"BTC": {"price": 101, "bid": 100.9, "ask": 101.1}},
                                                {"BTC": frames}), [])
        frames["15m"]["candle_time"] -= 7200
        self.assertEqual(paper_brain.position_action(db.get_trade(trade["id"]), 101, frames, now)[0], "hold")

    async def test_partial_exit_and_replay_reconcile_to_the_ledger(self):
        trade = await self.broker.open_trade(self.plan)
        self.assertLess(db.get_account()["equity"], 10000)
        self.assertEqual(await self.broker.mark({"BTC": {"price": 105}}, {}), [])
        partial = db.get_trade(trade["id"])
        self.assertAlmostEqual(partial["qty"], trade["qty"] / 2)
        self.assertGreaterEqual(partial["stop"], trade["entry"])
        closed, = await self.broker.mark({"BTC": {"price": 110}}, {})
        self.assertAlmostEqual(db.get_account()["equity"] - 10000, closed["pnl"], places=4)
        with self.assertRaisesRegex(BrokerError, "already"):
            await self.broker.open_trade(self.plan)
        self.assertEqual(len(db.recent_trades()), 1)
        self.assertEqual(db.get_strategies()["breakout"]["trades"], 1)

    async def test_interrupted_trade_rolls_back_cash_and_position(self):
        with patch.object(db, "add_event", side_effect=OSError("write failure")):
            with self.assertRaises(OSError):
                await self.broker.open_trade(self.plan)
        self.assertEqual(db.recent_trades(), [])
        self.assertEqual(db.get_account()["equity"], 10000)
        trade = await self.broker.open_trade(self.plan)
        before = db.get_account()
        with patch.object(db, "update_trade", side_effect=OSError("write failure")):
            with self.assertRaises(OSError):
                await self.broker.close_trade(trade["id"], 104)
        self.assertEqual(db.get_account(), before)
        self.assertEqual(db.get_trade(trade["id"])["status"], "open")

    async def test_old_quote_and_unprofitable_reprice_are_blocked(self):
        engine = Engine.__new__(Engine)
        now = datetime.now(timezone.utc)
        market = {"price": 100, "bid": 100, "ask": 100.01, "depth_usd": 900000,
                  "data_quality": {"score": 90}, "ts": (now - timedelta(minutes=3)).isoformat()}
        engine.markets = {"BTC": market}
        engine.last_scan_ts = time.time()
        plan = {**self.plan, "actionable": True, "valid_until": (now + timedelta(minutes=5)).isoformat(),
                "win_prob": 66}
        with self.assertRaisesRegex(BrokerError, "fresh"):
            engine.execution_plan(plan)
        market["ts"] = now.isoformat()
        self.assertAlmostEqual(engine.execution_plan(plan)["entry"], 100.005)
        market.update(bid=104.8, ask=104.81)
        with self.assertRaisesRegex(BrokerError, "expectancy"):
            engine.execution_plan(plan)

    async def test_live_mode_requires_a_live_quantity(self):
        engine = Engine.__new__(Engine)
        engine._trade_operation_lock = asyncio.Lock()
        engine._kill_switch_active = False
        engine._kill_switch_generation = 0
        engine.opportunities = [self.plan]
        engine._open_delta_trade = AsyncMock()
        db.set_settings({"execution_mode": "delta_live"})
        with patch.object(engine, "execution_plan", return_value=self.plan):
            with self.assertRaisesRegex(BrokerError, "contract quantity"):
                await engine.manual_open(self.plan["id"])
        engine._open_delta_trade.assert_not_awaited()


class ReleaseTests(unittest.IsolatedAsyncioTestCase):
    def test_expectancy_uses_split_targets(self):
        gross, cost, carry, net = scanner.expectancy(100, 95, 105, 110, 1, 0.5, 10, 0.001)
        self.assertAlmostEqual(gross, 0.25)
        self.assertAlmostEqual(cost, 0.02)
        self.assertAlmostEqual(carry, 0.02)
        self.assertAlmostEqual(net, 0.21)

    def test_gold_regular_hours_follow_daylight_saving(self):
        for month, day, expected in [(1, 5, True), (7, 6, False)]:
            moment = datetime(2026, month, day, 21, 30, tzinfo=timezone.utc)
            self.assertEqual(sessions.context(moment)["cme_gold_open"], expected)

    async def test_failed_exchange_confirmation_retains_protection(self):
        broker = LiveDeltaBroker()
        self.addAsyncCleanup(broker.close)
        broker.api_key = broker.api_secret = "dummy"
        broker.enabled = True
        broker.request = AsyncMock(side_effect=[{"result": {}}, {"result": [{"size": 2}]}])
        with patch.object(broker, "_persist_live_enabled"):
            with self.assertRaisesRegex(LiveDeltaError, "flat"):
                await broker.terminate_all()
        self.assertFalse(broker.enabled)
        self.assertFalse(any(call.args[0] == "DELETE" for call in broker.request.await_args_list))

    async def test_unauthenticated_service_rejects_untrusted_origins(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1") as client:
            response = await client.get("/", headers={"Origin": "https://unrelated.example"})
            self.assertEqual(response.status_code, 403)
            self.assertEqual((await client.get("/")).status_code, 303)

    async def test_invalid_credential_input_is_redacted(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://127.0.0.1") as client:
            with patch("app.main.auth.valid", return_value=True):
                response = await client.post("/api/delta/setup", json={"api_key": "private"})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("private", response.text)
