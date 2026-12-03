from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


# UTC windows chosen around the liquidity centres for crypto and gold.
# Asia 00-07, London 07-12, London/NY overlap 12-16, New York 16-21, late 21-24.
_SESSION_WINDOWS = (
    ("asia", "Asia", 0.0, 7.0),
    ("london", "London", 7.0, 12.0),
    ("overlap", "London / NY overlap", 12.0, 16.0),
    ("new_york", "New York", 16.0, 21.0),
    ("late", "Late session", 21.0, 24.0),
)


def _cme_gold_open(now: datetime) -> bool:
    """Regular Globex gold session, excluding holiday-specific changes."""
    chicago = now.astimezone(ZoneInfo("America/Chicago"))
    weekday = chicago.weekday()
    if weekday == 5:
        return False
    if weekday == 6:
        return chicago.hour >= 17
    if weekday == 4:
        return chicago.hour < 16
    return chicago.hour != 16


def context(now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    hour = now.hour + now.minute / 60.0
    key, label, start, end = _SESSION_WINDOWS[-1]
    for item in _SESSION_WINDOWS:
        if item[2] <= hour < item[3]:
            key, label, start, end = item
            break

    weekend = now.weekday() >= 5
    cme_open = _cme_gold_open(now)
    if weekend:
        liquidity = "low"
    elif key in ("london", "overlap", "new_york"):
        liquidity = "high"
    elif key == "asia":
        liquidity = "medium"
    else:
        liquidity = "low"

    return {
        "session": key,
        "session_label": label,
        "liquidity": liquidity,
        "weekend": weekend,
        "cme_gold_open": cme_open,
        "utc_hour": round(hour, 2),
        "window": f"{int(start):02d}:00–{int(end):02d}:00 UTC",
        "as_of": now.isoformat(timespec="seconds"),
    }


def score_adjustment(session: dict[str, Any], symbol: str, setup: str) -> float:
    """Small, bounded adjustment for where a setup is firing.

    Breakouts and momentum bursts need participation; mean reversion works
    better when the tape is quiet. The adjustment is deliberately small so a
    session label can never override price/flow evidence.
    """
    adj = 0.0
    liquidity = session.get("liquidity")
    if liquidity == "high":
        adj += 3.0
    elif liquidity == "low":
        adj -= 4.0
    if session.get("weekend"):
        adj -= 2.0
    if setup in ("breakout", "momentum_burst") and liquidity == "low":
        adj -= 2.0
    if setup == "range_fade" and liquidity == "low":
        adj += 1.0
    if symbol == "GOLD" and not session.get("cme_gold_open"):
        adj -= 4.0
    return clamp(adj, -8.0, 6.0)


def size_multiplier(session: dict[str, Any], symbol: str, atr_percentile: float | None) -> float:
    """Volatility- and liquidity-aware risk multiplier (never above 1.1×)."""
    mult = 1.0
    if session.get("liquidity") == "low":
        mult *= 0.72
    elif session.get("liquidity") == "medium":
        mult *= 0.9
    if session.get("weekend"):
        mult *= 0.85
    if symbol == "GOLD" and not session.get("cme_gold_open"):
        mult *= 0.75
    if atr_percentile is not None:
        if atr_percentile >= 85:
            mult *= 0.7
        elif atr_percentile >= 70:
            mult *= 0.85
        elif atr_percentile <= 20:
            mult *= 0.9
    return clamp(mult, 0.35, 1.1)
