from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any

from . import calibration, config, learning, sessions

SETUP_LABELS = {
    "breakout": "Range Breakout",
    "momentum_burst": "Momentum Burst",
    "vwap_reclaim": "VWAP Reclaim",
    "pullback": "Trend Pullback",
    "liquidity_sweep": "Liquidity Sweep",
    "range_fade": "Range Fade",
}


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _tick(value: float) -> float:
    if value >= 10_000:
        return round(value, 1)
    if value >= 100:
        return round(value, 2)
    return round(value, 4)


def _fresh_breakout(ind: dict[str, Any]) -> bool:
    up, prev_up = ind.get("donchian_up"), ind.get("prev_donchian_up")
    low, prev_low = ind.get("donchian_low"), ind.get("prev_donchian_low")
    prev_close = ind.get("prev_close") or ind.get("close")
    if not up or not prev_up or not prev_close:
        return False
    broke_up = ind["close"] > up and prev_close <= prev_up * 1.0004
    broke_down = ind["close"] < low and prev_close >= prev_low * 0.9996 if low and prev_low else False
    return bool(broke_up or broke_down)


def _detect(analysis: dict[str, Any], timeframe: str | None = None) -> list[dict[str, Any]]:
    """Return raw setup candidates for one timeframe."""
    ind = analysis["indicators"]
    price = analysis["price"]
    atr = ind.get("atr") or price * 0.005
    atr_pct = ind.get("atr_pct") or 0.3
    rsi = ind.get("rsi", 50.0)
    vol_z = ind.get("vol_z") or 0.0
    adx = ind.get("adx") or 0.0
    close = ind.get("close") or price
    candle_open = analysis.get("open") or close
    regime = analysis.get("regime")
    ema20, ema50 = ind.get("ema20"), ind.get("ema50")
    vwap = ind.get("vwap")
    prev_vwap = ind.get("prev_vwap")
    prev_close = ind.get("prev_close") or close
    bb_up, bb_low = ind.get("bb_up"), ind.get("bb_low")
    don_up, don_low = ind.get("donchian_up"), ind.get("donchian_low")
    patterns = ind.get("patterns") or []
    roc3 = ind.get("roc3") or 0.0
    high, low = analysis.get("high"), analysis.get("low")
    out: list[dict[str, Any]] = []

    # 1) Fresh range breakout with confirmation
    if don_up and close > don_up and prev_close <= (ind.get("prev_donchian_up") or don_up) * 1.0004:
        if (close - don_up) <= atr * 1.4:
            out.append({"setup": "breakout", "side": "long", "base": 58,
                        "why": "Price cleared the prior 20-bar high"})
    if don_low and close < don_low and prev_close >= (ind.get("prev_donchian_low") or don_low) * 0.9996:
        if (don_low - close) <= atr * 1.4:
            out.append({"setup": "breakout", "side": "short", "base": 58,
                        "why": "Price lost the prior 20-bar low"})

    # 2) Momentum burst (3-candle impulse + volume)
    burst = abs(roc3) >= max(atr_pct * 0.75, 0.10) and vol_z >= 1.0
    if burst and roc3 > 0 and close >= candle_open:
        out.append({"setup": "momentum_burst", "side": "long", "base": 56,
                    "why": f"3-bar impulse {roc3:+.2f}% with volume {vol_z:+.1f}σ"})
    if burst and roc3 < 0 and close <= candle_open:
        out.append({"setup": "momentum_burst", "side": "short", "base": 56,
                    "why": f"3-bar impulse {roc3:+.2f}% with volume {vol_z:+.1f}σ"})

    # 3) VWAP reclaim / rejection
    if vwap and prev_vwap:
        if prev_close <= prev_vwap and close > vwap and vol_z >= 0.3 and (close - vwap) <= atr * 1.1:
            out.append({"setup": "vwap_reclaim", "side": "long", "base": 54,
                        "why": "Reclaimed VWAP from below"})
        if prev_close >= prev_vwap and close < vwap and vol_z >= 0.3 and (vwap - close) <= atr * 1.1:
            out.append({"setup": "vwap_reclaim", "side": "short", "base": 54,
                        "why": "Lost VWAP from above"})

    # 4) Trend pullback continuation
    ema200 = ind.get("ema200")
    if timeframe == "4h" and ema20 and ema50 and ema200:
        # Require a shallow pullback inside a fully stacked trend.
        near_ema20 = abs(close - ema20) <= atr * 0.6
        if ema20 > ema50 > ema200 and near_ema20 and 38 <= rsi <= 58:
            out.append({"setup": "pullback", "side": "long", "base": 60,
                        "why": "Shallow 4h pullback inside an established uptrend"})
        if ema20 < ema50 < ema200 and near_ema20 and 42 <= rsi <= 62:
            out.append({"setup": "pullback", "side": "short", "base": 60,
                        "why": "Shallow 4h bounce inside an established downtrend"})
    elif timeframe != "4h" and ema20 and ema50:
        near_ema20 = abs(close - ema20) <= atr * 1.15
        if (analysis["trend_score"] >= 22 and 36 <= rsi <= 58 and close >= ema50 * 0.999
                and near_ema20 and (close >= candle_open or "hammer" in patterns)):
            out.append({"setup": "pullback", "side": "long", "base": 55,
                        "why": "Shallow pullback inside an uptrend"})
        if (analysis["trend_score"] <= -22 and 42 <= rsi <= 64 and close <= ema50 * 1.001
                and near_ema20 and (close <= candle_open or "shooting_star" in patterns)):
            out.append({"setup": "pullback", "side": "short", "base": 55,
                        "why": "Shallow bounce inside a downtrend"})

    # 5) Liquidity sweep / stop-hunt reversal
    if high is not None and low is not None and don_low:
        body = abs(close - candle_open)
        lower_wick = min(close, candle_open) - low
        upper_wick = high - max(close, candle_open)
        if low < don_low and close > don_low and lower_wick > max(body * 1.2, atr * 0.25):
            out.append({"setup": "liquidity_sweep", "side": "long", "base": 55,
                        "why": "Swept the prior low and reclaimed it"})
        if high > (don_up or high) and close < (don_up or close) and upper_wick > max(body * 1.2, atr * 0.25):
            out.append({"setup": "liquidity_sweep", "side": "short", "base": 55,
                        "why": "Swept the prior high and rejected it"})

    # 6) Range fade at statistical extremes
    if regime in ("range", "compression") and adx < 20:
        if bb_low and close <= bb_low and rsi <= 32:
            out.append({"setup": "range_fade", "side": "long", "base": 50,
                        "why": "Lower Bollinger extreme in a quiet range"})
        if bb_up and close >= bb_up and rsi >= 68:
            out.append({"setup": "range_fade", "side": "short", "base": 50,
                        "why": "Upper Bollinger extreme in a quiet range"})

    # Remove obvious chasing: never buy far above the upper band in a burst.
    filtered = []
    for cand in out:
        if cand["side"] == "long" and bb_up and close > bb_up + atr * 1.6 and cand["setup"] != "range_fade":
            continue
        if cand["side"] == "short" and bb_low and close < bb_low - atr * 1.6 and cand["setup"] != "range_fade":
            continue
        filtered.append(cand)
    return filtered


