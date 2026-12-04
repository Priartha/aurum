from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from . import config

_LOCK = threading.RLock()

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS dashboard_login (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    username TEXT NOT NULL, salt BLOB NOT NULL, password_hash BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS dashboard_sessions (
    digest BLOB PRIMARY KEY, expires_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    starting_equity REAL NOT NULL,
    equity REAL NOT NULL,
    realized_pnl REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS signals (
    id TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    setup TEXT NOT NULL,
    strategy TEXT NOT NULL,
    score REAL NOT NULL,
    confidence REAL NOT NULL,
    price REAL NOT NULL,
    stop REAL NOT NULL,
    tp1 REAL NOT NULL,
    tp2 REAL NOT NULL,
    rr REAL NOT NULL,
    regime TEXT,
    session TEXT,
    sentiment REAL,
    features TEXT,
    status TEXT NOT NULL DEFAULT 'new',
    trade_id TEXT
);

CREATE TABLE IF NOT EXISTS trades (
    id TEXT PRIMARY KEY,
    signal_id TEXT,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    qty REAL NOT NULL,
    entry REAL NOT NULL,
    stop REAL NOT NULL,
    tp1 REAL NOT NULL,
    tp2 REAL NOT NULL,
    initial_stop REAL NOT NULL,
    initial_qty REAL NOT NULL,
    risk_usd REAL NOT NULL,
    exit REAL,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    pnl REAL NOT NULL DEFAULT 0,
    r REAL NOT NULL DEFAULT 0,
    fees REAL NOT NULL DEFAULT 0,
    funding REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open',
    tp1_hit INTEGER NOT NULL DEFAULT 0,
    strategy TEXT,
    timeframe TEXT,
    confidence REAL,
    regime TEXT,
    session TEXT,
    features TEXT,
    entry_spread_bps REAL,
    size_mult REAL,
    last_funding_ts TEXT,
    mfe_r REAL,
    mae_r REAL,
    reason TEXT,
    lesson TEXT,
    mistake TEXT,
    peak REAL,
    trough REAL,
    source TEXT DEFAULT 'auto'
);

CREATE TABLE IF NOT EXISTS strategies (
    key TEXT PRIMARY KEY,
    wins INTEGER NOT NULL DEFAULT 0,
    losses INTEGER NOT NULL DEFAULT 0,
    breakeven INTEGER NOT NULL DEFAULT 0,
    sum_r REAL NOT NULL DEFAULT 0,
    trades INTEGER NOT NULL DEFAULT 0,
    weight REAL NOT NULL DEFAULT 1.0,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS equity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    equity REAL NOT NULL,
    btc REAL,
    gold REAL
);

CREATE TABLE IF NOT EXISTS lessons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    trade_id TEXT,
    symbol TEXT,
    strategy TEXT,
    outcome TEXT,
    lesson TEXT NOT NULL,
    mistake TEXT,
    source TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    level TEXT NOT NULL DEFAULT 'info',
    kind TEXT NOT NULL DEFAULT 'system',
    message TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS strategy_research (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    window_days INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    strategy TEXT NOT NULL,
    train_trades INTEGER NOT NULL,
    train_expectancy_r REAL NOT NULL,
    test_trades INTEGER NOT NULL,
    test_expectancy_r REAL NOT NULL,
    test_win_rate REAL NOT NULL,
    approved INTEGER NOT NULL DEFAULT 0,
    parameters TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
CREATE INDEX IF NOT EXISTS idx_trades_closed ON trades(closed_at);
CREATE INDEX IF NOT EXISTS idx_signals_ts ON signals(ts);
CREATE INDEX IF NOT EXISTS idx_equity_ts ON equity(ts);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str = "tr") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


_transaction_state = threading.local()


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """One synchronous ledger operation, including nested database helpers."""
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _transaction_state.connection = conn
        try:
            yield conn
        finally:
            del _transaction_state.connection


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    active = getattr(_transaction_state, "connection", None)
    if active is not None:
        yield active
        return
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        with _LOCK:
            yield conn
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def engine_owner() -> Iterator[None]:
    """Hold an OS lock for the lifetime of the engine using this local account."""
    path = config.DB_PATH.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".engine.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f"Cannot acquire the engine lock for {path}; check for another running instance") from exc
        # Closing the handle releases the lock, including on process exit.
        yield


def init_db() -> None:
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect() as conn:
        conn.executescript(SCHEMA)
        _ensure_columns(conn)
        conn.execute(
            "INSERT OR IGNORE INTO account (id, starting_equity, equity, realized_pnl, updated_at) VALUES (1, ?, ?, 0, ?)",
            (config.DEFAULT_SETTINGS["starting_equity"], config.DEFAULT_SETTINGS["starting_equity"], now_iso()),
        )
        for key, value in config.DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, json.dumps(value)),
            )


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """Lightweight forward migration for databases created by older builds."""
    additions = {
        "signals": {"session": "TEXT"},
        "trades": {
            "funding": "REAL NOT NULL DEFAULT 0",
            "session": "TEXT",
            "features": "TEXT",
            "entry_spread_bps": "REAL",
            "size_mult": "REAL",
            "last_funding_ts": "TEXT",
            "mfe_r": "REAL",
            "mae_r": "REAL",
        },
    }
    for table, columns in additions.items():
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, ddl in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


