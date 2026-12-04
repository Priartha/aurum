from __future__ import annotations

import asyncio
import time
import logging
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import auth, config, db, learning
from .brain import AIBrain
from .broker import BrokerError
from .engine import Engine
from .exchange import ExchangeError, ExchangeHub, overall_status


@asynccontextmanager
async def lifespan(app: FastAPI):
    with db.engine_owner():
        db.init_db()
        hub = ExchangeHub()
        brain = AIBrain()
        engine = Engine(hub, brain)
        app.state.hub = hub
        app.state.brain = brain
        app.state.engine = engine
        try:
            await engine.initialize()
            yield
        finally:
            await engine.stop()
            await hub.close()
            await brain.close()


app = FastAPI(
    title="AURUM Market Intelligence",
    description="Live BTC & GOLD analysis, hit-and-run scanner, paper execution, manually confirmed Delta India trading, and self-learning research.",
    version=config.VERSION,
    lifespan=lifespan,
)


def trusted_request(connection: Request | WebSocket) -> bool:
    origin = connection.headers.get("origin")
    if origin is None:
        return True
    try:
        parsed = urlsplit(origin)
        return parsed.scheme in {"http", "https"} and parsed.netloc == connection.headers.get("host")
    except ValueError:
        return False


@app.middleware("http")
async def web_cache_control(request: Request, call_next):
    """Keep the local dashboard assets in sync after an upgrade."""
    if not trusted_request(request):
        return JSONResponse(status_code=403, content={"error": "Untrusted request origin or host"})
    path = request.url.path
    needs_session = path.startswith("/api/") and path != "/api/login"
    if (needs_session or path in {"/", "/index.html"}) and not auth.valid(request.cookies.get(auth.COOKIE)):
        if needs_session:
            return JSONResponse({"error": "Sign in required"}, status_code=401, headers={"Cache-Control": "no-store"})
        return RedirectResponse("/login", status_code=303, headers={"Cache-Control": "no-store"})
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    if request.url.path in {"/", "/index.html", "/styles.css", "/app.js"}:
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    if path in {"/", "/index.html", "/login"}:
        response.headers["Cache-Control"] = "no-store"
    return response


def engine_of(request: Request) -> Engine:
    return request.app.state.engine


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class PasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=256)


@app.get("/login", include_in_schema=False)
async def login_page(request: Request):
    if auth.valid(request.cookies.get(auth.COOKIE)):
        return RedirectResponse("/", status_code=303)
    return FileResponse(config.WEB_DIR / "login.html")


def signed_in(request: Request, session: str) -> JSONResponse:
    response = JSONResponse({"ok": True})
    response.set_cookie(auth.COOKIE, session, max_age=auth.LIFETIME, httponly=True,
                        secure=request.url.scheme == "https", samesite="strict", path="/")
    return response


_login_lock = asyncio.Lock()
_failed: dict[str, list[float]] = {}


async def check_credentials(request: Request, username: str | None, password: str, new_password: str | None = None):
    peer = request.client.host if request.client else "local"
    async with _login_lock:
        now = time.monotonic()
        for address, attempts in list(_failed.items()):
            recent = [t for t in attempts if now - t < 60]
            if recent:
                _failed[address] = recent
            else:
                del _failed[address]
        if len(_failed.get(peer, [])) >= 6:
            raise HTTPException(429, "Too many attempts. Try again in one minute.")
        session = await asyncio.to_thread(auth.authenticate, username, password, new_password)
        if session is None:
            _failed.setdefault(peer, []).append(now)
            raise HTTPException(401, "Username or password is incorrect.")
        _failed.pop(peer, None)
        return signed_in(request, session)


@app.post("/api/login")
async def login(request: Request, body: LoginRequest):
    return await check_credentials(request, body.username, body.password)


@app.post("/api/password")
async def change_password(request: Request, body: PasswordRequest):
    return await check_credentials(request, None, body.current_password, body.new_password)


@app.post("/api/logout")
async def logout(request: Request):
    auth.revoke(request.cookies.get(auth.COOKIE))
    response = JSONResponse({"ok": True})
    response.delete_cookie(auth.COOKIE, path="/")
    return response


class OpenTradeRequest(BaseModel):
    opportunity_id: str = Field(min_length=4, max_length=80)
    contracts: int | None = Field(default=None, ge=1, le=1_000_000)


class SettingsRequest(BaseModel):
    risk_pct: float | None = Field(default=None, ge=0.1, le=3.0)
    max_positions: int | None = Field(default=None, ge=1, le=10)
    min_score: float | None = Field(default=None, ge=40.0, le=95.0)
    max_daily_loss_pct: float | None = Field(default=None, ge=0.5, le=15.0)
    auto_trade: bool | None = None
    cooldown_min: int | None = Field(default=None, ge=1, le=240)
    leverage_cap: float | None = Field(default=None, ge=1.0, le=20.0)
    max_portfolio_heat_pct: float | None = Field(default=None, ge=0.5, le=10.0)
    max_consecutive_losses: int | None = Field(default=None, ge=0, le=10)
    loss_pause_min: int | None = Field(default=None, ge=0, le=1440)
    max_spread_bps: float | None = Field(default=None, ge=1.0, le=50.0)
    min_depth_usd: float | None = Field(default=None, ge=0.0, le=5_000_000.0)