def expectancy(price: float, stop: float, tp1: float, tp2: float, direction: int,
               win_probability: float, round_trip_bps: float, funding_over_hold: float
               ) -> tuple[float, float, float, float]:
    """Binary model estimate with half the winning position at each target."""
    risk = direction * (price - stop)
    if risk <= 0 or direction * (tp1 - price) <= 0 or direction * (tp2 - tp1) <= 0:
        raise ValueError("Price is outside the planned stop and targets")
    winning_r = direction * ((tp1 + tp2) / 2 - price) / risk
    gross = win_probability * winning_r - (1 - win_probability)
    cost = round_trip_bps * price / (10_000 * risk)
    carry = direction * funding_over_hold * price / risk
    return gross, cost, carry, gross - cost - carry


def build_opportunities(
    symbol_key: str,
    analyses: dict[str, dict[str, Any]],
    market: dict[str, Any],
    settings: dict[str, Any],
    strategies: dict[str, dict[str, Any]],
    regime_perf: dict[str, dict[str, Any]],
    session_perf: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    equity = float(settings.get("_equity", 10_000))
    risk_pct = float(settings.get("risk_pct", 0.75))
    min_score = float(settings.get("min_score", 64))
    leverage_cap = float(settings.get("leverage_cap", 5))
    fee_bps = float(settings.get("fee_bps", 5))
    slip_bps = float(settings.get("slippage_bps", 2))
    max_spread = float(settings.get("max_spread_bps", 12))
    min_depth = float(settings.get("min_depth_usd", 20_000))
    spread_bps = float(market.get("spread_bps") or 0)
    depth_usd = float(market.get("depth_usd") or 0)
    data_quality = market.get("data_quality") or {}
    dq_score = float(data_quality.get("score", 0))
    dq_ok = dq_score >= 55
    session = market.get("session") or sessions.context()
    session_perf = session_perf or {}
    funding = float(market.get("funding") or 0.0)
    funding_interval = max(1.0, float(market.get("funding_interval_h") or 8.0))
    funding_pctile = market.get("funding_percentile")
    macro_score = market.get("macro_score")
    premium_bps = market.get("paxg_premium_bps")
    meta = config.SYMBOLS[symbol_key]
    now = datetime.now(timezone.utc)
    opps: list[dict[str, Any]] = []

    for tf, analysis in analyses.items():
        if tf not in config.SCAN_TIMEFRAMES:
            continue
        ind = analysis["indicators"]
        price = float(market.get("price") or analysis["price"])
        atr = float(ind.get("atr") or price * 0.005)
        atr = max(atr, price * 0.0004)
        vol_z = float(ind.get("vol_z") or 0.0)
        adx = float(ind.get("adx") or 0.0)
        rsi = float(ind.get("rsi", 50.0))
        atr_pctile = ind.get("atr_percentile")
        other_scores = [a["score"] for k, a in analyses.items() if k != tf and k in config.SCAN_TIMEFRAMES]
        multi = sum(other_scores) / len(other_scores) if other_scores else 0.0
        hold_h = float(config.TIMEFRAMES[tf]["max_hold_h"])
        model = config.RISK_MODEL.get(tf) or {}
        stop_atr = float(model.get("stop_atr", 1.0))
        tp1_r = float(model.get("tp1_r", 1.0))
        tp2_r = float(model.get("tp2_r", 2.0))
        trail_atr = float(model.get("trail_atr", 1.4))

        for cand in _detect(analysis, tf):
            setup = cand["setup"]
            side = cand["side"]
            direction = 1 if side == "long" else -1
            key = f"{setup}@{tf}"
            stats = strategies.get(key) or {}
            trades_n = int(stats.get("trades", 0) or 0)
            weight = learning.weight_for(strategies, key)
            cal_row = calibration.cell(symbol_key, tf, setup, side)
            if trades_n:
                win_rate = float(stats.get("win_rate") or (int(stats.get("wins", 0)) / trades_n * 100))
            else:
                win_rate = 50.0

            score = float(cand["base"])
            score += clamp(analysis["trend_score"] * direction * 0.13, -13, 13)
            score += clamp(analysis["momentum_score"] * direction * 0.07, -7, 7)
            score += clamp(analysis["flow_score"] * direction * 0.07, -7, 7)
            score += clamp(analysis["structure_score"] * direction * 0.05, -5, 5)
            score += clamp(analysis["derivatives_score"] * direction * 0.05, -5, 5)
            score += clamp(multi * direction * 0.08, -8, 8)
            score += clamp((vol_z - 0.8) * 4.0, 0, 7)
            score += clamp((adx - 18) * 0.3, 0, 6)
            if setup == "breakout" and vol_z < 1.2:
                score -= 5
            if setup == "range_fade":
                score -= clamp(abs(analysis["trend_score"]) * 0.05, 0, 5)
            if direction > 0 and ("bullish_engulfing" in (ind.get("patterns") or []) or "hammer" in (ind.get("patterns") or [])):
                score += 2
            if direction < 0 and ("bearish_engulfing" in (ind.get("patterns") or []) or "shooting_star" in (ind.get("patterns") or [])):
                score += 2
            score += clamp((weight - 1.0) * 10.0, -6, 6)
            if trades_n < 8:
                score += 1.5  # exploration bonus for under-sampled strategies
            score += learning.regime_adjustment(regime_perf, symbol_key, analysis["regime"])
            score += learning.session_adjustment(session_perf, symbol_key, session["session"])
            score += sessions.score_adjustment(session, symbol_key, setup)
            score += calibration.score_adjustment(cal_row)
            score -= clamp((spread_bps - 3.0) * 0.5, 0, 8)
            score = clamp(score, 5, 96)

            # Trade plan ---------------------------------------------------
            plan_spread = max(spread_bps, 1.0 if symbol_key == "BTC" else 2.0)
            round_trip_bps = 2 * fee_bps + 2 * slip_bps + plan_spread
            buffer = config.minimum_stop(price, atr * stop_atr, round_trip_bps)
            if side == "long":
                stop = price - buffer
                swing = analysis["levels"].get("support")
                if swing and swing < price and (price - swing) < buffer * 1.6:
                    stop = min(stop, swing - atr * 0.12)
                risk_per_unit = max(price - stop, price * 0.0005)
                tp1 = price + risk_per_unit * (0.9 if setup == "range_fade" else tp1_r)
                tp2 = price + risk_per_unit * (1.5 if setup == "range_fade" else tp2_r)
            else:
                stop = price + buffer
                swing = analysis["levels"].get("resistance")
                if swing and swing > price and (swing - price) < buffer * 1.6:
                    stop = max(stop, swing + atr * 0.12)
                risk_per_unit = max(stop - price, price * 0.0005)
                tp1 = price - risk_per_unit * (0.9 if setup == "range_fade" else tp1_r)
                tp2 = price - risk_per_unit * (1.5 if setup == "range_fade" else tp2_r)

            # Volatility / liquidity / data-quality sizing.
            size_mult = sessions.size_multiplier(session, symbol_key, atr_pctile)
            if depth_usd and depth_usd < 50_000:
                size_mult *= 0.75
            if depth_usd and depth_usd < 20_000:
                size_mult *= 0.7
            if dq_score < 70:
                size_mult *= 0.8
            size_mult *= calibration.size_multiplier(cal_row)
            size_mult = clamp(size_mult, 0.3, 1.1)

            risk_usd = equity * risk_pct / 100.0 * size_mult
            qty = risk_usd / risk_per_unit if risk_per_unit > 0 else 0.0
            notional = qty * price
            max_notional = equity * leverage_cap
            if notional > max_notional and price > 0:
                qty = max_notional / price
                risk_usd = qty * risk_per_unit
                notional = qty * price
            qty = round(qty, 6)
            risk_usd = round(qty * risk_per_unit, 2)
            notional = round(qty * price, 2)
            rr = round(abs(tp2 - price) / risk_per_unit, 2) if risk_per_unit else 0.0

            model_prob = clamp(
                0.30 + score / 100 * 0.38 + (win_rate / 100 - 0.5) * 0.18,
                0.35,
                0.72,
            )
            win_prob = calibration.blend_probability(cal_row, model_prob)
            ev_r, cost_r, funding_drag_r, ev_r_net = expectancy(
                price, stop, tp1, tp2, direction, win_prob,
                round_trip_bps,
                funding * hold_h / funding_interval,
            )
            ev_r_net = calibration.blend_net_expectancy(cal_row, ev_r_net)

            blockers: list[str] = []
            if cost_r > config.MAX_COST_R + 1e-8:
                blockers.append("execution cost")
            evidence = None
            if tf == "4h":
                evidence = calibration.load().get("validation", {}).get(f"{symbol_key}|{tf}|{setup}|{side}", {})
                if setup != "pullback" or not evidence.get("qualified"):
                    blockers.append("4h validation")
            if score < min_score:
                blockers.append("score")
            if ev_r_net < 0.05:
                blockers.append("net EV")
            if market.get("spread_bps") is None or spread_bps < 0 or spread_bps > max_spread:
                blockers.append("spread")
            if depth_usd < min_depth:
                blockers.append("depth")
            if not dq_ok:
                blockers.append("data quality")
            if calibration.blocks(cal_row):
                blockers.append("empirical edge")
            if symbol_key == "GOLD" and not session.get("cme_gold_open") and score < min_score + 6:
                blockers.append("COMEX closed")
            if symbol_key == "GOLD" and macro_score is not None:
                macro_veto = (
                    side == "long" and macro_score <= -80 and score < min_score + 8
                ) or (
                    side == "short" and macro_score >= 80 and score < min_score + 8
                )
                if macro_veto:
                    blockers.append("macro veto")
            actionable = not blockers
            paper_trial = blockers == ["4h validation"] and not evidence

            confidence = clamp(score * 0.55 + analysis["confidence"] * 0.45, 15, 96)
            bucket = int(analysis["candle_time"] // config.TIMEFRAMES[tf]["seconds"])
            sid = hashlib.sha1(f"{symbol_key}|{tf}|{setup}|{side}|{bucket}".encode()).hexdigest()[:12]
            valid_min = int(config.TIMEFRAMES[tf]["valid_min"])

            funding_label = (
                "funding negligible" if abs(funding_drag_r) < 0.005
                else f"funding cost {funding_drag_r:.2f}R" if funding_drag_r > 0
                else f"funding credit {-funding_drag_r:.2f}R"
            )
            reasons = [
                cand["why"],
                f"{tf} trend {analysis['trend_score']:+.0f} · flow {analysis['flow_score']:+.0f} · ADX {adx:.0f}",
                f"Volume {vol_z:+.1f}σ · RSI {rsi:.0f} · {analysis['regime'].replace('_', ' ')}",
                f"{session['session_label']} · {session['liquidity']} liquidity",
                f"Net EV {ev_r_net:+.2f}R after costs (fees/slippage/spread {cost_r:.2f}R, {funding_label})"
                + (" · empirical blend" if cal_row else ""),
            ]
            if funding_pctile is not None:
                reasons.append(f"Funding {funding_pctile:.0f}th percentile · {funding_interval:.0f}h interval")
            if cal_row:
                table = calibration.load()
                window = table.get("windows", {}).get(tf, table.get("window_days"))
                reasons.append(
                    f"Empirical {window or 'historical'}-day replay: {int(cal_row.get('n') or 0)} trades, "
                    f"{float(cal_row.get('win_rate') or 0):.0f}% win, "
                    f"{float(cal_row.get('net_expectancy_r') or 0):+.2f}R net "
                    f"(edge low {float(cal_row.get('edge_low_r') or 0):+.2f}R)"
                )
            if macro_score is not None and symbol_key == "GOLD":
                reasons.append(f"Gold macro {macro_score:+.0f}/100")
            if premium_bps is not None:
                reasons.append(f"PAXG {premium_bps:+.0f} bps vs spot")
            if trades_n:
                reasons.append(f"Learned edge {weight:.2f}× across {trades_n} closed trades ({win_rate:.0f}% win)")
            else:
                reasons.append("New setup — small exploratory size until the model has samples")
            reasons.append(f"Est. win {win_prob * 100:.0f}% · gross EV {ev_r:+.2f}R (model estimate, not a guarantee)")

            warnings = list(analysis.get("risks", []))[:3]
            if session["liquidity"] == "low":
                warnings.append("Low-liquidity session — expect wider fills")
            if depth_usd < min_depth:
                warnings.append(f"Book depth ${depth_usd:,.0f} is below the ${min_depth:,.0f} minimum")
            if not dq_ok:
                warnings.append("Data quality below the execution threshold")
            if paper_trial:
                warnings.append("Paper trial only: four-hour validation is missing")
            elif blockers:
                warnings.append("Not actionable: " + ", ".join(blockers))

            opps.append(
                {
                    "id": sid,
                    "symbol": symbol_key,
                    "label": meta["label"],
                    "glyph": meta["glyph"],
                    "accent": meta["accent"],
                    "side": side,
                    "timeframe": tf,
                    "setup": setup,
                    "setup_label": SETUP_LABELS.get(setup, setup.replace("_", " ").title()),
                    "strategy": key,
                    "score": round(score, 1),
                    "confidence": round(confidence, 1),
                    "entry": _tick(price),
                    "stop": _tick(stop),
                    "tp1": _tick(tp1),
                    "tp2": _tick(tp2),
                    "rr": rr,
                    "trail_atr_mult": trail_atr,
                    "qty": qty,
                    "risk_usd": risk_usd,
                    "notional": notional,
                    "risk_pct": round(risk_usd / equity * 100, 2) if equity else 0.0,
                    "size_mult": round(size_mult, 3),
                    "win_prob": round(win_prob * 100, 1),
                    "ev_r": round(ev_r, 2),
                    "ev_r_net": round(ev_r_net, 2),
                    "cost_r": round(cost_r, 3),
                    "funding_drag_r": round(funding_drag_r, 3),
                    "weight": round(weight, 3),
                    "samples": trades_n,
                    "regime": analysis["regime"],
                    "sentiment": analysis["score"],
                    "confidence_read": analysis["label"],
                    "spread_bps": round(spread_bps, 2),
                    "depth_usd": round(depth_usd, 2),
                    "data_quality": round(dq_score, 1),
                    "data_quality_ok": dq_ok,
                    "session": session["session"],
                    "session_label": session["session_label"],
                    "liquidity": session["liquidity"],
                    "weekend": session["weekend"],
                    "cme_gold_open": session["cme_gold_open"],
                    "funding_percentile": funding_pctile,
                    "funding_interval_h": funding_interval,
                    "macro_score": macro_score,
                    "paxg_premium_bps": premium_bps,
                    "basis_bps": market.get("basis_bps"),
                    "reasons": reasons[:10],
                    "warnings": warnings[:5],
                    "blockers": blockers,
                    "actionable": bool(actionable),
                    "paper_trial": paper_trial,
                    "valid_until": (now + timedelta(minutes=valid_min)).isoformat(timespec="seconds"),
                    "created_at": now.isoformat(timespec="seconds"),
                    "features": {
                        "trend": analysis["trend_score"],
                        "momentum": analysis["momentum_score"],
                        "flow": analysis["flow_score"],
                        "structure": analysis["structure_score"],
                        "derivatives": analysis["derivatives_score"],
                        "multi_tf": round(multi, 1),
                        "vol_z": vol_z,
                        "adx": adx,
                        "rsi": rsi,
                        "atr_percentile": atr_pctile,
                        "regime": analysis["regime"],
                        "session": session["session"],
                        "liquidity": session["liquidity"],
                        "funding_percentile": funding_pctile,
                        "funding_interval_h": funding_interval,
                        "oi_change_24h_pct": market.get("oi_change_24h_pct"),
                        "macro_score": macro_score,
                        "paxg_premium_bps": premium_bps,
                        "cost_r": round(cost_r, 3),
                        "funding_drag_r": round(funding_drag_r, 3),
                        "ev_r_net": round(ev_r_net, 2),
                        "size_mult": round(size_mult, 3),
                        "weight": weight,
                        "win_rate": win_rate,
                    },
                }
            )

    # One best idea per (timeframe, direction) to keep the board actionable.
    def priority(opp: dict[str, Any]) -> tuple[bool, bool, float]:
        return opp["actionable"], opp["paper_trial"], opp["score"]

    best: dict[tuple[str, str], dict[str, Any]] = {}
    for opp in opps:
        k = (opp["timeframe"], opp["side"])
        if k not in best or priority(opp) > priority(best[k]):
            best[k] = opp
    ranked = sorted(best.values(), key=priority, reverse=True)[:10]
    for i, opp in enumerate(ranked, 1):
        opp["rank"] = i
    return ranked
