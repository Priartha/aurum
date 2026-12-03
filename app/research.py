from __future__ import annotations

from typing import Any

import numpy as np

from . import indicators as ta

MIN_TRAIN_TRADES = 20
MIN_TEST_TRADES = 20


def _simulate(
    candles: list[dict[str, Any]],
    side: str,
    ema_fast: int,
    ema_slow: int,
    rsi_value: float,
    atr_stop: float,
    rr_target: float,
) -> list[float]:
    if len(candles) < ema_slow + 25:
        return []
    close = np.array([float(c["c"]) for c in candles], dtype=float)
    open_ = np.array([float(c.get("o", c["c"])) for c in candles], dtype=float)
    high = np.array([float(c["h"]) for c in candles], dtype=float)
    low = np.array([float(c["l"]) for c in candles], dtype=float)
    fast = ta.ema(close, ema_fast)
    slow = ta.ema(close, ema_slow)
    rsi = ta.rsi(close, 14)
    atr = ta.atr(high, low, close, 14)
    direction = 1 if side == "long" else -1
    results: list[float] = []
    i = ema_slow + 20
    while i < len(candles) - 2:
        if not all(np.isfinite(x) for x in (fast[i], slow[i], rsi[i], atr[i])):
            i += 1
            continue
        trend_ok = fast[i] > slow[i] if direction > 0 else fast[i] < slow[i]
        momentum_ok = rsi[i] >= rsi_value if direction > 0 else rsi[i] <= (100 - rsi_value)
        breakout_ok = close[i] > max(close[i - 20:i]) if direction > 0 else close[i] < min(close[i - 20:i])
        if not (trend_ok and momentum_ok and breakout_ok):
            i += 1
            continue
        entry_index = i + 1
        entry = open_[entry_index]
        stop = entry - direction * max(float(atr[i]) * atr_stop, entry * 0.001)
        target = entry + direction * abs(entry - stop) * rr_target
        end = min(entry_index + 96, len(candles))
        for j in range(entry_index, end):
            if direction > 0:
                if low[j] <= stop:
                    results.append(-1.0)
                    i = j + 1
                    break
                if high[j] >= target:
                    results.append(rr_target)
                    i = j + 1
                    break
            else:
                if high[j] >= stop:
                    results.append(-1.0)
                    i = j + 1
                    break
                if low[j] <= target:
                    results.append(rr_target)
                    i = j + 1
                    break
        else:
            exit_index = end - 1
            risk_per_unit = abs(entry - stop)
            if exit_index > i and risk_per_unit > 0:
                results.append(float(direction * (close[exit_index] - entry) / risk_per_unit))
                i = exit_index + 1
            else:
                i += 1
    return results


def discover(candles: list[dict[str, Any]], symbol: str, timeframe: str) -> list[dict[str, Any]]:
    split = int(len(candles) * 0.70)
    train = candles[:split]
    test = candles[split:]
    candidates: list[dict[str, Any]] = []
    for side in ("long", "short"):
        for fast in (10, 20):
            for slow in (50, 100):
                if fast >= slow:
                    continue
                for rsi_value in (55, 60, 65):
                    for stop in (1.0, 1.5, 2.0):
                        for target in (1.5, 2.0, 2.5):
                            params = {
                                "side": side,
                                "ema_fast": fast,
                                "ema_slow": slow,
                                "rsi": rsi_value,
                                "atr_stop": stop,
                                "rr": target,
                            }
                            train_r = _simulate(
                                train,
                                side=params["side"],
                                ema_fast=fast,
                                ema_slow=slow,
                                rsi_value=params["rsi"],
                                atr_stop=stop,
                                rr_target=target,
                            )
                            test_r = _simulate(
                                test,
                                side=params["side"],
                                ema_fast=fast,
                                ema_slow=slow,
                                rsi_value=params["rsi"],
                                atr_stop=stop,
                                rr_target=target,
                            )
                            if len(train_r) < MIN_TRAIN_TRADES or len(test_r) < MIN_TEST_TRADES:
                                continue
                            train_exp = float(np.mean(train_r))
                            test_exp = float(np.mean(test_r))
                            test_win = sum(1 for r in test_r if r > 0) / len(test_r) * 100
                            consistency = min(train_exp, test_exp) if train_exp > 0 else test_exp
                            approved = (
                                train_exp >= 0.15
                                and test_exp >= 0.10
                                and test_win >= 45
                                and test_exp >= train_exp * 0.35
                            )
                            candidates.append({
                                "symbol": symbol,
                                "timeframe": timeframe,
                                "strategy": f"research_{side}_e{fast}_{slow}_r{rsi_value}_a{stop}_t{target}",
                                "train_trades": len(train_r),
                                "train_expectancy_r": round(train_exp, 3),
                                "test_trades": len(test_r),
                                "test_expectancy_r": round(test_exp, 3),
                                "test_win_rate": round(test_win, 1),
                                "approved": approved,
                                "costs_included": False,
                                "parameters": params,
                                "consistency": round(consistency, 3),
                            })
    candidates.sort(
        key=lambda x: (
            x["approved"],
            x["test_expectancy_r"],
            x["test_win_rate"],
            -abs(x["train_expectancy_r"] - x["test_expectancy_r"]),
        ),
        reverse=True,
    )
    return candidates[:20]
