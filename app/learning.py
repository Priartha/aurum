from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Any

import numpy as np

from . import db


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _prior_stats() -> dict[str, Any]:
    return {
        "wins": 0, "losses": 0, "breakeven": 0, "sum_r": 0.0,
        "trades": 0, "weight": 1.0,
    }


def strategy_map() -> dict[str, dict[str, Any]]:
    return db.get_strategies()


def weight_for(strategies: dict[str, dict[str, Any]], key: str) -> float:
    row = strategies.get(key)
    if not row:
        return 1.0
    return float(row.get("weight", 1.0))


def record_outcome(strategy: str, r_multiple: float) -> dict[str, Any]:
    strategies = db.get_strategies()
    stats = dict(strategies.get(strategy) or _prior_stats())
    stats["trades"] = int(stats.get("trades", 0)) + 1
    stats["sum_r"] = float(stats.get("sum_r", 0.0)) + r_multiple
    if r_multiple > 0.05:
        stats["wins"] = int(stats.get("wins", 0)) + 1
    elif r_multiple < -0.05:
        stats["losses"] = int(stats.get("losses", 0)) + 1
    else:
        stats["breakeven"] = int(stats.get("breakeven", 0)) + 1

    trades = stats["trades"]
    smoothed_wr = (stats["wins"] + 5.0) / (trades + 10.0)
    avg_r = stats["sum_r"] / trades if trades else 0.0
    raw_weight = 0.55 + 0.95 * smoothed_wr + 0.18 * clamp(avg_r, -1.0, 1.0)
    # Shrink early estimates toward neutral so one lucky trade cannot dominate.
    shrink = min(1.0, trades / 6.0)
    stats["weight"] = round(clamp(1.0 + (raw_weight - 1.0) * shrink, 0.35, 1.65), 4)
    stats["avg_r"] = round(avg_r, 4)
    stats["win_rate"] = round(smoothed_wr * 100, 2)
    db.upsert_strategy(strategy, stats)
    return stats


def adjust_weight(strategy: str, delta: float) -> None:
    strategies = db.get_strategies()
    stats = dict(strategies.get(strategy) or _prior_stats())
    stats["weight"] = round(clamp(float(stats.get("weight", 1.0)) + clamp(delta, -0.2, 0.2), 0.35, 1.65), 4)
    db.upsert_strategy(strategy, stats)


def regime_performance() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for row in db.regime_stats():
        key = f"{row['symbol']}:{row['regime']}"
        n = int(row.get("n") or 0)
        wins = int(row.get("wins") or 0)
        out[key] = {
            "n": n,
            "wins": wins,
            "win_rate": round(wins / n * 100, 1) if n else 0.0,
            "avg_r": round(float(row.get("avg_r") or 0.0), 3),
            "pnl": round(float(row.get("pnl") or 0.0), 2),
        }
    return out


def regime_adjustment(perf: dict[str, dict[str, Any]], symbol: str, regime: str) -> float:
    row = perf.get(f"{symbol}:{regime}")
    if not row or row["n"] < 5:
        return 0.0
    return clamp((row["win_rate"] / 100.0 - 0.5) * 22.0, -6.0, 6.0)


def session_performance() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for row in db.session_stats():
        key = f"{row['symbol']}:{row['session']}"
        n = int(row.get("n") or 0)
        wins = int(row.get("wins") or 0)
        out[key] = {
            "n": n,
            "wins": wins,
            "win_rate": round(wins / n * 100, 1) if n else 0.0,
            "avg_r": round(float(row.get("avg_r") or 0.0), 3),
            "pnl": round(float(row.get("pnl") or 0.0), 2),
        }
    return out


def session_adjustment(perf: dict[str, dict[str, Any]], symbol: str, session: str) -> float:
    row = perf.get(f"{symbol}:{session}")
    if not row or row["n"] < 5:
        return 0.0
    return clamp((row["win_rate"] / 100.0 - 0.5) * 18.0, -5.0, 5.0)


