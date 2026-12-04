from pathlib import Path
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch, AsyncMock, Mock

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import auth, config, db
from app.brain import AIBrain
from app.live_delta import LiveDeltaBroker, LiveDeltaError
from app.main import app, _failed


class DashboardLoginTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(config, "DB_PATH", Path(directory) / "account.db"))
        db.init_db()
        auth.configure("admin", "example-password")
        _failed.clear()
        self.client = TestClient(app, follow_redirects=False, base_url="https://testserver")
        self.addCleanup(self.client.close)

    def login(self, password="example-password"):
        return self.client.post("/api/login", json={"username": "admin", "password": password})

    def test_login_dashboard_and_logout(self):
        self.assertEqual(self.client.get("/").headers["location"], "/login")
        self.assertEqual(self.client.get("/login").status_code, 200)
        self.assertEqual(self.client.get("/api/trades", headers={"Authorization": "Bearer obsolete"}).status_code, 401)
        self.assertEqual(self.login("wrong").status_code, 401)
        response = self.login()
        self.assertEqual(response.status_code, 200)
        for flag in ("HttpOnly", "SameSite=strict", "Secure", "Max-Age=2592000"):
            self.assertIn(flag, response.headers["set-cookie"])
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/api/trades").status_code, 200)
        session = self.client.cookies.get(auth.COOKIE)
        self.assertEqual(self.client.post("/api/logout").status_code, 200)
        self.assertFalse(auth.valid(session))
        self.assertEqual(self.client.get("/api/trades").status_code, 401)

    def test_password_rotation_and_expiration(self):
        self.login()
        previous = self.client.cookies.get(auth.COOKIE)
        self.assertEqual(self.client.post("/api/password", json={
            "current_password": "example-password", "new_password": "different-password"
        }).status_code, 200)
        self.assertFalse(auth.valid(previous))
        self.assertEqual(self.login().status_code, 401)
        self.assertEqual(self.login("different-password").status_code, 200)
        with db.connect() as conn:
            conn.execute("UPDATE dashboard_sessions SET expires_at=0")
        self.assertEqual(self.client.get("/api/trades").status_code, 401)

    def test_rate_limit_and_cross_origin(self):
        blocked = self.client.post("/api/login", headers={"Origin": "https://other"},
                                   json={"username": "admin", "password": "example-password"})
        self.assertEqual(blocked.status_code, 403)
        for _ in range(6):
            self.assertEqual(self.login("wrong").status_code, 401)
        self.assertEqual(self.login().status_code, 429)

    def test_websocket_requires_session(self):
        engine = Mock(connect=AsyncMock())
        with patch.object(app.state, "engine", engine, create=True):
            with self.assertRaises(WebSocketDisconnect):
                with self.client.websocket_connect("wss://testserver/ws"):
                    pass
            self.login()
            with self.client.websocket_connect("wss://testserver/ws") as ws:
                ws.send_text("ping")
                self.assertEqual(ws.receive_json(), {"type": "pong"})

    def test_existing_setup_preserves_sessions(self):
        self.login()
        auth.configure("admin", "another-password", if_missing=True)
        self.assertTrue(auth.valid(self.client.cookies.get(auth.COOKIE)))


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_disarmed_delta_only_signs_wallet_reads_with_configured_keys(self):
        with patch.object(config, "DELTA_LIVE_ENABLED", False), patch.object(config, "DELTA_API_KEY", "k"), patch.object(config, "DELTA_API_SECRET", "s"):
            broker = LiveDeltaBroker()
            self.addAsyncCleanup(broker.close)
            self.assertTrue(broker.status()["configured"])
            self.assertFalse(broker.enabled)
            self.assertEqual(broker._headers("GET", "/v2/wallet/balances", "", "")["api-key"], "k")
            with self.assertRaises(LiveDeltaError):
                broker._headers("POST", "/v2/orders", "", "")
            with self.assertRaises(LiveDeltaError):
                await broker.terminate_all()

    async def test_grok_is_optional_and_uses_its_own_provider(self):
        with patch.dict(config.AI["grok"], key="example"), patch.object(config, "AI_PROVIDER_ORDER", ["grok"]), patch.object(config, "AI_ENABLED", True):
            brain = AIBrain()
            self.addAsyncCleanup(brain.close)
            self.assertEqual(brain.providers[0]["base"], "https://api.x.ai/v1")
            self.assertEqual(brain.status()["chain"][0]["name"], "grok")