# ---------------------------------------------------------------------------
# Settings / account
# ---------------------------------------------------------------------------
def get_settings() -> dict[str, Any]:
    with connect() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    out = dict(config.DEFAULT_SETTINGS)
    for row in rows:
        try:
            out[row["key"]] = json.loads(row["value"])
        except Exception:
            out[row["key"]] = row["value"]
    return out


def set_settings(values: dict[str, Any]) -> dict[str, Any]:
    allowed = set(config.DEFAULT_SETTINGS.keys())
    with connect() as conn:
        for key, value in values.items():
            if key not in allowed:
                continue
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)),
            )
    return get_settings()


def get_account() -> dict[str, Any]:
    with connect() as conn:
        row = conn.execute("SELECT * FROM account WHERE id = 1").fetchone()
    return dict(row) if row else {}


def set_account(equity: float, realized_pnl: float) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE account SET equity = ?, realized_pnl = ?, updated_at = ? WHERE id = 1",
            (round(equity, 6), round(realized_pnl, 6), now_iso()),
        )


def total_fees() -> float:
    with connect() as conn:
        row = conn.execute("SELECT COALESCE(SUM(fees), 0) AS fees FROM trades").fetchone()
    return float(row["fees"] if row else 0.0)


def total_funding() -> float:
    with connect() as conn:
        row = conn.execute("SELECT COALESCE(SUM(funding), 0) AS funding FROM trades").fetchone()
    return float(row["funding"] if row else 0.0)


def reset_account(starting_equity: float) -> None:
    with connect() as conn:
        conn.execute("UPDATE settings SET value = ? WHERE key = 'starting_equity'", (json.dumps(starting_equity),))
        conn.execute("DELETE FROM trades")
        conn.execute("DELETE FROM signals")
        conn.execute("DELETE FROM equity")
        conn.execute("DELETE FROM lessons")
        conn.execute("DELETE FROM strategies")
        conn.execute("DELETE FROM events")
        conn.execute(
            "UPDATE account SET starting_equity = ?, equity = ?, realized_pnl = 0, updated_at = ? WHERE id = 1",
            (starting_equity, starting_equity, now_iso()),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('starting_equity', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(starting_equity),),
        )
        conn.execute(
            "INSERT INTO equity (ts, equity) VALUES (?, ?)",
            (now_iso(), starting_equity),
        )


