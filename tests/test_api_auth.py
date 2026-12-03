from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from app.main import app


class ApiAuthTests(unittest.TestCase):
    def test_api_requires_token_but_dashboard_remains_available(self) -> None:
        async def scenario() -> tuple[int, int, int]:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                unauthorized = await client.get("/api/state")
                authorized = await client.get(
                    "/api/health",
                    headers={"Authorization": f"Bearer {'a' * 32}"},
                )
                dashboard_response = await client.get("/")
                return (
                    unauthorized.status_code,
                    authorized.status_code,
                    dashboard_response.status_code,
                )

        old_engine = getattr(app.state, "engine", None)
        app.state.engine = SimpleNamespace(
            hub=SimpleNamespace(health_snapshot=lambda: {}),
            ready=True,
            brain=SimpleNamespace(status=lambda: {}),
            uptime_sec=1,
            last_error=None,
        )
        try:
            with patch("app.main.config.API_TOKEN", "a" * 32):
                unauthorized, authorized, dashboard_status = asyncio.run(scenario())
        finally:
            if old_engine is None:
                del app.state.engine
            else:
                app.state.engine = old_engine

        self.assertEqual(unauthorized, 401)
        self.assertEqual(authorized, 200)
        self.assertEqual(dashboard_status, 200)


if __name__ == "__main__":
    unittest.main()