# ---------------------------------------------------------------------------
# Performance
# ---------------------------------------------------------------------------
def performance() -> dict[str, Any]:
    account = db.get_account()
    starting = float(account.get("starting_equity", 0) or 0)
    equity = float(account.get("equity", starting))
    trades = db.closed_trades(1000)

    wins = [t for t in trades if float(t.get("pnl") or 0) > 0]
    losses = [t for t in trades if float(t.get("pnl") or 0) < 0]
    flats = [t for t in trades if abs(float(t.get("pnl") or 0)) < 1e-9]
    gross_profit = sum(float(t["pnl"]) for t in wins)
    gross_loss = abs(sum(float(t["pnl"]) for t in losses))
    net = sum(float(t.get("pnl") or 0) for t in trades)
    rs = [float(t.get("r") or 0) for t in trades]
    win_rate = len(wins) / len(trades) * 100 if trades else 0.0
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else (999.0 if gross_profit > 0 else 0.0)
    expectancy = float(np.mean(rs)) if rs else 0.0
    std_r = float(np.std(rs)) if len(rs) > 1 else 0.0
    # Unannualized reward-to-variability ratio of individual trade R multiples.
    sharpe = expectancy / std_r if std_r > 0 else None

    # Equity curve & drawdown
    curve = db.equity_curve()
    if len(curve) < 2 and trades:
        running = starting
        curve = [{"ts": trades[0]["opened_at"], "equity": starting}]
        for t in trades:
            running += float(t.get("pnl") or 0)
            curve.append({"ts": t.get("closed_at") or t.get("opened_at"), "equity": running})
    peak = -1e18
    max_dd = 0.0
    max_dd_pct = 0.0
    for point in curve:
        eq = float(point.get("equity") or 0)
        peak = max(peak, eq)
        dd = peak - eq
        max_dd = max(max_dd, dd)
        if peak > 0:
            max_dd_pct = max(max_dd_pct, dd / peak * 100)

    streak = 0
    for t in reversed(trades):
        pnl = float(t.get("pnl") or 0)
        if pnl > 0:
            if streak >= 0:
                streak += 1
            else:
                break
        elif pnl < 0:
            if streak <= 0:
                streak -= 1
            else:
                break
        else:
            break

    hold_minutes = []
    for t in trades:
        try:
            opened = datetime.fromisoformat(t["opened_at"])
            closed = datetime.fromisoformat(t["closed_at"])
            hold_minutes.append((closed - opened).total_seconds() / 60)
        except Exception:
            continue

    by_strategy: dict[str, dict[str, Any]] = defaultdict(lambda: {"n": 0, "wins": 0, "pnl": 0.0, "sum_r": 0.0})
    by_symbol: dict[str, dict[str, Any]] = defaultdict(lambda: {"n": 0, "wins": 0, "pnl": 0.0, "sum_r": 0.0})
    by_session: dict[str, dict[str, Any]] = defaultdict(lambda: {"n": 0, "wins": 0, "pnl": 0.0, "sum_r": 0.0})
    for t in trades:
        for bucket, key in (
            (by_strategy, t.get("strategy") or "unknown"),
            (by_symbol, t.get("symbol") or "?"),
            (by_session, t.get("session") or "unknown"),
        ):
            bucket[key]["n"] += 1
            bucket[key]["wins"] += 1 if float(t.get("pnl") or 0) > 0 else 0
            bucket[key]["pnl"] += float(t.get("pnl") or 0)
            bucket[key]["sum_r"] += float(t.get("r") or 0)
    for bucket in (by_strategy, by_symbol, by_session):
        for key, row in bucket.items():
            row["pnl"] = round(row["pnl"], 2)
            row["win_rate"] = round(row["wins"] / row["n"] * 100, 1) if row["n"] else 0.0
            row["avg_r"] = round(row["sum_r"] / row["n"], 3) if row["n"] else 0.0

    mfe_values = [float(t["mfe_r"]) for t in trades if t.get("mfe_r") is not None]
    mae_values = [float(t["mae_r"]) for t in trades if t.get("mae_r") is not None]
    funding_paid = sum(float(t.get("funding") or 0) for t in trades)

    # Daily P&L, last 14 calendar days
    daily: dict[str, float] = defaultdict(float)
    for t in trades:
        day = (t.get("closed_at") or "")[:10]
        if day:
            daily[day] += float(t.get("pnl") or 0)
    daily_rows = [{"date": k, "pnl": round(v, 2)} for k, v in sorted(daily.items())[-14:]]

    curve_small = curve
    if len(curve_small) > 240:
        step = max(1, len(curve_small) // 240)
        curve_small = curve_small[::step] + [curve_small[-1]]

    return {
        "equity": round(equity, 2),
        "starting_equity": round(starting, 2),
        "net_pnl": round(net, 2),
        "return_pct": round((equity - starting) / starting * 100, 2) if starting else 0.0,
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "flats": len(flats),
        "win_rate": round(win_rate, 1),
        "profit_factor": round(min(profit_factor, 99.0), 2),
        "expectancy_r": round(expectancy, 3),
        "sharpe": round(sharpe, 2) if sharpe is not None else None,
        "avg_win_r": round(float(np.mean([float(t["r"]) for t in wins])), 2) if wins else 0.0,
        "avg_loss_r": round(float(np.mean([float(t["r"]) for t in losses])), 2) if losses else 0.0,
        "best_r": round(max(rs), 2) if rs else 0.0,
        "worst_r": round(min(rs), 2) if rs else 0.0,
        "max_drawdown": round(max_dd, 2),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "streak": streak,
        "avg_hold_min": round(float(np.mean(hold_minutes)), 1) if hold_minutes else 0.0,
        "avg_mfe_r": round(float(np.mean(mfe_values)), 3) if mfe_values else 0.0,
        "avg_mae_r": round(float(np.mean(mae_values)), 3) if mae_values else 0.0,
        "funding_paid": round(funding_paid, 2),
        "gross_profit": round(gross_profit, 2),
        "gross_loss": round(gross_loss, 2),
        "equity_curve": [
            {"ts": p.get("ts"), "equity": round(float(p.get("equity") or 0), 2)} for p in curve_small
        ],
        "by_strategy": sorted(
            [{"strategy": k, **v} for k, v in by_strategy.items()],
            key=lambda x: x["n"], reverse=True,
        )[:12],
        "by_symbol": [{"symbol": k, **v} for k, v in by_symbol.items()],
        "by_session": sorted(
            [{"session": k, **v} for k, v in by_session.items()],
            key=lambda x: x["n"], reverse=True,
        )[:8],
        "daily": daily_rows,
    }


def calibration() -> list[dict[str, Any]]:
    trades = db.closed_trades(1000)
    buckets = [(50, 60), (60, 70), (70, 80), (80, 90), (90, 101)]
    out = []
    for low, high in buckets:
        sample = [t for t in trades if low <= float(t.get("confidence") or 0) < high]
        if not sample:
            out.append({"bucket": f"{low}-{high}", "n": 0, "win_rate": None, "avg_r": None})
            continue
        wins = sum(1 for t in sample if float(t.get("pnl") or 0) > 0)
        out.append(
            {
                "bucket": f"{low}-{high}",
                "n": len(sample),
                "win_rate": round(wins / len(sample) * 100, 1),
                "avg_r": round(float(np.mean([float(t.get("r") or 0) for t in sample])), 3),
            }
        )
    return out


def strategy_leaderboard() -> list[dict[str, Any]]:
    rows = []
    for key, stats in db.get_strategies().items():
        trades = int(stats.get("trades", 0))
        wins = int(stats.get("wins", 0))
        rows.append(
            {
                "strategy": key,
                "trades": trades,
                "wins": wins,
                "win_rate": round(wins / trades * 100, 1) if trades else 0.0,
                "avg_r": round(float(stats.get("sum_r", 0)) / trades, 3) if trades else 0.0,
                "weight": round(float(stats.get("weight", 1.0)), 3),
            }
        )
    rows.sort(key=lambda x: (x["trades"] >= 3, x["weight"]), reverse=True)
    return rows[:12]


# ---------------------------------------------------------------------------
# Deterministic trade review (always available, no LLM required)
# ---------------------------------------------------------------------------
def fallback_lesson(trade: dict[str, Any]) -> tuple[str, str, float]:
    r = float(trade.get("r") or 0)
    strategy = trade.get("strategy") or "setup"
    setup = strategy.split("@")[0]
    reason = (trade.get("reason") or "").lower()
    regime = str(trade.get("regime") or "unknown").replace("_", " ")
    side = trade.get("side") or "long"
    symbol = trade.get("symbol") or "market"

    if "time stop" in reason:
        return (
            f"{symbol} {side} stalled and was closed on the time stop ({r:+.2f}R). "
            "The setup did not attract follow-through volume. Next time require a volume "
            "expansion within the first three candles and skip entries into a flat tape.",
            "no_follow_through",
            -0.05,
        )

    funding = float(trade.get("funding") or 0)
    risk_usd = float(trade.get("risk_usd") or 0)
    if risk_usd and funding < -0.15 * risk_usd:
        return (
            f"{symbol} {side} paid {abs(funding) / risk_usd:.2f}R in perpetual funding during the hold. "
            "Carry is a real cost when positioning is crowded. Prefer entries where funding is "
            "near its historical median, or let the funding percentile veto the trade.",
            "funding_drag",
            -0.03,
        )

    if r > 0:
        if "tp2" in reason or r >= 1.8:
            lesson = (
                f"{symbol} {side} ran to target for {r:+.2f}R. The trend/flow alignment worked. "
                "Keep the same risk unit, bank half at 1R and trail the runner with 1.2×ATR."
            )
            mistake = "none"
            hint = 0.04
        else:
            lesson = (
                f"{symbol} {side} closed green for {r:+.2f}R. Exit was early relative to the plan; "
                "if the regime is still trending, let the runner breathe to the second target."
            )
            mistake = "premature_exit"
            hint = -0.02
        return lesson, mistake, hint

    # Losses — attribute the most likely mistake from the setup + regime.
    if setup in ("breakout", "vwap_reclaim"):
        lesson = (
            f"{symbol} {side} failed on a {setup} in a {regime} regime ({r:+.2f}R). "
            "False breaks cluster when volume is unconfirmed and price is already extended. "
            "Require volume z ≥ 1.3, ADX ≥ 20, and at least 0.8×ATR of room to the next level."
        )
        mistake = "ignored_volume" if "breakout" in setup else "regime_mismatch"
    elif setup == "momentum_burst":
        lesson = (
            f"{symbol} {side} momentum burst reversed ({r:+.2f}R). Chasing the third candle "
            "is the usual error. Wait for a controlled retest of EMA20/VWAP and enter only "
            "if the higher-low holds."
        )
        mistake = "chased_entry"
    elif setup == "pullback":
        lesson = (
            f"{symbol} {side} pullback turned into a reversal ({r:+.2f}R). The higher-timeframe "
            "trend filter weakened after entry. Require EMA50 slope and 1h sentiment to agree "
            "before buying dips or selling rallies."
        )
        mistake = "trend_filter"
    elif setup == "range_fade":
        lesson = (
            f"{symbol} {side} mean-reversion fade lost ({r:+.2f}R). Fading extremes only works "
            "when ADX < 20 and the range is intact; a volatility expansion invalidates the trade."
        )
        mistake = "regime_mismatch"
    else:
        lesson = (
            f"{symbol} {side} stopped out ({r:+.2f}R). Stop discipline protected the account. "
            "Re-entry requires a fresh setup, not revenge; wait for the next signal."
        )
        mistake = "stop_hit"
    return lesson, mistake, -0.08
