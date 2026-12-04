from __future__ import annotations

import ipaddress
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = Path(os.getenv("AURUM_ENV_FILE", str(ROOT / ".env")))
load_dotenv(ENV_FILE)

APP_NAME = "AURUM"
APP_TAGLINE = "BTC · GOLD MARKET INTELLIGENCE"
VERSION = "1.2.13"

HOST = os.getenv("AURUM_HOST", "127.0.0.1")
PORT = int(os.getenv("AURUM_PORT", "8000"))
API_TOKEN = os.getenv("AURUM_API_TOKEN", "").strip()
try:
    _loopback_host = HOST.lower() == "localhost" or ipaddress.ip_address(HOST).is_loopback
except ValueError:
    _loopback_host = False
if API_TOKEN and len(API_TOKEN) < 32:
    raise ValueError("AURUM_API_TOKEN must contain at least 32 characters")
if not _loopback_host and not API_TOKEN:
    raise ValueError("AURUM_API_TOKEN is required when AURUM_HOST is not a loopback address")
DB_PATH = Path(os.getenv("AURUM_DB", str(ROOT / "data" / "aurum.db")))
WEB_DIR = ROOT / "web"

# ---------------------------------------------------------------------------
# Instruments
# ---------------------------------------------------------------------------
SYMBOLS: dict[str, dict] = {
    "BTC": {
        "key": "BTC",
        "label": "Bitcoin",
        "sub": "BTC / USDT",
        "glyph": "₿",
        "binance": "BTCUSDT",
        "delta": "BTCUSD",
        "kind": "crypto",
        "accent": "#f0b35b",
    },
    "GOLD": {
        "key": "GOLD",
        "label": "Gold",
        "sub": "PAXG / USDT",
        "glyph": "Au",
        "binance": "PAXGUSDT",
        "delta": "PAXGUSD",
        "kind": "metal",
        "accent": "#e3c97a",
    },
}

TIMEFRAMES: dict[str, dict] = {
    "5m": {"seconds": 300, "label": "5 MIN", "weight": 0.20, "max_hold_h": 6, "valid_min": 12},
    "15m": {"seconds": 900, "label": "15 MIN", "weight": 0.35, "max_hold_h": 18, "valid_min": 30},
    "1h": {"seconds": 3600, "label": "1 HOUR", "weight": 0.45, "max_hold_h": 72, "valid_min": 120},
    "4h": {"seconds": 14400, "label": "4 HOUR", "weight": 0.00, "max_hold_h": 180, "valid_min": 480},
}
SCAN_TIMEFRAMES = ("5m", "15m", "1h", "4h")
CHART_TIMEFRAMES = ("5m", "15m", "1h", "4h")

# Execution model per timeframe, measured on real candles (see calibration.py).
# Lower timeframes keep a tight stop because their signals are frequent; the
# 4h trend model uses a wide stop and a 1R/3R target.
MAX_COST_R = 0.25


def minimum_stop(price: float, atr_distance: float, round_trip_bps: float) -> float:
    return max(atr_distance, price * 0.0012, price * round_trip_bps / 10_000 / MAX_COST_R)


RISK_MODEL: dict[str, dict[str, float]] = {
    "5m": {"stop_atr": 1.0, "tp1_r": 1.0, "tp2_r": 2.0, "trail_atr": 1.4},
    "15m": {"stop_atr": 1.5, "tp1_r": 1.0, "tp2_r": 2.0, "trail_atr": 1.4},
    "1h": {"stop_atr": 2.0, "tp1_r": 1.0, "tp2_r": 2.0, "trail_atr": 1.4},
    "4h": {"stop_atr": 2.0, "tp1_r": 1.0, "tp2_r": 3.0, "trail_atr": 2.0},
}

