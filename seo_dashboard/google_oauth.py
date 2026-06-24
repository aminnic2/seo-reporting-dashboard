"""Google OAuth web-server flow + token crypto (Phase 4.1).

Stateless helpers only (no DB): build the consent URL, sign/verify the OAuth ``state``,
exchange/refresh/revoke tokens (via httpx), read the connected email from the id_token,
build google credentials, and list the user's Search Console sites / GA4 properties.

Security:
  * Refresh tokens are encrypted at rest with Fernet (key from ``TOKEN_ENCRYPTION_KEY``);
    encryption/decryption helpers live here, storage lives in connections.py.
  * ``state`` is signed + time-limited with itsdangerous (already a dependency).
  * Nothing here logs or returns tokens/secrets in error text.

If OAuth env vars or the encryption key are missing, callers fall back to the manual /
service-account flow and show "OAuth not configured" — these helpers never crash the app.
"""
from __future__ import annotations

import base64
import json
import os
import secrets
from typing import Any
from urllib.parse import urlencode

import httpx

ENV_CLIENT_ID = "GOOGLE_OAUTH_CLIENT_ID"
ENV_CLIENT_SECRET = "GOOGLE_OAUTH_CLIENT_SECRET"
ENV_REDIRECT_URI = "GOOGLE_OAUTH_REDIRECT_URI"
ENV_ENC_KEY = "TOKEN_ENCRYPTION_KEY"

AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
REVOKE_URI = "https://oauth2.googleapis.com/revoke"

GSC_SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"
GA4_SCOPE = "https://www.googleapis.com/auth/analytics.readonly"
BASE_SCOPES = ["openid", "email"]
SCOPES_FOR = {"gsc": [GSC_SCOPE, *BASE_SCOPES], "ga4": [GA4_SCOPE, *BASE_SCOPES]}

STATE_MAX_AGE = 600  # seconds (10 min)


def client_id() -> str:
    return os.environ.get(ENV_CLIENT_ID, "").strip()


def client_secret() -> str:
    return os.environ.get(ENV_CLIENT_SECRET, "").strip()


def redirect_uri() -> str:
    return os.environ.get(ENV_REDIRECT_URI, "").strip()


def is_configured() -> bool:
    return bool(client_id() and client_secret() and redirect_uri())


def encryption_available() -> bool:
    key = os.environ.get(ENV_ENC_KEY, "").strip()
    if not key:
        return False
    try:
        from cryptography.fernet import Fernet

        Fernet(key.encode("ascii") if isinstance(key, str) else key)
        return True
    except Exception:
        return False


def status_message() -> str:
    if not is_configured():
        return (f"Google OAuth is not configured. Set {ENV_CLIENT_ID}, {ENV_CLIENT_SECRET} and "
                f"{ENV_REDIRECT_URI} on the server (or use Advanced manual entry).")
    if not encryption_available():
        return (f"Token encryption is not configured. Set {ENV_ENC_KEY} (a Fernet key) on the server "
                "before connecting Google accounts.")
    return "Google OAuth configured."


# --------------------------------------------------------------------------- #
# Encryption (Fernet)
# --------------------------------------------------------------------------- #
def _fernet():
    from cryptography.fernet import Fernet

    key = os.environ.get(ENV_ENC_KEY, "").strip()
    return Fernet(key.encode("ascii") if isinstance(key, str) else key)


def encrypt(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt(ciphertext: str) -> str:
    return _fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")


# --------------------------------------------------------------------------- #
# Signed, time-limited state (itsdangerous; secret derives from the OAuth client secret)
# --------------------------------------------------------------------------- #
def _serializer():
    from itsdangerous import URLSafeTimedSerializer

    return URLSafeTimedSerializer(client_secret() or "oauth-state-fallback", salt="google-oauth-state")


def make_state(project_id: int, itype: str) -> str:
    return _serializer().dumps({"pid": int(project_id), "type": itype, "n": secrets.token_urlsafe(8)})


def verify_state(state: str) -> dict[str, Any] | None:
    try:
        data = _serializer().loads(state, max_age=STATE_MAX_AGE)
    except Exception:
        return None
    if isinstance(data, dict) and data.get("type") in ("gsc", "ga4") and isinstance(data.get("pid"), int):
        return data
    return None


# --------------------------------------------------------------------------- #
# OAuth dance
# --------------------------------------------------------------------------- #
def build_auth_url(project_id: int, itype: str) -> str:
    params = {
        "response_type": "code",
        "client_id": client_id(),
        "redirect_uri": redirect_uri(),
        "scope": " ".join(SCOPES_FOR[itype]),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": make_state(project_id, itype),
    }
    return f"{AUTH_URI}?{urlencode(params)}"


def exchange_code(code: str) -> dict[str, Any]:
    resp = httpx.post(TOKEN_URI, data={
        "code": code, "client_id": client_id(), "client_secret": client_secret(),
        "redirect_uri": redirect_uri(), "grant_type": "authorization_code",
    }, timeout=30)
    resp.raise_for_status()
    return resp.json()


def refresh_access_token(refresh_token: str) -> dict[str, Any]:
    resp = httpx.post(TOKEN_URI, data={
        "refresh_token": refresh_token, "client_id": client_id(),
        "client_secret": client_secret(), "grant_type": "refresh_token",
    }, timeout=30)
    resp.raise_for_status()
    return resp.json()


def revoke_token(token: str) -> bool:
    try:
        httpx.post(REVOKE_URI, data={"token": token}, timeout=15)
        return True
    except Exception:
        return False


def email_from_id_token(id_token: str | None) -> str | None:
    """Read the email claim from a Google id_token (came directly from Google over TLS, so
    used for display only — no signature verification)."""
    try:
        payload = (id_token or "").split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload.encode("ascii"))).get("email")
    except Exception:
        return None


def build_credentials(access_token: str | None, refresh_token: str | None, scopes: Any):
    from google.oauth2.credentials import Credentials

    scope_list = scopes.split() if isinstance(scopes, str) else (scopes or None)
    return Credentials(
        token=access_token, refresh_token=refresh_token, token_uri=TOKEN_URI,
        client_id=client_id(), client_secret=client_secret(), scopes=scope_list,
    )


# --------------------------------------------------------------------------- #
# Property listing (uses the user's OAuth credentials)
# --------------------------------------------------------------------------- #
def list_gsc_sites(creds) -> list[str]:
    from googleapiclient.discovery import build

    svc = build("searchconsole", "v1", credentials=creds, cache_discovery=False)
    resp = svc.sites().list().execute()
    return [s["siteUrl"] for s in (resp.get("siteEntry") or []) if s.get("siteUrl")]


def list_ga4_properties(creds) -> list[dict[str, str]]:
    from googleapiclient.discovery import build

    svc = build("analyticsadmin", "v1beta", credentials=creds, cache_discovery=False)
    resp = svc.accountSummaries().list().execute()
    out: list[dict[str, str]] = []
    for acc in (resp.get("accountSummaries") or []):
        acc_name = acc.get("displayName", "")
        for p in (acc.get("propertySummaries") or []):
            if p.get("property"):
                out.append({"property": p["property"], "display": f"{acc_name} › {p.get('displayName', '')}".strip(" ›")})
    return out
