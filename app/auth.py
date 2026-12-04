"""Single-operator dashboard credentials and persistent, revocable sessions."""
from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import secrets
import sys
import time

from . import db

COOKIE = "aurum_session"
LIFETIME = 30 * 24 * 60 * 60


def _hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=32768, r=8, p=1,
                          maxmem=64 * 1024 * 1024, dklen=32)


def _digest(session: str) -> bytes:
    return hashlib.sha256(session.encode()).digest()


def valid(session: str | None) -> bool:
    if not session or len(session) != 43:
        return False
    with db.connect() as conn:
        return conn.execute("SELECT 1 FROM dashboard_sessions WHERE digest=? AND expires_at>?",
                            (_digest(session), int(time.time()))).fetchone() is not None


def revoke(session: str | None) -> None:
    if session:
        with db.connect() as conn:
            conn.execute("DELETE FROM dashboard_sessions WHERE digest=?", (_digest(session),))


def configure(username: str, password: str, if_missing: bool = False) -> None:
    if not 1 <= len(username.strip()) <= 64 or not 12 <= len(password) <= 256:
        raise ValueError("Use a username of 1–64 characters and a password of 12–256 characters.")
    salt = secrets.token_bytes(16)
    hashed = _hash(password, salt)
    with db.transaction() as conn:
        if if_missing and conn.execute("SELECT 1 FROM dashboard_login").fetchone():
            return
        conn.execute("INSERT OR REPLACE INTO dashboard_login VALUES (1, ?, ?, ?)",
                     (username.strip(), salt, hashed))
        conn.execute("DELETE FROM dashboard_sessions")


def authenticate(username: str | None, password: str, new_password: str | None = None) -> str | None:
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM dashboard_login WHERE id=1").fetchone()
    if row is None or not hmac.compare_digest(_hash(password, row["salt"]), row["password_hash"]):
        return None
    if username != row["username"] and not (username is None and new_password is not None):
        return None
    if new_password is not None:
        if not 12 <= len(new_password) <= 256:
            raise ValueError("Use a password of 12–256 characters.")
        salt = secrets.token_bytes(16)
        hashed = _hash(new_password, salt)
    session = secrets.token_urlsafe(32)
    now = int(time.time())
    with db.transaction() as conn:
        # A concurrent credential change invalidates this password check.
        if not conn.execute("SELECT 1 FROM dashboard_login WHERE id=1 AND password_hash=?",
                            (row["password_hash"],)).fetchone():
            return None
        if new_password is not None:
            conn.execute("UPDATE dashboard_login SET salt=?, password_hash=? WHERE id=1", (salt, hashed))
            conn.execute("DELETE FROM dashboard_sessions")
        conn.execute("DELETE FROM dashboard_sessions WHERE expires_at<=?", (now,))
        conn.execute("INSERT INTO dashboard_sessions VALUES (?, ?)", (_digest(session), now + LIFETIME))
    return session


def main() -> None:
    parser = argparse.ArgumentParser(description="Create or reset the Aurum dashboard login.")
    parser.add_argument("--username", default="admin")
    parser.add_argument("--if-missing", action="store_true")
    parser.add_argument("--stdin", action="store_true", help="Read a password from standard input.")
    args = parser.parse_args()
    db.init_db()
    if args.if_missing:
        with db.connect() as conn:
            if conn.execute("SELECT 1 FROM dashboard_login").fetchone():
                return
    if args.stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = getpass.getpass(f"Choose a dashboard password for {args.username}: ")
        if password != getpass.getpass("Confirm password: "):
            parser.error("Passwords do not match.")
    try:
        configure(args.username, password, args.if_missing)
    except ValueError as exc:
        parser.error(str(exc))
    print("Dashboard login configured.")


if __name__ == "__main__":
    main()
