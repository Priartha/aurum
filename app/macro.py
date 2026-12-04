from __future__ import annotations

import asyncio
import csv
import io
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _pct_rank(values: list[float], value: float) -> float | None:
    if not values:
        return None
    return sum(1 for v in values if v <= value) / len(values) * 100.0


def _zscore(values: list[float], value: float) -> float | None:
    if len(values) < 10:
        return None
    mean = sum(values) / len(values)
    variance = sum((v - mean) ** 2 for v in values) / len(values)
    sd = variance ** 0.5
    return (value - mean) / sd if sd else 0.0


def _series_stats(rows: list[tuple[str, float]]) -> dict[str, Any] | None:
    if not rows:
        return None
    values = [v for _, v in rows]
    last_date, last = rows[-1]
    chg_5 = last - rows[-6][1] if len(rows) >= 6 else None
    chg_20 = last - rows[-21][1] if len(rows) >= 21 else None
    return {
        "value": round(last, 4),
        "date": last_date,
        "chg_5d": round(chg_5, 4) if chg_5 is not None else None,
        "chg_20d": round(chg_20, 4) if chg_20 is not None else None,
        "z": round(_zscore(values[-252:], last) or 0.0, 3),
        "percentile": round(_pct_rank(values[-252:], last) or 50.0, 1),
        "observations": len(rows),
    }


def _parse_fred_csv(text: str) -> list[tuple[str, float]]:
    rows: list[tuple[str, float]] = []
    reader = csv.reader(io.StringIO(text))
    for i, row in enumerate(reader):
        if i == 0 or len(row) < 2:
            continue
        date, raw = row[0].strip(), row[1].strip()
        if not date or not raw:
            continue
        try:
            rows.append((date, float(raw)))
        except ValueError:
            continue
    rows.sort(key=lambda r: r[0])
    return rows


class MacroDesk:
    """Slow-moving gold macro context: real yields, broad dollar and spot gold.

    FRED publishes daily with a lag, so this is deliberately a background
    overlay, not a tick-by-tick signal. The score is a bounded tilt that is
    blended into the gold read at a low weight.
    """

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.data: dict[str, Any] | None = None
        self.last_attempt = 0.0
        self.updated_at = 0.0
        self.last_error: str | None = None
        self._lock = asyncio.Lock()

    @property
    def due(self) -> bool:
        return time.time() - self.updated_at >= 900 and time.time() - self.last_attempt >= 60

    async def _fred(self, series: str) -> list[tuple[str, float]]:
        start = (datetime.now(timezone.utc) - timedelta(days=550)).date().isoformat()
        url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}"
        resp = await self.client.get(url)
        resp.raise_for_status()
        return [row for row in _parse_fred_csv(resp.text) if row[0] >= start]

    async def _gold_spot(self) -> dict[str, Any]:
        resp = await self.client.get("https://api.gold-api.com/price/XAU")
        resp.raise_for_status()
        data = resp.json()
        return {
            "price": float(data.get("price")),
            "updated_at": data.get("updatedAt"),
            "source": "gold-api.com",
        }

    async def refresh(self, force: bool = False) -> dict[str, Any] | None:
        if not force and not self.due:
            return self.data
        async with self._lock:
            if not force and not self.due:
                return self.data
            self.last_attempt = time.time()
            results = await asyncio.gather(
                self._fred("DFII10"),
                self._fred("DTWEXBGS"),
                self._gold_spot(),
                return_exceptions=True,
            )
            real_rows, dollar_rows, gold = results
            errors = [str(r) for r in results if isinstance(r, BaseException)]
            self.last_error = errors[0][:240] if errors else None

            real = _series_stats(real_rows) if isinstance(real_rows, list) else None
            dollar = _series_stats(dollar_rows) if isinstance(dollar_rows, list) else None
            spot = gold if isinstance(gold, dict) else None

            if not real and not dollar and not spot:
                self.last_error = self.last_error or "macro sources unavailable"
                return self.data

            score = 0.0
            if real:
                # Falling real yields are a tailwind for gold; rising yields a headwind.
                score -= (real.get("chg_20d") or 0.0) * 220.0
                score -= (real.get("z") or 0.0) * 10.0
            if dollar:
                # A weaker broad dollar is a tailwind for gold.
                dollar_chg_pct = (dollar.get("chg_20d") or 0.0) / max(abs(dollar.get("value") or 1.0), 1e-9) * 100.0
                score -= dollar_chg_pct * 3.5
                score -= (dollar.get("z") or 0.0) * 5.0
            score = round(clamp(score, -100, 100), 1)
            label = "Macro tailwind" if score >= 20 else "Macro headwind" if score <= -20 else "Macro neutral"

            drivers: list[str] = []
            risks: list[str] = []
            if real:
                direction = "falling" if (real.get("chg_20d") or 0) < 0 else "rising"
                drivers.append(
                    f"US 10y real yield {real['value']:.2f}% · {direction} "
                    f"{(real.get('chg_20d') or 0) * 100:+.0f}bp/20d"
                )
                if real.get("percentile", 50) >= 80:
                    risks.append("Real yields sit near the top of their 1y range — gold headwind")
            if dollar:
                dchg = (dollar.get("chg_20d") or 0.0) / max(abs(dollar.get("value") or 1.0), 1e-9) * 100.0
                drivers.append(
                    f"Broad dollar {dollar['value']:.1f} · {dchg:+.2f}%/20d"
                )
                if dollar.get("percentile", 50) >= 80:
                    risks.append("Broad dollar is near the top of its 1y range — gold headwind")
            if spot:
                drivers.append(f"Spot gold ${spot['price']:,.0f}/oz")
                try:
                    updated = datetime.fromisoformat(str(spot.get("updated_at")).replace("Z", "+00:00"))
                    age_h = (datetime.now(timezone.utc) - updated).total_seconds() / 3600
                    if age_h > 6:
                        risks.append(f"Spot gold quote is {age_h:.0f}h old — verify PAXG premium")
                except Exception:
                    pass
            if real and real.get("date"):
                try:
                    obs = datetime.fromisoformat(real["date"]).replace(tzinfo=timezone.utc)
                    if (datetime.now(timezone.utc) - obs).days > 7:
                        risks.append("FRED macro series is more than a week old (publication lag)")
                except Exception:
                    pass
            if not risks:
                risks.append("Macro data is slow-moving; it cannot time entries by itself")

            self.data = {
                "score": score,
                "label": label,
                "real_yield": real,
                "dollar": dollar,
                "gold_spot": spot.get("price") if spot else None,
                "gold_spot_updated_at": spot.get("updated_at") if spot else None,
                "drivers": drivers[:4],
                "risks": risks[:3],
                "as_of": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "last_error": self.last_error,
            }
            self.updated_at = time.time()
            return self.data

    def snapshot(self) -> dict[str, Any] | None:
        if not self.data:
            return None
        out = dict(self.data)
        out["age_sec"] = round(time.time() - self.updated_at, 1)
        return out

    def decorate(self, market: dict[str, Any]) -> None:
        data = self.snapshot()
        if not data:
            return
        market["macro"] = data
        market["macro_score"] = data.get("score")
        if market.get("symbol") == "GOLD":
            market["gold_macro"] = data
            spot = data.get("gold_spot")
            price = market.get("price")
            if spot and price:
                market["paxg_premium_bps"] = round((float(price) / float(spot) - 1.0) * 10_000, 1)
