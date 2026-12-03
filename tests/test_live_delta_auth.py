from __future__ import annotations

import asyncio
import unittest

import httpx

from app.live_delta import LiveDeltaBroker, LiveDeltaError


class LiveDeltaAuthTests(unittest.TestCase):
    def test_invalid_key_error_names_the_configured_environment(self) -> None:
        async def scenario() -> str:
            broker = LiveDeltaBroker()
            broker.api_key = "private-test-key"
            broker.api_secret = "private-test-secret"

            async def handler(_request: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    401,
                    json={"success": False, "error": {"code": "invalid_api_key"}},
                )

            await broker.client.aclose()
            broker.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            try:
                with self.assertRaises(LiveDeltaError) as raised:
                    await broker.request("GET", "/v2/wallet/balances")
                return str(raised.exception)
            finally:
                await broker.close()

        message = asyncio.run(scenario())

        self.assertIn("api.india.delta.exchange", message)
        self.assertIn("India production", message)
        self.assertIn("matching secret", message)
        self.assertIn("does not save", message)
        self.assertNotIn("private-test-key", message)
        self.assertNotIn("private-test-secret", message)


if __name__ == "__main__":
    unittest.main()
