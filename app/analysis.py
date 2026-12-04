from __future__ import annotations

import math
from typing import Any

import numpy as np

from . import indicators as ta, sessions


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _sign(value: float | None) -> int:
    if value is None:
        return 0
    return 1 if value > 0 else -1 if value < 0 else 0


def _fmt_price(value: float | None) -> str:
    if value is None:
        return "—"
    if value >= 1000:
        return f"{value:,.0f}"
    if value >= 10:
        return f"{value:,.2f}"
    return f"{value:,.4f}"


def _label(score: float) -> str:
    if score >= 55:
        return "Strong Bullish"
    if score >= 20:
        return "Bullish"
    if score <= -55:
        return "Strong Bearish"
    if score <= -20:
        return "Bearish"
    return "Neutral"


def _bias_word(score: float) -> str:
    if score >= 20:
        return "buyers control the tape"
    if score <= -20:
        return "sellers control the tape"
    return "neither side has control"


def _regime(ind: dict[str, Any], trend: float) -> str:
    adx = ind.get("adx") or 0
    width_pct = ind.get("bb_width_percentile")
    atr_pctile = ind.get("atr_percentile")
    if adx >= 22 and abs(trend) >= 22:
        return "trend_up" if trend > 0 else "trend_down"
    if atr_pctile is not None and atr_pctile >= 82:
        return "volatile"
    if width_pct is not None and width_pct <= 25 and adx < 20:
        return "compression"
    return "range"


def _volatility_state(ind: dict[str, Any]) -> str:
    pct = ind.get("atr_percentile")
    if pct is None:
        return "normal"
    if pct >= 75:
        return "expanded"
    if pct <= 25:
        return "compressed"
    return "normal"


