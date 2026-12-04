from __future__ import annotations

import asyncio
import math
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from . import config


class ExchangeError(RuntimeError):
    pass


def _f(value: Any, default: float | None = None) -> float | None:
    try:
        if value is None or value == "":
            return default
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def _now_ms() -> int:
    return int(time.time() * 1000)


def _pct_rank(values: list[float], value: float) -> float | None:
    if not values:
        return None
    return sum(1 for v in values if v <= value) / len(values) * 100.0


def _zscore(values: list[float], value: float) -> float | None:
    if len(values) < 8:
        return None
    mean = sum(values) / len(values)
    variance = sum((v - mean) ** 2 for v in values) / len(values)
    sd = variance ** 0.5
    return (value - mean) / sd if sd else 0.0


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _iso_ms(ms: Any) -> str | None:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return None


class ExchangeHub:
    """Public market-data client for Binance and Delta Exchange.

    No API keys are required for any call in this module. Every call is
    best-effort: if one venue fails the other is still used, and failures are
    surfaced in the health snapshot instead of crashing the engine.
    """

    def __init__(self) -> None:
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(config.HTTP_TIMEOUT, connect=6.0),
            headers={"User-Agent": config.USER_AGENT, "Accept": "application/json"},
            follow_redirects=True,
        )
        self.health: dict[str, dict[str, Any]] = {
            "binance": {"ok": False, "last_ok": None, "last_error": None, "latency_ms": None, "calls": 0},
            "delta": {"ok": False, "last_ok": None, "last_error": None, "latency_ms": None, "calls": 0},
        }
        self._chart_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._cache: dict[str, tuple[float, Any]] = {}

    async def close(self) -> None:
        await self.client.aclose()

    async def _cached(self, key: str, ttl: float, factory: Any) -> Any:
        hit = self._cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        value = await factory()
        self._cache[key] = (time.time(), value)
        return value

    # ------------------------------------------------------------------
    # low-level
    # ------------------------------------------------------------------
    async def _get(self, venue: str, url: str, params: dict[str, Any] | None = None) -> Any:
        started = time.perf_counter()
        self.health[venue]["calls"] += 1
        last_err: Exception | None = None
        for attempt in range(2):
            try:
                resp = await self.client.get(url, params=params)
                resp.raise_for_status()
                data = resp.json()
                if isinstance(data, dict) and data.get("success") is False:
                    raise ExchangeError(str(data.get("error") or "venue returned success=false"))
                latency = round((time.perf_counter() - started) * 1000, 1)
                self.health[venue].update(
                    {
                        "ok": True,
                        "last_ok": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "last_error": None,
                        "latency_ms": latency,
                    }
                )
                return data
            except Exception as exc:  # noqa: BLE001 - venue calls are best effort
                last_err = exc
                if attempt == 0:
                    await asyncio.sleep(0.35)
        msg = f"{type(last_err).__name__}: {last_err}" if last_err else "unknown error"
        self.health[venue].update({"ok": False, "last_error": msg[:240]})
        raise ExchangeError(msg)

    async def _binance(self, path: str, params: dict[str, Any] | None = None) -> Any:
        bases = (
            "https://data-api.binance.vision",
            "https://api.binance.com",
        )
        last: Exception | None = None
        for base in bases:
            try:
                return await self._get("binance", f"{base}{path}", params)
            except Exception as exc:  # noqa: BLE001
                last = exc
        raise ExchangeError(str(last))

    # ------------------------------------------------------------------
    # Binance
    # ------------------------------------------------------------------
    async def binance_klines(self, pair: str, interval: str, limit: int = 400) -> list[dict[str, Any]]:
        requested = max(50, min(limit, 40_000))
        raw: list[Any] = []
        end_time: int | None = None
        while len(raw) < requested:
            page_limit = min(1000, requested - len(raw))
            params: dict[str, Any] = {
                "symbol": pair,
                "interval": interval,
                "limit": page_limit,
            }
            if end_time is not None:
                params["endTime"] = end_time
            page = await self._binance("/api/v3/klines", params)
            if not isinstance(page, list) or not page:
                break
            if end_time is not None:
                page = [row for row in page if int(row[0]) <= end_time]
            if not page:
                break
            raw = page + raw
            if len(page) < page_limit:
                break
            next_end_time = int(page[0][0]) - 1
            if end_time is not None and next_end_time >= end_time:
                break
            end_time = next_end_time

        out: list[dict[str, Any]] = []
        for k in raw or []:
            try:
                out.append(
                    {
                        "t": int(k[0]) // 1000,
                        "o": float(k[1]),
                        "h": float(k[2]),
                        "l": float(k[3]),
                        "c": float(k[4]),
                        "v": float(k[5]),
                        "qv": float(k[7]),
                        "trades": int(k[8]),
                        "tb": float(k[9]),
                    }
                )
            except (IndexError, TypeError, ValueError):
                continue
        return out

    async def binance_ticker(self, pair: str) -> dict[str, Any]:
        raw = await self._binance("/api/v3/ticker/24hr", {"symbol": pair})
        return {
            "quoted_at": (_f(raw.get("closeTime")) or 0) / 1000,
            "price": _f(raw.get("lastPrice")),
            "change_pct": _f(raw.get("priceChangePercent")),
            "high": _f(raw.get("highPrice")),
            "low": _f(raw.get("lowPrice")),
            "volume_usd": _f(raw.get("quoteVolume")),
            "bid": _f(raw.get("bidPrice")),
            "ask": _f(raw.get("askPrice")),
        }

    async def binance_depth(self, pair: str) -> dict[str, Any]:
        raw = await self._binance("/api/v3/depth", {"symbol": pair, "limit": 50})
        bids = [(float(p), float(q)) for p, q in (raw.get("bids") or [])[:25]]
        asks = [(float(p), float(q)) for p, q in (raw.get("asks") or [])[:25]]
        if not bids or not asks:
            raise ExchangeError("empty order book")
        best_bid, best_ask = bids[0][0], asks[0][0]
        mid = (best_bid + best_ask) / 2
        bid_notional = sum(p * q for p, q in bids)
        ask_notional = sum(p * q for p, q in asks)
        total = bid_notional + ask_notional
        return {
            "bid": best_bid,
            "ask": best_ask,
            "spread_bps": (best_ask - best_bid) / mid * 10_000 if mid else None,
            "book_imbalance": bid_notional / total if total else None,
            "depth_usd": total,
        }

    async def binance_futures_context(self, pair: str) -> dict[str, Any]:
        """Funding, open interest, positioning and taker flow. All optional.

        Funding is only meaningful relative to its own history, so the current
        rate is ranked against the last several hundred settlements. The heavy
        history calls are cached; the fast premium/OI calls are refreshed each
        market tick.
        """

        async def premium() -> dict[str, Any]:
            return await self._cached(
                f"premium:{pair}", 20,
                lambda: self._get("binance", "https://fapi.binance.com/fapi/v1/premiumIndex", {"symbol": pair}),
            )

        async def oi() -> dict[str, Any]:
            return await self._cached(
                f"oi:{pair}", 20,
                lambda: self._get("binance", "https://fapi.binance.com/fapi/v1/openInterest", {"symbol": pair}),
            )

        async def oi_hist() -> list[dict[str, Any]]:
            return await self._cached(
                f"oi_hist:{pair}", 300,
                lambda: self._get(
                    "binance",
                    "https://fapi.binance.com/futures/data/openInterestHist",
                    {"symbol": pair, "period": "1h", "limit": 168},
                ),
            )

        async def funding_hist() -> list[dict[str, Any]]:
            return await self._cached(
                f"funding_hist:{pair}", 600,
                lambda: self._get(
                    "binance",
                    "https://fapi.binance.com/fapi/v1/fundingRate",
                    {"symbol": pair, "limit": 500},
                ),
            )

        async def long_short() -> list[dict[str, Any]]:
            return await self._cached(
                f"ls_hist:{pair}", 300,
                lambda: self._get(
                    "binance",
                    "https://fapi.binance.com/futures/data/globalLongShortAccountRatio",
                    {"symbol": pair, "period": "1h", "limit": 24},
                ),
            )

        async def taker() -> list[dict[str, Any]]:
            return await self._cached(
                f"taker_hist:{pair}", 300,
                lambda: self._get(
                    "binance",
                    "https://fapi.binance.com/futures/data/takerlongshortRatio",
                    {"symbol": pair, "period": "1h", "limit": 24},
                ),
            )

        results = await asyncio.gather(
            premium(), oi(), oi_hist(), funding_hist(), long_short(), taker(),
            return_exceptions=True,
        )
        prem, oi_now, oi_history, funding_history, ls, tk = results

        ctx: dict[str, Any] = {
            "funding": None,
            "funding_percentile": None,
            "funding_z": None,
            "funding_interval_h": 8.0,
            "funding_annualized_pct": None,
            "funding_extreme": False,
            "next_funding": None,
            "mark_price": None,
            "index_price": None,
            "perp_basis_bps": None,
            "oi_contracts": None,
            "oi_usd": None,
            "oi_change_pct": None,
            "oi_change_1h_pct": None,
            "oi_change_24h_pct": None,
            "oi_change_7d_pct": None,
            "oi_percentile": None,
            "long_short_ratio": None,
            "ls_percentile": None,
            "taker_buy_ratio": None,
            "taker_buy_ratio_4h": None,
            "taker_buy_ratio_24h": None,
        }

        if isinstance(prem, dict):
            ctx["funding"] = _f(prem.get("lastFundingRate"))
            nf = prem.get("nextFundingTime")
            if nf:
                ctx["next_funding"] = _iso_ms(nf)
            ctx["mark_price"] = _f(prem.get("markPrice"))
            ctx["index_price"] = _f(prem.get("indexPrice"))
            if ctx["mark_price"] and ctx["index_price"]:
                ctx["perp_basis_bps"] = (ctx["mark_price"] - ctx["index_price"]) / ctx["index_price"] * 10_000

        # Funding history: interval and percentile rank of the current rate.
        if isinstance(funding_history, list) and funding_history:
            rows = sorted(
                [r for r in funding_history if isinstance(r, dict) and _f(r.get("fundingRate")) is not None],
                key=lambda r: int(r.get("fundingTime") or 0),
            )
            rates = [float(_f(r.get("fundingRate")) or 0.0) for r in rows]
            times = [int(r.get("fundingTime") or 0) for r in rows]
            if rates:
                current = ctx["funding"] if ctx["funding"] is not None else rates[-1]
                ctx["funding"] = current
                ctx["funding_percentile"] = round(_pct_rank(rates, current) or 50.0, 1)
                ctx["funding_z"] = round(_zscore(rates, current) or 0.0, 3)
                ctx["funding_extreme"] = bool(
                    ctx["funding_percentile"] >= 90
                    or ctx["funding_percentile"] <= 10
                    or abs(ctx["funding_z"] or 0) >= 2.0
                )
                diffs_h = [
                    (b - a) / 3_600_000.0
                    for a, b in zip(times, times[1:])
                    if b > a
                ]
                interval = _median(diffs_h) if diffs_h else 8.0
                if interval <= 0:
                    interval = 8.0
                ctx["funding_interval_h"] = round(interval, 2)
                ctx["funding_annualized_pct"] = round(
                    current * (24.0 / interval) * 365.0 * 100.0, 2
                )

        if isinstance(oi_now, dict):
            ctx["oi_contracts"] = _f(oi_now.get("openInterest"))

        if isinstance(oi_history, list) and len(oi_history) >= 2:
            rows = sorted(
                [r for r in oi_history if isinstance(r, dict) and _f(r.get("sumOpenInterest")) is not None],
                key=lambda r: int(r.get("timestamp") or 0),
            )
            values = [float(_f(r.get("sumOpenInterest")) or 0.0) for r in rows]
            if len(values) >= 2:
                last = values[-1]
                ctx["oi_change_1h_pct"] = round((last - values[-2]) / values[-2] * 100, 3) if values[-2] else None
                base_24 = values[-24] if len(values) >= 24 else values[0]
                ctx["oi_change_24h_pct"] = round((last - base_24) / base_24 * 100, 3) if base_24 else None
                ctx["oi_change_7d_pct"] = round((last - values[0]) / values[0] * 100, 3) if values[0] else None
                ctx["oi_change_pct"] = ctx["oi_change_24h_pct"]
                ctx["oi_percentile"] = round(_pct_rank(values, last) or 50.0, 1)
            if rows:
                ctx["oi_usd"] = _f(rows[-1].get("sumOpenInterestValue"))

        if isinstance(ls, list) and ls:
            rows = sorted(
                [r for r in ls if isinstance(r, dict) and _f(r.get("longShortRatio")) is not None],
                key=lambda r: int(r.get("timestamp") or 0),
            )
            ratios = [float(_f(r.get("longShortRatio")) or 0.0) for r in rows]
            if ratios:
                ctx["long_short_ratio"] = ratios[-1]
                ctx["ls_percentile"] = round(_pct_rank(ratios, ratios[-1]) or 50.0, 1)

        if isinstance(tk, list) and tk:
            rows = sorted(
                [r for r in tk if isinstance(r, dict) and _f(r.get("buySellRatio")) is not None],
                key=lambda r: int(r.get("timestamp") or 0),
            )
            shares = []
            for r in rows:
                ratio = float(_f(r.get("buySellRatio")) or 0.0)
                if ratio >= 0:
                    shares.append(ratio / (1 + ratio))
            if shares:
                ctx["taker_buy_ratio"] = shares[-1]
                ctx["taker_buy_ratio_4h"] = sum(shares[-4:]) / len(shares[-4:])
                ctx["taker_buy_ratio_24h"] = sum(shares) / len(shares)

        return ctx

    # ------------------------------------------------------------------
    # Delta Exchange
    # ------------------------------------------------------------------
    async def delta_ticker(self, symbol: str) -> dict[str, Any]:
        raw = await self._get("delta", f"{config.DELTA_BASE_URL}/v2/tickers/{symbol}")
        return raw.get("result") or {}

    async def delta_book(self, symbol: str) -> dict[str, Any]:
        raw = await self._get("delta", f"{config.DELTA_BASE_URL}/v2/l2orderbook/{symbol}")
        book = raw.get("result") or {}
        bids = [(float(x.get("price", 0)), float(x.get("size", 0))) for x in (book.get("buy") or [])[:25]]
        asks = [(float(x.get("price", 0)), float(x.get("size", 0))) for x in (book.get("sell") or [])[:25]]
        if not bids or not asks:
            raise ExchangeError("empty delta order book")
        bid_notional = sum(p * q for p, q in bids)
        ask_notional = sum(p * q for p, q in asks)
        total = bid_notional + ask_notional
        return {
            "bid": bids[0][0],
            "ask": asks[0][0],
            "book_imbalance": bid_notional / total if total else None,
            "depth_contract_value": total,
        }

    async def delta_candles(self, symbol: str, resolution: str, limit: int = 400) -> list[dict[str, Any]]:
        seconds = config.TIMEFRAMES[resolution]["seconds"]
        end = int(time.time())
        start = end - seconds * (limit + 2)
        raw = await self._get(
            "delta",
            f"{config.DELTA_BASE_URL}/v2/history/candles",
            {"resolution": resolution, "symbol": symbol, "start": start, "end": end},
        )
        rows = raw.get("result") or []
        out = []
        for k in sorted(rows, key=lambda x: x.get("time", 0)):
            try:
                out.append(
                    {
                        "t": int(k["time"]),
                        "o": float(k["open"]),
                        "h": float(k["high"]),
                        "l": float(k["low"]),
                        "c": float(k["close"]),
                        "v": float(k.get("volume", 0)),
                        "qv": None,
                        "trades": 0,
                        "tb": 0.0,
                    }
                )
            except (KeyError, TypeError, ValueError):
                continue
        return out

    # ------------------------------------------------------------------
    # Aggregated market snapshot
    # ------------------------------------------------------------------
    async def market_snapshot(self, symbol_key: str) -> dict[str, Any]:
        meta = config.SYMBOLS[symbol_key]
        b_pair = meta["binance"]
        d_pair = meta["delta"]
        started = time.perf_counter()

        b_ticker, b_depth, b_fut, d_ticker, d_book = await asyncio.gather(
            self.binance_ticker(b_pair),
            self.binance_depth(b_pair),
            self.binance_futures_context(b_pair),
            self.delta_ticker(d_pair),
            self.delta_book(d_pair),
            return_exceptions=True,
        )

        def ok(x: Any) -> bool:
            return not isinstance(x, BaseException)

        bt = b_ticker if ok(b_ticker) else {}
        bd = b_depth if ok(b_depth) else {}
        bf = b_fut if ok(b_fut) else {}
        dt = d_ticker if ok(d_ticker) else {}
        db = d_book if ok(d_book) else {}

        now = time.time()
        if not -5 <= now - (bt.get("quoted_at") or 0) <= 60 or (bt.get("price") or 0) <= 0:
            bt = {}
            bd = {}
        delta_time = (_f(dt.get("timestamp")) or 0) / 1_000_000
        if not -5 <= now - delta_time <= 60:
            dt = {}
            db = {}
        if not any(bf.get(key) is not None for key in ("mark_price", "funding", "oi_contracts", "oi_usd",
                                                       "oi_change_24h_pct", "long_short_ratio", "taker_buy_ratio")):
            bf = {}
        price = bt.get("price") or _f(dt.get("mark_price")) or _f(dt.get("spot_price")) or _f(dt.get("close"))
        delta_mark = _f(dt.get("mark_price")) or _f(dt.get("spot_price"))
        if not price or price <= 0:
            raise ExchangeError("no price available from Binance or Delta")

        if bt:
            bid, ask = bd.get("bid") or bt.get("bid"), bd.get("ask") or bt.get("ask")
        else:
            bid, ask = db.get("bid"), db.get("ask")
        if not bid or not ask or not 0 < bid <= ask:
            bid = ask = None
        mid = ((bid + ask) / 2) if bid and ask else price
        spread_bps = ((ask - bid) / mid * 10_000) if bid and ask and mid else None

        imbalance = bd.get("book_imbalance")
        if imbalance is None:
            imbalance = db.get("book_imbalance")

        change = bt.get("change_pct")
        if change is None:
            change = _f(dt.get("mark_change_24h"))

        delta_turnover = _f(dt.get("turnover_usd"))
        binance_turnover = bt.get("volume_usd")
        # Delta PAXG is extremely thin; its mark is not a reliable cross-venue
        # reference. Only publish a Delta basis when that venue has real flow.
        delta_basis_raw = ((delta_mark - price) / price * 10_000) if delta_mark and bt else None
        delta_basis_reliable = bool(delta_turnover and delta_turnover >= 100_000)
        delta_basis_bps = delta_basis_raw if delta_basis_reliable else None
        perp_basis_bps = bf.get("perp_basis_bps")
        basis_bps = delta_basis_bps if delta_basis_bps is not None else perp_basis_bps

        # Delta publishes percentage points. Binance uses a decimal fraction.
        delta_rate_pct = _f(dt.get("funding_rate"))
        delta_funding = delta_rate_pct / 100 if delta_rate_pct is not None else None
        funding = bf.get("funding")
        funding_source = "binance"
        if funding is None and delta_basis_reliable:
            funding = delta_funding
            funding_source = "delta"
        if funding is None:
            funding_source = None

        oi_usd = bf.get("oi_usd")
        if oi_usd is None and bf.get("oi_contracts"):
            oi_usd = bf["oi_contracts"] * price
        if oi_usd is None:
            oi_usd = _f(dt.get("oi_value_usd"))

        depth_binance = bd.get("depth_usd")
        contract_size = _f(dt.get("contract_value"))
        depth_delta = db["depth_contract_value"] * contract_size if db and contract_size and contract_size > 0 else None
        depth_usd = depth_binance if bt else depth_delta

        quality = 100.0
        if not bt:
            quality -= 35
        if not bf:
            quality -= 15
        if not dt:
            quality -= 5
        if spread_bps is None:
            quality -= 5
        elif spread_bps > 12:
            quality -= 12
        elif spread_bps > 6:
            quality -= 5
        if basis_bps is not None and abs(basis_bps) > 50:
            quality -= 10
        if depth_usd and depth_usd < 50_000:
            quality -= 8
        quality = round(max(0.0, min(100.0, quality)), 1)
        quality_status = "ok" if quality >= 80 else "degraded" if quality >= 55 else "poor"

        return {
            "symbol": symbol_key,
            "pair": b_pair,
            "ts": datetime.fromtimestamp(bt["quoted_at"] if bt else delta_time, timezone.utc).isoformat(timespec="seconds"),
            "price": price,
            "change24h": change,
            "high24h": bt.get("high") or _f(dt.get("mark_high_24h")),
            "low24h": bt.get("low") or _f(dt.get("mark_low_24h")),
            "volume24h_usd": binance_turnover or _f(dt.get("turnover_usd")),
            "binance_turnover_usd": binance_turnover,
            "delta_turnover_usd": delta_turnover,
            "bid": bid,
            "ask": ask,
            "spread_bps": spread_bps,
            "book_imbalance": imbalance,
            "funding": funding,
            "funding_source": funding_source,
            "funding_percentile": bf.get("funding_percentile"),
            "funding_z": bf.get("funding_z"),
            "funding_interval_h": bf.get("funding_interval_h"),
            "funding_annualized_pct": bf.get("funding_annualized_pct"),
            "funding_extreme": bf.get("funding_extreme"),
            "delta_funding": delta_funding,
            "next_funding": bf.get("next_funding"),
            "mark_price": bf.get("mark_price") or delta_mark,
            "index_price": bf.get("index_price"),
            "perp_basis_bps": perp_basis_bps,
            "oi_usd": oi_usd,
            "oi_change_pct": bf.get("oi_change_24h_pct") if bf.get("oi_change_24h_pct") is not None else bf.get("oi_change_pct"),
            "oi_change_1h_pct": bf.get("oi_change_1h_pct"),
            "oi_change_24h_pct": bf.get("oi_change_24h_pct"),
            "oi_change_7d_pct": bf.get("oi_change_7d_pct"),
            "oi_percentile": bf.get("oi_percentile"),
            "long_short_ratio": bf.get("long_short_ratio"),
            "ls_percentile": bf.get("ls_percentile"),
            "taker_buy_ratio": bf.get("taker_buy_ratio"),
            "taker_buy_ratio_4h": bf.get("taker_buy_ratio_4h"),
            "taker_buy_ratio_24h": bf.get("taker_buy_ratio_24h"),
            "delta_mark": delta_mark,
            "delta_basis_bps": delta_basis_bps,
            "delta_basis_raw_bps": delta_basis_raw,
            "delta_basis_reliable": delta_basis_reliable,
            "basis_bps": basis_bps,
            "basis_source": "delta" if delta_basis_bps is not None else "binance_perp" if perp_basis_bps is not None else None,
            "depth_usd": depth_usd,
            "binance_depth_usd": depth_binance,
            "delta_depth_usd": depth_delta,
            "data_quality": {"score": quality, "status": quality_status},
            "sources": {
                "binance": bool(bt),
                "delta": bool(dt),
                "binance_futures": bool(bf),
                "funding_history": bf.get("funding_percentile") is not None,
                "oi_history": bf.get("oi_change_24h_pct") is not None,
                "delta_liquid": delta_basis_reliable,
            },
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        }

    async def chart_candles(self, symbol: str, timeframe: str, limit: int) -> tuple[list[dict[str, Any]], str]:
        # Share one short-lived exchange response across viewers and request sizes.
        lock = self._chart_locks.setdefault((symbol, timeframe), asyncio.Lock())
        async with lock:
            rows, source = await self._cached(
                f"chart:{symbol}:{timeframe}", 4,
                lambda: self.candles(symbol, timeframe, 500, include_open=True),
            )
        return rows[-limit:], source

    async def candles(self, symbol_key: str, timeframe: str, limit: int = 400, *,
                      include_open: bool = False) -> tuple[list[dict[str, Any]], str]:
        meta = config.SYMBOLS[symbol_key]
        interval = config.TIMEFRAMES[timeframe]["seconds"]

        def available_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            now = int(time.time())
            return [row for row in rows if int(row["t"]) + (0 if include_open else interval) <= now]

        try:
            candles = available_rows(await self.binance_klines(meta["binance"], timeframe, limit + 1))
            if len(candles) >= 50:
                return candles[-limit:], "binance"
        except Exception:
            pass
        candles = available_rows(await self.delta_candles(meta["delta"], timeframe, limit))
        if len(candles) < 20:
            raise ExchangeError("insufficient candle data")
        return candles[-limit:], "delta"

    def health_snapshot(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        out: dict[str, Any] = {}
        for name, raw in self.health.items():
            item = dict(raw)
            fresh = False
            if item.get("last_ok"):
                try:
                    age = (now - datetime.fromisoformat(item["last_ok"])).total_seconds()
                    fresh = age <= 180
                except ValueError:
                    fresh = False
            item["fresh"] = fresh
            out[name] = item
        return out


def overall_status(snapshot: dict[str, Any]) -> str:
    """Live when every venue answered recently, degraded when one is stale.

    A single transient network error should not flip the terminal to degraded
    while prices are still flowing, so recency of the last success is used
    instead of the outcome of the most recent call.
    """
    venues = [v for k, v in snapshot.items() if k != "status"]
    if not venues:
        return "offline"
    fresh = sum(1 for v in venues if v.get("fresh"))
    if fresh == len(venues):
        return "live"
    return "degraded" if fresh else "offline"