# ---------------------------------------------------------------------------
# Signals
# ---------------------------------------------------------------------------
def insert_signal(sig: dict[str, Any]) -> bool:
    with connect() as conn:
        try:
            conn.execute(
                """INSERT INTO signals
                (id, ts, symbol, side, timeframe, setup, strategy, score, confidence, price,
                 stop, tp1, tp2, rr, regime, session, sentiment, features, status)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'new')""",
                (
                    sig["id"], now_iso(), sig["symbol"], sig["side"], sig["timeframe"],
                    sig["setup"], sig["strategy"], sig["score"], sig["confidence"],
                    sig["entry"], sig["stop"], sig["tp1"], sig["tp2"], sig["rr"],
                    sig.get("regime"), sig.get("session"), sig.get("sentiment"),
                    json.dumps(sig.get("features", {})),
                ),
            )
            return True
        except sqlite3.IntegrityError:
            return False


def update_signal_status(signal_id: str, status: str, trade_id: str | None = None) -> None:
    if not signal_id:
        return
    with connect() as conn:
        conn.execute(
            "UPDATE signals SET status = ?, trade_id = COALESCE(?, trade_id) WHERE id = ?",
            (status, trade_id, signal_id),
        )


# ---------------------------------------------------------------------------
# Trades
# ---------------------------------------------------------------------------
def insert_trade(trade: dict[str, Any]) -> None:
    cols = (
        "id", "signal_id", "symbol", "side", "qty", "entry", "stop", "tp1", "tp2",
        "initial_stop", "initial_qty", "risk_usd", "opened_at", "pnl", "fees",
        "funding", "status", "tp1_hit", "strategy", "timeframe", "confidence",
        "regime", "session", "features", "entry_spread_bps", "size_mult",
        "last_funding_ts", "mfe_r", "mae_r", "reason", "peak", "trough", "source",
    )
    values = tuple(trade.get(c) for c in cols)
    with connect() as conn:
        conn.execute(
            f"INSERT INTO trades ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
            values,
        )


def get_open_trades() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM trades WHERE status = 'open' ORDER BY opened_at ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def get_trade(trade_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
    return dict(row) if row else None


def update_trade(trade_id: str, **fields: Any) -> None:
    if not fields:
        return
    keys = list(fields.keys())
    with connect() as conn:
        conn.execute(
            f"UPDATE trades SET {', '.join(f'{k} = ?' for k in keys)} WHERE id = ?",
            (*[fields[k] for k in keys], trade_id),
        )


def recent_trades(limit: int = 100) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM trades ORDER BY opened_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def closed_trades(limit: int = 500) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM (SELECT * FROM trades WHERE status = 'closed' "
            "ORDER BY closed_at DESC LIMIT ?) ORDER BY closed_at ASC",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def realized_today() -> float:
    today = datetime.now(timezone.utc).date().isoformat()
    with connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(pnl), 0) AS pnl FROM trades WHERE status = 'closed' AND substr(closed_at, 1, 10) = ?",
            (today,),
        ).fetchone()
    return float(row["pnl"] if row else 0.0)


def last_trade_at(symbol: str) -> str | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT MAX(COALESCE(closed_at, opened_at)) AS ts FROM trades WHERE symbol = ?",
            (symbol,),
        ).fetchone()
    return row["ts"] if row and row["ts"] else None


