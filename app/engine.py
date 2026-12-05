from __future__ import annotations

import asyncio
import json
import math
import time
from datetime import datetime, timezone
from typing import Any

import numpy as np

from . import analysis as analysis_mod
from . import brain as brain_mod
from . import broker as broker_mod
from . import auth, live_delta, research
from . import config, db, exchange, indicators as ta, learning, macro as macro_mod, scanner, sessions
from . import calibration, paper_brain


class Engine:
    def __init__(self, hub: Any, brain: brain_mod.AIBrain) -> None:
        self.hub = hub
        self.brain = brain
        self.broker = broker_mod.PaperBroker()
        self.live_delta = live_delta.LiveDeltaBroker()
        self.macro = macro_mod.MacroDesk(hub.client)
        self.markets: dict[str, dict[str, Any]] = {}
        self.candles: dict[str, dict[str, list[dict[str, Any]]]] = {}
        self.candle_source: dict[str, dict[str, str]] = {}
        self.analyses: dict[str, dict[str, dict[str, Any]]] = {}
        self.composites: dict[str, dict[str, Any]] = {}
        self.opportunities: list[dict[str, Any]] = []
        self.brief: dict[str, Any] | None = None
        self.ready = False
        self.ready_at = 0.0
        self.last_update: str | None = None
        self.last_error: str | None = None
        self.last_scan_ts = 0.0
        self.last_brief_attempt = 0.0
        self.last_local_brief = 0.0
        self.correlation_1h: float | None = None
        self.data_quality: dict[str, Any] = {}
        self.clients: set[Any] = set()
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._brief_task: asyncio.Task | None = None
        self._macro_task: asyncio.Task | None = None
        self._review_tasks: set[asyncio.Task] = set()
        self._cooldowns: dict[str, float] = {}
        self.research_task: asyncio.Task | None = None
        self.research_status: dict[str, Any] = {"state": "idle"}
        self._trade_operation_lock = asyncio.Lock()
        self._kill_switch_active = False
        self._kill_switch_generation = 0
        self._last_auto_error: str | None = None
        self._auto_status = "Waiting for the first scan"
        self._last_auto_trade: str | None = None
        self._broadcast_lock = asyncio.Lock()
        self._started_at = time.time()

    @property
    def uptime_sec(self) -> int:
        return max(0, int(time.time() - self._started_at))

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def initialize(self) -> None:
        if config.DELTA_LIVE_ENABLED and config.DELTA_API_KEY and config.DELTA_API_SECRET:
            try:
                self.live_delta.configure(
                    config.DELTA_API_KEY,
                    config.DELTA_API_SECRET,
                    True,
                    persist=False,
                )
                await asyncio.wait_for(self.live_delta.verify(), timeout=12)
                db.set_settings({"execution_mode": "delta_live"})
            except Exception as exc:
                db.set_settings({"execution_mode": "paper", "auto_trade": False})
                self.live_delta.enabled = False
                self.last_error = f"initial Delta verification: {exc}"
        elif db.get_settings().get("execution_mode") == "delta_live":
            db.set_settings({"execution_mode": "paper", "auto_trade": False})
        self._task = asyncio.create_task(self._start_engine(), name="aurum-engine")

    async def _start_engine(self) -> None:
        await self.maybe_refresh_macro()
        try:
            await asyncio.wait_for(self.refresh_markets(), timeout=25)
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"initial market load: {exc}"
        try:
            await asyncio.wait_for(self.refresh_scan(), timeout=40)
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"initial scan: {exc}"
        self.ready = self.is_ready()
        if self.ready:
            self.ready_at = time.time()
        self.brief = self.brain.local_brief(self.brief_payload())
        self.last_local_brief = time.time()
        account = db.get_account()
        db.add_equity_point(
            float(account.get("equity") or 0),
            (self.markets.get("BTC") or {}).get("price"),
            (self.markets.get("GOLD") or {}).get("price"),
        )
        mode = (
            "Delta live execution armed — manual confirmation required"
            if self.live_delta.enabled and self.live_delta.require_confirmation
            else "Delta live execution armed"
            if self.live_delta.enabled
            else "paper execution active"
        )
        db.add_event("info", "system", f"AURUM engine online — {mode}")
        await self._loop()

    async def stop(self) -> None:
        self._stop.set()
        tasks = [t for t in [self._task, self._brief_task, self._macro_task, self.research_task, *self._review_tasks] if t]
        for task in tasks:
            if task and not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.live_delta.close()

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.refresh_markets()
                await self.maybe_refresh_macro()
                if time.time() - self.last_scan_ts >= config.SCAN_SECONDS or not self.analyses:
                    await self.refresh_scan()
                if self.live_delta.enabled:
                    try:
                        await self.live_delta.refresh_positions()
                    except live_delta.LiveDeltaError as exc:
                        self.last_error = f"Delta position sync: {exc}"
                closed = await self.broker.mark({sym: self.fresh_market(sym) for sym in config.SYMBOLS}, self.analyses)
                for trade in closed:
                    await self._after_close(trade)
                self.ready = self.is_ready()
                await self.maybe_auto_trade()
                await self.maybe_refresh_brief()
                await self.broadcast()
                self._persist_equity()
                if self.ready and not self.ready_at:
                    self.ready_at = time.time()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep the engine alive
                self.last_error = f"{type(exc).__name__}: {exc}"
                db.add_event("error", "engine", self.last_error[:300])
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=config.TICK_SECONDS)
            except asyncio.TimeoutError:
                pass

    # ------------------------------------------------------------------
    # Data refresh
    # ------------------------------------------------------------------
    def is_ready(self) -> bool:
        return (time.time() - self.last_scan_ts <= 2 * config.SCAN_SECONDS
                and any(self.fresh_market(sym) and self.analyses.get(sym) for sym in config.SYMBOLS))

    def fresh_market(self, symbol: str) -> dict[str, Any]:
        market = self.markets.get(symbol) or {}
        if not market.get("price") or market.get("price_fresh") is False:
            return {}
        try:
            quoted_at = datetime.fromisoformat(market["ts"]).timestamp()
        except (KeyError, ValueError, TypeError):
            return {}
        return market if -5 <= time.time() - quoted_at <= 60 else {}

    async def refresh_markets(self) -> None:
        results = await asyncio.gather(
            *[self.hub.market_snapshot(sym) for sym in config.SYMBOLS],
            return_exceptions=True,
        )
        for sym, result in zip(config.SYMBOLS, results):
            if isinstance(result, BaseException):
                if sym in self.markets:
                    self.markets[sym]["price_fresh"] = False
                self.opportunities = [o for o in self.opportunities if o["symbol"] != sym]
                self.last_error = f"{sym} market: {result}"
                continue
            self.markets[sym] = result
        session = sessions.context()
        for market in self.markets.values():
            market["session"] = session
            self.macro.decorate(market)
        received = [market["ts"] for market in self.markets.values() if market.get("ts")]
        self.last_update = max(received, default=None)

    async def refresh_scan(self) -> None:
        tasks = []
        for sym in config.SYMBOLS:
            for tf in config.SCAN_TIMEFRAMES:
                tasks.append((sym, tf, asyncio.create_task(self.hub.candles(sym, tf, config.CANDLE_LIMIT))))
        results = await asyncio.gather(*[t[2] for t in tasks], return_exceptions=True)

        session = sessions.context()
        self.analyses.clear()
        self.composites.clear()
        for (sym, tf, _), result in zip(tasks, results):
            if isinstance(result, BaseException):
                continue
            candles, source = result
            if len(candles) < 60:
                continue
            self.candles.setdefault(sym, {})[tf] = candles
            self.candle_source.setdefault(sym, {})[tf] = source
            market = dict(self.markets.get(sym) or {})
            market["candle_source"] = source
            market["candle_age_sec"] = max(0.0, time.time() - float(candles[-1]["t"]))
            if not self.fresh_market(sym) or market["candle_age_sec"] > config.TIMEFRAMES[tf]["seconds"] * 2.5:
                continue
            market["session"] = session
            self.macro.decorate(market)
            try:
                result_analysis = analysis_mod.analyze_timeframe(sym, tf, candles, market)
                self.analyses.setdefault(sym, {})[tf] = result_analysis
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"{sym} {tf} analysis: {exc}"

        for sym in config.SYMBOLS:
            if self.analyses.get(sym):
                self.composites[sym] = analysis_mod.composite_sentiment(self.analyses[sym])

        self._update_correlation()
        self._update_data_quality()

        settings = db.get_settings()
        account = db.get_account()
        settings["_equity"] = float(account.get("equity") or settings.get("starting_equity", 10_000))
        strategies = learning.strategy_map()
        regimes = learning.regime_performance()
        session_perf = learning.session_performance()
        all_opps: list[dict[str, Any]] = []
        for sym in config.SYMBOLS:
            if not self.analyses.get(sym):
                continue
            try:
                all_opps.extend(
                    scanner.build_opportunities(
                        sym,
                        self.analyses[sym],
                        self.markets.get(sym) or {},
                        settings,
                        strategies,
                        regimes,
                        session_perf,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"{sym} scanner: {exc}"
        all_opps.sort(key=lambda x: (x["actionable"], x.get("paper_trial", False), x["score"]), reverse=True)
        self.opportunities = all_opps[:12]
        for i, opp in enumerate(self.opportunities, 1):
            opp["rank"] = i

        # Persist actionable signals for audit (duplicates are ignored by id).
        for opp in self.opportunities:
            if opp["score"] >= 55:
                db.insert_signal(opp)

        if not self.brain.providers and time.time() - self.last_local_brief > 45:
            self.brief = self.brain.local_brief(self.brief_payload())
            self.last_local_brief = time.time()
        self.last_scan_ts = time.time()

    def _update_correlation(self) -> None:
        btc = (self.candles.get("BTC") or {}).get("1h") or []
        gold = (self.candles.get("GOLD") or {}).get("1h") or []
        if len(btc) < 40 or len(gold) < 40:
            self.correlation_1h = None
            return
        btc_map = {int(c["t"]): float(c["c"]) for c in btc}
        gold_map = {int(c["t"]): float(c["c"]) for c in gold}
        common = sorted(set(btc_map) & set(gold_map))[-96:]
        if len(common) < 30:
            self.correlation_1h = None
            return
        b = np.array([btc_map[t] for t in common], dtype=float)
        g = np.array([gold_map[t] for t in common], dtype=float)
        rb = np.diff(np.log(b))
        rg = np.diff(np.log(g))
        if len(rb) < 10 or float(np.std(rb)) == 0 or float(np.std(rg)) == 0:
            self.correlation_1h = None
            return
        self.correlation_1h = round(float(np.corrcoef(rb, rg)[0, 1]), 2)

    def _update_data_quality(self) -> None:
        ages: dict[str, float] = {}
        stale: list[str] = []
        for sym in config.SYMBOLS:
            for tf in config.SCAN_TIMEFRAMES:
                candles = (self.candles.get(sym) or {}).get(tf) or []
                if not candles or tf not in self.analyses.get(sym, {}):
                    stale.append(f"{sym}:{tf}")
                    continue
                age = max(0.0, time.time() - float(candles[-1]["t"]))
                ages[f"{sym}:{tf}"] = round(age)
                expected = float(config.TIMEFRAMES[tf]["seconds"])
                if age > expected * 2.5:
                    stale.append(f"{sym}:{tf}")
        spreads = [float(m.get("spread_bps") or 0) for m in self.markets.values()]
        bases = [abs(float(m.get("basis_bps") or 0)) for m in self.markets.values()]
        max_spread = max(spreads) if spreads else 0.0
        max_basis = max(bases) if bases else 0.0
        score = 100.0
        score -= 20.0 * len(stale)
        if max_spread > 12:
            score -= 15
        elif max_spread > 8:
            score -= 8
        if max_basis > 50:
            score -= 10
        for market in self.markets.values():
            if not (market.get("sources") or {}).get("binance_futures"):
                score -= 8
        score = max(0.0, min(100.0, score))
        self.data_quality = {
            "score": round(score, 1),
            "status": "ok" if score >= 80 else "degraded" if score >= 55 else "poor",
            "stale": stale,
            "candle_age_sec": ages,
            "max_spread_bps": round(max_spread, 2),
            "max_basis_bps": round(max_basis, 2),
            "sources": {sym: (self.candle_source.get(sym) or {}) for sym in config.SYMBOLS},
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        for market in self.markets.values():
            local = market.get("data_quality") or {}
            local_score = float(local.get("local", local.get("score", 0)))
            merged = min(local_score, score)
            market["data_quality"] = {
                "score": round(merged, 1),
                "status": "ok" if merged >= 80 else "degraded" if merged >= 55 else "poor",
                "local": local_score,
                "global": round(score, 1),
            }

    async def maybe_refresh_macro(self) -> None:
        if self._macro_task and not self._macro_task.done():
            return
        if not self.macro.due:
            return
        self._macro_task = asyncio.create_task(self._refresh_macro_bg())

    async def _refresh_macro_bg(self) -> None:
        try:
            await self.macro.refresh(force=True)
            for market in self.markets.values():
                self.macro.decorate(market)
            await self.broadcast()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"macro: {exc}"
        finally:
            self._macro_task = None

    def _persist_equity(self) -> None:
        account = db.get_account()
        db.add_equity_point(
            float(account.get("equity") or 0),
            (self.markets.get("BTC") or {}).get("price"),
            (self.markets.get("GOLD") or {}).get("price"),
        )

    # ------------------------------------------------------------------
    # Chart payload
    # ------------------------------------------------------------------
    async def chart(self, symbol: str, timeframe: str, limit: int = 320) -> dict[str, Any]:
        candles, source = await self.hub.chart_candles(symbol, timeframe, limit)
        if len(candles) < 30:
            raise ValueError("not enough candles")
        close = np.array([c["c"] for c in candles], dtype=float)
        high = np.array([c["h"] for c in candles], dtype=float)
        low = np.array([c["l"] for c in candles], dtype=float)
        vol = np.array([c["v"] for c in candles], dtype=float)
        ema20 = ta.ema(close, 20)
        ema50 = ta.ema(close, 50)
        ema200 = ta.ema(close, 200)
        vwap = ta.rolling_vwap(high, low, close, vol, 96)
        bb_low, _, bb_up = ta.bollinger(close, 20, 2.0)
        rsi = ta.rsi(close, 14)

        def line(arr: np.ndarray) -> list[dict[str, Any]]:
            out = []
            for i, value in enumerate(arr):
                if np.isfinite(value):
                    out.append({"time": candles[i]["t"], "value": round(float(value), 6)})
            return out

        chart_candles = [
            {
                "time": c["t"],
                "open": c["o"],
                "high": c["h"],
                "low": c["l"],
                "close": c["c"],
                "volume": c["v"],
            }
            for c in candles
        ]

        plan = None
        for opp in self.opportunities:
            if opp["symbol"] == symbol and opp["timeframe"] == timeframe:
                plan = {
                    "id": opp["id"],
                    "side": opp["side"],
                    "entry": opp["entry"],
                    "stop": opp["stop"],
                    "tp1": opp["tp1"],
                    "tp2": opp["tp2"],
                    "score": opp["score"],
                    "setup": opp["setup_label"],
                }
                break

        positions = [
            p for p in (
                self.broker.positions_view(self.markets) + self.live_delta.positions_view()
            )
            if p["symbol"] == symbol
        ]
        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "source": source,
            "candles": chart_candles,
            "overlays": {
                "ema20": line(ema20),
                "ema50": line(ema50),
                "ema200": line(ema200),
                "vwap": line(vwap),
                "bb_up": line(bb_up),
                "bb_low": line(bb_low),
            },
            "rsi": line(rsi),
            "plan": plan,
            "position": positions[0] if positions else None,
            "sentiment": (self.composites.get(symbol) or {}),
        }

    # ------------------------------------------------------------------
    # Auto-trader
    # ------------------------------------------------------------------
    async def maybe_auto_trade(self) -> None:
        self._last_auto_error = None
        if self._kill_switch_active:
            self._auto_status = "Paused by kill switch"
            return
        settings = db.get_settings()
        if not settings.get("auto_trade"):
            self._auto_status = "Autopilot is off"
            return
        execution_mode = settings.get("execution_mode")
        if execution_mode == "delta_live":
            self._auto_status = "Manual confirmation required for Delta"
            self._last_auto_error = "Live Delta autopilot is disabled; every live order must be manually confirmed"
            return
        if execution_mode != "paper" or not self.ready or not self.opportunities:
            self._auto_status = "Waiting for a fresh scan" if not self.ready else "No current paper setups"
            return
        if time.time() - self.ready_at < 15:
            self._auto_status = "Waiting for startup quotes"
            return
        positions = self.broker.positions_view(self.markets)
        held = {p["symbol"] for p in positions}
        if len(positions) >= int(settings.get("max_positions", 3)):
            self._auto_status = "Position limit reached"
            return
        min_score = float(settings.get("min_score", 64))
        cooldown = int(settings.get("cooldown_min", 25)) * 60
        now = time.time()

        reasons = []
        histories = db.get_strategies()

        def priority(opp: dict) -> tuple[bool, bool, float, float]:
            edge = paper_brain.entry_edge(float(opp.get("ev_r_net") or 0), histories.get(opp["strategy"], {}))
            return bool(opp.get("actionable")), bool(opp.get("paper_trial")), edge, opp["score"]

        for opp in sorted(self.opportunities, key=priority, reverse=True):
            if not (opp.get("actionable") or opp.get("paper_trial")) or opp["score"] < min_score:
                blockers = opp.get("blockers") or ["score"]
                reasons.extend(blockers)
                continue
            if opp["symbol"] in held:
                reasons.append("already holding symbol")
                continue
            last_activity = self._cooldowns.get(opp["symbol"], 0)
            last_iso = db.last_trade_at(opp["symbol"])
            if last_iso:
                try:
                    last_activity = max(last_activity, datetime.fromisoformat(last_iso).timestamp())
                except ValueError:
                    pass
            if now - last_activity < cooldown:
                reasons.append("symbol cooldown")
                continue
            if float(opp.get("spread_bps") or 0) > 15:
                reasons.append("spread")
                continue
            sentiment = float((self.composites.get(opp["symbol"]) or {}).get("score") or 0)
            if opp["side"] == "long" and sentiment < -40:
                reasons.append("opposing sentiment")
                continue
            if opp["side"] == "short" and sentiment > 40:
                reasons.append("opposing sentiment")
                continue
            # Slow macro is a veto only when it is extreme and the setup is not
            # strong enough to justify fighting the backdrop.
            if opp["symbol"] == "GOLD":
                macro_score = float((self.markets.get("GOLD") or {}).get("macro_score") or 0)
                if opp["side"] == "long" and macro_score <= -80 and opp["score"] < min_score + 8:
                    reasons.append("gold macro veto")
                    continue
                if opp["side"] == "short" and macro_score >= 80 and opp["score"] < min_score + 8:
                    reasons.append("gold macro veto")
                    continue
            try:
                async with self._trade_operation_lock:
                    current_settings = db.get_settings()
                    if opp not in self.opportunities or self._kill_switch_active or not current_settings.get("auto_trade"):
                        return
                    if current_settings.get("execution_mode") != "paper":
                        return
                    plan = self.execution_plan(opp, paper=True)
                    history = histories.get(opp["strategy"], {})
                    net = min(plan["ev_r_net"], opp.get("ev_r_net", plan["ev_r_net"]))
                    edge = paper_brain.entry_edge(net, history)
                    samples = history.get("trades", 0)
                    if not math.isfinite(edge) or edge < 0.05:
                        reasons.append(f"{opp['symbol']} learned expectancy {edge:+.2f}R is below +0.05R")
                        continue
                    decision = (f"{opp['symbol']} {opp['side']} on {opp['timeframe']}: "
                                f"estimated {net:+.2f}R after costs, adjusted to {edge:+.2f}R "
                                f"using {samples} closed strategy trades")
                    plan["features"] = {**(plan.get("features") or {}), "brain_entry": decision}
                    trade = await self.broker.open_trade(plan, source="paper_trial" if opp.get("paper_trial") else "auto")
                self._cooldowns[opp["symbol"]] = now
                order = trade.get("order") or {}
                self._last_auto_trade = str(trade.get("id") or order.get("id") or opp["id"])
                self._last_auto_error = None
                self._auto_status = "Opened " + decision
                await self.broadcast()
                return
            except broker_mod.BrokerError as exc:
                self._last_auto_error = str(exc)
                reasons.append(str(exc))
        self._auto_status = "Waiting: " + ", ".join(dict.fromkeys(reasons))

    # ------------------------------------------------------------------
    # Trade lifecycle / AI reviews
    # ------------------------------------------------------------------
    async def _after_close(self, trade: dict[str, Any]) -> None:
        lesson, mistake, _ = learning.fallback_lesson(trade)
        db.update_trade(trade["id"], lesson=lesson, mistake=mistake)
        db.add_lesson(
            trade["id"], trade.get("symbol"), trade.get("strategy"),
            "win" if float(trade.get("pnl") or 0) > 0 else "loss",
            lesson, mistake, source="engine",
        )
        if self.brain.providers:
            task = asyncio.create_task(self._ai_review(trade["id"]))
            self._review_tasks.add(task)
            task.add_done_callback(self._review_tasks.discard)
        await self.broadcast()

    async def _ai_review(self, trade_id: str) -> None:
        try:
            trade = db.get_trade(trade_id)
            if not trade:
                return
            context = {
                "market": self._market_summary(),
                "analysis": {
                    sym: (self.analyses.get(sym) or {}).get(trade.get("timeframe") or "15m")
                    for sym in config.SYMBOLS
                },
                "performance": {
                    k: v for k, v in learning.performance().items()
                    if k in ("win_rate", "expectancy_r", "profit_factor", "trades", "max_drawdown_pct")
                },
            }
            review = await self.brain.review_trade(trade, context)
            if not db.get_trade(trade_id) or review.get("source") == "engine":
                return
            db.update_trade(trade_id, lesson=review["lesson"], mistake=review.get("mistake"))
            db.add_lesson(
                trade_id, trade.get("symbol"), trade.get("strategy"),
                "win" if float(trade.get("pnl") or 0) > 0 else "loss",
                review["lesson"], review.get("mistake"), source=review.get("source", "ai"),
            )
            if review.get("source") != "engine" and review.get("weight_hint"):
                learning.adjust_weight(trade.get("strategy") or "unknown", float(review["weight_hint"]))
            await self.broadcast()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"AI review: {exc}"

    # ------------------------------------------------------------------
    # AI brief
    # ------------------------------------------------------------------
    def _market_summary(self) -> dict[str, Any]:
        out = {}
        for sym in config.SYMBOLS:
            market = self.markets.get(sym) or {}
            analysis = (self.analyses.get(sym) or {}).get("15m") or {}
            comp = self.composites.get(sym) or {}
            ind = analysis.get("indicators") or {}
            levels = analysis.get("levels") or {}
            out[sym] = {
                "price": market.get("price"),
                "change24h": market.get("change24h"),
                "score": comp.get("score"),
                "label": comp.get("label"),
                "confidence": comp.get("confidence"),
                "regime": analysis.get("regime"),
                "rsi": ind.get("rsi"),
                "trend": analysis.get("trend_score"),
                "momentum": analysis.get("momentum_score"),
                "flow": analysis.get("flow_score"),
                "funding": market.get("funding"),
                "funding_percentile": market.get("funding_percentile"),
                "funding_annualized_pct": market.get("funding_annualized_pct"),
                "basis_bps": market.get("basis_bps"),
                "oi_change_pct": market.get("oi_change_24h_pct"),
                "long_short_ratio": market.get("long_short_ratio"),
                "session": (market.get("session") or {}).get("session_label"),
                "liquidity": (market.get("session") or {}).get("liquidity"),
                "macro_score": market.get("macro_score"),
                "paxg_premium_bps": market.get("paxg_premium_bps"),
                "support": levels.get("support"),
                "resistance": levels.get("resistance"),
                "drivers": analysis.get("drivers", [])[:3],
                "risks": analysis.get("risks", [])[:3],
            }
        return out

    def brief_payload(self) -> dict[str, Any]:
        perf = learning.performance()
        positions = self.broker.positions_view(self.markets)
        return {
            "as_of": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "markets": self._market_summary(),
            "opportunities": [
                {
                    "symbol": o["symbol"], "setup": o["setup_label"], "timeframe": o["timeframe"],
                    "side": o["side"], "score": o["score"], "entry": o["entry"],
                    "stop": o["stop"], "target": o["tp2"], "win_prob": o["win_prob"],
                    "actionable": o["actionable"],
                }
                for o in self.opportunities[:4]
            ],
            "portfolio": {
                "equity": perf["equity"],
                "open_positions": len(positions),
                "unrealized": round(sum(p["pnl"] for p in positions), 2),
                "heat_pct": self.broker.exposure(self.markets).get("heat_pct"),
                "day_pnl": round(db.realized_today(), 2),
                "win_rate": perf["win_rate"],
                "expectancy_r": perf["expectancy_r"],
                "trades": perf["trades"],
            },
            "session": sessions.context(),
            "macro": self.macro.snapshot(),
            "correlation_1h": self.correlation_1h,
            "data_quality": self.data_quality,
            "recent_lessons": [l["lesson"] for l in db.recent_lessons(3)],
        }

    async def refresh_brief(self, force: bool = False) -> dict[str, Any]:
        self.last_brief_attempt = time.time()
        brief = await self.brain.market_brief(self.brief_payload(), force=force)
        self.brief = brief
        return brief

    async def maybe_refresh_brief(self) -> None:
        if not self.ready:
            return
        if not self.brain.providers:
            if time.time() - self.last_local_brief > 60:
                self.brief = self.brain.local_brief(self.brief_payload())
                self.last_local_brief = time.time()
            return
        if self._brief_task and not self._brief_task.done():
            return
        if time.time() - self.last_brief_attempt < config.AI_BRIEF_INTERVAL:
            return
        self._brief_task = asyncio.create_task(self._refresh_brief_bg())

    async def _refresh_brief_bg(self) -> None:
        try:
            await self.refresh_brief(force=True)
            await self.broadcast()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"brief: {exc}"

    # ------------------------------------------------------------------
    # Public actions
    # ------------------------------------------------------------------
    async def _open_delta_trade(
        self,
        opportunity: dict[str, Any],
        settings: dict[str, Any],
        contracts: int | None = None,
    ) -> dict[str, Any]:
        if not self.live_delta.enabled:
            raise broker_mod.BrokerError("Delta live adapter is not enabled")
        opportunity = {**opportunity, "_live_settings": dict(settings)}
        try:
            trade = await self.live_delta.open_market(
                opportunity,
                notional_limit=float(settings.get("max_live_notional_usd") or self.live_delta.max_notional_usd),
                contracts=contracts,
            )
            if trade.get("filled"):
                stop = trade.get("protective_stop") or {}
                take_profit = trade.get("protective_take_profit") or {}
                db.add_event(
                    "info",
                    "delta_trade_open",
                    f"Delta India filled {trade['size']} {trade['contract']} contracts; "
                    f"verified reduce-only bracket: stop {stop.get('stop_price')} "
                    f"(order {stop.get('id')}), take profit {take_profit.get('stop_price')} "
                    f"(order {take_profit.get('id')}).",
                )
            return trade
        except live_delta.LiveDeltaError as exc:
            raise broker_mod.BrokerError(str(exc)) from exc

    async def preview_live_trade(
        self,
        opportunity_id: str,
        contracts: int | None = None,
    ) -> dict[str, Any]:
        opportunity = next((o for o in self.opportunities if o["id"] == opportunity_id), None)
        if not opportunity:
            raise broker_mod.BrokerError("Opportunity expired or not found — refresh the scanner")
        opportunity = self.execution_plan(opportunity)
        settings = db.get_settings()
        if settings.get("execution_mode") != "delta_live":
            raise broker_mod.BrokerError("Delta live execution is not selected")
        if not self.live_delta.enabled:
            raise broker_mod.BrokerError("Delta live adapter is not enabled")
        opportunity = {**opportunity, "_live_settings": dict(settings)}
        try:
            return await self.live_delta.preview_market(
                opportunity,
                notional_limit=float(settings.get("max_live_notional_usd") or self.live_delta.max_notional_usd),
                contracts=contracts,
            )
        except live_delta.LiveDeltaError as exc:
            raise broker_mod.BrokerError(str(exc)) from exc

    def execution_plan(self, opp: dict[str, Any], *, paper: bool = False) -> dict[str, Any]:
        self._validate_opportunity(opp, paper=paper)
        market = self.fresh_market(opp["symbol"])
        if not market or time.time() - self.last_scan_ts > 2 * config.SCAN_SECONDS:
            raise broker_mod.BrokerError("Waiting for a fresh quote and scan")
        bid, ask = market.get("bid"), market.get("ask")
        if not bid or not ask or not 0 < bid <= ask:
            raise broker_mod.BrokerError("Current bid and ask unavailable")
        price = (bid + ask) / 2
        settings = db.get_settings()
        spread = (ask - bid) / price * 10_000
        depth = market.get("depth_usd") or 0
        if spread > settings["max_spread_bps"] or depth < settings["min_depth_usd"]:
            raise broker_mod.BrokerError("Current order book fails the spread or depth limit")
        if (market.get("data_quality") or {}).get("score", 0) < 55:
            raise broker_mod.BrokerError("Data quality is below the execution threshold")
        interval = max(1, market.get("funding_interval_h") or 8)
        hold = config.TIMEFRAMES[opp["timeframe"]]["max_hold_h"]
        try:
            _, _, _, net = scanner.expectancy(
                price, opp["stop"], opp["tp1"], opp["tp2"], 1 if opp["side"] == "long" else -1,
                opp["win_prob"] / 100, 2 * (settings["fee_bps"] + settings["slippage_bps"]) + spread,
                (market.get("funding") or 0) * hold / interval,
            )
        except ValueError as exc:
            raise broker_mod.BrokerError(str(exc)) from exc
        if paper and opp.get("paper_trial"):
            cell = calibration.cell(opp["symbol"], opp["timeframe"], opp["setup"], opp["side"])
            net = min(net, calibration.blend_net_expectancy(cell, net))
        if net < 0.05:
            raise broker_mod.BrokerError("Current quote no longer clears the net expectancy threshold")
        return {**opp, "entry": price, "spread_bps": spread, "depth_usd": depth, "ev_r_net": net}

    async def manual_open(
        self,
        opportunity_id: str,
        contracts: int | None = None,
    ) -> dict[str, Any]:
        kill_active = self._kill_switch_active
        kill_generation = self._kill_switch_generation
        async with self._trade_operation_lock:
            if (
                kill_active
                or self._kill_switch_active
                or kill_generation != self._kill_switch_generation
            ):
                raise broker_mod.BrokerError("Kill-all is in progress; new trades are temporarily blocked")
            opp = next((o for o in self.opportunities if o["id"] == opportunity_id), None)
            if not opp:
                raise broker_mod.BrokerError("Opportunity expired or not found — refresh the scanner")
            settings = db.get_settings()
            opp = self.execution_plan(opp, paper=settings.get("execution_mode") == "paper")
            if settings.get("execution_mode") == "delta_live":
                if contracts is None:
                    raise broker_mod.BrokerError("Confirm a live contract quantity in the Delta order ticket")
                trade = await self._open_delta_trade(opp, settings, contracts)
            else:
                if contracts is not None:
                    raise broker_mod.BrokerError("Manual contract quantity only applies to Delta live trades")
                trade = await self.broker.open_trade(opp, source="paper_trial" if opp.get("paper_trial") else "manual")
            self._cooldowns[opp["symbol"]] = time.time()
            await self.broadcast()
            return trade

    @staticmethod
    def _validate_opportunity(opportunity: dict[str, Any], *, paper: bool = False) -> None:
        trial = paper and opportunity.get("paper_trial") and opportunity.get("blockers") == ["4h validation"]
        if not (opportunity.get("actionable") or trial):
            blockers = ", ".join(opportunity.get("blockers") or [])
            suffix = f": {blockers}" if blockers else ""
            raise broker_mod.BrokerError(f"Setup is not actionable{suffix}")
        valid_until = opportunity.get("valid_until")
        if not valid_until:
            raise broker_mod.BrokerError("Missing setup expiry")
        try:
            expires_at = datetime.fromisoformat(str(valid_until))
        except ValueError as exc:
            raise broker_mod.BrokerError("Setup expiry is invalid; refresh the scanner") from exc
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= datetime.now(timezone.utc):
            raise broker_mod.BrokerError("Setup expired; refresh the scanner before trading")

    async def manual_close(self, trade_id: str) -> dict[str, Any]:
        async with self._trade_operation_lock:
            return await self._manual_close_locked(trade_id)

    async def _manual_close_locked(self, trade_id: str) -> dict[str, Any]:
        if trade_id.startswith("delta:"):
            delta_symbol = trade_id.partition(":")[2]
            if not delta_symbol:
                raise broker_mod.BrokerError("Delta position identifier is invalid")
            try:
                result = await self.live_delta.close_position(delta_symbol)
            except live_delta.LiveDeltaError as exc:
                raise broker_mod.BrokerError(str(exc)) from exc
            db.add_event(
                "info",
                "delta_trade_close",
                f"Delta India position {delta_symbol} was closed with a reduce-only order.",
            )
            await self.broadcast()
            return result
        trade = db.get_trade(trade_id)
        if not trade or trade["status"] != "open":
            raise broker_mod.BrokerError("Trade is not open")
        market = self.fresh_market(trade["symbol"])
        price = market.get("price")
        if not price:
            raise broker_mod.BrokerError("No live price available")
        closed = await self.broker.close_trade(trade_id, float(price), "manual close")
        await self._after_close(closed)
        return closed

    async def kill_all(self) -> dict[str, Any]:
        if self._kill_switch_active:
            raise broker_mod.BrokerError("Kill-all is already in progress")
        self._kill_switch_active = True
        self._kill_switch_generation += 1
        errors: list[str] = []
        delta_closed = False
        paper_closed = 0
        try:
            db.set_settings({"execution_mode": "paper", "auto_trade": False})
            async with self._trade_operation_lock:
                if self.live_delta.api_key and self.live_delta.api_secret:
                    try:
                        await self.live_delta.terminate_all()
                        delta_closed = True
                    except (live_delta.LiveDeltaError, OSError, TypeError, ValueError) as exc:
                        self.live_delta.disable_entries(
                            "Kill-all could not verify Delta is flat; live entries were disarmed."
                        )
                        errors.append(f"Delta close/cancel failed: {exc}")

                for trade in db.get_open_trades():
                    market = self.fresh_market(trade["symbol"])
                    try:
                        price = float(market.get("price"))
                    except (TypeError, ValueError):
                        price = 0.0
                    if not math.isfinite(price) or price <= 0:
                        errors.append(f"Paper {trade['symbol']} position was not closed: no valid market price.")
                        continue
                    try:
                        closed = await self.broker.close_trade(trade["id"], price, "kill all trades")
                    except broker_mod.BrokerError as exc:
                        latest = db.get_trade(trade["id"])
                        if latest and latest.get("status") != "open":
                            paper_closed += 1
                            continue
                        errors.append(f"Paper {trade['symbol']} position could not be closed: {exc}")
                        continue
                    await self._after_close(closed)
                    paper_closed += 1

                db.set_settings({"execution_mode": "paper", "auto_trade": False})
                await self.broadcast()
                if errors:
                    db.add_event("error", "kill_all", f"Kill-all incomplete: {'; '.join(errors)}"[:300])
                    raise broker_mod.BrokerError(
                        f"Kill-all incomplete: {paper_closed} paper position(s) closed; "
                        + "; ".join(errors)
                    )
                db.add_event(
                    "warning",
                    "kill_all",
                    f"Kill-all completed: {paper_closed} paper position(s) closed. Delta account checked: {delta_closed}.",
                )
                return {
                    "ok": True,
                    "delta_closed": delta_closed,
                    "paper_closed": paper_closed,
                    "execution_mode": "paper",
                    "auto_trade": False,
                }
        finally:
            self._kill_switch_active = False

    async def update_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        clean: dict[str, Any] = {}
        ranges = {
            "risk_pct": (0.1, 3.0), "max_positions": (1, 10), "min_score": (40, 95),
            "max_daily_loss_pct": (0.5, 15.0), "cooldown_min": (1, 240),
            "leverage_cap": (1, 20), "max_portfolio_heat_pct": (0.5, 10.0),
            "max_consecutive_losses": (0, 10), "loss_pause_min": (0, 1440),
            "max_spread_bps": (1, 50), "min_depth_usd": (0, 5_000_000),
        }
        for key, (low, high) in ranges.items():
            if key in values:
                try:
                    numeric = float(values[key])
                    if math.isfinite(numeric):
                        clean[key] = max(low, min(high, numeric))
                except (TypeError, ValueError):
                    continue
        if "auto_trade" in values:
            clean["auto_trade"] = bool(values["auto_trade"])
        if "min_score" in clean:
            clean["min_score"] = float(clean["min_score"])
        if "max_positions" in clean:
            clean["max_positions"] = int(clean["max_positions"])
        if "cooldown_min" in clean:
            clean["cooldown_min"] = int(clean["cooldown_min"])
        if "max_consecutive_losses" in clean:
            clean["max_consecutive_losses"] = int(clean["max_consecutive_losses"])
        if "loss_pause_min" in clean:
            clean["loss_pause_min"] = int(clean["loss_pause_min"])
        updated = db.set_settings(clean)
        if clean.keys() - {"auto_trade"}:
            self.last_scan_ts = 0
        if "auto_trade" in clean:
            db.add_event("info", "settings", f"Automation {'enabled' if clean['auto_trade'] else 'disabled'}")
        await self.broadcast()
        return updated

    async def research_job(self, window_days: int) -> dict[str, Any]:
        try:
            result = await self.run_historical_research(window_days)
        except Exception as exc:
            self.research_status.update(state="failed", error=str(exc))
        else:
            self.research_status.update(state="completed", **result)
        return self.research_status

    async def run_historical_research(self, window_days: int = 30) -> dict[str, Any]:
        limit_by_tf = {"15m": window_days * 96, "1h": window_days * 24}
        candidates: list[dict[str, Any]] = []
        for symbol in config.SYMBOLS:
            for timeframe in ("15m", "1h"):
                try:
                    candles, _source = await self.hub.candles(
                        symbol,
                        timeframe,
                        limit_by_tf[timeframe],
                    )
                    if len(candles) < limit_by_tf[timeframe]:
                        raise ValueError(f"Received {len(candles)} of {limit_by_tf[timeframe]} requested candles")
                    candidates.extend(await asyncio.to_thread(research.discover, candles, symbol, timeframe))
                except Exception as exc:
                    db.add_event("warning", "research", f"{symbol} {timeframe}: {exc}")
                    raise exchange.ExchangeError(f"Research incomplete for {symbol} {timeframe}") from exc
        candidates.sort(
            key=lambda x: (
                x["approved"],
                x["test_expectancy_r"],
                x["test_win_rate"],
            ),
            reverse=True,
        )
        top = candidates[:100]
        db.save_research(top, window_days)
        db.add_event(
            "info",
            "research",
            f"Historical research completed: {len(top)} candidates, "
            f"{sum(1 for r in top if r['approved'])} approved",
        )
        await self.broadcast()
        return {
            "window_days": window_days,
            "tested": len(candidates),
            "top": top,
        }

    async def reset_paper(self, starting_equity: float | None = None) -> None:
        account = db.get_account()
        if starting_equity is None:
            starting = float(account.get("starting_equity") or 10_000)
        else:
            try:
                starting = float(starting_equity)
            except (TypeError, ValueError):
                starting = float(account.get("starting_equity") or 10_000)
        if not math.isfinite(starting):
            starting = float(account.get("starting_equity") or 10_000)
        starting = max(100, min(1_000_000, starting))
        db.reset_account(starting)
        self._cooldowns.clear()
        self._last_auto_trade = self._last_auto_error = None
        self.opportunities = []
        self.last_scan_ts = 0
        db.add_event("info", "system", f"Paper account reset to ${starting:,.2f}")
        await self.broadcast()

    # ------------------------------------------------------------------
    # State / websocket
    # ------------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        account = db.get_account()
        equity = float(account.get("equity") or 0)
        paper_positions = self.broker.positions_view(self.markets)
        live_positions = self.live_delta.positions_view()
        positions = paper_positions + live_positions
        open_pnl = round(sum(p["pnl"] for p in paper_positions), 2)
        live_open_pnl = round(sum(p["pnl_net"] for p in live_positions), 2)
        notional = round(sum(p["notional"] for p in paper_positions), 2)
        live_notional = round(sum(p["notional"] for p in live_positions), 2)
        exposure = self.broker.exposure(self.markets)
        perf = learning.performance()
        settings = db.get_settings()
        realized_day = round(db.realized_today(), 2)
        day_start = db.day_start_equity(float(account.get("starting_equity") or 0))
        day_pnl = round(equity + open_pnl - day_start, 2)
        daily_limit = float(account.get("starting_equity") or 0) * float(settings.get("max_daily_loss_pct", 3)) / 100

        markets: dict[str, Any] = {}
        for sym in config.SYMBOLS:
            market = dict(self.markets.get(sym) or {})
            market["price_fresh"] = bool(self.fresh_market(sym))
            comp = self.composites.get(sym) or {}
            analysis = (self.analyses.get(sym) or {}).get("15m") or {}
            ind = analysis.get("indicators") or {}
            market["sentiment"] = comp.get("score")
            market["sentiment_label"] = comp.get("label", "Neutral")
            market["sentiment_confidence"] = comp.get("confidence")
            market["forecast"] = comp.get("forecast", "SIDEWAYS")
            market["forecast_probability"] = comp.get("forecast_probability", 50.0)
            market["forecast_horizon"] = comp.get("forecast_horizon", "next 24h")
            market["regime"] = analysis.get("regime")
            market["rsi"] = ind.get("rsi")
            market["atr_pct"] = ind.get("atr_pct")
            market["funding_pct"] = round(market["funding"] * 100, 5) if market.get("funding") is not None else None
            market["basis_bps"] = market.get("basis_bps")
            market["session"] = market.get("session") or sessions.context()
            market["macro"] = self.macro.snapshot()
            market["data_quality"] = market.get("data_quality") or self.data_quality
            spark = (self.candles.get(sym) or {}).get("15m") or []
            market["spark"] = [c["c"] for c in spark[-48:]]
            markets[sym] = market

        health = self.hub.health_snapshot()
        health["status"] = exchange.overall_status(health)

        return {
            "ready": self.ready,
            "version": config.VERSION,
            "updated_at": self.last_update,
            "server_time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "uptime_sec": self.uptime_sec,
            "markets": markets,
            "composites": self.composites,
            "analyses": self.analyses,
            "opportunities": self.opportunities,
            "positions": positions,
            "account": {
                "equity": round(equity, 2),
                "net_equity": round(equity + open_pnl, 2),
                "starting_equity": round(float(account.get("starting_equity") or 0), 2),
                "realized_pnl": round(float(account.get("realized_pnl") or 0), 2),
                "open_pnl": open_pnl,
                "live_open_pnl": live_open_pnl,
                "notional": notional,
                "live_notional": live_notional,
                "exposure_pct": round(notional / equity * 100, 1) if equity else 0.0,
                "heat_pct": exposure.get("heat_pct"),
                "max_heat_pct": exposure.get("max_heat_pct"),
                "day_pnl": day_pnl,
                "realized_day": realized_day,
                "fees_paid": round(db.total_fees(), 2),
                "daily_loss_limit": round(daily_limit, 2),
                "guard_active": day_pnl <= -daily_limit if daily_limit else False,
                "return_pct": round((equity - float(account.get("starting_equity") or 0)) / float(account.get("starting_equity") or 1) * 100, 2),
            },
            "performance": perf,
            "learning": {
                "leaderboard": learning.strategy_leaderboard(),
                "regimes": learning.regime_performance(),
                "sessions": learning.session_performance(),
                "calibration": learning.calibration(),
            },
            "brief": self.brief or self.brain.local_brief(self.brief_payload()),
            "settings": {
                k: settings.get(k) for k in (
                    "risk_pct", "max_positions", "min_score", "max_daily_loss_pct",
                    "auto_trade", "cooldown_min", "leverage_cap", "fee_bps",
                    "slippage_bps", "starting_equity", "execution_mode",
                    "max_portfolio_heat_pct", "max_consecutive_losses", "loss_pause_min",
                    "max_spread_bps", "min_depth_usd",
                )
            },
            "ai": self.brain.status(),
            "delta": self.live_delta.status(),
            "auto": {
                "enabled": bool(settings.get("auto_trade")),
                "status": self._auto_status,
                "last_trade_id": self._last_auto_trade,
                "last_error": self._last_auto_error,
                "cooldowns": self._cooldowns,
            },
            "session": sessions.context(),
            "macro": self.macro.snapshot(),
            "empirical": calibration.summary(),
            "correlation_1h": self.correlation_1h,
            "data_quality": self.data_quality,
            "exposure": exposure,
            "health": health,
            "events": db.recent_events(20),
            "recent_trades": db.recent_trades(15),
            "lessons": db.recent_lessons(12),
            "last_error": self.last_error,
        }

    async def connect(self, websocket: Any) -> None:
        self.clients.add(websocket)
        try:
            await websocket.send_text(json.dumps({"type": "state", "data": self.snapshot()}, default=str))
        except Exception:
            self.clients.discard(websocket)

    def disconnect(self, websocket: Any) -> None:
        self.clients.discard(websocket)

    async def broadcast(self) -> None:
        if not self.clients:
            return
        async with self._broadcast_lock:
            try:
                message = json.dumps({"type": "state", "data": self.snapshot()}, default=str)
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"snapshot: {exc}"
                return
            dead = []
            for ws in list(self.clients):
                try:
                    if not auth.valid(ws.cookies.get(auth.COOKIE)):
                        dead.append(ws)
                        await ws.close(code=1008)
                        continue
                    await asyncio.wait_for(ws.send_text(message), timeout=3)
                except Exception:
                    dead.append(ws)
            for ws in dead:
                self.clients.discard(ws)
