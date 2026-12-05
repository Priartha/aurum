"""Local decisions for the paper account. Returns are measured in units of initial risk."""
from __future__ import annotations

import json
import math
from datetime import datetime
from typing import Any

from . import config


def manages(position: dict) -> bool:
    if position.get("source") != "paper_trial":
        return position.get("source") == "auto"
    # Manual and automatic trials share a source. Only automatic trials carry
    # a recorded brain decision. Older trial records may have no such feature.
    try:
        features = json.loads(position.get("features") or "{}")
    except (TypeError, ValueError):
        return False
    return isinstance(features, dict) and bool(features.get("brain_entry"))


def entry_edge(net_r: float, history: dict[str, Any]) -> float:
    """Start with the scanner's estimate, then incorporate realized paper results."""
    trades = int(history.get("trades") or 0)
    if not trades:
        return net_r
    observed = float(history["sum_r"]) / trades
    weight = min(0.5, trades / (20 + trades))
    return net_r + weight * (observed - net_r)


def position_action(position: dict, price: float, analyses: dict, now: float) -> tuple[str, str]:
    tf = position["timeframe"]
    confirmation = {"5m": "15m", "15m": "1h", "1h": "4h", "4h": "1h"}.get(tf)
    if not confirmation:
        return "hold", "No confirmation timeframe"
    try:
        opened = datetime.fromisoformat(position["opened_at"]).timestamp()
    except (TypeError, ValueError, KeyError):
        return "hold", "Waiting for entry time"

    direction = 1 if position["side"] == "long" else -1
    scores = []
    for timeframe in (tf, confirmation):
        bar = analyses.get(timeframe) or {}
        interval = config.TIMEFRAMES[timeframe]["seconds"]
        closed_at = float(bar.get("candle_time") or 0) + interval
        if not 0 <= now - closed_at <= interval + 60 or bar.get("score") is None:
            return "hold", "Waiting for fresh closed candles"
        if timeframe == tf and closed_at <= opened:
            return "hold", "Waiting for a candle to close after entry"
        scores.append(direction * float(bar["score"]))
    if not all(math.isfinite(value) for value in scores):
        return "hold", "Waiting for valid signal scores"

    if max(scores) <= -30:
        return "exit", f"Both {tf} and {confirmation} signals oppose the position"
    entry = float(position["entry"])
    initial_distance = abs(entry - float(position["initial_stop"]))
    if (initial_distance > 0 and direction * (price - entry) >= 0.75 * initial_distance
            and scores[0] <= -15 and direction * (entry - float(position["stop"])) > 0):
        return "protect", f"{tf} signal weakened after a gain of at least 0.75R"
    return "hold", f"{tf} and {confirmation} signals do not confirm an exit"