class ResetRequest(BaseModel):
    starting_equity: float | None = Field(default=None, ge=100.0, le=1_000_000.0)


class DeltaSetupRequest(BaseModel):
    api_key: str = Field(min_length=10, max_length=300)
    api_secret: str = Field(min_length=10, max_length=300)
    require_confirmation: bool = True


@app.get("/api/health")
async def health(request: Request) -> dict[str, Any]:
    engine: Engine = engine_of(request)
    snapshot_health = engine.hub.health_snapshot()
    return {
        "status": overall_status(snapshot_health),
        "ready": engine.ready,
        "version": config.VERSION,
        "sources": snapshot_health,
        "ai": engine.brain.status(),
        "uptime_sec": engine.uptime_sec,
        "last_error": engine.last_error,
        "time": db.now_iso(),
    }


@app.get("/health")
async def health_alias(request: Request) -> dict[str, Any]:
    return {"ready": engine_of(request).ready}


@app.get("/ready")
async def readiness(request: Request) -> JSONResponse:
    engine = engine_of(request)
    ready = engine.is_ready()
    return JSONResponse({"ready": ready}, status_code=200 if ready else 503)


@app.get("/api/state")
async def state(request: Request) -> dict[str, Any]:
    return engine_of(request).snapshot()


@app.get("/api/chart/{symbol}")
async def chart(
    request: Request,
    symbol: str,
    tf: str = Query("15m"),
    limit: int = Query(320, ge=80, le=500),
) -> dict[str, Any]:
    symbol = symbol.upper()
    if symbol not in config.SYMBOLS:
        raise HTTPException(404, "Unknown symbol")
    if tf not in config.CHART_TIMEFRAMES:
        raise HTTPException(400, "Unsupported timeframe")
    try:
        return await engine_of(request).chart(symbol, tf, limit)
    except (ExchangeError, ValueError) as exc:
        raise HTTPException(502, f"Chart data unavailable: {exc}") from exc


@app.get("/api/scanner")
async def scanner(request: Request) -> dict[str, Any]:
    engine: Engine = engine_of(request)
    return {"updated_at": engine.last_update, "opportunities": engine.opportunities}


@app.get("/api/trades")
async def trades(limit: int = Query(50, ge=1, le=500)) -> dict[str, Any]:
    return {"trades": db.recent_trades(limit)}


@app.get("/api/performance")
async def performance() -> dict[str, Any]:
    return {
        "performance": learning.performance(),
        "leaderboard": learning.strategy_leaderboard(),
        "regimes": learning.regime_performance(),
        "calibration": learning.calibration(),
    }


@app.get("/api/brief")
async def brief(request: Request, refresh: bool = False) -> dict[str, Any]:
    engine: Engine = engine_of(request)
    if refresh:
        try:
            return await asyncio.wait_for(engine.refresh_brief(force=True), timeout=40)
        except asyncio.TimeoutError:
            return {**(engine.brief or {}), "error": "AI brief timed out; showing last cached read"}
    return engine.brief or engine.brain.local_brief(engine.brief_payload())


@app.post("/api/brief/refresh")
async def refresh_brief(request: Request) -> dict[str, Any]:
    return await brief(request, refresh=True)


@app.post("/api/trade/open")
async def open_trade(request: Request, body: OpenTradeRequest) -> dict[str, Any]:
    try:
        return {
            "ok": True,
            "trade": await engine_of(request).manual_open(
                body.opportunity_id,
                contracts=body.contracts,
            ),
        }
    except BrokerError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/delta/preview")
async def delta_preview(request: Request, body: OpenTradeRequest) -> dict[str, Any]:
    engine = engine_of(request)
    try:
        preview = await engine.preview_live_trade(
            body.opportunity_id,
            contracts=body.contracts,
        )
        await engine.broadcast()
        return {"ok": True, "preview": preview}
    except BrokerError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/trade/{trade_id}/close")
async def close_trade(request: Request, trade_id: str) -> dict[str, Any]:
    try:
        return {"ok": True, "trade": await engine_of(request).manual_close(trade_id)}
    except BrokerError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/settings")
async def update_settings(request: Request, body: SettingsRequest) -> dict[str, Any]:
    values = body.model_dump(exclude_none=True)
    updated = await engine_of(request).update_settings(values)
    return {"ok": True, "settings": updated}


@app.post("/api/reset")
async def reset(request: Request, body: ResetRequest) -> dict[str, Any]:
    await engine_of(request).reset_paper(body.starting_equity)
    return {"ok": True, "message": "Paper account reset"}


@app.get("/api/delta/status")
async def delta_status(request: Request) -> dict[str, Any]:
    return engine_of(request).live_delta.status()


