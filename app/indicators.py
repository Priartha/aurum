from __future__ import annotations

from typing import Any, Iterable

import numpy as np


def _arr(values: Iterable[float]) -> np.ndarray:
    return np.asarray(list(values), dtype=np.float64)


def last_valid(values: np.ndarray, default: float | None = None) -> float | None:
    if values is None or len(values) == 0:
        return default
    finite = np.isfinite(values)
    if not finite.any():
        return default
    return float(values[finite][-1])


def sma(values: np.ndarray, period: int) -> np.ndarray:
    v = _arr(values)
    out = np.full(len(v), np.nan)
    if len(v) < period:
        return out
    for i in range(period - 1, len(v)):
        window = v[i - period + 1:i + 1]
        if np.isfinite(window).all():
            out[i] = float(np.mean(window))
    return out


def ema(values: np.ndarray, period: int) -> np.ndarray:
    v = _arr(values)
    out = np.full(len(v), np.nan)
    if len(v) < period:
        return out
    alpha = 2.0 / (period + 1.0)
    out[period - 1] = float(np.mean(v[:period]))
    for i in range(period, len(v)):
        out[i] = v[i] * alpha + out[i - 1] * (1.0 - alpha)
    return out


def rsi(values: np.ndarray, period: int = 14) -> np.ndarray:
    v = _arr(values)
    out = np.full(len(v), np.nan)
    if len(v) <= period:
        return out
    delta = np.diff(v)
    gain = np.where(delta > 0, delta, 0.0)
    loss = np.where(delta < 0, -delta, 0.0)
    avg_gain = float(np.mean(gain[:period]))
    avg_loss = float(np.mean(loss[:period]))
    out[period] = 100.0 * avg_gain / (avg_gain + avg_loss) if avg_gain + avg_loss else 50.0
    for i in range(period + 1, len(v)):
        avg_gain = (avg_gain * (period - 1) + gain[i - 1]) / period
        avg_loss = (avg_loss * (period - 1) + loss[i - 1]) / period
        out[i] = 100.0 * avg_gain / (avg_gain + avg_loss) if avg_gain + avg_loss else 50.0
    return out


