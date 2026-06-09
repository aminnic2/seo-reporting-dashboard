"""Authentication: hashed passwords, server-side sessions, and bootstrap.

Replaces the old single-password Basic Auth with real users + session cookies.
No external crypto dependency — uses PBKDF2-HMAC-SHA256 from the stdlib.
"""
import hashlib
import hmac
import os
import secrets
import time
from typing import Any

from .db import connect, init_db, insert_returning_id, row_to_dict

PBKDF2_ROUNDS = 200_000
SESSION_COOKIE = "seo_session"
SESSION_DAYS = 14
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "").strip().lower() in ("1", "true", "yes")


# --- passwords --------------------------------------------------------------
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    try:
        algo, rounds, salt_hex, hash_hex = str(stored).split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(rounds))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


# --- users ------------------------------------------------------------------
def get_user_by_login(conn, login: str) -> dict[str, Any] | None:
    return row_to_dict(conn.execute("SELECT * FROM users WHERE lower(email) = lower(?)", (login.strip(),)).fetchone())


def get_user_by_id(conn, user_id: int) -> dict[str, Any] | None:
    return row_to_dict(conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone())


def list_users(conn) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT id, email, name, role, is_active, created_at FROM users ORDER BY id").fetchall()
    return [row_to_dict(r) or {} for r in rows]


def create_user(conn, email: str, password: str, name: str | None = None, role: str = "client") -> int:
    return insert_returning_id(
        conn,
        "INSERT INTO users (email, name, password_hash, role) VALUES (?, ?, ?, ?)",
        (email.strip(), name, hash_password(password), role),
    )


# --- sessions ---------------------------------------------------------------
def _utc_iso(offset_seconds: float = 0.0) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() + offset_seconds))


def create_session(conn, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    insert_returning_id(
        conn,
        "INSERT INTO sessions (token, user_id, expires_at) VALUES (?, ?, ?)",
        (token, user_id, _utc_iso(SESSION_DAYS * 86400)),
    )
    return token


def get_session_user(conn, token: str | None) -> dict[str, Any] | None:
    if not token:
        return None
    row = conn.execute(
        """
        SELECT u.*, s.expires_at AS _session_expires
        FROM sessions s JOIN users u ON u.id = s.user_id
        WHERE s.token = ?
        """,
        (token,),
    ).fetchone()
    user = row_to_dict(row)
    if not user:
        return None
    expires = user.pop("_session_expires", None)
    if expires and str(expires) < _utc_iso():
        return None  # expired
    if not user.get("is_active"):
        return None
    return user


def delete_session(conn, token: str | None) -> None:
    if token:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))


def purge_expired_sessions(conn) -> None:
    conn.execute("DELETE FROM sessions WHERE expires_at IS NOT NULL AND expires_at < ?", (_utc_iso(),))


# --- bootstrap --------------------------------------------------------------
def seed_admin(db_path) -> None:
    """Create the first admin from env if no users exist yet, so the team can log in.
    Uses ADMIN_EMAIL/ADMIN_PASSWORD, or falls back to the legacy DASHBOARD_USER/PASSWORD
    so existing director credentials keep working after the switch to session login."""
    init_db(db_path)
    with connect(db_path) as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        if count:
            return
        email = (os.environ.get("ADMIN_EMAIL") or os.environ.get("DASHBOARD_USER") or "director").strip()
        password = os.environ.get("ADMIN_PASSWORD") or os.environ.get("DASHBOARD_PASSWORD")
        if not password:
            return  # no bootstrap credentials available; first user created elsewhere
        create_user(conn, email, password, name="Administrator", role="admin")
        conn.commit()