# ---------------------------------------------------------------------------
# Runtime defaults (persisted overrides live in the settings table)
# ---------------------------------------------------------------------------
DEFAULT_SETTINGS: dict[str, object] = {
    "starting_equity": float(os.getenv("AURUM_STARTING_EQUITY", "10000")),
    "risk_pct": float(os.getenv("AURUM_RISK_PCT", "0.75")),
    "max_positions": int(os.getenv("AURUM_MAX_POSITIONS", "3")),
    "max_daily_loss_pct": float(os.getenv("AURUM_MAX_DAILY_LOSS_PCT", "3.0")),
    "min_score": float(os.getenv("AURUM_MIN_SCORE", "64")),
    "auto_trade": os.getenv("AURUM_AUTO_TRADE", "true").lower() in ("1", "true", "yes", "on"),
    "fee_bps": float(os.getenv("AURUM_FEE_BPS", "5")),
    "slippage_bps": float(os.getenv("AURUM_SLIPPAGE_BPS", "2")),
    "leverage_cap": float(os.getenv("AURUM_LEVERAGE_CAP", "5")),
    "cooldown_min": int(os.getenv("AURUM_COOLDOWN_MIN", "25")),
    "max_portfolio_heat_pct": float(os.getenv("AURUM_MAX_PORTFOLIO_HEAT_PCT", "3.0")),
    "max_consecutive_losses": int(os.getenv("AURUM_MAX_CONSECUTIVE_LOSSES", "4")),
    "loss_pause_min": int(os.getenv("AURUM_LOSS_PAUSE_MIN", "120")),
    "min_depth_usd": float(os.getenv("AURUM_MIN_DEPTH_USD", "20000")),
    "max_spread_bps": float(os.getenv("AURUM_MAX_SPREAD_BPS", "12")),
    "max_live_notional_usd": float(os.getenv("DELTA_MAX_NOTIONAL_USD", "1000")),
    "execution_mode": "paper",  # Delta live mode is selected only after verification
}

# Real brokerage adapter configuration. Credentials are read only on the server
# and are never returned by API responses or sent to the browser.
DELTA_API_KEY = os.getenv("DELTA_API_KEY", "")
DELTA_API_SECRET = os.getenv("DELTA_API_SECRET", "")
DELTA_ENVIRONMENT = os.getenv("DELTA_ENVIRONMENT", "india").strip().lower()
DELTA_ENDPOINTS = {
    "india": "https://api.india.delta.exchange",
    "india_demo": "https://cdn-ind.testnet.deltaex.org",
}
if DELTA_ENVIRONMENT not in DELTA_ENDPOINTS:
    raise ValueError("DELTA_ENVIRONMENT must be 'india' or 'india_demo'")
DELTA_BASE_URL = DELTA_ENDPOINTS[DELTA_ENVIRONMENT]
DELTA_LIVE_ENABLED = os.getenv("DELTA_LIVE_ENABLED", "false").lower() in ("1", "true", "yes", "on")
DELTA_REQUIRE_CONFIRMATION = True
DELTA_MAX_NOTIONAL_USD = float(os.getenv("DELTA_MAX_NOTIONAL_USD", "1000"))
DELTA_MAX_SLIPPAGE_BPS = float(os.getenv("DELTA_MAX_SLIPPAGE_BPS", "10"))

# ---------------------------------------------------------------------------
# AI brain — Google Gemini primary, Groq fallback. Both are free-tier capable.
# Without a key AURUM uses its deterministic engine (full functionality kept).
# ---------------------------------------------------------------------------
AI = {
    "gemini": {
        "api": "gemini",
        "key": os.getenv("GEMINI_API_KEY", ""),
        "base": os.getenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta"),
        "model": os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
        # Tried in order if the primary model is overloaded or retired.
        "fallback_models": [
            m.strip()
            for m in os.getenv(
                "GEMINI_FALLBACK_MODELS", "gemini-3.1-flash-lite,gemini-flash-lite-latest"
            ).split(",")
            if m.strip()
        ],
    },
    "groq": {
        "api": "openai",
        "key": os.getenv("GROQ_API_KEY", ""),
        "base": os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1"),
        "model": os.getenv("GROQ_MODEL", "openai/gpt-oss-120b"),
        "fallback_models": [
            m.strip()
            for m in os.getenv(
                "GROQ_FALLBACK_MODELS", "qwen/qwen3.8-27b,openai/gpt-oss-20b"
            ).split(",")
            if m.strip()
        ],
    },
}
AI_PROVIDER_ORDER = [p.strip() for p in os.getenv("AI_PROVIDER_ORDER", "gemini,groq").split(",") if p.strip()]
AI_BRIEF_INTERVAL = int(os.getenv("AI_BRIEF_INTERVAL", "180"))
AI_ENABLED = os.getenv("AI_ENABLED", "true").lower() in ("1", "true", "yes", "on")

# ---------------------------------------------------------------------------
# Engine cadence
# ---------------------------------------------------------------------------
TICK_SECONDS = 12
SCAN_SECONDS = 40
CANDLE_LIMIT = 320
STATE_BROADCAST_SECONDS = 8

# HTTP
USER_AGENT = "AURUM/1.0 (+market-intelligence)"
HTTP_TIMEOUT = 9.0