def analyze_timeframe(
    symbol_key: str,
    timeframe: str,
    candles: list[dict[str, Any]],
    market: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if len(candles) < 60:
        raise ValueError(f"need at least 60 candles, got {len(candles)}")

    ind = ta.compute_all(candles)
    price = ind["price"]
    atr = ind["atr"] or price * 0.005
    atr = max(atr, price * 0.0004)
    rsi = ind["rsi"]
    adx = ind["adx"] or 0.0
    ema20, ema50, ema200 = ind["ema20"], ind["ema50"], ind["ema200"]
    vwap = ind["vwap"]
    close = ind["close"]
    open_ = ind["open"]
    vol_z = ind["vol_z"] or 0.0
    market = market or {}
    session = market.get("session") or sessions.context()

    # ------------------------------------------------------------------
    # Component 1: trend (30%)
    # ------------------------------------------------------------------
    trend = 0.0
    trend_notes: list[str] = []
    if ema20:
        trend += 18 if price > ema20 else -18
    if ema50:
        trend += 16 if price > ema50 else -16
    if ema200:
        trend += 12 if price > ema200 else -12
    if ema20 and ema50 and ema200:
        if ema20 > ema50 > ema200:
            trend += 24
            trend_notes.append("EMA stack aligned bullish")
        elif ema20 < ema50 < ema200:
            trend -= 24
            trend_notes.append("EMA stack aligned bearish")
        else:
            trend_notes.append("EMA stack mixed")
    slope = ind.get("ema20_slope")
    if slope is not None:
        trend += clamp(slope * 9, -14, 14)
    if adx >= 18:
        direction = 1 if (ind.get("di_plus") or 0) >= (ind.get("di_minus") or 0) else -1
        trend += direction * min(12.0, adx * 0.34)
    structure = ind.get("structure")
    if structure == "bullish_structure":
        trend += 8
    elif structure == "bearish_structure":
        trend -= 8
    if vwap:
        trend += 6 if price > vwap else -6
    trend = clamp(trend, -100, 100)

    # ------------------------------------------------------------------
    # Component 2: momentum (24%)
    # ------------------------------------------------------------------
    momentum = (rsi - 50.0) / 50.0 * 38.0
    hist = ind.get("macd_hist")
    if hist is not None:
        momentum += clamp(hist / atr * 30.0, -24, 24)
    stoch = ind.get("stoch_k", 50.0)
    momentum += (stoch - 50.0) / 50.0 * 12.0
    roc3 = ind.get("roc3") or 0.0
    atr_pct = ind.get("atr_pct") or 0.5
    momentum += clamp(roc3 / max(atr_pct, 0.05) * 10.0, -18, 18)
    momentum = clamp(momentum, -100, 100)

    # ------------------------------------------------------------------
    # Component 3: flow (18%)
    # ------------------------------------------------------------------
    flow = 0.0
    candle_dir = 1 if close >= open_ else -1
    flow += clamp(vol_z * 13.0 * candle_dir, -24, 24)
    obv_slope = ind.get("obv_slope")
    if obv_slope is not None:
        flow += clamp(obv_slope * 0.9, -18, 18)
    taker = market.get("taker_buy_ratio")
    if taker is not None:
        flow += clamp((taker - 0.5) * 130.0, -22, 22)
    imbalance = market.get("book_imbalance")
    if imbalance is not None:
        flow += clamp((imbalance - 0.5) * 110.0, -18, 18)
    flow = clamp(flow, -100, 100)

    # ------------------------------------------------------------------
    # Component 4: structure / levels (11%)
    # ------------------------------------------------------------------
    structure_score = 0.0
    support, resistance = ind.get("support"), ind.get("resistance")
    if support and price - support <= atr * 0.9:
        structure_score += 16
    if resistance and resistance - price <= atr * 0.9:
        structure_score -= 16
    if ind.get("donchian_up") and close > ind["donchian_up"]:
        structure_score += 22
    if ind.get("donchian_low") and close < ind["donchian_low"]:
        structure_score -= 22
    patterns = ind.get("patterns") or []
    if "bullish_engulfing" in patterns or "hammer" in patterns:
        structure_score += 14
    if "bearish_engulfing" in patterns or "shooting_star" in patterns:
        structure_score -= 14
    if structure == "expansion":
        structure_score += 4 * _sign(trend)
    structure_score = clamp(structure_score, -100, 100)

    # ------------------------------------------------------------------
    # Component 5: derivatives (12%)
    # ------------------------------------------------------------------
    derivatives = 0.0
    funding = market.get("funding")
    funding_pctile = market.get("funding_percentile")
    funding_z = market.get("funding_z")
    if funding is not None:
        derivatives -= clamp(funding / 0.0003 * 12.0, -14, 14)
    if funding_pctile is not None:
        # Contrarian: a rate in the top decile of its own history is crowded.
        derivatives -= clamp((float(funding_pctile) - 50.0) / 50.0 * 12.0, -12, 12)
    if funding_z is not None:
        derivatives -= clamp(float(funding_z) * 4.0, -8, 8)

    oi_change = market.get("oi_change_24h_pct")
    if oi_change is None:
        oi_change = market.get("oi_change_pct")
    price_change = ind.get("roc10") or 0.0
    oi_confirm = False
    if oi_change is not None:
        direction = _sign(price_change)
        oi_confirm = direction != 0 and float(oi_change) > 0
        # Price and OI rising together = new positioning; falling OI = unwind.
        oi_bias = direction * clamp(abs(float(oi_change)) * 1.1, 0, 12) if oi_confirm else direction * clamp(abs(float(oi_change)) * 0.35, 0, 4)
        derivatives += oi_bias

    ls_ratio = market.get("long_short_ratio")
    ls_pctile = market.get("ls_percentile")
    if ls_pctile is not None:
        derivatives -= clamp((float(ls_pctile) - 50.0) / 50.0 * 12.0, -12, 12)
    elif ls_ratio is not None:
        derivatives -= clamp((ls_ratio - 1.4) / 1.2 * 22.0, -22, 22)
    derivatives = clamp(derivatives, -100, 100)

    # ------------------------------------------------------------------
    # Component 6: cross-venue / perp basis (5%)
    # ------------------------------------------------------------------
    basis = market.get("basis_bps")
    if basis is None:
        basis = market.get("delta_basis_bps")
    cross = clamp((basis or 0.0) / 25.0 * 10.0, -10, 10)

    sentiment = clamp(
        trend * 0.30 + momentum * 0.24 + flow * 0.18 + structure_score * 0.11 + derivatives * 0.12 + cross * 0.05,
        -100,
        100,
    )

    # Slow macro overlay. Gold is far more sensitive to real yields and the
    # dollar than BTC, so the tilt is larger for GOLD. The PAXG token premium
    # is a small mean-reversion tilt: a rich token is a worse long.
    macro = market.get("gold_macro") if symbol_key == "GOLD" else market.get("macro")
    macro_score = float(macro.get("score") or 0.0) if macro else 0.0
    premium_bps = market.get("paxg_premium_bps")
    premium_adj = 0.0
    if symbol_key == "GOLD" and premium_bps is not None:
        premium_adj = clamp(-float(premium_bps) / 25.0, -6.0, 6.0)
    macro_adj = macro_score * (0.08 if symbol_key == "GOLD" else 0.02)
    sentiment = clamp(sentiment + macro_adj + premium_adj, -100, 100)

    regime = _regime(ind, trend)
    vol_state = _volatility_state(ind)
    components = [trend, momentum, flow, structure_score, derivatives]
    dispersion = float(np.std(components))
    agreement = clamp(100.0 - dispersion * 1.15, 20, 100)
    sources = market.get("sources") or {}
    data_quality = 100.0
    if not sources.get("binance"):
        data_quality -= 30
    if not sources.get("delta"):
        data_quality -= 5
    if sources.get("binance") and not sources.get("binance_futures"):
        data_quality -= 8
    candle_source = market.get("candle_source")
    if candle_source and candle_source != "binance":
        data_quality -= 12
    candle_age = market.get("candle_age_sec")
    expected_age = {"5m": 300, "15m": 900, "1h": 3600}.get(timeframe, 900)
    if candle_age is not None and float(candle_age) > expected_age * 2.5:
        data_quality -= 15
    perp_basis = market.get("perp_basis_bps")
    if perp_basis is not None and abs(float(perp_basis)) > 50:
        data_quality -= 8
    spread_bps = market.get("spread_bps")
    if spread_bps is not None and float(spread_bps) > 10:
        data_quality -= 6
    data_quality = clamp(data_quality, 20, 100)
    trend_strength = clamp(adx * 2.2, 10, 100)
    spread_penalty = clamp((spread_bps or 0) * 0.8, 0, 14)
    session_penalty = 0.0
    if session.get("liquidity") == "low":
        session_penalty += 5.0
    if session.get("weekend"):
        session_penalty += 3.0
    if symbol_key == "GOLD" and not session.get("cme_gold_open"):
        session_penalty += 4.0
    confidence = clamp(
        agreement * 0.48 + trend_strength * 0.24 + data_quality * 0.28 - spread_penalty - session_penalty,
        15,
        96,
    )

    # ------------------------------------------------------------------
    # Key levels & context
    # ------------------------------------------------------------------
    levels = {
        "support": ind.get("support") or ind.get("bb_low") or price * 0.99,
        "resistance": ind.get("resistance") or ind.get("bb_up") or price * 1.01,
        "vwap": ind.get("vwap"),
        "bb_low": ind.get("bb_low"),
        "bb_up": ind.get("bb_up"),
        "donchian_up": ind.get("donchian_up"),
        "donchian_low": ind.get("donchian_low"),
    }

    drivers: list[str] = []
    if ema20 and ema50:
        if ema20 > ema50:
            drivers.append(f"EMA20 above EMA50 · trend support")
        else:
            drivers.append(f"EMA20 below EMA50 · trend pressure")
    drivers.append(f"RSI {rsi:.1f} · {'overbought' if rsi > 70 else 'oversold' if rsi < 30 else 'balanced'}")
    drivers.append(f"ADX {adx:.1f} · {'trending' if adx >= 22 else 'weak trend'}")
    if vol_z:
        drivers.append(f"Volume {vol_z:+.1f}σ vs 20-bar average")
    if taker is not None:
        drivers.append(f"Taker buy share {taker * 100:.0f}%")
    drivers.append(f"Session {session.get('session_label')} · {session.get('liquidity')} liquidity")
    if funding is not None:
        if funding_pctile is not None:
            drivers.append(f"Funding {funding * 100:+.4f}% · {funding_pctile:.0f}th percentile")
        else:
            drivers.append(f"Funding {funding * 100:+.4f}%")
    if oi_change is not None:
        drivers.append(f"OI 24h {oi_change:+.1f}% · {'confirms' if oi_confirm else 'diverges from'} price")
    if ls_ratio is not None:
        drivers.append(f"Long/short accounts {ls_ratio:.2f}")
    if basis is not None:
        basis_name = "Delta" if market.get("delta_basis_bps") is not None else "Perp"
        drivers.append(f"{basis_name} basis {basis:+.1f} bps")
    if macro:
        macro_driver = (macro.get("drivers") or [""])[0]
        drivers.append(f"{macro.get('label')} · {macro_driver}")
    if premium_bps is not None:
        drivers.append(f"PAXG {premium_bps:+.0f} bps vs spot gold")

    depth_usd = market.get("depth_usd")
    risks: list[str] = []
    if vol_state == "compressed":
        risks.append("Volatility compressed — breakout entries can fail without volume confirmation")
    if vol_state == "expanded":
        risks.append("Volatility expanded — widen stops or reduce size")
    if rsi >= 72:
        risks.append("RSI overbought — chase risk is elevated")
    if rsi <= 28:
        risks.append("RSI oversold — bounce risk is elevated")
    if ls_ratio and ls_ratio >= 2.5:
        risks.append("Crowded long positioning — long squeeze risk")
    if ls_ratio and ls_ratio <= 0.6:
        risks.append("Crowded short positioning — short squeeze risk")
    if funding_pctile is not None and (funding_pctile >= 90 or funding_pctile <= 10):
        risks.append(f"Funding is in the {funding_pctile:.0f}th percentile — leveraged positioning is crowded")
    elif funding is not None and abs(funding) >= 0.0003:
        risks.append("Funding is extreme — leveraged positioning is crowded")
    if oi_change is not None and price_change and float(oi_change) < 0:
        risks.append("Price/OI divergence — the move may be a positioning unwind")
    if session.get("liquidity") == "low":
        risks.append("Low-liquidity session — slippage and false breaks are more likely")
    if symbol_key == "GOLD" and not session.get("cme_gold_open"):
        risks.append("COMEX gold is closed — PAXG price discovery is thinner")
    if depth_usd is not None and float(depth_usd) < 50_000:
        risks.append(f"Thin top-of-book depth (${float(depth_usd):,.0f}) — size down")
    if premium_bps is not None and abs(premium_bps) >= 100:
        risks.append(f"PAXG premium/discount {premium_bps:+.0f} bps — token basis risk")
    if data_quality < 65:
        risks.append("Data quality is degraded — verify feeds before acting")
    if macro and macro_score <= -20 and symbol_key == "GOLD":
        risks.append("Macro backdrop is a headwind for gold")
    if spread_bps and spread_bps > 8:
        risks.append(f"Wide spread ({spread_bps:.1f} bps) — execution cost is elevated")
    if resistance and resistance - price < atr * 0.5:
        risks.append("Price is pressing into resistance")
    if support and price - support < atr * 0.5:
        risks.append("Price is sitting on support — stop placement is tight")

    label = _label(sentiment)
    narrative = (
        f"{symbol_key} is {label.lower()} on the {timeframe} chart ({sentiment:+.0f}/100, "
        f"{confidence:.0f}% confidence). {_bias_word(sentiment).capitalize()}; "
        f"RSI is {rsi:.0f}, ADX {adx:.0f}, and volume is {vol_z:+.1f}σ. "
        f"Session is {session.get('session_label')} with {session.get('liquidity')} liquidity. "
        f"Nearest support {_fmt_price(levels['support'])}, resistance {_fmt_price(levels['resistance'])}."
    )

    return {
        "symbol": symbol_key,
        "timeframe": timeframe,
        "ts": market.get("ts"),
        "candle_time": candles[-1]["t"],
        "price": price,
        "open": ind["open"],
        "high": ind["high"],
        "low": ind["low"],
        "close": ind["close"],
        "change24h": market.get("change24h"),
        "score": round(sentiment, 1),
        "label": label,
        "confidence": round(confidence, 1),
        "regime": regime,
        "volatility": vol_state,
        "trend_score": round(trend, 1),
        "momentum_score": round(momentum, 1),
        "flow_score": round(flow, 1),
        "structure_score": round(structure_score, 1),
        "derivatives_score": round(derivatives, 1),
        "cross_venue_score": round(cross, 1),
        "macro_score": round(macro_score, 1),
        "paxg_premium_bps": premium_bps,
        "data_quality": round(data_quality, 1),
        "session": session,
        "narrative": narrative,
        "drivers": drivers[:7],
        "risks": risks[:5],
        "levels": {k: (round(v, 6) if isinstance(v, (int, float)) else v) for k, v in levels.items()},
        "indicators": {
            "rsi": round(rsi, 2),
            "macd_hist": round(ind.get("macd_hist") or 0.0, 6),
            "atr": round(atr, 6),
            "atr_pct": round(atr_pct, 4),
            "atr_percentile": ind.get("atr_percentile"),
            "adx": round(adx, 2),
            "di_plus": round(ind.get("di_plus") or 0.0, 2),
            "di_minus": round(ind.get("di_minus") or 0.0, 2),
            "ema20": round(ema20, 6) if ema20 else None,
            "ema50": round(ema50, 6) if ema50 else None,
            "ema200": round(ema200, 6) if ema200 else None,
            "vwap": round(vwap, 6) if vwap else None,
            "vol_z": round(vol_z, 2),
            "stoch_k": round(ind.get("stoch_k", 50.0), 2),
            "bb_width": round(ind.get("bb_width") or 0.0, 4),
            "bb_width_percentile": ind.get("bb_width_percentile"),
            "donchian_up": round(ind["donchian_up"], 6) if ind.get("donchian_up") else None,
            "donchian_low": round(ind["donchian_low"], 6) if ind.get("donchian_low") else None,
            "prev_close": round(ind.get("prev_close") or price, 6),
            "prev_vwap": round(ind["prev_vwap"], 6) if ind.get("prev_vwap") else None,
            "prev_donchian_up": round(ind["prev_donchian_up"], 6) if ind.get("prev_donchian_up") else None,
            "prev_donchian_low": round(ind["prev_donchian_low"], 6) if ind.get("prev_donchian_low") else None,
            "bb_up": ind["bb_up"],
            "bb_low": ind["bb_low"],
            "prev_bb_up": round(ind["prev_bb_up"], 6) if ind.get("prev_bb_up") else None,
            "prev_bb_low": round(ind["prev_bb_low"], 6) if ind.get("prev_bb_low") else None,
            "prev_rsi": round(ind.get("prev_rsi", 50.0), 2),
            "roc3": round(ind.get("roc3") or 0.0, 4),
            "roc10": round(ind.get("roc10") or 0.0, 4),
            "structure": ind.get("structure"),
            "patterns": patterns,
            "support": round(support, 6) if support else None,
            "resistance": round(resistance, 6) if resistance else None,
        },
        "components": {
            "trend": round(trend, 1),
            "momentum": round(momentum, 1),
            "flow": round(flow, 1),
            "structure": round(structure_score, 1),
            "derivatives": round(derivatives, 1),
            "cross_venue": round(cross, 1),
            "macro": round(macro_adj, 1),
            "token_premium": round(premium_adj, 1),
        },
        "market": {
            "funding": market.get("funding"),
            "funding_percentile": market.get("funding_percentile"),
            "funding_z": market.get("funding_z"),
            "funding_interval_h": market.get("funding_interval_h"),
            "funding_annualized_pct": market.get("funding_annualized_pct"),
            "oi_change_pct": market.get("oi_change_pct"),
            "oi_change_1h_pct": market.get("oi_change_1h_pct"),
            "oi_change_24h_pct": market.get("oi_change_24h_pct"),
            "oi_percentile": market.get("oi_percentile"),
            "long_short_ratio": market.get("long_short_ratio"),
            "ls_percentile": market.get("ls_percentile"),
            "taker_buy_ratio": market.get("taker_buy_ratio"),
            "book_imbalance": market.get("book_imbalance"),
            "basis_bps": market.get("basis_bps"),
            "perp_basis_bps": market.get("perp_basis_bps"),
            "delta_basis_bps": market.get("delta_basis_bps"),
            "spread_bps": market.get("spread_bps"),
            "depth_usd": market.get("depth_usd"),
            "macro_score": round(macro_score, 1),
            "paxg_premium_bps": premium_bps,
            "session": session.get("session"),
            "liquidity": session.get("liquidity"),
        },
        "sources": sources,
    }


def composite_sentiment(analyses: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Blend timeframe reads into one symbol-level sentiment."""
    from . import config

    total_w = 0.0
    score = 0.0
    confidence = 0.0
    for tf, analysis in analyses.items():
        weight = config.TIMEFRAMES.get(tf, {}).get("weight", 0.0)
        if weight <= 0:
            continue
        score += analysis["score"] * weight
        confidence += analysis["confidence"] * weight
        total_w += weight
    if total_w <= 0:
        return {"score": 0.0, "label": "Neutral", "confidence": 0.0}
    score /= total_w
    confidence /= total_w
    probability = 50.0 + min(25.0, abs(score) * 0.25) * min(1.0, confidence / 70.0)
    direction = "UP" if score > 8 else "DOWN" if score < -8 else "SIDEWAYS"
    return {
        "score": round(clamp(score, -100, 100), 1),
        "label": _label(score),
        "confidence": round(confidence, 1),
        "forecast": direction,
        "forecast_probability": round(probability if direction != "SIDEWAYS" else 50.0, 1),
        "forecast_horizon": "next 24h",
    }
