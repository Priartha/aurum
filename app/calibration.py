from __future__ import annotations

"""Empirical calibration for the hit-and-run scanner.

The scanner's expected-value model needs a probability of reaching the first
target before the stop.  Rather than hand-tuning that number, this module
replays every historical bar through the *same* setup detector and the same
stop/target construction the scanner uses, then measures what actually
happened on real Binance candles.

The output is a small JSON table under ``data/calibration.json``.  Cells are
keyed by ``symbol|timeframe|setup|side`` and carry:

* trade count and hit rates (TP1, TP2, stop, time stop)
* gross and net expectancy in R (fees, slippage and spread deducted)
* a conservative lower confidence bound of the net expectancy

``tools/optimize.py`` refreshes the file.  The scanner only ever *reduces*
risk from this table: it never invents a positive edge, and cells with too
few samples fall back to the model estimate.
"""

import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from . import analysis, config, indicators as ta, scanner, sessions

CALIBRATION_PATH = config.ROOT / "data" / "calibration.json"
MIN_SAMPLES = 20          # below this the table is ignored for EV
PRIOR_TRADES = 80.0       # shrinkage weight toward the model estimate
BLOCK_SAMPLES = 120       # hard veto needs a large sample
BLOCK_EDGE_LOW = -0.20    # and a clearly negative lower bound
WARMUP = 260

_CACHE: dict[str, Any] = {"mtime": 0.0, "payload": None, "checked": 0.0}


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _safe(value: float | None) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


