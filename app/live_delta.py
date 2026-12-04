from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from . import config


class LiveDeltaError(RuntimeError):
    def __init__(self, message: str, *, outcome_unknown: bool = False) -> None:
        super().__init__(message)
        self.outcome_unknown = outcome_unknown


def _write_environment(path: Path, lines: list[str]) -> None:
    # Replace in the same directory so interruption cannot truncate other keys.
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write("\n".join(lines).rstrip() + "\n")
            output.flush()
            os.fsync(output.fileno())
        except BaseException:
            output.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class LiveDeltaBroker:
    """Conservative Delta Exchange REST adapter.

    Credentials are injected from server configuration only. This adapter never
    exposes a key or secret to an API response.
    """

    def __init__(self) -> None:
        self.api_key = ""
        self.api_secret = ""
        self.enabled = False
        self.require_confirmation = True
        self.max_notional_usd = config.DELTA_MAX_NOTIONAL_USD
        self._account: dict[str, Any] | None = None
        self._account_error: str | None = None
        self._position_error: str | None = None
        self._positions_updated_at: str | None = None
        self._execution_error: str | None = None
        self._positions: dict[str, dict[str, Any]] = {}
        self._open_orders: list[dict[str, Any]] = []
        self._order_lock = asyncio.Lock()
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(config.HTTP_TIMEOUT, connect=6.0),
            headers={"User-Agent": config.USER_AGENT, "Accept": "application/json"},
            follow_redirects=False,
        )
        self._products: dict[str, dict[str, Any]] = {}
        if config.DELTA_LIVE_ENABLED and config.DELTA_API_KEY and config.DELTA_API_SECRET:
            self.api_key = config.DELTA_API_KEY
            self.api_secret = config.DELTA_API_SECRET
            self.require_confirmation = True

    async def close(self) -> None:
        await self.client.aclose()

    def configure(
        self,
        api_key: str,
        api_secret: str,
        require_confirmation: bool = True,
        persist: bool = True,
    ) -> None:
        api_key = api_key.strip()
        api_secret = api_secret.strip()
        if not api_key or not api_secret:
            raise LiveDeltaError("Both Delta API key and secret are required")
        if not require_confirmation:
            raise LiveDeltaError("Live Delta trades must retain manual confirmation")
        if "\n" in api_key or "\r" in api_key or "\n" in api_secret or "\r" in api_secret:
            raise LiveDeltaError("Credentials cannot contain line breaks")
        self.enabled = False
        self.api_key = api_key
        self.api_secret = api_secret
        self.require_confirmation = True
        if persist:
            self._persist_credentials(True)

    def _persist_credentials(self, require_confirmation: bool) -> None:
        env_path = config.ENV_FILE
        existing = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
        replacements = {
            "DELTA_API_KEY": self.api_key,
            "DELTA_API_SECRET": self.api_secret,
            "DELTA_LIVE_ENABLED": "true",
            "DELTA_REQUIRE_CONFIRMATION": "true",
        }
        lines = existing.splitlines()
        seen: set[str] = set()
        out: list[str] = []
        for line in lines:
            key = line.split("=", 1)[0].strip() if "=" in line else ""
            if key in replacements:
                out.append(f"{key}={replacements[key]}")
                seen.add(key)
            else:
                out.append(line)
        for key, value in replacements.items():
            if key not in seen:
                out.append(f"{key}={value}")
        _write_environment(env_path, out)

    @staticmethod
    def _persist_live_enabled(enabled: bool) -> None:
        env_path = config.ENV_FILE
        existing = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
        key = "DELTA_LIVE_ENABLED"
        value = "true" if enabled else "false"
        lines = existing.splitlines()
        replaced = False
        out = []
        for line in lines:
            if line.split("=", 1)[0].strip() == key and "=" in line:
                out.append(f"{key}={value}")
                replaced = True
            else:
                out.append(line)
        if not replaced:
            out.append(f"{key}={value}")
        _write_environment(env_path, out)

    def status(self) -> dict[str, Any]:
        return {
            "configured": bool((self.api_key and self.api_secret) or (config.DELTA_API_KEY and config.DELTA_API_SECRET)),
            "enabled": self.enabled,
            "venue": "Delta India Demo" if config.DELTA_ENVIRONMENT == "india_demo" else "Delta India",
            "environment": config.DELTA_ENVIRONMENT,
            "base_url": config.DELTA_BASE_URL,
            "require_confirmation": self.require_confirmation,
            "max_notional_usd": self.max_notional_usd,
            "account": self._account,
            "account_error": self._account_error,
            "position_sync_error": self._position_error,
            "positions_updated_at": self._positions_updated_at,
            "execution_error": self._execution_error,
            "positions": self.positions_view(),
        }

    def clear_credentials(self) -> None:
        self.api_key = ""
        self.api_secret = ""
        self.enabled = False
        self._account = None
        self._account_error = None
        self._products.clear()
        self._positions.clear()
        self._open_orders.clear()
        self._position_error = None
        self._positions_updated_at = None
        self._execution_error = None

    def _headers(self, method: str, path: str, query: str, payload: str) -> dict[str, str]:
        key, secret = self.api_key, self.api_secret
        if not key and method == "GET" and path == "/v2/wallet/balances":
            key, secret = config.DELTA_API_KEY, config.DELTA_API_SECRET
        if not key or not secret:
            raise LiveDeltaError("Delta credentials are not configured")
        timestamp = str(int(time.time()))
        prehash = method + timestamp + path + query + payload
        signature = hmac.new(
            secret.encode("utf-8"),
            prehash.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return {
            "api-key": key,
            "timestamp": timestamp,
            "signature": signature,
            "Content-Type": "application/json",
        }

    async def request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        authenticated: bool = True,
    ) -> dict[str, Any]:
        method = method.upper()
        encoded_params = httpx.QueryParams(params or {})
        query = f"?{encoded_params}" if params else ""
        body = json.dumps(payload, separators=(",", ":")) if payload is not None else ""
        headers = self._headers(method, path, query, body) if authenticated else {}
        try:
            response = await self.client.request(
                method,
                f"{config.DELTA_BASE_URL}{path}",
                params=params,
                content=body or None,
                headers=headers,
            )
        except httpx.TransportError as exc:
            raise LiveDeltaError(
                f"Delta network request failed: {exc}",
                outcome_unknown=method in {"POST", "PUT", "DELETE"},
            ) from exc
        try:
            data = response.json()
        except ValueError as exc:
            raise LiveDeltaError(
                f"Invalid Delta response ({response.status_code})",
                outcome_unknown=method in {"POST", "PUT", "DELETE"},
            ) from exc
        if not isinstance(data, dict) or 300 <= response.status_code < 400:
            raise LiveDeltaError("Unexpected Delta response", outcome_unknown=method != "GET")
        if response.status_code >= 500:
            raise LiveDeltaError(
                f"Delta returned HTTP {response.status_code}",
                outcome_unknown=method in {"POST", "PUT", "DELETE"},
            )
        if response.status_code >= 400 or (isinstance(data, dict) and data.get("success") is False):
            error = data.get("error") if isinstance(data, dict) else None
            error_code = error.get("code") if isinstance(error, dict) else None
            if error_code == "invalid_api_key":
                environment = (
                    "India production (keys created at delta.exchange)"
                    if config.DELTA_ENVIRONMENT == "india"
                    else "India demo (keys created at demo.delta.exchange)"
                )
                raise LiveDeltaError(
                    f"Delta rejected this API key at {config.DELTA_BASE_URL} "
                    f"(invalid_api_key). AURUM is configured for {environment}; "
                    "check that the key is active and its matching secret belongs to this environment. "
                    "A failed verification does not save the credentials."
                )
            code = str(error_code or "request_rejected")
            raise LiveDeltaError(f"Delta HTTP {response.status_code}: {code[:80]}")
        return data

    async def verify(self) -> dict[str, Any]:
        account = await self.refresh_account()
        await self.load_products()
        self.enabled = True
        try:
            await self.refresh_positions()
        except BaseException:
            self.enabled = False
            raise
        self._execution_error = None
        return {"account": account, "products": len(self._products)}

    @staticmethod
    def _amount(value: Any, field: str) -> float:
        try:
            amount = float(value)
        except (TypeError, ValueError) as exc:
            raise LiveDeltaError(f"Delta wallet returned an invalid {field}") from exc
        if not math.isfinite(amount):
            raise LiveDeltaError(f"Delta wallet returned an invalid {field}")
        return amount

    async def refresh_account(self) -> dict[str, Any]:
        try:
            response = await self.request("GET", "/v2/wallet/balances")
            rows = response.get("result")
            if isinstance(rows, dict):
                rows = [rows]
            if not isinstance(rows, list):
                raise LiveDeltaError("Delta wallet response did not contain balance rows")

            assets = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                asset = row.get("asset_symbol") or row.get("symbol") or row.get("asset")
                if isinstance(asset, dict):
                    asset = asset.get("symbol")
                if not asset:
                    continue
                if "available_balance" not in row:
                    raise LiveDeltaError("Delta wallet response is missing available_balance")
                available = self._amount(row["available_balance"], "available balance")
                total_value = row.get("balance") or row.get("total_balance") or available
                total = self._amount(total_value, "total balance")
                position_margin = self._amount(row.get("position_margin") or 0, "position margin")
                order_margin = self._amount(row.get("order_margin") or 0, "order margin")
                assets.append({
                    "asset": str(asset),
                    "available_balance": available,
                    "total_balance": total,
                    "position_margin": position_margin,
                    "order_margin": order_margin,
                    "locked_balance": max(0.0, total - available),
                })
            if not assets:
                raise LiveDeltaError("Delta wallet returned no usable balances")

            self._account = {
                "assets": assets,
                "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            self._account_error = None
            return self._account
        except Exception as exc:
            self._account_error = str(exc)[:240]
            raise

    async def load_products(self) -> None:
        products: dict[str, dict[str, Any]] = {}
        symbols = sorted({item["delta"] for item in config.SYMBOLS.values()})
        for symbol in symbols:
            response = await self.request("GET", f"/v2/products/{symbol}", authenticated=False)
            product = response.get("result")
            if not isinstance(product, dict) or product.get("symbol") != symbol:
                raise LiveDeltaError(f"Delta product not found: {symbol}")
            if product.get("state") != "live" or product.get("trading_status") != "operational":
                raise LiveDeltaError(f"Delta product is not tradable: {symbol}")
            products[symbol] = product
        self._products = products

    async def product(self, symbol: str) -> dict[str, Any]:
        if not self._products:
            await self.load_products()
        product = self._products.get(symbol)
        if not product:
            raise LiveDeltaError(f"Delta product not found: {symbol}")
        return product

    async def get_position(self, product_id: int) -> dict[str, Any]:
        response = await self.request(
            "GET",
            "/v2/positions",
            params={"product_id": product_id},
        )
        position = response.get("result")
        if isinstance(position, list):
            position = next(
                (row for row in position if int(row.get("product_id") or 0) == product_id),
                None,
            )
        if not isinstance(position, dict) or "size" not in position:
            raise LiveDeltaError(f"Delta did not return a usable position for product {product_id}")
        self._amount(position["size"], "position size")
        return position

    async def _get_open_orders(self, product_ids: list[int]) -> list[dict[str, Any]]:
        response = await self.request(
            "GET",
            "/v2/orders",
            params={
                "product_ids": ",".join(str(product_id) for product_id in product_ids),
                "states": "open,pending",
            },
        )
        orders = response.get("result")
        if not isinstance(orders, list):
            raise LiveDeltaError("Delta did not return a usable open-order list")
        return [order for order in orders if isinstance(order, dict)]

    async def refresh_positions(self) -> list[dict[str, Any]]:
        try:
            if not self._products:
                await self.load_products()
            products = list(self._products.values())
            positions = await asyncio.gather(
                *[self.get_position(int(product["id"])) for product in products]
            )
            orders = await self._get_open_orders([int(product["id"]) for product in products])
            self._positions = {
                str(position.get("product_symbol") or product["symbol"]): position
                for product, position in zip(products, positions)
            }
            self._open_orders = orders
            self._position_error = None
            positions_view = self.positions_view()
            self._positions_updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            unprotected = [
                position["contract"] for position in positions_view
                if position["protection_status"] != "protected"
            ]
            if unprotected:
                raise LiveDeltaError(
                    "Open Delta position(s) lack a verified reduce-only stop: "
                    + ", ".join(unprotected)
                )
            return positions_view
        except Exception as exc:
            self._position_error = str(exc)[:240]
            if isinstance(exc, LiveDeltaError):
                raise
            raise LiveDeltaError(f"Could not reconcile Delta positions: {exc}") from exc

    def positions_view(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for symbol, position in self._positions.items():
            signed_size = self._contract_count(position.get("size") or 0, "position size")
            contracts = abs(signed_size)
            if contracts == 0:
                continue
            product = self._products.get(symbol)
            if not product:
                continue
            contract_value = self._amount(product.get("contract_value"), "contract value")
            entry = self._amount(position.get("entry_price"), "position entry price")
            mark_value = position.get("mark_price")
            mark = self._amount(mark_value, "position mark price") if mark_value is not None else entry
            side = str(position.get("side") or ("long" if signed_size > 0 else "short")).lower()
            if side in {"buy", "long"}:
                side = "long"
                direction = 1
            elif side in {"sell", "short"}:
                side = "short"
                direction = -1
            else:
                raise LiveDeltaError(f"Delta returned an invalid position side for {symbol}")
            stop_order = next(
                (
                    order for order in self._open_orders
                    if int(order.get("product_id") or 0) == int(product["id"])
                    and order.get("stop_order_type") == "stop_loss_order"
                    and order.get("reduce_only") is True
                    and self._contract_count(order.get("size"), "protective stop size") == contracts
                ),
                None,
            )
            take_profit_order = next(
                (
                    order for order in self._open_orders
                    if int(order.get("product_id") or 0) == int(product["id"])
                    and order.get("stop_order_type") == "take_profit_order"
                    and order.get("reduce_only") is True
                    and self._contract_count(order.get("size"), "take-profit size") == contracts
                ),
                None,
            )
            stop_value = stop_order.get("stop_price") if stop_order else None
            stop = self._amount(stop_value, "protective stop") if stop_value is not None else None
            take_profit_value = (
                take_profit_order.get("stop_price") or take_profit_order.get("limit_price")
                if take_profit_order
                else None
            )
            take_profit = (
                self._amount(take_profit_value, "protective take profit")
                if take_profit_value is not None
                else None
            )
            risk_usd = abs(entry - stop) * contracts * contract_value if stop is not None else 0.0
            pnl_value = position.get("unrealized_pnl")
            pnl = (
                self._amount(pnl_value, "unrealized PnL")
                if pnl_value is not None
                else (mark - entry) * direction * contracts * contract_value
            )
            opened_at = position.get("created_at") or datetime.now(timezone.utc).isoformat(timespec="seconds")
            out.append({
                "id": f"delta:{symbol}",
                "symbol": next(
                    (app_symbol for app_symbol, item in config.SYMBOLS.items() if item["delta"] == symbol),
                    symbol,
                ),
                "contract": symbol,
                "side": side,
                "qty": contracts,
                "entry": entry,
                "mark": mark,
                "stop": stop,
                "tp1": None,
                "tp2": take_profit,
                "pnl": pnl,
                "pnl_net": pnl,
                "funding": 0.0,
                "r": pnl / risk_usd if risk_usd else 0.0,
                "progress": 0.0,
                "tp1_hit": False,
                "strategy": "Delta Exchange position",
                "timeframe": None,
                "confidence": None,
                "regime": None,
                "session": None,
                "age_min": 0.0,
                "source": "delta_live",
                "notional": mark * contracts * contract_value,
                "risk_usd": risk_usd,
                "protection_status": "protected" if stop_order else "UNPROTECTED",
                "protective_stop_id": stop_order.get("id") if stop_order else None,
                "protective_take_profit_id": take_profit_order.get("id") if take_profit_order else None,
                "opened_at": opened_at,
            })
        return out

    async def preview_market(
        self,
        opportunity: dict[str, Any],
        notional_limit: float | None = None,
        contracts: int | None = None,
    ) -> dict[str, Any]:
        if not self.enabled:
            raise LiveDeltaError("Live Delta adapter is not enabled")
        if not opportunity.get("actionable"):
            raise LiveDeltaError("This setup is not currently actionable; no live order will be placed.")
        if opportunity.get("data_quality_ok") is False:
            raise LiveDeltaError("Data quality is below the execution threshold")
        settings = opportunity.get("_live_settings") or {}
        score = self._amount(opportunity.get("score"), "setup score")
        min_score = self._amount(settings.get("min_score", 64), "minimum setup score")
        if score < min_score:
            raise LiveDeltaError("Setup score is below the configured live-trading threshold.")

        symbol = opportunity["symbol"]
        if symbol not in config.SYMBOLS:
            raise LiveDeltaError(f"Unsupported live symbol: {symbol}")
        delta_symbol = config.SYMBOLS[symbol]["delta"]
        product = await self.product(delta_symbol)
        if product.get("contract_type") != "perpetual_futures":
            raise LiveDeltaError(f"Unsupported Delta contract type: {delta_symbol}")
        await self.refresh_positions()
        existing_positions = self.positions_view()
        if any(position["contract"] == delta_symbol for position in existing_positions):
            raise LiveDeltaError(
                f"Delta already has an open {delta_symbol} position; manage or close it before opening another."
            )
        max_positions = int((opportunity.get("_live_settings") or {}).get("max_positions", 3))
        if len(existing_positions) >= max_positions:
            raise LiveDeltaError("Delta maximum concurrent positions reached; no order will be placed.")
        if any(int(order.get("product_id") or 0) == int(product["id"]) for order in self._open_orders):
            raise LiveDeltaError(
                f"Delta has an active {delta_symbol} order; reconcile or cancel it before opening another."
            )

        ticker_response = await self.request(
            "GET",
            f"/v2/tickers/{delta_symbol}",
            authenticated=False,
        )
        ticker = ticker_response.get("result")
        if isinstance(ticker, list):
            ticker = next((row for row in ticker if row.get("symbol") == delta_symbol), None)
        if not isinstance(ticker, dict):
            raise LiveDeltaError(f"Delta ticker unavailable: {delta_symbol}")
        timestamp = ticker.get("timestamp")
        if timestamp is None:
            raise LiveDeltaError("Delta quote timestamp unavailable")
        ticker_time = self._amount(timestamp, "ticker timestamp")
        if ticker_time > 100_000_000_000_000:
            ticker_time /= 1_000_000
        elif ticker_time > 100_000_000_000:
            ticker_time /= 1_000
        quote_age = time.time() - ticker_time
        if quote_age < -5 or quote_age > 15:
            raise LiveDeltaError(f"Delta quote is stale ({quote_age:.1f}s old); no live order will be placed.")
        quotes = ticker.get("quotes") or {}
        side = opportunity.get("side")
        if side not in {"long", "short"}:
            raise LiveDeltaError("Unsupported trade direction")
        bid = self._amount(quotes.get("best_bid"), "best bid")
        ask = self._amount(quotes.get("best_ask"), "best ask")
        if bid <= 0 or ask < bid:
            raise LiveDeltaError(f"Delta order book is invalid: {delta_symbol}")
        price = ask if side == "long" else bid
        if price <= 0:
            raise LiveDeltaError(f"Delta ticker has no executable quote: {delta_symbol}")
        spread_bps = (ask - bid) / ((ask + bid) / 2) * 10_000
        max_spread_bps = self._amount(settings.get("max_spread_bps", 12), "maximum spread")
        if spread_bps > max_spread_bps:
            raise LiveDeltaError(
                f"Delta spread {spread_bps:.1f} bps exceeds the {max_spread_bps:.1f} bps execution cap."
            )
        tick_size = self._amount(product.get("tick_size"), "product tick size")
        if tick_size <= 0:
            raise LiveDeltaError(f"Delta product has no usable tick size: {delta_symbol}")
        max_slippage_bps = self._amount(
            settings.get("delta_max_slippage_bps", config.DELTA_MAX_SLIPPAGE_BPS),
            "maximum slippage",
        )
        if max_slippage_bps <= 0:
            raise LiveDeltaError("Maximum live slippage must be positive")
        raw_limit = price * (
            1 + max_slippage_bps / 10_000
            if side == "long"
            else 1 - max_slippage_bps / 10_000
        )
        tick_count = raw_limit / tick_size
        limit_price = (
            math.floor(tick_count + 1e-12) * tick_size
            if side == "long"
            else math.ceil(tick_count - 1e-12) * tick_size
        )

        stop = self._amount(opportunity.get("stop"), "stop price")
        if (side == "long" and stop >= price) or (side == "short" and stop <= price):
            raise LiveDeltaError("Delta price is beyond the setup stop; refresh the opportunity")
        target = self._amount(opportunity.get("tp2"), "take-profit price")
        if (side == "long" and target <= price) or (side == "short" and target >= price):
            raise LiveDeltaError("Delta price is beyond the setup take-profit; refresh the opportunity")

        settling_asset = product.get("settling_asset") or {}
        currency = settling_asset.get("symbol") if isinstance(settling_asset, dict) else str(settling_asset)
        if currency != "USD":
            raise LiveDeltaError(
                f"Live sizing for {delta_symbol} requires USD-settled collateral; Delta reports {currency or 'unknown'}"
            )

        account = await self.refresh_account()
        wallet_asset = next((row for row in account["assets"] if row["asset"] == currency), None)
        if not wallet_asset:
            raise LiveDeltaError(f"Delta wallet did not return an available {currency} balance")
        available_balance = float(wallet_asset["available_balance"])
        if available_balance <= 0:
            return {
                "executable": False,
                "reason": f"Available {currency} balance is zero; no order will be placed.",
                "currency": currency,
                "available_balance": available_balance,
                "size": 0,
            }

        try:
            contract_value = float(product.get("contract_value"))
        except (TypeError, ValueError) as exc:
            raise LiveDeltaError(f"Delta product has no usable contract value: {delta_symbol}") from exc
        if not math.isfinite(contract_value) or contract_value <= 0:
            raise LiveDeltaError(f"Delta product has no usable contract value: {delta_symbol}")
        risk_per_contract = abs(price - stop) * contract_value
        notional_per_contract = price * contract_value
        if risk_per_contract <= 0 or notional_per_contract <= 0:
            raise LiveDeltaError("Invalid stop distance")

        configured_limit = float(
            notional_limit
            if notional_limit is not None
            else settings.get("max_live_notional_usd", self.max_notional_usd)
        )
        if not math.isfinite(configured_limit) or configured_limit <= 0:
            raise LiveDeltaError("Maximum live notional must be a positive finite amount")
        leverage_cap = self._amount(product.get("default_leverage"), "Delta product leverage")
        if leverage_cap <= 0:
            raise LiveDeltaError("Delta product returned an invalid leverage value")
        leverage_cap = min(200.0, leverage_cap)
        configured_limit = min(configured_limit, self.max_notional_usd)
        notional_cap = min(configured_limit, available_balance * leverage_cap * 0.8)
        capped_notional_per_contract = max(price, limit_price) * contract_value
        notional_size = math.floor(notional_cap / capped_notional_per_contract + 1e-12)
        position_limit = self._contract_count(product.get("position_size_limit") or 0, "position size limit")
        min_size = self._contract_count(
            product.get("minimum_order_size")
            or product.get("min_order_size")
            or product.get("order_size_min")
            or 1,
            "minimum order size",
        )
        maximum_size = min(notional_size, position_limit or notional_size)
        size = min_size if contracts is None else self._contract_count(contracts, "requested contract size")
        if size <= 0:
            raise LiveDeltaError("Requested contract size must be a positive whole number")
        estimated_risk = size * risk_per_contract
        estimated_notional = size * notional_per_contract
        risk_pct_of_balance = estimated_risk / available_balance * 100.0
        blockers: list[str] = []
        required_balance = 0.0
        if size < min_size:
            blockers.append(f"requested quantity {size} is below the product minimum of {min_size} contract(s)")
        if size > notional_size:
            if configured_limit < size * capped_notional_per_contract:
                blockers.append(
                    f"{size}-contract notional at the price cap {size * capped_notional_per_contract:.2f} {currency} "
                    f"exceeds the {configured_limit:.2f} {currency} live notional cap"
                )
            else:
                required_balance = size * capped_notional_per_contract / (leverage_cap * 0.8)
                blockers.append(
                    f"available collateral and Delta's {leverage_cap:.1f}× product leverage support at most "
                    f"{notional_size} contract(s); {size} requested needs about "
                    f"{required_balance:.2f} {currency} available balance"
                )
        if position_limit and size > position_limit:
            blockers.append(
                f"requested quantity {size} exceeds the product position limit of {position_limit} contract(s)"
            )
        if blockers:
            return {
                "executable": False,
                "reason": f"No order will be placed: {'; '.join(blockers)}.",
                "symbol": delta_symbol,
                "currency": currency,
                "available_balance": available_balance,
                "estimated_risk": estimated_risk,
                "risk_pct_of_balance": risk_pct_of_balance,
                "risk_per_contract": risk_per_contract,
                "notional": estimated_notional,
                "leverage_cap": leverage_cap,
                "minimum_balance_required": required_balance or None,
                "blockers": blockers,
                "minimum_size": min_size,
                "maximum_size": maximum_size,
                "size": size,
            }

        return {
            "executable": True,
            "symbol": delta_symbol,
            "currency": currency,
            "available_balance": available_balance,
            "estimated_risk": estimated_risk,
            "risk_pct_of_balance": risk_pct_of_balance,
            "risk_per_contract": risk_per_contract,
            "notional": estimated_notional,
            "notional_cap": notional_cap,
            "leverage_cap": leverage_cap,
            "entry_price": price,
            "stop_price": stop,
            "limit_price": limit_price,
            "spread_bps": spread_bps,
            "max_slippage_bps": max_slippage_bps,
            "minimum_size": min_size,
            "maximum_size": maximum_size,
            "size": size,
        }

    async def open_market(
        self,
        opportunity: dict[str, Any],
        notional_limit: float | None = None,
        contracts: int | None = None,
    ) -> dict[str, Any]:
        async with self._order_lock:
            preview = await self.preview_market(
                opportunity,
                notional_limit,
                contracts=contracts,
            )
            if not preview.get("executable"):
                raise LiveDeltaError(str(preview.get("reason") or "Live order is not executable"))

            symbol = opportunity["symbol"]
            delta_symbol = config.SYMBOLS[symbol]["delta"]
            product = await self.product(delta_symbol)
            size = int(preview["size"])
            client_id = self._client_order_id("aur-e-", str(opportunity["id"]))
            payload = {
                "product_id": int(product["id"]),
                "size": size,
                "side": "buy" if opportunity["side"] == "long" else "sell",
                "order_type": "limit_order",
                "limit_price": str(preview["limit_price"]),
                "time_in_force": "ioc",
                "client_order_id": client_id,
            }
            order = await self._post_order(payload, client_id)
            try:
                order = await self._reconcile_ioc_order(order, int(product["id"]))
                filled_size = self._filled_size(order, size)
            except LiveDeltaError as reconcile_error:
                self._disarm("Delta entry fill could not be reconciled; checking order state before any close.")
                try:
                    active_orders = await self._get_open_orders([int(product["id"])])
                except Exception as inspect_error:
                    self._execution_error = (
                        f"CRITICAL: entry order state is uncertain and active orders could not be checked: "
                        f"{inspect_error}"
                    )[:240]
                    raise LiveDeltaError(
                        "CRITICAL: Delta entry status is uncertain and active orders could not be checked. "
                        "No further order was sent; inspect Delta immediately and do not retry this entry."
                    ) from inspect_error
                if any(
                    str(active_order.get("client_order_id") or "") == client_id
                    for active_order in active_orders
                ):
                    self._execution_error = (
                        "CRITICAL: the Delta entry order may still be active; manual cancellation and position "
                        "verification are required."
                    )
                    raise LiveDeltaError(
                        "CRITICAL: Delta entry order remains active after reconciliation failed. An emergency "
                        "close was not sent because the entry could still fill; cancel it and verify the position "
                        "in Delta before retrying."
                    ) from reconcile_error
                try:
                    await self._emergency_close(product)
                except Exception as close_error:
                    self._execution_error = (
                        f"CRITICAL: entry fill reconciliation and emergency close failed: {close_error}"
                    )[:240]
                    raise LiveDeltaError(
                        "CRITICAL: Delta entry status could not be reconciled and the emergency close failed. "
                        "Check Delta immediately; do not retry this entry."
                    ) from close_error
                self._execution_error = (
                    "Entry status could not be reconciled; emergency close was confirmed and live entries are disabled."
                )
                raise LiveDeltaError(
                    "Delta entry status could not be reconciled. A reduce-only emergency close was confirmed; "
                    "live entries are disabled."
                ) from reconcile_error
            if not filled_size:
                return {
                    "venue": "delta",
                    "order": order,
                    "contract": delta_symbol,
                    "size": 0,
                    "requested_size": size,
                    "filled": False,
                    "sizing": preview,
                }

            try:
                protection = await self._attach_protection(
                    delta_symbol, product, opportunity, filled_size
                )
            except Exception as protection_error:
                self._disarm("Protective bracket verification failed; attempting emergency close.")
                try:
                    await self._emergency_close(product)
                except Exception as close_error:
                    self._execution_error = (
                        f"CRITICAL: entry filled but bracket verification and emergency close failed: {close_error}"
                    )[:240]
                    raise LiveDeltaError(
                        f"CRITICAL: Delta filled {filled_size} {delta_symbol} contracts, but the protective "
                        "bracket could not be verified and the emergency close failed. Check Delta immediately; "
                        "do not retry this entry."
                    ) from close_error
                self._execution_error = (
                    "Protective bracket verification failed; emergency close was confirmed and live entries are disabled."
                )
                raise LiveDeltaError(
                    f"Delta filled {filled_size} {delta_symbol} contracts, but its protective bracket was not "
                    "verified. A reduce-only emergency close was confirmed; live entries are disabled."
                ) from protection_error

            self._execution_error = None
            try:
                await self.refresh_positions()
            except LiveDeltaError:
                pass
            return {
                "venue": "delta",
                "order": order,
                "contract": delta_symbol,
                "size": filled_size,
                "requested_size": size,
                "filled": True,
                "average_fill_price": self._amount(
                    order.get("average_fill_price") or preview["entry_price"],
                    "average fill price",
                ),
                "protective_stop": protection["stop"],
                "protective_take_profit": protection["take_profit"],
                "sizing": preview,
            }

    @staticmethod
    def _client_order_id(prefix: str, seed: str) -> str:
        digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
        return f"{prefix}{digest}"[:32]

    def _disarm(self, reason: str) -> None:
        self.enabled = False
        self._execution_error = reason[:240]
        try:
            self._persist_live_enabled(False)
        except OSError as exc:
            self._execution_error = f"{self._execution_error} Could not persist disabled state: {exc}"[:240]

    def disable_entries(self, reason: str) -> None:
        self._disarm(reason)

    async def _lookup_order(self, client_id: str) -> dict[str, Any] | None:
        try:
            response = await self.request(
                "GET",
                f"/v2/orders/client_order_id/{client_id}",
            )
        except LiveDeltaError as exc:
            message = str(exc).lower()
            if "http 404" in message or "not_found" in message or "not found" in message:
                return None
            raise
        order = response.get("result")
        return order if isinstance(order, dict) else None

    async def _get_order(self, order_id: Any) -> dict[str, Any]:
        response = await self.request("GET", f"/v2/orders/{order_id}")
        order = response.get("result")
        if not isinstance(order, dict):
            raise LiveDeltaError(f"Delta did not return order {order_id}")
        return order

    async def _post_order(
        self,
        payload: dict[str, Any],
        client_id: str,
    ) -> dict[str, Any]:
        try:
            response = await self.request("POST", "/v2/orders", payload=payload)
        except LiveDeltaError as exc:
            if not exc.outcome_unknown:
                raise
            try:
                order = await self._lookup_order(client_id)
            except LiveDeltaError as lookup_error:
                self._disarm("Delta order outcome could not be reconciled; manual account review is required.")
                raise LiveDeltaError(
                    "Delta's order response was ambiguous and its status could not be reconciled. "
                    "Live entries are disabled; inspect Delta before retrying."
                ) from lookup_error
            if order is None:
                self._disarm("Delta order outcome could not be reconciled; manual account review is required.")
                raise LiveDeltaError(
                    "Delta's order response was ambiguous and no matching order could be found. "
                    "Live entries are disabled; inspect Delta before retrying."
                ) from exc
            return order

        order = response.get("result")
        if isinstance(order, dict) and order.get("id") is not None:
            return order
        try:
            order = await self._lookup_order(client_id)
        except LiveDeltaError as exc:
            self._disarm("Delta accepted an order but its result could not be reconciled.")
            raise LiveDeltaError(
                "Delta may have accepted the order, but the response omitted its order id and status lookup failed. "
                "Live entries are disabled; inspect Delta before retrying."
            ) from exc
        if order is None:
            self._disarm("Delta accepted an order but its result could not be reconciled.")
            raise LiveDeltaError(
                "Delta may have accepted the order, but returned no order id and no matching order was found. "
                "Live entries are disabled; inspect Delta before retrying."
            )
        return order

    async def _reconcile_ioc_order(
        self,
        order: dict[str, Any],
        product_id: int,
    ) -> dict[str, Any]:
        order_id = order.get("id")
        if order_id is None:
            self._disarm("Delta returned an order without an id; order state is unknown.")
            raise LiveDeltaError(
                "Delta returned an order without an id. Live entries are disabled; inspect Delta before retrying."
            )
        state = str(order.get("state") or "").lower()
        for attempt in range(6):
            if state in {"closed", "cancelled"}:
                try:
                    latest = await self._get_order(order_id)
                except LiveDeltaError as exc:
                    self._disarm("Delta could not confirm the final entry-order status.")
                    raise LiveDeltaError(
                        "Delta did not confirm the final order status. Live entries are disabled; inspect Delta."
                    ) from exc
                latest_state = str(latest.get("state") or "").lower()
                if latest_state in {"closed", "cancelled"}:
                    return latest
                order = latest
                state = latest_state
            elif state not in {"open", "pending"}:
                break
            if attempt == 0 and state in {"open", "pending"}:
                try:
                    await self.request(
                        "DELETE",
                        "/v2/orders",
                        payload={"id": order_id, "product_id": product_id},
                    )
                except LiveDeltaError:
                    pass
            if attempt == 5:
                break
            await asyncio.sleep(0.15)
            try:
                order = await self._get_order(order_id)
            except LiveDeltaError as exc:
                self._disarm("Delta could not reconcile the final entry-order status.")
                raise LiveDeltaError(
                    "Delta order status could not be reconciled. Live entries are disabled; inspect Delta."
                ) from exc
            state = str(order.get("state") or "").lower()
        if state not in {"closed", "cancelled"}:
            self._disarm("Delta entry order did not reach a terminal state.")
            raise LiveDeltaError(
                "Delta entry order remains active or has an unknown state after cancellation. "
                "Live entries are disabled; inspect Delta before retrying."
            )
        return order

    def _filled_size(self, order: dict[str, Any], requested_size: int) -> int:
        try:
            order_size = self._contract_count(order["size"], "order size")
            unfilled_size = self._contract_count(order["unfilled_size"], "unfilled size")
        except (KeyError, TypeError, ValueError, LiveDeltaError) as exc:
            self._disarm("Delta order response omitted fill quantities.")
            raise LiveDeltaError(
                "Delta did not return reliable fill quantities. Live entries are disabled; inspect Delta before retrying."
            ) from exc
        if order_size != requested_size or not 0 <= unfilled_size <= order_size:
            self._disarm("Delta order fill quantities did not match the submitted order.")
            raise LiveDeltaError(
                "Delta returned inconsistent order quantities. Live entries are disabled; inspect Delta before retrying."
            )
        if str(order.get("state") or "").lower() not in {"closed", "cancelled"}:
            self._disarm("Delta order fill state was not terminal.")
            raise LiveDeltaError(
                "Delta order fill state was not final. Live entries are disabled; inspect Delta before retrying."
            )
        return order_size - unfilled_size

    @classmethod
    def _contract_count(cls, value: Any, field: str) -> int:
        count = cls._amount(value, field)
        if not count.is_integer():
            raise LiveDeltaError(f"Delta returned a non-integer {field}")
        return int(count)

    async def _emergency_close(self, product: dict[str, Any]) -> None:
        product_id = int(product["id"])
        for _ in range(3):
            position = await self.get_position(product_id)
            remaining = abs(self._contract_count(position["size"], "position size"))
            if remaining == 0:
                return
            signed_size = float(position["size"])
            position_side = str(position.get("side") or "").lower()
            close_side = (
                "sell" if position_side in {"buy", "long"}
                else "buy" if position_side in {"sell", "short"}
                else "sell" if signed_size > 0
                else "buy"
            )
            client_id = self._client_order_id("aur-c-", f"{product_id}:{uuid4().hex}")
            close_order = await self._post_order({
                "product_id": product_id,
                "size": remaining,
                "side": close_side,
                "order_type": "market_order",
                "time_in_force": "ioc",
                "reduce_only": True,
                "client_order_id": client_id,
            }, client_id)
            close_order = await self._reconcile_ioc_order(close_order, product_id)
            if self._filled_size(close_order, remaining) == 0:
                raise LiveDeltaError("The reduce-only emergency close did not fill.")
        final_position = await self.get_position(product_id)
        if self._contract_count(final_position["size"], "position size") != 0:
            raise LiveDeltaError("Delta still reports an open position after the emergency close.")

    async def _attach_protection(
        self,
        delta_symbol: str,
        product: dict[str, Any],
        opportunity: dict[str, Any],
        size: int,
    ) -> dict[str, dict[str, Any]]:
        direction = "sell" if opportunity["side"] == "long" else "buy"
        stop_price = self._amount(opportunity.get("stop"), "stop price")
        target_price = self._amount(opportunity.get("tp2"), "take-profit price")
        if (
            opportunity["side"] == "long" and target_price <= stop_price
        ) or (
            opportunity["side"] == "short" and target_price >= stop_price
        ):
            raise LiveDeltaError("Delta bracket requires a take-profit beyond the stop price.")
        product_id = int(product["id"])
        bracket_payload = {
            "product_id": product_id,
            "product_symbol": delta_symbol,
            "stop_loss_order": {
                "order_type": "market_order",
                "stop_price": str(stop_price),
            },
            "take_profit_order": {
                "order_type": "limit_order",
                "stop_price": str(target_price),
                "limit_price": str(target_price),
            },
            "bracket_stop_trigger_method": "mark_price",
        }
        response = await self.request("POST", "/v2/orders/bracket", payload=bracket_payload)
        if response.get("success") is not True:
            raise LiveDeltaError("Delta did not confirm the protective bracket.")

        confirmed_orders = await self._get_open_orders([product_id])

        def find_confirmed_order(
            stop_order_type: str,
            expected_price: float,
            expected_order_type: str,
            expected_limit_price: float | None = None,
        ) -> dict[str, Any] | None:
            for candidate in confirmed_orders:
                if (
                    candidate.get("product_id") not in {product_id, str(product_id)}
                    or candidate.get("stop_order_type") != stop_order_type
                    or str(candidate.get("state") or "").lower() not in {"open", "pending"}
                    or candidate.get("order_type") != expected_order_type
                    or candidate.get("side") != direction
                    or candidate.get("reduce_only") is not True
                ):
                    continue
                try:
                    candidate_size = self._contract_count(candidate.get("size"), "bracket order size")
                    candidate_price = self._amount(candidate.get("stop_price"), "bracket trigger price")
                    candidate_tick = self._amount(product.get("tick_size"), "product tick size")
                    candidate_limit = (
                        self._amount(candidate.get("limit_price"), "bracket limit price")
                        if expected_limit_price is not None
                        else None
                    )
                except (TypeError, ValueError, LiveDeltaError):
                    continue
                tolerance = max(candidate_tick / 2, 1e-8)
                if (
                    candidate_size == size
                    and math.isclose(candidate_price, expected_price, rel_tol=0.0, abs_tol=tolerance)
                    and (
                        expected_limit_price is None
                        or (
                            candidate_limit is not None
                            and math.isclose(
                                candidate_limit,
                                expected_limit_price,
                                rel_tol=0.0,
                                abs_tol=tolerance,
                            )
                        )
                    )
                ):
                    return candidate
            return None

        stop_order = find_confirmed_order(
            "stop_loss_order",
            stop_price,
            "market_order",
        )
        take_profit_order = find_confirmed_order(
            "take_profit_order",
            target_price,
            "limit_order",
            target_price,
        )
        if stop_order is None or take_profit_order is None:
            missing = "stop" if stop_order is None else "take-profit"
            raise LiveDeltaError(
                f"Delta did not verify the full-size reduce-only protective {missing} for {delta_symbol}."
            )
        return {"stop": stop_order, "take_profit": take_profit_order}

    async def close_position(self, delta_symbol: str) -> dict[str, Any]:
        async with self._order_lock:
            return await self._close_position_locked(delta_symbol)

    async def _close_position_locked(self, delta_symbol: str) -> dict[str, Any]:
        product = await self.product(delta_symbol)
        product_id = int(product["id"])
        close_order: dict[str, Any] | None = None
        for _ in range(3):
            position = await self.get_position(product_id)
            remaining = abs(self._contract_count(position["size"], "position size"))
            if remaining == 0:
                break
            signed_size = float(position["size"])
            position_side = str(position.get("side") or "").lower()
            close_side = (
                "sell" if position_side in {"buy", "long"}
                else "buy" if position_side in {"sell", "short"}
                else "sell" if signed_size > 0
                else "buy"
            )
            client_id = self._client_order_id("aur-c-", f"{product_id}:{uuid4().hex}")
            order = await self._post_order({
                "product_id": product_id,
                "size": remaining,
                "side": close_side,
                "order_type": "market_order",
                "time_in_force": "ioc",
                "reduce_only": True,
                "client_order_id": client_id,
            }, client_id)
            order = await self._reconcile_ioc_order(order, product_id)
            if self._filled_size(order, remaining) == 0:
                raise LiveDeltaError("Delta did not fill the reduce-only close order.")
            close_order = order
        else:
            raise LiveDeltaError("Delta position remains open after repeated reduce-only close attempts.")

        position = await self.get_position(product_id)
        if self._contract_count(position["size"], "position size") != 0:
            raise LiveDeltaError("Delta still reports an open position after the close order.")

        orders = await self._get_open_orders([product_id])
        for active_order in orders:
            if str(active_order.get("client_order_id") or "").startswith("aur-s-"):
                await self.request(
                    "DELETE",
                    "/v2/orders",
                    payload={"id": active_order["id"], "product_id": product_id},
                )
        await self.refresh_positions()
        return {"contract": delta_symbol, "closed": True, "order": close_order}

    async def terminate_all(self) -> dict[str, Any]:
        async with self._order_lock:
            return await self._terminate_all_locked()

    async def _terminate_all_locked(self) -> dict[str, Any]:
        if not self.api_key or not self.api_secret:
            raise LiveDeltaError("Delta credentials are not configured")
        self._disarm("Termination requested; live entries are disabled")
        closed = await self.request("POST", "/v2/positions/close_all")
        await self._confirm_account_flat()
        cancelled = await self.request("DELETE", "/v2/orders/all")
        remaining = await self.request("GET", "/v2/orders", params={"states": "open,pending"})
        if remaining.get("result") != []:
            raise LiveDeltaError("Delta has not confirmed that all outstanding orders were cancelled")
        await self._confirm_account_flat()
        await self.refresh_positions()
        self._persist_live_enabled(False)
        return {"cancelled": cancelled.get("result"), "closed": closed.get("result"), "enabled": False}

    async def _confirm_account_flat(self) -> None:
        response = await self.request("GET", "/v2/positions/margined")
        positions = response.get("result")
        if not isinstance(positions, list) or any(
            not isinstance(position, dict) or self._amount(position.get("size"), "position size") != 0
            for position in positions
        ):
            raise LiveDeltaError("Delta has not confirmed that the account is flat")