# ---------------------------------------------------------------------------
# Strategies / learning
# ---------------------------------------------------------------------------
def get_strategies() -> dict[str, dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM strategies").fetchall()
    return {r["key"]: dict(r) for r in rows}


def upsert_strategy(key: str, stats: dict[str, Any]) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO strategies (key, wins, losses, breakeven, sum_r, trades, weight, updated_at)
            VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(key) DO UPDATE SET
                wins=excluded.wins, losses=excluded.losses, breakeven=excluded.breakeven,
                sum_r=excluded.sum_r, trades=excluded.trades, weight=excluded.weight,
                updated_at=excluded.updated_at""",
            (
                key, stats.get("wins", 0), stats.get("losses", 0), stats.get("breakeven", 0),
                stats.get("sum_r", 0.0), stats.get("trades", 0), stats.get("weight", 1.0),
                now_iso(),
            ),
        )


def regime_stats() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            """SELECT symbol, regime, COUNT(*) AS n,
                      SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
                      AVG(r) AS avg_r, SUM(pnl) AS pnl
               FROM trades WHERE status='closed' AND regime IS NOT NULL
               GROUP BY symbol, regime"""
        ).fetchall()
    return [dict(r) for r in rows]


def session_stats() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            """SELECT symbol, session, COUNT(*) AS n,
                      SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins,
                      AVG(r) AS avg_r, SUM(pnl) AS pnl
               FROM trades WHERE status='closed' AND session IS NOT NULL
               GROUP BY symbol, session"""
        ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Lessons / events / equity
# ---------------------------------------------------------------------------
def add_lesson(
    trade_id: str | None,
    symbol: str | None,
    strategy: str | None,
    outcome: str | None,
    lesson: str,
    mistake: str | None = None,
    source: str = "engine",
) -> None:
    with connect() as conn:
        if trade_id and source != "engine":
            conn.execute("DELETE FROM lessons WHERE trade_id = ? AND source = 'engine'", (trade_id,))
        conn.execute(
            "INSERT INTO lessons (ts, trade_id, symbol, strategy, outcome, lesson, mistake, source) VALUES (?,?,?,?,?,?,?,?)",
            (now_iso(), trade_id, symbol, strategy, outcome, lesson, mistake, source),
        )


def recent_lessons(limit: int = 20) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM lessons ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def save_research(rows: list[dict[str, Any]], window_days: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM strategy_research")
        for row in rows:
            conn.execute(
                """INSERT INTO strategy_research
                (ts, window_days, symbol, timeframe, strategy, train_trades,
                 train_expectancy_r, test_trades, test_expectancy_r,
                 test_win_rate, approved, parameters)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    now_iso(), window_days, row["symbol"], row["timeframe"],
                    row["strategy"], row["train_trades"], row["train_expectancy_r"],
                    row["test_trades"], row["test_expectancy_r"], row["test_win_rate"],
                    1 if row["approved"] else 0,
                    json.dumps(row["parameters"], separators=(",", ":")),
                ),
            )


def recent_research(limit: int = 100) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM strategy_research ORDER BY approved DESC, test_expectancy_r DESC LIMIT ?",
            (limit,),
        ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        try:
            item["parameters"] = json.loads(item["parameters"])
        except Exception:
            item["parameters"] = {}
        out.append(item)
    return out


def add_event(level: str, kind: str, message: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO events (ts, level, kind, message) VALUES (?,?,?,?)",
            (now_iso(), level, kind, message),
        )
        conn.execute(
            "DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 400)"
        )


def recent_events(limit: int = 40) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def add_equity_point(equity: float, btc: float | None, gold: float | None) -> None:
    with connect() as conn:
        last = conn.execute("SELECT ts FROM equity ORDER BY id DESC LIMIT 1").fetchone()
        # Persist at most one snapshot per 2 minutes.
        if last:
            try:
                prev = datetime.fromisoformat(last["ts"])
                if (datetime.now(timezone.utc) - prev).total_seconds() < 110:
                    return
            except Exception:
                pass
        conn.execute(
            "INSERT INTO equity (ts, equity, btc, gold) VALUES (?,?,?,?)",
            (now_iso(), round(equity, 6), btc, gold),
        )


def equity_curve(limit: int = 800) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT ts, equity, btc, gold FROM equity ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


def day_start_equity(starting: float) -> float:
    """Equity at the previous UTC close, used for an accurate daily P&L.

    Falls back to the configured starting balance on the first day (or after a
    reset), so the daily loss guard always has a stable reference point.
    """
    today = datetime.now(timezone.utc).date().isoformat()
    with connect() as conn:
        row = conn.execute(
            "SELECT equity FROM equity WHERE substr(ts, 1, 10) < ? ORDER BY ts DESC LIMIT 1",
            (today,),
        ).fetchone()
    return float(row["equity"]) if row else float(starting or 0)