@app.get("/api/delta/account")
async def delta_account(request: Request) -> dict[str, Any]:
    engine = engine_of(request)
    try:
        account = await engine.live_delta.refresh_account()
        await engine.broadcast()
        return {"account": account}
    except Exception as exc:
        raise HTTPException(502, str(exc)) from exc


@app.post("/api/delta/setup")
async def delta_setup(request: Request, body: DeltaSetupRequest) -> dict[str, Any]:
    try:
        engine = engine_of(request)
        async with engine._trade_operation_lock:
            engine.live_delta.configure(
                body.api_key,
                body.api_secret,
                body.require_confirmation,
                persist=False,
            )
            try:
                verification = await engine.live_delta.verify()
            except Exception:
                engine.live_delta.disable_entries(
                    "Delta verification failed; live entries remain disarmed."
                )
                engine.live_delta.clear_credentials()
                db.set_settings({"execution_mode": "paper", "auto_trade": False})
                raise
            try:
                engine.live_delta._persist_credentials(True)
            except OSError:
                engine.live_delta.disable_entries("Could not save verified Delta configuration")
                db.set_settings({"execution_mode": "paper", "auto_trade": False})
                raise
            db.set_settings({"execution_mode": "delta_live"})
            db.add_event("info", "delta", "Delta Exchange live credentials verified — trading adapter armed")
        await engine.broadcast()
        return {
            "ok": True,
            "status": engine.live_delta.status(),
            "products_loaded": verification["products"],
        }
    except Exception as exc:
        db.add_event("error", "delta_setup", f"Delta setup failed: {str(exc)[:240]}")
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/delta/terminate")
async def delta_terminate(request: Request) -> dict[str, Any]:
    try:
        engine = engine_of(request)
        async with engine._trade_operation_lock:
            result = await engine.live_delta.terminate_all()
            db.set_settings({"execution_mode": "paper", "auto_trade": False})
            db.add_event("warning", "delta", "Terminate-all executed; live trading disabled")
        await engine.broadcast()
        return {"ok": True, **result}
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/trades/kill-all")
async def kill_all_trades(request: Request) -> dict[str, Any]:
    try:
        return await engine_of(request).kill_all()
    except BrokerError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get("/api/events")
async def events(limit: int = Query(50, ge=1, le=200)) -> dict[str, Any]:
    return {"events": db.recent_events(limit)}


@app.get("/api/lessons")
async def lessons(limit: int = Query(30, ge=1, le=200)) -> dict[str, Any]:
    return {"lessons": db.recent_lessons(limit)}


@app.get("/api/research")
async def research(limit: int = Query(100, ge=1, le=200)) -> dict[str, Any]:
    return {"strategies": db.recent_research(limit)}


@app.get("/api/calibration")
async def calibration_table(limit: int = Query(40, ge=1, le=200)) -> dict[str, Any]:
    from . import calibration

    payload = calibration.load()
    cells = list((payload.get("cells") or {}).items())
    cells.sort(key=lambda kv: float(kv[1].get("edge_low_r") or 0), reverse=True)
    return {
        "summary": calibration.summary(),
        "top": [{"cell": key, **row} for key, row in cells[:limit]],
        "bottom": [{"cell": key, **row} for key, row in cells[-limit:]],
        "sessions": payload.get("sessions") or {},
    }


@app.get("/api/research/status")
async def research_status(request: Request) -> dict[str, Any]:
    return engine_of(request).research_status


@app.post("/api/research/run")
async def run_research(request: Request, window_days: int = Query(30, ge=30, le=365), background: bool = False):
    engine = engine_of(request)
    if engine.research_task and not engine.research_task.done():
        if background and engine.research_status["window_days"] == window_days:
            return JSONResponse(engine.research_status, status_code=202)
        raise HTTPException(409, "A research run is already in progress")
    engine.research_status = {"id": db.new_id("research"), "state": "running", "window_days": window_days}
    engine.research_task = asyncio.create_task(engine.research_job(window_days))
    if background:
        return JSONResponse(engine.research_status, status_code=202)
    result = await asyncio.shield(engine.research_task)
    if result["state"] == "failed":
        raise HTTPException(502, result["error"])
    return {"ok": True, **result}


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    engine: Engine = websocket.app.state.engine
    if not trusted_request(websocket) or not auth.valid(websocket.cookies.get(auth.COOKIE)):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    try:
        await engine.connect(websocket)
        while True:
            message = await websocket.receive_text()
            if message.strip().lower() in ("ping", "heartbeat"):
                await websocket.send_text('{"type":"pong"}')
    except WebSocketDisconnect:
        engine.disconnect(websocket)
    except asyncio.TimeoutError:
        await websocket.close(code=1008)
    except Exception:
        engine.disconnect(websocket)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    errors = [{"loc": err["loc"], "msg": err["msg"], "type": err["type"]} for err in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception) -> JSONResponse:
    logging.getLogger(__name__).exception("Unhandled request error", exc_info=exc)
    return JSONResponse(status_code=500, content={"error": "Internal server error"})


app.mount("/", StaticFiles(directory=str(config.WEB_DIR), html=True), name="web")