def true_range(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    h, l, c = _arr(high), _arr(low), _arr(close)
    tr = np.full(len(h), np.nan)
    if len(h) == 0:
        return tr
    tr[0] = h[0] - l[0]
    for i in range(1, len(h)):
        tr[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
    return tr


def atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    tr = true_range(high, low, close)
    out = np.full(len(tr), np.nan)
    if len(tr) < period:
        return out
    out[period - 1] = float(np.nanmean(tr[:period]))
    for i in range(period, len(tr)):
        out[i] = (out[i - 1] * (period - 1) + tr[i]) / period
    return out


def macd(values: np.ndarray, fast: int = 12, slow: int = 26, signal: int = 9) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    v = _arr(values)
    line = ema(v, fast) - ema(v, slow)
    sig = np.full(len(v), np.nan)
    hist = np.full(len(v), np.nan)
    valid = np.isfinite(line)
    if valid.sum() >= signal:
        idx = np.flatnonzero(valid)
        sub = ema(line[idx], signal)
        sig[idx] = sub
        hist[idx] = line[idx] - sub
    return line, sig, hist


def bollinger(values: np.ndarray, period: int = 20, mult: float = 2.0) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    v = _arr(values)
    mid = sma(v, period)
    std = np.full(len(v), np.nan)
    if len(v) >= period:
        for i in range(period - 1, len(v)):
            std[i] = float(np.std(v[i - period + 1:i + 1]))
    return mid - mult * std, mid, mid + mult * std


def adx(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    h, l, c = _arr(high), _arr(low), _arr(close)
    n = len(h)
    out = np.full(n, np.nan)
    plus_di = np.full(n, np.nan)
    minus_di = np.full(n, np.nan)
    if n <= period + 1:
        return out, plus_di, minus_di
    tr = true_range(h, l, c)
    plus_dm = np.zeros(n)
    minus_dm = np.zeros(n)
    for i in range(1, n):
        up = h[i] - h[i - 1]
        down = l[i - 1] - l[i]
        plus_dm[i] = up if (up > down and up > 0) else 0.0
        minus_dm[i] = down if (down > up and down > 0) else 0.0

    tr_s = np.full(n, np.nan)
    pdm_s = np.full(n, np.nan)
    mdm_s = np.full(n, np.nan)
    tr_s[period] = float(np.sum(tr[1:period + 1]))
    pdm_s[period] = float(np.sum(plus_dm[1:period + 1]))
    mdm_s[period] = float(np.sum(minus_dm[1:period + 1]))
    dx = np.full(n, np.nan)
    for i in range(period + 1, n):
        tr_s[i] = tr_s[i - 1] - tr_s[i - 1] / period + tr[i]
        pdm_s[i] = pdm_s[i - 1] - pdm_s[i - 1] / period + plus_dm[i]
        mdm_s[i] = mdm_s[i - 1] - mdm_s[i - 1] / period + minus_dm[i]
    for i in range(period, n):
        if tr_s[i] and tr_s[i] > 0:
            plus_di[i] = 100.0 * pdm_s[i] / tr_s[i]
            minus_di[i] = 100.0 * mdm_s[i] / tr_s[i]
            denom = plus_di[i] + minus_di[i]
            dx[i] = 100.0 * abs(plus_di[i] - minus_di[i]) / denom if denom else 0.0
    start = period * 2
    if n > start:
        out[start] = float(np.nanmean(dx[period:start + 1]))
        for i in range(start + 1, n):
            out[i] = (out[i - 1] * (period - 1) + dx[i]) / period
    return out, plus_di, minus_di


def stochastic(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14, smooth: int = 3) -> tuple[np.ndarray, np.ndarray]:
    h, l, c = _arr(high), _arr(low), _arr(close)
    n = len(c)
    k = np.full(n, np.nan)
    for i in range(period - 1, n):
        hh = float(np.max(h[i - period + 1:i + 1]))
        ll = float(np.min(l[i - period + 1:i + 1]))
        k[i] = 100.0 * (c[i] - ll) / (hh - ll) if hh > ll else 50.0
    d = sma(k, smooth)
    return k, d


def obv(close: np.ndarray, volume: np.ndarray) -> np.ndarray:
    c, v = _arr(close), _arr(volume)
    out = np.zeros(len(c))
    for i in range(1, len(c)):
        if c[i] > c[i - 1]:
            out[i] = out[i - 1] + v[i]
        elif c[i] < c[i - 1]:
            out[i] = out[i - 1] - v[i]
        else:
            out[i] = out[i - 1]
    return out


def rolling_vwap(high: np.ndarray, low: np.ndarray, close: np.ndarray, volume: np.ndarray, period: int = 96) -> np.ndarray:
    h, l, c, v = _arr(high), _arr(low), _arr(close), _arr(volume)
    typical = (h + l + c) / 3.0
    out = np.full(len(c), np.nan)
    for i in range(len(c)):
        start = max(0, i - period + 1)
        vol = float(np.sum(v[start:i + 1]))
        if vol > 0:
            out[i] = float(np.sum(typical[start:i + 1] * v[start:i + 1]) / vol)
        else:
            out[i] = float(np.mean(typical[start:i + 1]))
    return out


def donchian(high: np.ndarray, low: np.ndarray, period: int = 20) -> tuple[np.ndarray, np.ndarray]:
    h, l = _arr(high), _arr(low)
    upper = np.full(len(h), np.nan)
    lower = np.full(len(l), np.nan)
    for i in range(period, len(h)):
        upper[i] = float(np.max(h[i - period:i]))  # prior N candles, excludes current
        lower[i] = float(np.min(l[i - period:i]))
    return upper, lower


def zscore(values: np.ndarray, period: int = 20) -> np.ndarray:
    v = _arr(values)
    out = np.full(len(v), np.nan)
    for i in range(period - 1, len(v)):
        window = v[i - period + 1:i + 1]
        std = float(np.std(window))
        if std > 0:
            out[i] = (v[i] - float(np.mean(window))) / std
    return out


def roc(values: np.ndarray, period: int = 3) -> np.ndarray:
    v = _arr(values)
    out = np.full(len(v), np.nan)
    if len(v) > period:
        out[period:] = (v[period:] - v[:-period]) / np.where(v[:-period] == 0, np.nan, v[:-period]) * 100.0
    return out


def slope_pct(values: np.ndarray, period: int = 10) -> float | None:
    v = _arr(values)
    finite = v[np.isfinite(v)]
    if len(finite) <= period:
        return None
    a = finite[-period - 1]
    b = finite[-1]
    if a == 0:
        return None
    return (b - a) / abs(a) * 100.0


def percentile_rank(values: np.ndarray, lookback: int = 100) -> float | None:
    v = _arr(values)
    finite = v[np.isfinite(v)]
    if len(finite) < 5:
        return None
    window = finite[-lookback:]
    current = window[-1]
    return float((window <= current).mean() * 100.0)


def pivot_points(high: np.ndarray, low: np.ndarray, left: int = 3, right: int = 3) -> tuple[list[float], list[float]]:
    h, l = _arr(high), _arr(low)
    highs: list[float] = []
    lows: list[float] = []
    for i in range(left, len(h) - right):
        if h[i] == np.max(h[i - left:i + right + 1]):
            highs.append(float(h[i]))
        if l[i] == np.min(l[i - left:i + right + 1]):
            lows.append(float(l[i]))
    return highs[-12:], lows[-12:]


def cluster_levels(levels: list[float], tolerance: float) -> list[float]:
    if not levels:
        return []
    ordered = sorted(levels)
    clusters: list[list[float]] = [[ordered[0]]]
    for level in ordered[1:]:
        if abs(level - clusters[-1][-1]) <= tolerance:
            clusters[-1].append(level)
        else:
            clusters.append([level])
    return [float(np.mean(c)) for c in clusters]


def nearest_levels(price: float, highs: list[float], lows: list[float], tolerance: float) -> tuple[float | None, float | None]:
    highs_c = cluster_levels(highs, tolerance)
    lows_c = cluster_levels(lows, tolerance)
    resistance = min([x for x in highs_c if x > price], default=None)
    support = max([x for x in lows_c if x < price], default=None)
    return support, resistance


def candle_patterns(open_: np.ndarray, high: np.ndarray, low: np.ndarray, close: np.ndarray) -> list[str]:
    o, h, l, c = _arr(open_), _arr(high), _arr(low), _arr(close)
    patterns: list[str] = []
    if len(c) < 3:
        return patterns
    body = abs(c[-1] - o[-1])
    rng = max(h[-1] - l[-1], 1e-12)
    upper = h[-1] - max(c[-1], o[-1])
    lower = min(c[-1], o[-1]) - l[-1]
    prev_body = abs(c[-2] - o[-2])
    bullish = c[-1] > o[-1]
    prev_bearish = c[-2] < o[-2]
    if bullish and prev_bearish and c[-1] >= o[-2] and o[-1] <= c[-2] and body > prev_body:
        patterns.append("bullish_engulfing")
    if not bullish and not prev_bearish and c[-1] <= o[-2] and o[-1] >= c[-2] and body > prev_body:
        patterns.append("bearish_engulfing")
    if lower > body * 2 and upper < body * 0.8 and c[-1] > o[-1]:
        patterns.append("hammer")
    if upper > body * 2 and lower < body * 0.8 and c[-1] < o[-1]:
        patterns.append("shooting_star")
    if body / rng > 0.72:
        patterns.append("momentum_candle")
    if h[-1] <= h[-2] and l[-1] >= l[-2]:
        patterns.append("inside_bar")
    return patterns


def structure_state(high: np.ndarray, low: np.ndarray, lookback: int = 4) -> str:
    """Classify recent swing structure using pivot highs/lows."""
    highs, lows = pivot_points(high, low, 2, 2)
    if len(highs) < 2 or len(lows) < 2:
        return "unclear"
    hh = highs[-1] > highs[-2]
    hl = lows[-1] > lows[-2]
    lh = highs[-1] < highs[-2]
    ll = lows[-1] < lows[-2]
    if hh and hl:
        return "bullish_structure"
    if lh and ll:
        return "bearish_structure"
    if hh and ll:
        return "expansion"
    if lh and hl:
        return "compression"
    return "unclear"


def compute_all(candles: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute the full indicator stack from normalized candles."""
    if not candles:
        raise ValueError("no candles")
    o = _arr([c["o"] for c in candles])
    h = _arr([c["h"] for c in candles])
    l = _arr([c["l"] for c in candles])
    c = _arr([c["c"] for c in candles])
    v = _arr([c["v"] for c in candles])

    ema20, ema50, ema200 = ema(c, 20), ema(c, 50), ema(c, 200)
    rsi14 = rsi(c, 14)
    macd_line, macd_sig, macd_hist = macd(c)
    atr14 = atr(h, l, c, 14)
    bb_low, bb_mid, bb_up = bollinger(c, 20, 2.0)
    adx14, di_plus, di_minus = adx(h, l, c, 14)
    stoch_k, stoch_d = stochastic(h, l, c)
    vwap = rolling_vwap(h, l, c, v, 96)
    obv_line = obv(c, v)
    vol_z = zscore(v, 20)
    roc3 = roc(c, 3)
    roc10 = roc(c, 10)
    don_up, don_low = donchian(h, l, 20)
    atr_pct_series = atr14 / np.where(c == 0, np.nan, c) * 100
    bb_width_series = (bb_up - bb_low) / np.where(bb_mid == 0, np.nan, bb_mid) * 100
    atr_pct = last_valid(atr_pct_series, 0.0) or 0.0
    bb_width = last_valid(bb_width_series, 0.0) or 0.0
    price = float(c[-1])

    support, resistance = nearest_levels(
        price,
        *pivot_points(h, l, 2, 2),
        tolerance=max((last_valid(atr14, price * 0.005) or price * 0.005) * 0.45, price * 0.0008),
    )

    bb_width_pctile = percentile_rank(bb_width_series, 120)
    atr_pctile = percentile_rank(atr_pct_series, 120)

    vwap_val = last_valid(vwap)
    ema20_val = last_valid(ema20)
    ema50_val = last_valid(ema50)
    ema200_val = last_valid(ema200)

    return {
        "price": price,
        "open": float(o[-1]),
        "high": float(h[-1]),
        "low": float(l[-1]),
        "close": price,
        "volume": float(v[-1]),
        "ema20": ema20_val,
        "ema50": ema50_val,
        "ema200": ema200_val,
        "ema20_slope": slope_pct(ema20, 10),
        "rsi": last_valid(rsi14, 50.0),
        "macd": last_valid(macd_line),
        "macd_signal": last_valid(macd_sig),
        "macd_hist": last_valid(macd_hist),
        "atr": last_valid(atr14, price * 0.005),
        "atr_pct": atr_pct,
        "atr_percentile": atr_pctile,
        "bb_low": last_valid(bb_low),
        "bb_mid": last_valid(bb_mid),
        "bb_up": last_valid(bb_up),
        "bb_width": bb_width,
        "bb_width_percentile": bb_width_pctile,
        "adx": last_valid(adx14, 0.0),
        "di_plus": last_valid(di_plus, 0.0),
        "di_minus": last_valid(di_minus, 0.0),
        "stoch_k": last_valid(stoch_k, 50.0),
        "stoch_d": last_valid(stoch_d, 50.0),
        "vwap": vwap_val or price,
        "vol_z": last_valid(vol_z, 0.0),
        "obv_slope": slope_pct(obv_line, 20),
        "roc3": last_valid(roc3, 0.0),
        "roc10": last_valid(roc10, 0.0),
        "donchian_up": last_valid(don_up),
        "donchian_low": last_valid(don_low),
        "prev_close": float(c[-2]) if len(c) > 1 else price,
        "prev_vwap": last_valid(vwap[:-1]),
        "prev_donchian_up": last_valid(don_up[:-1]),
        "prev_donchian_low": last_valid(don_low[:-1]),
        "prev_bb_up": last_valid(bb_up[:-1]),
        "prev_bb_low": last_valid(bb_low[:-1]),
        "prev_rsi": last_valid(rsi14[:-1], 50.0),
        "support": support,
        "resistance": resistance,
        "patterns": candle_patterns(o, h, l, c),
        "structure": structure_state(h, l),
        "support_raw": support or price * 0.99,
        "resistance_raw": resistance or price * 1.01,
    }
