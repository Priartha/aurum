import asyncio
import time
import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app.live_delta import LiveDeltaBroker, LiveDeltaError


class LiveDeltaSizingTests(unittest.TestCase):
    def run_preview(
        self,
        available_balance: float,
        position_size: int = 0,
        notional_limit: float = 1000,
        risk_pct: float = 1,
        contracts: int | None = None,
        product_limit: int = 125000,
    ) -> dict:
        async def scenario() -> dict:
            broker = LiveDeltaBroker()
            broker.api_key = "test-api-key"
            broker.api_secret = "test-api-secret"
            broker.enabled = True
            broker._products["BTCUSD"] = {
                "id": 27,
                "symbol": "BTCUSD",
                "contract_type": "perpetual_futures",
                "contract_value": "0.001",
                "tick_size": "0.5",
                "default_leverage": "200",
                "contract_unit_currency": "BTC",
                "settling_asset": {"symbol": "USD"},
                "position_size_limit": product_limit,
            }

            async def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/v2/wallet/balances":
                    return httpx.Response(200, json={
                        "success": True,
                        "result": [{
                            "asset_symbol": "USD",
                            "available_balance": str(available_balance),
                            "balance": str(available_balance),
                            "position_margin": "0",
                            "order_margin": "0",
                        }],
                    })
                if request.url.path == "/v2/tickers/BTCUSD":
                    return httpx.Response(200, json={
                        "success": True,
                        "result": {
                            "symbol": "BTCUSD",
                            "mark_price": "50000",
                            "timestamp": int(time.time() * 1_000_000),
                            "quotes": {"best_ask": "50000", "best_bid": "49999"},
                        },
                    })
                if request.url.path == "/v2/positions":
                    return httpx.Response(200, json={
                        "success": True,
                        "result": {
                            "product_id": 27, "product_symbol": "BTCUSD", "size": position_size,
                            "entry_price": "50000", "mark_price": "50000",
                        },
                    })
                if request.url.path == "/v2/orders" and request.method == "GET":
                    orders = []
                    if position_size:
                        orders.append({
                            "id": 88,
                            "product_id": 27,
                            "stop_order_type": "stop_loss_order",
                            "reduce_only": True,
                            "size": abs(position_size),
                            "stop_price": "49500",
                            "state": "open",
                        })
                    return httpx.Response(200, json={"success": True, "result": orders})
                return httpx.Response(404)

            await broker.client.aclose()
            broker.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            opportunity = {
                "id": "test-opportunity",
                "symbol": "BTC",
                "side": "long",
                "actionable": True,
                "score": 80,
                "stop": 49500,
                "tp2": 51000,
                "size_mult": 1,
                "_live_settings": {
                    "risk_pct": risk_pct,
                    "leverage_cap": 5,
                    "max_live_notional_usd": notional_limit,
                    "_equity": 1_000_000,
                },
            }
            try:
                return await broker.preview_market(
                    opportunity,
                    notional_limit=notional_limit,
                    contracts=contracts,
                )
            finally:
                await broker.close()

        return asyncio.run(scenario())

    def test_defaults_manual_quantity_to_the_product_minimum(self) -> None:
        preview = self.run_preview(100)

        self.assertTrue(preview["executable"])
        self.assertEqual(preview["size"], preview["minimum_size"])
        self.assertEqual(preview["size"], 1)
        self.assertEqual(preview["available_balance"], 100)
        self.assertAlmostEqual(preview["estimated_risk"], 0.5)
        self.assertAlmostEqual(preview["risk_pct_of_balance"], 0.5)

    def test_manual_quantity_is_not_blocked_by_configured_risk_percentage(self) -> None:
        preview = self.run_preview(1000, risk_pct=0.1, contracts=3)

        self.assertTrue(preview["executable"])
        self.assertEqual(preview["size"], 3)
        self.assertAlmostEqual(preview["estimated_risk"], 1.5)
        self.assertAlmostEqual(preview["risk_pct_of_balance"], 0.15)

    def test_notional_cap_block_reports_its_actual_cause(self) -> None:
        preview = self.run_preview(1000, notional_limit=10, contracts=1)

        self.assertFalse(preview["executable"])
        self.assertIn("notional cap", preview["reason"])
        self.assertNotIn("risk budget", preview["reason"])

    def test_manual_size_remains_blocked_if_collateral_cap_does_not_support_it(self) -> None:
        preview = self.run_preview(0.1, contracts=1)

        self.assertFalse(preview["executable"])
        self.assertEqual(preview["size"], 1)
        self.assertIn("available collateral", preview["reason"])
        # Reserve collateral up to the IOC limit, including one tick of rounding.
        self.assertAlmostEqual(preview["minimum_balance_required"], 0.3128125, delta=0.000004)

    def test_two_manual_contracts_fit_using_deltas_reported_200x_leverage(self) -> None:
        preview = self.run_preview(5.62, contracts=2)

        self.assertTrue(preview["executable"])
        self.assertEqual(preview["size"], 2)
        self.assertEqual(preview["leverage_cap"], 200)
        self.assertAlmostEqual(preview["risk_pct_of_balance"], 100 / 5.62)

    def test_manual_quantity_respects_product_position_limit(self) -> None:
        preview = self.run_preview(100, contracts=3, product_limit=2)

        self.assertFalse(preview["executable"])
        self.assertEqual(preview["size"], 3)
        self.assertIn("product position limit", preview["reason"])

    def test_live_submission_rechecks_manual_quantity_before_sending_an_order(self) -> None:
        async def scenario() -> None:
            broker = LiveDeltaBroker()
            opportunity = {"id": "test-opportunity", "symbol": "BTC"}
            broker.preview_market = AsyncMock(return_value={
                "executable": False,
                "reason": "Fresh collateral check failed",
            })
            broker._post_order = AsyncMock()
            try:
                with self.assertRaisesRegex(LiveDeltaError, "Fresh collateral check failed"):
                    await broker.open_market(
                        opportunity,
                        notional_limit=100,
                        contracts=2,
                    )
                broker.preview_market.assert_awaited_once_with(
                    opportunity,
                    100,
                    contracts=2,
                )
                broker._post_order.assert_not_awaited()
            finally:
                await broker.close()

        asyncio.run(scenario())

    def test_blocks_entry_when_delta_already_has_a_position(self) -> None:
        with self.assertRaisesRegex(LiveDeltaError, "already has an open BTCUSD position"):
            self.run_preview(100, position_size=1)

    def test_position_sync_status_includes_last_successful_refresh(self) -> None:
        async def scenario() -> dict:
            broker = LiveDeltaBroker()
            broker.api_key = "test-api-key"
            broker.api_secret = "test-api-secret"
            broker._products["BTCUSD"] = {"id": 27, "symbol": "BTCUSD"}

            async def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/v2/positions":
                    return httpx.Response(200, json={
                        "success": True,
                        "result": {
                            "product_id": 27,
                            "product_symbol": "BTCUSD",
                            "size": 0,
                        },
                    })
                if request.url.path == "/v2/orders":
                    return httpx.Response(200, json={"success": True, "result": []})
                return httpx.Response(404)

            await broker.client.aclose()
            broker.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            try:
                await broker.refresh_positions()
                return broker.status()
            finally:
                await broker.close()

        status = asyncio.run(scenario())
        self.assertIsNotNone(status["positions_updated_at"])
        self.assertIsNone(status["position_sync_error"])

    def test_bracket_protection_matches_actual_partial_fill(self) -> None:
        async def scenario() -> tuple[dict, list[dict], list[dict], list[dict]]:
            broker = LiveDeltaBroker()
            broker.api_key = "test-api-key"
            broker.api_secret = "test-api-secret"
            broker.enabled = True
            broker._products["BTCUSD"] = {
                "id": 27,
                "symbol": "BTCUSD",
                "contract_type": "perpetual_futures",
                "contract_value": "0.001",
                "tick_size": "0.5",
                "default_leverage": "200",
                "settling_asset": {"symbol": "USD"},
                "position_size_limit": 125000,
            }
            order_payloads: list[dict] = []
            bracket_payloads: list[dict] = []
            orders_by_id: dict[str, dict] = {}
            position_size = 0

            async def handler(request: httpx.Request) -> httpx.Response:
                nonlocal position_size
                if request.url.path == "/v2/wallet/balances":
                    return httpx.Response(200, json={
                        "success": True,
                        "result": [{"asset_symbol": "USD", "available_balance": "100", "balance": "100"}],
                    })
                if request.url.path == "/v2/tickers/BTCUSD":
                    return httpx.Response(200, json={
                        "success": True,
                        "result": {
                            "symbol": "BTCUSD",
                            "mark_price": "50000",
                            "timestamp": int(time.time() * 1_000_000),
                            "quotes": {"best_ask": "50000", "best_bid": "49999"},
                        },
                    })
                if request.url.path == "/v2/positions":
                    return httpx.Response(200, json={
                        "success": True,
                        "result": {
                            "product_id": 27,
                            "product_symbol": "BTCUSD",
                            "size": position_size,
                            "entry_price": "50000",
                            "mark_price": "50000",
                        },
                    })
                if request.method == "GET" and request.url.path == "/v2/orders":
                    return httpx.Response(200, json={
                        "success": True,
                        "result": [order for order in orders_by_id.values() if order.get("state") in {"open", "pending"}],
                    })
                if request.method == "GET" and request.url.path.startswith("/v2/orders/"):
                    order_id = request.url.path.rsplit("/", 1)[-1]
                    order = orders_by_id.get(order_id)
                    if order:
                        return httpx.Response(200, json={"success": True, "result": order})
                    return httpx.Response(404, json={"success": False, "error": {"code": "order_not_found"}})
                if request.method == "POST" and request.url.path == "/v2/orders":
                    payload = json.loads(request.content)
                    order_payloads.append(payload)
                    position_size = 1
                    result = {
                        "id": 101, "size": 2, "unfilled_size": 1, "state": "cancelled",
                        "average_fill_price": "50000",
                    }
                    orders_by_id["101"] = result
                    return httpx.Response(200, json={"success": True, "result": result})
                if request.method == "POST" and request.url.path == "/v2/orders/bracket":
                    payload = json.loads(request.content)
                    bracket_payloads.append(payload)
                    stop = payload["stop_loss_order"]
                    target = payload["take_profit_order"]
                    orders_by_id["102"] = {
                        "id": 102, "product_id": 27, "size": position_size, "side": "sell",
                        "order_type": stop["order_type"], "stop_order_type": "stop_loss_order",
                        "stop_price": stop["stop_price"], "reduce_only": True, "state": "pending",
                    }
                    orders_by_id["103"] = {
                        "id": 103, "product_id": 27, "size": position_size, "side": "sell",
                        "order_type": target["order_type"], "stop_order_type": "take_profit_order",
                        "stop_price": target["stop_price"], "limit_price": target["limit_price"],
                        "reduce_only": True, "state": "pending",
                    }
                    return httpx.Response(200, json={"success": True})
                return httpx.Response(404)

            await broker.client.aclose()
            broker.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            opportunity = {
                "id": "test-opportunity",
                "symbol": "BTC",
                "side": "long",
                "actionable": True,
                "score": 80,
                "stop": 49500,
                "tp2": 51000,
                "size_mult": 1,
                "_live_settings": {"risk_pct": 1, "leverage_cap": 5, "max_live_notional_usd": 1000},
            }
            try:
                trade = await broker.open_market(opportunity, notional_limit=1000, contracts=2)
                return trade, order_payloads, bracket_payloads, broker.positions_view()
            finally:
                await broker.close()

        trade, order_payloads, bracket_payloads, positions = asyncio.run(scenario())

        self.assertEqual(trade["size"], 1)
        self.assertTrue(trade["filled"])
        self.assertEqual(len(order_payloads), 1)
        self.assertEqual(order_payloads[0]["size"], 2)
        self.assertEqual(order_payloads[0]["time_in_force"], "ioc")
        self.assertEqual(order_payloads[0]["order_type"], "limit_order")
        self.assertIn("limit_price", order_payloads[0])
        self.assertEqual(len(bracket_payloads), 1)
        self.assertEqual(bracket_payloads[0]["product_id"], 27)
        self.assertEqual(bracket_payloads[0]["stop_loss_order"], {
            "order_type": "market_order",
            "stop_price": "49500.0",
        })
        self.assertEqual(bracket_payloads[0]["take_profit_order"], {
            "order_type": "limit_order",
            "stop_price": "51000.0",
            "limit_price": "51000.0",
        })
        self.assertEqual(trade["protective_stop"]["size"], 1)
        self.assertEqual(trade["protective_take_profit"]["size"], 1)
        self.assertEqual(positions[0]["protection_status"], "protected")
        self.assertEqual(positions[0]["tp2"], 51000)

    def test_bracket_failure_triggers_reduce_only_emergency_close_and_disarms(self) -> None:
        async def scenario() -> tuple[list[dict], int, bool]:
            broker = LiveDeltaBroker()
            broker.api_key = "test-api-key"
            broker.api_secret = "test-api-secret"
            broker.enabled = True
            broker._products["BTCUSD"] = {
                "id": 27,
                "symbol": "BTCUSD",
                "contract_type": "perpetual_futures",
                "contract_value": "0.001",
                "tick_size": "0.5",
                "default_leverage": "200",
                "settling_asset": {"symbol": "USD"},
                "position_size_limit": 125000,
            }
            order_payloads: list[dict] = []
            orders_by_id: dict[str, dict] = {}
            position_size = 0

            async def handler(request: httpx.Request) -> httpx.Response:
                nonlocal position_size
                if request.url.path == "/v2/wallet/balances":
                    return httpx.Response(200, json={
                        "success": True,
                        "result": [{"asset_symbol": "USD", "available_balance": "100", "balance": "100"}],
                    })
                if request.url.path == "/v2/tickers/BTCUSD":
                    return httpx.Response(200, json={
                        "success": True,
                        "result": {
                            "symbol": "BTCUSD",
                            "timestamp": int(time.time() * 1_000_000),
                            "quotes": {"best_ask": "50000", "best_bid": "49999"},
                        },
                    })
                if request.url.path == "/v2/positions":
                    return httpx.Response(200, json={
                        "success": True,
                        "result": {
                            "product_id": 27,
                            "product_symbol": "BTCUSD",
                            "size": position_size,
                            "entry_price": "50000",
                            "mark_price": "50000",
                        },
                    })
                if request.method == "GET" and request.url.path == "/v2/orders":
                    return httpx.Response(200, json={
                        "success": True,
                        "result": [order for order in orders_by_id.values() if order.get("state") in {"open", "pending"}],
                    })
                if request.method == "GET" and request.url.path.startswith("/v2/orders/"):
                    order_id = request.url.path.rsplit("/", 1)[-1]
                    order = orders_by_id.get(order_id)
                    if order:
                        return httpx.Response(200, json={"success": True, "result": order})
                    return httpx.Response(404, json={"success": False, "error": {"code": "order_not_found"}})
                if request.method == "POST" and request.url.path == "/v2/orders":
                    payload = json.loads(request.content)
                    order_payloads.append(payload)
                    if len(order_payloads) == 1:
                        position_size = 1
                        result = {"id": 201, "size": 2, "unfilled_size": 1, "state": "cancelled"}
                        orders_by_id["201"] = result
                        return httpx.Response(200, json={"success": True, "result": result})
                    position_size = 0
                    result = {
                        "id": 203, "size": 1, "unfilled_size": 0, "state": "closed",
                        "side": payload["side"], "order_type": payload["order_type"],
                        "reduce_only": payload["reduce_only"], "product_id": payload["product_id"],
                        "client_order_id": payload["client_order_id"],
                    }
                    orders_by_id["203"] = result
                    return httpx.Response(200, json={"success": True, "result": result})
                if request.method == "POST" and request.url.path == "/v2/orders/bracket":
                    return httpx.Response(400, json={
                        "success": False, "error": {"code": "invalid_bracket"},
                    })
                return httpx.Response(404)

            await broker.client.aclose()
            broker.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            opportunity = {
                "id": "test-stop-failure",
                "symbol": "BTC",
                "side": "long",
                "actionable": True,
                "score": 80,
                "stop": 49500,
                "tp2": 51000,
                "size_mult": 1,
                "_live_settings": {"risk_pct": 1, "leverage_cap": 5, "max_live_notional_usd": 1000},
            }
            try:
                with patch.object(LiveDeltaBroker, "_persist_live_enabled", return_value=None):
                    with self.assertRaisesRegex(LiveDeltaError, "reduce-only emergency close was confirmed"):
                        await broker.open_market(opportunity, notional_limit=1000, contracts=2)
                return order_payloads, position_size, broker.enabled
            finally:
                await broker.close()

        payloads, remaining_size, enabled = asyncio.run(scenario())
        self.assertEqual(len(payloads), 2)
        self.assertTrue(payloads[1]["reduce_only"])
        self.assertEqual(payloads[1]["size"], 1)
        self.assertEqual(remaining_size, 0)
        self.assertFalse(enabled)

    def test_does_not_emergency_close_while_entry_order_may_still_be_active(self) -> None:
        async def scenario() -> tuple[LiveDeltaBroker, AsyncMock]:
            broker = LiveDeltaBroker()
            broker.api_key = "test-api-key"
            broker.api_secret = "test-api-secret"
            broker.enabled = True
            broker._products["BTCUSD"] = {
                "id": 27,
                "symbol": "BTCUSD",
                "contract_type": "perpetual_futures",
                "contract_value": "0.001",
                "tick_size": "0.5",
                "settling_asset": {"symbol": "USD"},
            }
            broker.preview_market = AsyncMock(return_value={
                "executable": True,
                "size": 1,
                "limit_price": 50000,
                "entry_price": 50000,
            })
            broker._post_order = AsyncMock(return_value={"id": 301})
            broker._reconcile_ioc_order = AsyncMock(
                side_effect=LiveDeltaError("could not reconcile IOC order")
            )
            broker._get_open_orders = AsyncMock(return_value=[{
                "id": 301,
                "client_order_id": LiveDeltaBroker._client_order_id("aur-e-", "active-entry"),
            }])
            broker._emergency_close = AsyncMock()
            opportunity = {
                "id": "active-entry",
                "symbol": "BTC",
                "side": "long",
            }
            try:
                with patch.object(LiveDeltaBroker, "_persist_live_enabled", return_value=None):
                    with self.assertRaisesRegex(LiveDeltaError, "remains active"):
                        await broker.open_market(opportunity)
                return broker, broker._emergency_close
            finally:
                await broker.close()

        broker, emergency_close = asyncio.run(scenario())
        emergency_close.assert_not_awaited()
        self.assertFalse(broker.enabled)


if __name__ == "__main__":
    unittest.main()
