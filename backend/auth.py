"""Single-admin-account auth: pbkdf2 password hashing + HMAC-signed session
tokens carried in an httpOnly cookie. No extra deps (no PyJWT/passlib)."""
import base64
import hashlib
import hmac
import json
import os
import time

from fastapi import Request, HTTPException

COOKIE_NAME = "session"
TOKEN_TTL_SECONDS = 7 * 24 * 3600  # 7 days
_PBKDF2_ITERATIONS = 260_000

_secret_key_cache: str | None = None


def _secret_key() -> str:
    """Lazily resolved so this doesn't hit the DB at import time, before
    init_db() has created the settings table."""
    global _secret_key_cache
    if _secret_key_cache:
        return _secret_key_cache
    env_key = os.environ.get("AUTH_SECRET_KEY")
    if env_key:
        _secret_key_cache = env_key
        return _secret_key_cache
    from database import get_setting, set_setting
    key = get_setting("auth_secret_key")
    if not key:
        key = base64.urlsafe_b64encode(os.urandom(32)).decode()
        set_setting("auth_secret_key", key)
    _secret_key_cache = key
    return _secret_key_cache


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _PBKDF2_ITERATIONS)
    return f"{salt.hex()}${digest.hex()}"


def verify_password(password: str, password_hash: str) -> bool:
    try:
        salt_hex, digest_hex = password_hash.split("$", 1)
    except ValueError:
        return False
    salt = bytes.fromhex(salt_hex)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _PBKDF2_ITERATIONS)
    return hmac.compare_digest(digest.hex(), digest_hex)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sign(payload_b64: str) -> str:
    sig = hmac.new(_secret_key().encode(), payload_b64.encode(), hashlib.sha256).digest()
    return _b64(sig)


def create_token(username: str) -> str:
    payload = json.dumps({"u": username, "exp": int(time.time()) + TOKEN_TTL_SECONDS}).encode()
    payload_b64 = _b64(payload)
    return f"{payload_b64}.{_sign(payload_b64)}"


def verify_token(token: str) -> str | None:
    try:
        payload_b64, sig = token.split(".", 1)
    except ValueError:
        return None
    if not hmac.compare_digest(_sign(payload_b64), sig):
        return None
    try:
        payload = json.loads(_unb64(payload_b64))
    except Exception:
        return None
    if payload.get("exp", 0) < time.time():
        return None
    return payload.get("u")


def current_username(request: Request) -> str | None:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    return verify_token(token)


def require_auth(request: Request) -> str:
    username = current_username(request)
    if not username:
        raise HTTPException(status_code=401, detail="未登入")
    return username
