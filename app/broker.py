from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from typing import Any

from . import config, db, learning, paper_brain


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


class BrokerError(RuntimeError):
    pass


class PaperBroker:
    """Simulated derivatives broker with conservative risk controls.

    Fills are modelled with taker fees and slippage. Exits use polled prices,
    so results are deliberately conservative rather than look-ahead perfect.
    """

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.position_decisions: dict[str, str] = {}

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _equity(self) -> float:
        account = db.get_account()
        return float(account.get("equity") or 0)

    def _open_pnl(self) -> float:
        markets = getattr(self, "_last_markets", {}) or {}
        total = 0.0
        for pos in db.get_open_trades():
            price = (markets.get(pos.get("symbol")) or {}).get("price")
            if not price:
                continue
            direction = 1 if pos.get("side") == "long" else -1
            total += (float(price) - float(pos.get("entry") or 0)) * direction * float(pos.get("qty") or 0)
        return total

    def _guardrails(self, settings: dict[str, Any], symbol: str | None = None, prospective_risk: float = 0.0) -> tuple[bool, str]:
        account = db.get_account()
        equity = float(account.get("equity") or 0)
        starting = float(account.get("starting_equity") or equity or 1)
        open_pnl = self._open_pnl()
        positions = db.get_open_trades()
        marks = getattr(self, "_last_markets", {})
        if any(not (marks.get(pos["symbol"]) or {}).get("price") for pos in positions):
            return False, "Waiting for current quotes on all open paper positions"
        if len(positions) >= int(settings.get("max_positions", 3)):
            return False, "Max concurrent positions reached"
        if symbol and any(p["symbol"] == symbol for p in positions):
            return False, f"Already holding an open {symbol} position"
        loss_limit = starting * float(settings.get("max_daily_loss_pct", 3.0)) / 100.0
        day_start = db.day_start_equity(starting)
        if equity + open_pnl - day_start <= -loss_limit:
            return False, "Daily loss guard is active — new risk is blocked until tomorrow"
        if equity + open_pnl <= starting * 0.5:
            return False, "Equity floor reached — automation halted for safety"

        # Portfolio heat: the sum of open initial risk cannot exceed the cap.
        heat_cap = equity * float(settings.get("max_portfolio_heat_pct", 3.0)) / 100.0
        open_risk = sum(float(p.get("risk_usd") or 0) for p in positions)
        if prospective_risk > 0 and heat_cap > 0 and open_risk + prospective_risk > heat_cap + 1e-9:
            return False, (
                f"Portfolio heat cap reached (${open_risk:,.2f} open + "
                f"${prospective_risk:,.2f} new > ${heat_cap:,.2f})"
            )

        # Consecutive-loss circuit breaker: pause after a losing run.
        max_losses = int(settings.get("max_consecutive_losses", 4) or 0)
        if max_losses > 0:
            closed = db.closed_trades(max_losses)
            if len(closed) >= max_losses and all(float(t.get("pnl") or 0) < 0 for t in closed[-max_losses:]):
                pause_min = float(settings.get("loss_pause_min", 120))
                try:
                    last_close = datetime.fromisoformat(closed[-1].get("closed_at") or "")
                    age_min = (datetime.now(timezone.utc) - last_close).total_seconds() / 60
                except Exception:
                    age_min = 1e9
                if age_min < pause_min:
                    return False, (
                        f"{max_losses} consecutive losses — new risk paused for "
                        f"{pause_min - age_min:.0f} more minutes"
                    )
        return True, ""

    # ------------------------------------------------------------------
    # Open
    # ------------------------------------------------------------------
    async def open_trade(self, opportunity: dict[str, Any], source: str = "auto") -> dict[str, Any]:
        async with self.lock:
            with db.transaction() as conn:
                settings = db.get_settings()
                if conn.execute("SELECT 1 FROM trades WHERE signal_id = ?", (opportunity["id"],)).fetchone():
                    raise BrokerError("This setup already has a paper trade")
                if opportunity.get("spread_bps") is None:
                    raise BrokerError("Current spread unavailable")
                spread_bps = float(opportunity["spread_bps"])
                max_spread = float(settings.get("max_spread_bps", 12))
                if spread_bps > max_spread:
                    raise BrokerError(f"Spread {spread_bps:.1f} bps exceeds the {max_spread:.1f} bps cap")
                depth = float(opportunity.get("depth_usd") or 0)
                min_depth = float(settings.get("min_depth_usd", 20_000))
                if depth < min_depth:
                    raise BrokerError(f"Book depth ${depth:,.0f} is below the ${min_depth:,.0f} minimum")
                if not opportunity.get("data_quality_ok", True):
                    raise BrokerError("Data quality is below the execution threshold")

                account = db.get_account()
                equity = float(account.get("equity") or 0)
                side = opportunity["side"]
                symbol = opportunity["symbol"]
                direction = 1 if side == "long" else -1
                price = float(opportunity["entry"])
                fee_bps = float(settings.get("fee_bps", 5))
                slip = float(settings.get("slippage_bps", 2)) / 10_000.0
                size_mult = clamp(float(opportunity.get("size_mult") or 1.0), 0.25, 1.25)
                risk_pct = float(settings.get("risk_pct", 0.75))
                prospective_risk = equity * risk_pct / 100.0 * size_mult

                allowed, reason = self._guardrails(settings, symbol, prospective_risk)
                if not allowed:
                    raise BrokerError(reason)

                # Conservative fill: cross half the quoted spread plus slippage.
                half_spread = price * spread_bps / 2.0 / 10_000.0
                entry = (
                    price + half_spread + price * slip
                    if direction > 0
                    else price - half_spread - price * slip
                )
                stop = float(opportunity["stop"])
                if (direction > 0 and stop >= entry) or (direction < 0 and stop <= entry):
                    raise BrokerError("Invalid stop relative to entry")
                if direction * (float(opportunity["tp1"]) - entry) <= 0:
                    raise BrokerError("Current fill is beyond the first target")
                if opportunity["score"] < float(settings["min_score"]):
                    raise BrokerError("Setup score is below the current minimum")
                risk_per_unit = abs(entry - stop)
                if risk_per_unit <= 0:
                    raise BrokerError("Zero stop distance")
                spread_floor = 1.0 if symbol == "BTC" else 2.0
                cost_fraction = (2 * fee_bps + max(spread_bps, spread_floor)) / 10_000 + 2 * slip
                if entry * cost_fraction / risk_per_unit > config.MAX_COST_R + 1e-8:
                    raise BrokerError("Current fill exceeds the execution cost cap")

                risk_usd = prospective_risk
                qty = risk_usd / risk_per_unit
                leverage_cap = float(settings.get("leverage_cap", 5))
                max_notional = equity * leverage_cap
                if qty * entry > max_notional:
                    qty = max_notional / entry
                    risk_usd = qty * risk_per_unit
                qty = round(qty, 6)
                if qty <= 0 or qty * entry < 10:
                    raise BrokerError("Position too small after risk sizing")

                opened_at = db.now_iso()
                fee = entry * qty * fee_bps / 10_000.0
                trade = {
                    "id": db.new_id("tr"),
                    "signal_id": opportunity.get("id"),
                    "symbol": symbol,
                    "side": side,
                    "qty": qty,
                    "entry": round(entry, 6),
                    "stop": round(stop, 6),
                    "tp1": round(float(opportunity["tp1"]), 6),
                    "tp2": round(float(opportunity["tp2"]), 6),
                    "initial_stop": round(stop, 6),
                    "initial_qty": qty,
                    "risk_usd": round(qty * risk_per_unit, 4),
                    "opened_at": opened_at,
                    "pnl": 0.0,
                    "fees": round(fee, 6),
                    "funding": 0.0,
                    "status": "open",
                    "tp1_hit": 0,
                    "strategy": opportunity.get("strategy"),
                    "timeframe": opportunity.get("timeframe"),
                    "confidence": opportunity.get("confidence"),
                    "regime": opportunity.get("regime"),
                    "session": opportunity.get("session"),
                    "features": json.dumps(opportunity.get("features") or {}, separators=(",", ":")),
                    "entry_spread_bps": round(spread_bps, 2),
                    "size_mult": round(size_mult, 3),
                    "last_funding_ts": opened_at,
                    "mfe_r": 0.0,
                    "mae_r": 0.0,
                    "reason": (
                        f"{source}: {opportunity.get('setup_label')} · score {opportunity.get('score')} "
                        f"· net EV {opportunity.get('ev_r_net', 0):+.2f}R · {opportunity.get('session_label', '')}"
                    ),
                    "peak": round(entry, 6),
                    "trough": round(entry, 6),
                    "source": source,
                }
                db.insert_trade(trade)
                # Entry fees are realized costs: deduct them from both the balance
                # and realized P&L so equity == starting + realized at all times.
                db.set_account(equity - fee, float(account.get("realized_pnl") or 0) - fee)
                db.update_signal_status(opportunity.get("id", ""), "taken", trade["id"])
                db.add_event(
                    "info",
                    "trade_open",
                    f"{source.upper()} {side.upper()} {symbol} @ {entry:,.2f} · risk ${trade['risk_usd']:,.2f} "
                    f"· size {size_mult:.2f}× · {opportunity.get('setup_label')}",
                )
                return trade

    # ------------------------------------------------------------------
    # Close helpers (lock held by caller)
    # ------------------------------------------------------------------
    def _close_portion(
        self,
        trade: dict[str, Any],
        price: float,
        qty: float,
        reason: str,
        final: bool,
    ) -> dict[str, Any]:
        settings = db.get_settings()
        fee_bps = float(settings.get("fee_bps", 5))
        direction = 1 if trade["side"] == "long" else -1
        entry = float(trade["entry"])
        qty = min(qty, float(trade["qty"]))
        gross = (price - entry) * direction * qty
        exit_fee = price * qty * fee_bps / 10_000.0
        net = gross - exit_fee
        entry_fee = entry * float(trade.get("initial_qty") or trade.get("qty") or 0) * fee_bps / 10_000.0
        funding_total = float(trade.get("funding") or 0.0)
        total_pnl = float(trade.get("pnl") or 0) + net
        total_fees = float(trade.get("fees") or 0) + exit_fee

        account = db.get_account()
        equity = float(account.get("equity") or 0) + net
        realized = float(account.get("realized_pnl") or 0) + net
        if final:
            # The entry fee was already booked to realized P&L at fill time;
            # subtract it from the trade's reported P&L so the journal matches
            # the realized account change for the round trip. Funding was also
            # booked to the account at settlement, so include it in the journal.
            total_pnl -= entry_fee
            total_pnl += funding_total
        db.set_account(equity, realized)

        if final:
            risk_usd = float(trade.get("risk_usd") or 0) or 1.0
            r_multiple = total_pnl / risk_usd
            initial_qty = float(trade.get("initial_qty") or qty or 0)
            peak = max(float(trade.get("peak") or entry), price)
            trough = min(float(trade.get("trough") or entry), price)
            if direction > 0:
                mfe_r = (peak - entry) * initial_qty / risk_usd
                mae_r = (trough - entry) * initial_qty / risk_usd
            else:
                mfe_r = (entry - trough) * initial_qty / risk_usd
                mae_r = (entry - peak) * initial_qty / risk_usd
            mfe_r = clamp(mfe_r, 0.0, 20.0)
            mae_r = clamp(mae_r, -20.0, 0.0)
            db.update_trade(
                trade["id"],
                qty=0.0,
                exit=round(price, 6),
                closed_at=db.now_iso(),
                pnl=round(total_pnl, 6),
                r=round(r_multiple, 4),
                fees=round(total_fees, 6),
                funding=round(funding_total, 6),
                mfe_r=round(mfe_r, 4),
                mae_r=round(mae_r, 4),
                status="closed",
                reason=reason,
                lesson="",
            )
            learning.record_outcome(trade.get("strategy") or "unknown", r_multiple)
            db.update_signal_status(trade.get("signal_id") or "", "closed", trade["id"])
            funding_note = f" · funding {funding_total:+,.2f}" if abs(funding_total) >= 0.01 else ""
            db.add_event(
                "profit" if total_pnl > 0 else "loss",
                "trade_close",
                f"CLOSED {trade['side'].upper()} {trade['symbol']} @ {price:,.2f} · "
                f"{total_pnl:+,.2f} USD ({r_multiple:+.2f}R){funding_note} · {reason}",
            )
            updated = db.get_trade(trade["id"]) or trade
            markets = getattr(self, "_last_markets", {}) or {}
            db.add_equity_point(
                equity,
                (markets.get("BTC") or {}).get("price"),
                (markets.get("GOLD") or {}).get("price"),
            )
            return updated

        remaining = round(float(trade["qty"]) - qty, 8)
        db.update_trade(
            trade["id"],
            qty=remaining,
            pnl=round(total_pnl, 6),
            fees=round(total_fees, 6),
            tp1_hit=1,
            stop=round(entry, 6),
        )
        db.add_event(
            "info",
            "partial",
            f"TP1 {trade['symbol']} {trade['side']} · banked {qty:.6f} @ {price:,.2f} · stop to break-even",
        )
        return db.get_trade(trade["id"]) or trade

    async def close_trade(self, trade_id: str, price: float, reason: str = "manual close") -> dict[str, Any]:
        async with self.lock:
            with db.transaction():
                trade = db.get_trade(trade_id)
                if not trade or trade["status"] != "open":
                    raise BrokerError("Trade is not open")
                slip = float(db.get_settings().get("slippage_bps", 2)) / 10_000
                price *= (1 - slip) if trade["side"] == "long" else (1 + slip)
                return self._close_portion(trade, price, float(trade["qty"]), reason, final=True)

    # ------------------------------------------------------------------
    # Mark-to-market / exit management
    # ------------------------------------------------------------------
    def _settle_funding(self, pos: dict[str, Any], market: dict[str, Any], price: float) -> dict[str, Any] | None:
        """Book perpetual funding at the most recent settlement boundary.

        Binance publishes the next funding time. The most recent settlement is
        one interval before it. A position that was open across that boundary
        pays (long, positive rate) or receives (short, positive rate) funding on
        its notional. If the engine was offline, up to 12 missed settlements are
        caught up using the current rate.
        """
        next_iso = market.get("next_funding")
        if not next_iso or market.get("funding") is None:
            return None
        interval_h = max(0.25, float(market.get("funding_interval_h") or 8.0))
        try:
            next_ts = datetime.fromisoformat(str(next_iso)).timestamp()
        except (TypeError, ValueError):
            return None
        last_iso = pos.get("last_funding_ts") or pos.get("opened_at")
        try:
            last_ts = datetime.fromisoformat(str(last_iso)).timestamp()
        except (TypeError, ValueError):
            last_ts = 0.0

        settlement_ts = next_ts - interval_h * 3600.0
        now_ts = datetime.now(timezone.utc).timestamp()
        if now_ts < settlement_ts or last_ts >= settlement_ts:
            return None

        rate = float(market.get("funding") or 0.0)
        direction = 1 if pos["side"] == "long" else -1
        notional = price * float(pos.get("qty") or 0)
        boundaries: list[float] = []
        cursor = settlement_ts
        while cursor > last_ts and len(boundaries) < 12:
            boundaries.append(cursor)
            cursor -= interval_h * 3600.0
        if not boundaries:
            return None

        payment = 0.0
        for _ in boundaries:
            payment += -direction * notional * rate
        funding_total = float(pos.get("funding") or 0.0) + payment
        latest_iso = datetime.fromtimestamp(max(boundaries), timezone.utc).isoformat(timespec="seconds")
        db.update_trade(
            pos["id"],
            funding=round(funding_total, 6),
            last_funding_ts=latest_iso,
        )
        if payment:
            account = db.get_account()
            equity = float(account.get("equity") or 0.0) + payment
            realized = float(account.get("realized_pnl") or 0.0) + payment
            db.set_account(equity, realized)
            db.add_event(
                "info",
                "funding",
                f"FUNDING {pos['symbol']} {pos['side']} · {payment:+,.2f} USD "
                f"({rate * 100:+.4f}% × {len(boundaries)} settlement{'s' if len(boundaries) > 1 else ''})",
            )
        return {
            "funding": funding_total,
            "last_funding_ts": latest_iso,
            "payment": payment,
            "settlements": len(boundaries),
        }

    async def mark(self, markets: dict[str, dict[str, Any]], analyses: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        self._last_markets = markets
        closed: list[dict[str, Any]] = []
        async with self.lock:
            self.position_decisions.clear()
            with db.transaction():
                positions = db.get_open_trades()
                if not positions:
                    return closed
                settings = db.get_settings()
                slip = float(settings.get("slippage_bps", 2)) / 10_000.0

                for pos in positions:
                    market = markets.get(pos["symbol"]) or {}
                    price = market.get("price")
                    if not price:
                        continue
                    price = float(price)
                    direction = 1 if pos["side"] == "long" else -1
                    peak = max(float(pos.get("peak") or price), price)
                    trough = min(float(pos.get("trough") or price), price)
                    db.update_trade(pos["id"], peak=peak, trough=trough)
                    settled = self._settle_funding(pos, market, price)
                    if settled:
                        pos["funding"] = settled["funding"]
                        pos["last_funding_ts"] = settled["last_funding_ts"]

                    tf = pos.get("timeframe") or "15m"
                    analysis = (analyses.get(pos["symbol"]) or {}).get(tf) or {}
                    atr = float((analysis.get("indicators") or {}).get("atr") or price * 0.005)

                    stop = float(pos["stop"])
                    tp1 = float(pos["tp1"])
                    tp2 = float(pos["tp2"])
                    tp1_hit = bool(pos.get("tp1_hit"))
                    remaining = float(pos["qty"])
                    current = pos

                    # Stop hit — fill at the polled price with slippage.
                    hit_stop = price <= stop if direction > 0 else price >= stop
                    if hit_stop:
                        exit_price = price * (1 - slip) if direction > 0 else price * (1 + slip)
                        closed.append(self._close_portion(current, exit_price, remaining, "stop loss", final=True))
                        continue

                    # First target — bank half, move stop to break-even.
                    reached_tp1 = price >= tp1 if direction > 0 else price <= tp1
                    if not tp1_hit and reached_tp1:
                        half = round(remaining / 2.0, 8)
                        current = self._close_portion(current, tp1, half, "tp1 partial", final=False)
                        remaining = float(current["qty"])
                        tp1_hit = True
                        stop = float(current["stop"])

                    # Runner target.
                    reached_tp2 = price >= tp2 if direction > 0 else price <= tp2
                    if remaining > 0 and reached_tp2:
                        closed.append(self._close_portion(current, tp2, remaining, "tp2 target", final=True))
                        continue

                    # ATR trailing stop after TP1, using the timeframe's model.
                    trail_mult = float(
                        (config.RISK_MODEL.get(tf) or {}).get("trail_atr", 1.4)
                    )
                    if tp1_hit and remaining > 0:
                        if direction > 0:
                            trail = peak - atr * trail_mult
                            if trail > stop:
                                stop = trail
                        else:
                            trail = trough + atr * trail_mult
                            if trail < stop:
                                stop = trail
                        if abs(stop - float(current["stop"])) > 1e-9:
                            db.update_trade(pos["id"], stop=round(stop, 6))
                            current["stop"] = stop

                    # Time stop for stalled trades.
                    try:
                        opened = datetime.fromisoformat(pos["opened_at"])
                        age_h = (datetime.now(timezone.utc) - opened).total_seconds() / 3600
                    except Exception:
                        age_h = 0.0
                    max_hold = float(config.TIMEFRAMES.get(tf, {}).get("max_hold_h", 24))
                    risk_usd = float(pos.get("risk_usd") or 1.0) or 1.0
                    unrealized_r = (price - float(pos["entry"])) * direction * remaining / risk_usd
                    if age_h >= max_hold and unrealized_r < 0.25:
                        exit_price = price * (1 - slip) if direction > 0 else price * (1 + slip)
                        closed.append(self._close_portion(current, exit_price, remaining, "time stop", final=True))
                        continue

                    if not settings.get("auto_trade") or settings.get("execution_mode") != "paper":
                        continue
                    if not paper_brain.manages(pos):
                        continue
                    bid, ask = market.get("bid"), market.get("ask")
                    if not bid or not ask or not 0 < bid <= ask:
                        self.position_decisions[pos["id"]] = "Hold · waiting for an executable quote"
                        continue
                    quote = bid if direction > 0 else ask
                    action, reason = paper_brain.position_action(
                        current, quote, analyses.get(pos["symbol"]) or {}, time.time()
                    )
                    self.position_decisions[pos["id"]] = f"{action.title()} · {reason}"
                    if action == "protect":
                        db.update_trade(pos["id"], stop=float(current["entry"]))
                        db.add_event("info", "paper_brain", f"{pos['symbol']} stop moved to entry: {reason}")
                    elif action == "exit":
                        exit_price = quote * (1 - direction * slip)
                        closed.append(self._close_portion(current, exit_price, remaining,
                                                          f"Paper brain exit: {reason}", final=True))

                return closed

    # ------------------------------------------------------------------
    # Views
    # ------------------------------------------------------------------
    def positions_view(self, markets: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for pos in db.get_open_trades():
            market = markets.get(pos["symbol"]) or {}
            price = float(market.get("price") or pos["entry"])
            direction = 1 if pos["side"] == "long" else -1
            qty = float(pos["qty"])
            entry = float(pos["entry"])
            pnl = (price - entry) * direction * qty
            funding = float(pos.get("funding") or 0.0)
            pnl_net = pnl + funding
            risk_usd = float(pos.get("risk_usd") or 1.0) or 1.0
            r_now = pnl_net / risk_usd
            tp1, tp2 = float(pos["tp1"]), float(pos["tp2"])
            if direction > 0:
                progress = (price - entry) / (tp2 - entry) * 100 if tp2 != entry else 0
            else:
                progress = (entry - price) / (entry - tp2) * 100 if tp2 != entry else 0
            try:
                age_min = (datetime.now(timezone.utc) - datetime.fromisoformat(pos["opened_at"])).total_seconds() / 60
            except Exception:
                age_min = 0
            out.append(
                {
                    "id": pos["id"],
                    "symbol": pos["symbol"],
                    "side": pos["side"],
                    "qty": round(qty, 6),
                    "entry": entry,
                    "mark": price,
                    "stop": float(pos["stop"]),
                    "tp1": tp1,
                    "tp2": tp2,
                    "pnl": round(pnl, 2),
                    "pnl_net": round(pnl_net, 2),
                    "funding": round(funding, 2),
                    "r": round(r_now, 2),
                    "progress": round(clamp(progress, -100, 140), 1),
                    "tp1_hit": bool(pos.get("tp1_hit")),
                    "strategy": pos.get("strategy"),
                    "timeframe": pos.get("timeframe"),
                    "confidence": pos.get("confidence"),
                    "regime": pos.get("regime"),
                    "session": pos.get("session"),
                    "age_min": round(age_min, 0),
                    "source": pos.get("source"),
                    "brain_decision": self.position_decisions.get(pos["id"]),
                    "notional": round(price * qty, 2),
                    "risk_usd": round(risk_usd, 2),
                    "mfe_r": pos.get("mfe_r"),
                    "mae_r": pos.get("mae_r"),
                    "entry_spread_bps": pos.get("entry_spread_bps"),
                    "size_mult": pos.get("size_mult"),
                    "next_funding": market.get("next_funding"),
                    "funding_interval_h": market.get("funding_interval_h"),
                }
            )
        return out

    def exposure(self, markets: dict[str, dict[str, Any]]) -> dict[str, Any]:
        positions = self.positions_view(markets)
        notional = sum(p["notional"] for p in positions)
        unrealized = sum(p["pnl"] for p in positions)
        risk_deployed = sum(p["risk_usd"] for p in positions)
        equity = self._equity()
        settings = db.get_settings()
        return {
            "open_positions": len(positions),
            "notional": round(notional, 2),
            "unrealized": round(unrealized, 2),
            "exposure_pct": round(notional / equity * 100, 1) if equity else 0.0,
            "risk_deployed": round(risk_deployed, 2),
            "heat_pct": round(risk_deployed / equity * 100, 2) if equity else 0.0,
            "max_heat_pct": float(settings.get("max_portfolio_heat_pct", 3.0)),
        }