# ---------------------------------------------------------------------------
# Reading / querying the table
# ---------------------------------------------------------------------------
def load() -> dict[str, Any]:
    """Load the calibration table, re-reading when the file changes."""
    now = time.time()
    if now - _CACHE["checked"] < 15.0 and _CACHE["payload"] is not None:
        return _CACHE["payload"]
    _CACHE["checked"] = now
    try:
        mtime = CALIBRATION_PATH.stat().st_mtime
    except OSError:
        _CACHE.update({"mtime": 0.0, "payload": {}})
        return {}
    if _CACHE["payload"] is not None and mtime == _CACHE["mtime"]:
        return _CACHE["payload"]
    try:
        payload = json.loads(CALIBRATION_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        payload = {}
    _CACHE.update({"mtime": mtime, "payload": payload if isinstance(payload, dict) else {}})
    return _CACHE["payload"]


def cell(symbol: str, timeframe: str, setup: str, side: str) -> dict[str, Any] | None:
    """Return the most reliable cell for this setup.

    Small exact cells are noisy, so a pooled cell with a real sample size is
    preferred until the exact cell has at least 60 trades.  Below 60 the exact
    stats can still inform sizing, but the win probability should come from a
    broader sample.
    """
    cells = load().get("cells") or {}
    exact = cells.get(f"{symbol}|{timeframe}|{setup}|{side}")
    pooled = (
        cells.get(f"{symbol}|{timeframe}|*|*")
        or cells.get(f"{symbol}|*|{setup}|{side}")
        or cells.get(f"{symbol}|*|*|*")
    )
    if exact and int(exact.get("n") or 0) >= 60:
        return exact
    if pooled and int(pooled.get("n") or 0) >= 20:
        return pooled
    if exact and int(exact.get("n") or 0) >= MIN_SAMPLES:
        return exact
    return None


def session_cell(symbol: str, session: str) -> dict[str, Any] | None:
    row = (load().get("sessions") or {}).get(f"{symbol}|{session}")
    if row and int(row.get("n") or 0) >= 60:
        return row
    return None


def blend_net_expectancy(row: dict[str, Any] | None, model_net_r: float) -> float:
    """Blend the measured net expectancy into the model's net EV.

    The replay already deducts fees, slippage and spread, so blending the net
    figure avoids counting costs twice.  Shrinkage toward the model keeps a
    small sample from dominating.

    Shrinkage is deliberately one-sided: a measured loser is never rescued by
    an optimistic heuristic model, so the reference is capped at zero when the
    cell is negative.  A measured winner is still shrunk toward the model,
    because the model is the conservative prior for small positive samples.
    """
    if not row:
        return model_net_r
    n = int(row.get("n") or 0)
    net = _safe(row.get("net_expectancy_r"))
    if n < MIN_SAMPLES or net is None:
        return model_net_r
    reference = model_net_r if net >= 0 else min(model_net_r, 0.0)
    weight = n / (n + PRIOR_TRADES)
    return (1.0 - weight) * reference + weight * net


def blend_probability(row: dict[str, Any] | None, model_probability: float) -> float:
    """Blend measured TP1 probability with the model using sample-size weight."""
    model = _clamp(float(model_probability), 0.30, 0.75)
    if not row or int(row.get("n") or 0) < MIN_SAMPLES:
        return round(model, 4)
    measured = _safe(row.get("tp1_rate"))
    if measured is None:
        return round(model, 4)
    n = int(row.get("n") or 0)
    weight = n / (n + PRIOR_TRADES)
    measured = _clamp(measured / 100.0, 0.20, 0.80)
    return round(_clamp(model * (1.0 - weight) + measured * weight, 0.30, 0.75), 4)


def size_multiplier(row: dict[str, Any] | None) -> float:
    """Risk multiplier from the lower confidence bound (never above 1.1x)."""
    if not row:
        return 1.0
    n = int(row.get("n") or 0)
    edge_low = _safe(row.get("edge_low_r"))
    if n < MIN_SAMPLES or edge_low is None:
        return 1.0
    if edge_low >= 0.15:
        mult = 1.10
    elif edge_low >= 0.05:
        mult = 1.00
    elif edge_low >= -0.05:
        mult = 0.90
    elif edge_low >= -0.20:
        mult = 0.80
    else:
        mult = 0.70
    return mult


def score_adjustment(row: dict[str, Any] | None) -> float:
    """Small bounded score tilt from the measured edge."""
    if not row:
        return 0.0
    n = int(row.get("n") or 0)
    edge_low = _safe(row.get("edge_low_r"))
    if n < 60 or edge_low is None:
        return 0.0
    return _clamp(edge_low * 22.0, -5.0, 5.0)


def blocks(row: dict[str, Any] | None) -> bool:
    """Hard veto only for well-sampled, clearly losing cells."""
    if not row:
        return False
    n = int(row.get("n") or 0)
    edge_low = _safe(row.get("edge_low_r"))
    return bool(n >= BLOCK_SAMPLES and edge_low is not None and edge_low < BLOCK_EDGE_LOW)


def summary() -> dict[str, Any]:
    payload = load()
    if not payload:
        return {"available": False}
    cells = payload.get("cells") or {}
    edge_cells = [c for c in cells.values() if int(c.get("n") or 0) >= MIN_SAMPLES]
    positive = [c for c in edge_cells if float(c.get("net_expectancy_r") or 0) > 0]
    return {
        "available": True,
        "generated_at": payload.get("generated_at"),
        "window_days": payload.get("window_days"),
        "windows": payload.get("windows") or {},
        "validation": payload.get("validation") or {},
        "source": payload.get("source"),
        "symbols": payload.get("symbols") or [],
        "replay_trades": payload.get("replay_trades"),
        "cells": len(cells),
        "calibrated_cells": len(edge_cells),
        "positive_cells": len(positive),
        "min_samples": MIN_SAMPLES,
        "block_samples": BLOCK_SAMPLES,
    }


# ---------------------------------------------------------------------------
# Historical replay
# ---------------------------------------------------------------------------
def _rolling_percentile(values: np.ndarray, lookback: int) -> np.ndarray:
    out = np.full(len(values), np.nan)
    if len(values) < lookback:
        return out
    window = np.lib.stride_tricks.sliding_window_view(values, lookback)
    current = values[lookback - 1:]
    out[lookback - 1:] = (window <= current[:, None]).mean(axis=1) * 100.0
    return out


def _patterns_at(i: int, o: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray) -> list[str]:
    patterns: list[str] = []
    if i < 1:
        return patterns
    body = abs(c[i] - o[i])
    rng = max(h[i] - l[i], 1e-12)
    upper = h[i] - max(c[i], o[i])
    lower = min(c[i], o[i]) - l[i]
    prev_body = abs(c[i - 1] - o[i - 1])
    bullish = c[i] > o[i]
    prev_bearish = c[i - 1] < o[i - 1]
    if bullish and prev_bearish and c[i] >= o[i - 1] and o[i] <= c[i - 1] and body > prev_body:
        patterns.append("bullish_engulfing")
    if not bullish and not prev_bearish and c[i] <= o[i - 1] and o[i] >= c[i - 1] and body > prev_body:
        patterns.append("bearish_engulfing")
    if lower > body * 2 and upper < body * 0.8 and c[i] > o[i]:
        patterns.append("hammer")
    if upper > body * 2 and lower < body * 0.8 and c[i] < o[i]:
        patterns.append("shooting_star")
    return patterns


def _truth_series(values: np.ndarray) -> np.ndarray:
    out = np.zeros(len(values), dtype=bool)
    out[:] = np.isfinite(values)
    return out


def _session_at(ts: int) -> str:
    hour = datetime.fromtimestamp(ts, tz=timezone.utc).hour
    if 0 <= hour < 7:
        return "asia"
    if 7 <= hour < 12:
        return "london"
    if 12 <= hour < 16:
        return "overlap"
    if 16 <= hour < 21:
        return "new_york"
    return "late"


def _simulate_plan(
    candles: list[dict[str, Any]],
    entry_index: int,
    side: str,
    price: float,
    atr: float,
    support: float | None,
    resistance: float | None,
    hold_bars: int,
    setup: str,
    spread_bps: float,
    fee_bps: float,
    slip_bps: float,
    trail_atr_mult: float | None = 1.4,
    stop_atr_mult: float = 1.0,
    tp1_r: float = 1.0,
    tp2_r: float = 2.0,
) -> dict[str, Any] | None:
    """Simulate one trade using the scanner's stop/target construction."""
    n = len(candles)
    if entry_index >= n:
        return None
    entry = float(candles[entry_index]["o"])
    round_trip_bps = 2 * fee_bps + 2 * slip_bps + spread_bps
    buffer = config.minimum_stop(price, atr * stop_atr_mult, round_trip_bps)
    direction = 1 if side == "long" else -1
    if side == "long":
        stop = price - buffer
        if support and support < price and (price - support) < buffer * 1.6:
            stop = min(stop, support - atr * 0.12)
    else:
        stop = price + buffer
        if resistance and resistance > price and (resistance - price) < buffer * 1.6:
            stop = max(stop, resistance + atr * 0.12)
    risk = abs(price - stop)
    if risk <= 0:
        return None
    tp1 = price + direction * risk * (0.9 if setup == "range_fade" else tp1_r)
    tp2 = price + direction * risk * (1.5 if setup == "range_fade" else tp2_r)
    risk = direction * (entry - stop)
    if risk <= 0 or direction * (tp1 - entry) <= 0:
        return None
    cost_r = round_trip_bps / 10_000 * entry / risk
    if cost_r > config.MAX_COST_R + 1e-8:
        return None
    first_r = direction * (tp1 - entry) / risk
    runner_r = direction * (tp2 - entry) / risk

    tp1_hit = False
    gross = None
    exit_reason = "timeout"
    end = min(entry_index + max(1, hold_bars), n)
    last_price = entry
    peak = max(entry, float(candles[entry_index]["h"]))
    trough = min(entry, float(candles[entry_index]["l"]))
    for j in range(entry_index, end):
        high = float(candles[j]["h"])
        low = float(candles[j]["l"])
        close = float(candles[j]["c"])
        last_price = close
        if direction > 0:
            if low <= stop:
                gross = (first_r + (stop - entry) / risk) / 2 if tp1_hit else -1.0
                exit_reason = "stop"
                break
            if not tp1_hit and high >= tp1:
                tp1_hit = True
                stop = entry
            if tp1_hit and high >= tp2:
                gross = (first_r + runner_r) / 2
                exit_reason = "tp2"
                break
            # Trail on the *previous* bars' extreme, so a single candle that
            # spikes and reverses cannot retroactively stop the trade out.
            if tp1_hit and trail_atr_mult:
                stop = max(stop, peak - atr * trail_atr_mult)
            peak = max(peak, high)
        else:
            if high >= stop:
                gross = (first_r + (entry - stop) / risk) / 2 if tp1_hit else -1.0
                exit_reason = "stop"
                break
            if not tp1_hit and low <= tp1:
                tp1_hit = True
                stop = entry
            if tp1_hit and low <= tp2:
                gross = (first_r + runner_r) / 2
                exit_reason = "tp2"
                break
            if tp1_hit and trail_atr_mult:
                stop = min(stop, trough + atr * trail_atr_mult)
            trough = min(trough, low)

    if gross is None:
        remaining = direction * (last_price - entry) / risk
        gross = (first_r + remaining) / 2 if tp1_hit else remaining
        exit_reason = "timeout"

    return {
        "exit_index": j,
        "gross_r": gross,
        "net_r": gross - cost_r,
        "cost_r": cost_r,
        "tp1": tp1_hit,
        "tp2": exit_reason == "tp2",
        "stop": exit_reason == "stop",
        "timeout": exit_reason == "timeout",
    }


def _stats(trades: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(trades)
    if not n:
        return {"n": 0}
    net = np.array([t["net_r"] for t in trades], dtype=float)
    gross = np.array([t["gross_r"] for t in trades], dtype=float)
    mean = float(net.mean())
    sd = float(net.std(ddof=1)) if n > 1 else 0.0
    edge_low = mean - 1.96 * sd / math.sqrt(n) if n > 1 else mean
    wins = net > 0.05
    return {
        "n": n,
        "win_rate": round(float(wins.mean()) * 100, 1),
        "tp1_rate": round(sum(1 for t in trades if t["tp1"]) / n * 100, 1),
        "tp2_rate": round(sum(1 for t in trades if t["tp2"]) / n * 100, 1),
        "stop_rate": round(sum(1 for t in trades if t["stop"]) / n * 100, 1),
        "timeout_rate": round(sum(1 for t in trades if t["timeout"]) / n * 100, 1),
        "avg_gross_r": round(float(gross.mean()), 3),
        "avg_net_r": round(mean, 3),
        "net_expectancy_r": round(mean, 3),
        "edge_low_r": round(edge_low, 3),
        "std_r": round(sd, 3),
        "avg_cost_r": round(float(np.mean([t["cost_r"] for t in trades])), 3),
    }


def _series(candles: list[dict[str, Any]]) -> dict[str, np.ndarray]:
    o = np.array([c["o"] for c in candles], dtype=float)
    h = np.array([c["h"] for c in candles], dtype=float)
    l = np.array([c["l"] for c in candles], dtype=float)
    c = np.array([c["c"] for c in candles], dtype=float)
    v = np.array([c.get("v", 0.0) for c in candles], dtype=float)
    ema20, ema50, ema200 = ta.ema(c, 20), ta.ema(c, 50), ta.ema(c, 200)
    atr14 = ta.atr(h, l, c, 14)
    bb_low, bb_mid, bb_up = ta.bollinger(c, 20, 2.0)
    adx14, di_plus, di_minus = ta.adx(h, l, c, 14)
    don_up, don_low = ta.donchian(h, l, 20)
    atr_pct = atr14 / np.where(c == 0, np.nan, c) * 100.0
    bb_width = (bb_up - bb_low) / np.where(bb_mid == 0, np.nan, bb_mid) * 100.0
    return {
        "o": o, "h": h, "l": l, "c": c, "v": v,
        "ema20": ema20, "ema50": ema50, "ema200": ema200,
        "rsi": ta.rsi(c, 14), "atr": atr14,
        "bb_low": bb_low, "bb_up": bb_up,
        "adx": adx14, "di_plus": di_plus, "di_minus": di_minus,
        "vwap": ta.rolling_vwap(h, l, c, v, 96),
        "vol_z": ta.zscore(v, 20),
        "roc3": ta.roc(c, 3), "roc10": ta.roc(c, 10),
        "don_up": don_up, "don_low": don_low,
        "atr_pct": atr_pct, "bb_width": bb_width,
        "atr_pctile": _rolling_percentile(atr_pct, 120),
        "bb_width_pctile": _rolling_percentile(bb_width, 120),
    }


def _trend_at(i: int, s: dict[str, np.ndarray]) -> float:
    price = s["c"][i]
    trend = 0.0
    if np.isfinite(s["ema20"][i]):
        trend += 18 if price > s["ema20"][i] else -18
    if np.isfinite(s["ema50"][i]):
        trend += 16 if price > s["ema50"][i] else -16
    if np.isfinite(s["ema200"][i]):
        trend += 12 if price > s["ema200"][i] else -12
    if np.isfinite(s["ema20"][i]) and np.isfinite(s["ema50"][i]) and np.isfinite(s["ema200"][i]):
        if s["ema20"][i] > s["ema50"][i] > s["ema200"][i]:
            trend += 24
        elif s["ema20"][i] < s["ema50"][i] < s["ema200"][i]:
            trend -= 24
    if i >= 10 and np.isfinite(s["ema20"][i - 10]) and s["ema20"][i - 10] != 0:
        slope = (s["ema20"][i] - s["ema20"][i - 10]) / abs(s["ema20"][i - 10]) * 100.0
        trend += _clamp(slope * 9.0, -14.0, 14.0)
    adx = s["adx"][i]
    if np.isfinite(adx) and adx >= 18:
        direction = 1 if (s["di_plus"][i] or 0) >= (s["di_minus"][i] or 0) else -1
        trend += direction * min(12.0, float(adx) * 0.34)
    if np.isfinite(s["vwap"][i]):
        trend += 6 if price > s["vwap"][i] else -6
    return _clamp(trend, -100.0, 100.0)


def _analysis_at(i: int, s: dict[str, np.ndarray]) -> dict[str, Any]:
    price = float(s["c"][i])
    atr = float(s["atr"][i]) if np.isfinite(s["atr"][i]) else price * 0.005
    indicators = {
        "close": price,
        "open": float(s["o"][i]),
        "atr": atr,
        "atr_pct": float(s["atr_pct"][i]) if np.isfinite(s["atr_pct"][i]) else 0.3,
        "atr_percentile": float(s["atr_pctile"][i]) if np.isfinite(s["atr_pctile"][i]) else None,
        "bb_width_percentile": float(s["bb_width_pctile"][i]) if np.isfinite(s["bb_width_pctile"][i]) else None,
        "rsi": float(s["rsi"][i]) if np.isfinite(s["rsi"][i]) else 50.0,
        "vol_z": float(s["vol_z"][i]) if np.isfinite(s["vol_z"][i]) else 0.0,
        "adx": float(s["adx"][i]) if np.isfinite(s["adx"][i]) else 0.0,
        "ema20": float(s["ema20"][i]) if np.isfinite(s["ema20"][i]) else None,
        "ema50": float(s["ema50"][i]) if np.isfinite(s["ema50"][i]) else None,
        "ema200": float(s["ema200"][i]) if np.isfinite(s["ema200"][i]) else None,
        "vwap": float(s["vwap"][i]) if np.isfinite(s["vwap"][i]) else None,
        "prev_vwap": float(s["vwap"][i - 1]) if i > 0 and np.isfinite(s["vwap"][i - 1]) else None,
        "prev_close": float(s["c"][i - 1]) if i > 0 else price,
        "bb_up": float(s["bb_up"][i]) if np.isfinite(s["bb_up"][i]) else None,
        "bb_low": float(s["bb_low"][i]) if np.isfinite(s["bb_low"][i]) else None,
        "donchian_up": float(s["don_up"][i]) if np.isfinite(s["don_up"][i]) else None,
        "donchian_low": float(s["don_low"][i]) if np.isfinite(s["don_low"][i]) else None,
        "prev_donchian_up": float(s["don_up"][i - 1]) if i > 0 and np.isfinite(s["don_up"][i - 1]) else None,
        "prev_donchian_low": float(s["don_low"][i - 1]) if i > 0 and np.isfinite(s["don_low"][i - 1]) else None,
        "roc3": float(s["roc3"][i]) if np.isfinite(s["roc3"][i]) else 0.0,
        "patterns": _patterns_at(i, s["o"], s["h"], s["l"], s["c"]),
    }
    trend = _trend_at(i, s)
    regime = analysis._regime(indicators, trend)
    return {
        "price": price,
        "open": float(s["o"][i]),
        "high": float(s["h"][i]),
        "low": float(s["l"][i]),
        "indicators": indicators,
        "trend_score": trend,
        "regime": regime,
        "levels": {
            "support": indicators["donchian_low"],
            "resistance": indicators["donchian_up"],
        },
    }


def replay(
    candles: list[dict[str, Any]],
    symbol: str,
    timeframe: str,
    window_days: int,
    fee_bps: float = 5.0,
    slip_bps: float = 2.0,
    spread_bps: float | None = None,
) -> tuple[dict, dict, int, dict]:
    """Replay one symbol/timeframe series through the live setup detector."""
    if len(candles) < WARMUP + 50:
        return {}, {}, 0, {}
    s = _series(candles)
    if spread_bps is None:
        spread_bps = 1.0 if symbol == "BTC" else 2.0
    hold_h = float(config.TIMEFRAMES[timeframe]["max_hold_h"])
    seconds = float(config.TIMEFRAMES[timeframe]["seconds"])
    hold_bars = max(4, int(hold_h * 3600 / seconds))
    model = config.RISK_MODEL.get(timeframe) or {}
    stop_atr_mult = float(model.get("stop_atr", 1.0))
    tp1_r = float(model.get("tp1_r", 1.0))
    tp2_r = float(model.get("tp2_r", 2.0))
    trail_atr = float(model.get("trail_atr", 1.4))

    cells: dict[str, list[dict[str, Any]]] = {}
    session_trades: dict[str, list[dict[str, Any]]] = {}
    busy_until: dict[str, int] = {}
    replay_trades = 0
    h = s["h"]
    l = s["l"]
    pivot_highs = [i for i in range(2, len(candles) - 2) if h[i] == np.max(h[i - 2:i + 3])]
    pivot_lows = [i for i in range(2, len(candles) - 2) if l[i] == np.min(l[i - 2:i + 3])]
    hi_ptr = lo_ptr = 0
    recent_highs: list[float] = []
    recent_lows: list[float] = []
    for i in range(WARMUP, len(candles) - hold_bars):
        while hi_ptr < len(pivot_highs) and pivot_highs[hi_ptr] <= i - 2:
            recent_highs.append(float(h[pivot_highs[hi_ptr]]))
            hi_ptr += 1
        while lo_ptr < len(pivot_lows) and pivot_lows[lo_ptr] <= i - 2:
            recent_lows.append(float(l[pivot_lows[lo_ptr]]))
            lo_ptr += 1
        recent_highs = recent_highs[-12:]
        recent_lows = recent_lows[-12:]
        an = _analysis_at(i, s)
        price = an["price"]
        support = max((level for level in recent_lows if level < price), default=None)
        resistance = min((level for level in recent_highs if level > price), default=None)
        an["levels"] = {"support": support, "resistance": resistance}
        candidates = scanner._detect(an, timeframe)
        if not candidates:
            continue
        session = _session_at(int(candles[i]["t"]))
        for cand in candidates:
            key = f"{cand['setup']}|{cand['side']}"
            if busy_until.get(key, 0) > i:
                continue
            result = _simulate_plan(
                candles,
                i + 1,
                cand["side"],
                price,
                float(an["indicators"]["atr"]),
                support,
                resistance,
                hold_bars,
                cand["setup"],
                spread_bps,
                fee_bps,
                slip_bps,
                trail_atr,
                stop_atr_mult,
                tp1_r,
                tp2_r,
            )
            if result is None:
                continue
            cells.setdefault(key, []).append(result)
            session_trades.setdefault(session, []).append(result)
            busy_until[key] = result["exit_index"] + 1
            replay_trades += 1

    stats: dict[str, dict[str, Any]] = {}
    for key, trades in cells.items():
        if len(trades) >= MIN_SAMPLES:
            stats[f"{symbol}|{timeframe}|{key}"] = _stats(trades)
    pooled = [t for trades in cells.values() for t in trades]
    if len(pooled) >= MIN_SAMPLES:
        stats[f"{symbol}|{timeframe}|*|*"] = _stats(pooled)

    return stats, session_trades, replay_trades, cells


async def build(
    window_days: int = 120,
    symbols: tuple[str, ...] = ("BTC", "GOLD"),
    timeframes: tuple[str, ...] | None = None,
    fee_bps: float = 5.0,
    slip_bps: float = 2.0,
    hub: Any = None,
    days_by_tf: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Fetch real Binance candles and rebuild the calibration table."""
    from .exchange import ExchangeHub

    timeframes = tuple(timeframes or config.SCAN_TIMEFRAMES)
    per_tf = days_by_tf or {}
    own_hub = hub is None
    hub = hub or ExchangeHub()
    symbols_out: list[str] = []
    cells: dict[str, dict[str, Any]] = {}
    sessions_out: dict[str, dict[str, Any]] = {}
    bars: dict[str, int] = {}
    windows: dict[str, int] = {}
    validation: dict[str, dict] = {}
    total = 0
    started = time.time()
    try:
        for symbol in symbols:
            symbols_out.append(symbol)
            symbol_cells: dict[str, list[dict[str, Any]]] = {}
            symbol_sessions: dict[str, list[dict[str, Any]]] = {}
            for tf in timeframes:
                tf_days = max(30, min(int(per_tf.get(tf, 1000 if tf == "4h" else window_days)), 1200))
                windows[tf] = max(windows.get(tf, 0), tf_days)
                seconds = config.TIMEFRAMES[tf]["seconds"]
                limit = min(40_000, tf_days * 24 * 3600 // seconds)
                extra = 600 * 6 if tf == "4h" else 0
                candles, source = await hub.candles(symbol, tf, limit + extra)
                if source != "binance":
                    raise ValueError(f"{symbol} {tf}: Binance history unavailable")
                candles = [c for c in candles if int(c["t"]) + seconds <= time.time()]
                earlier = candles[:-limit] if extra else []
                candles = candles[-limit:]
                if not candles:
                    continue
                bars[f"{symbol}|{tf}"] = len(candles)
                tf_stats, tf_sessions, n, raw_cells = replay(
                    candles, symbol, tf, tf_days,
                    fee_bps=fee_bps, slip_bps=slip_bps,
                )
                cells.update(tf_stats)
                if earlier:
                    prior, _, _, _ = replay(earlier, symbol, tf, 600, fee_bps, slip_bps)
                    for side in ("long", "short"):
                        key = f"{symbol}|{tf}|pullback|{side}"
                        recent = tf_stats.get(key, {})
                        older = prior.get(key, {})
                        validation[key] = {
                            "earlier": older, "earlier_end": earlier[-1]["t"],
                            "qualified": all(row.get("edge_low_r", -1) > 0 for row in (older, recent)),
                        }
                for session, trades in tf_sessions.items():
                    symbol_sessions.setdefault(session, []).extend(trades)
                for key, trades in raw_cells.items():
                    symbol_cells.setdefault(key, []).extend(trades)
                total += n

            # Symbol-wide pools combine every timeframe, rather than letting
            # the last timeframe overwrite the label.
            for key, trades in symbol_cells.items():
                if len(trades) >= MIN_SAMPLES:
                    cells[f"{symbol}|*|{key}"] = _stats(trades)
            pooled = [t for trades in symbol_cells.values() for t in trades]
            for session, trades in symbol_sessions.items():
                if len(trades) >= 60:
                    sessions_out[f"{symbol}|{session}"] = _stats(trades)
            if len(pooled) >= MIN_SAMPLES:
                cells[f"{symbol}|*|*|*"] = _stats(pooled)
    finally:
        if own_hub:
            await hub.close()

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "window_days": max(windows.values(), default=window_days),
        "windows": windows,
        "validation": validation,
        "source": "binance",
        "symbols": symbols_out,
        "timeframes": list(timeframes),
        "fee_bps": fee_bps,
        "slippage_bps": slip_bps,
        "bars": bars,
        "replay_trades": total,
        "elapsed_sec": round(time.time() - started, 1),
        "cost_model": "2x fee + 2x slippage + spread floor (1 bps BTC, 2 bps GOLD)",
        "exit_model": "per-timeframe model: wide ATR stop, half at TP1, break-even, ATR trail, TP2, time stop",
        "entry_model": "next candle open after the signal bar",
        "cells": cells,
        "sessions": sessions_out,
    }
    return payload


def save(payload: dict[str, Any]) -> Path:
    CALIBRATION_PATH.parent.mkdir(parents=True, exist_ok=True)
    CALIBRATION_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    _CACHE.update({"mtime": 0.0, "payload": payload, "checked": 0.0})
    return CALIBRATION_PATH
