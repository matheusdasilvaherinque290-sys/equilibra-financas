"""Password hashing, signed short-lived access tokens, and rotating sessions."""
from __future__ import annotations

import hashlib
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
from pwdlib import PasswordHash

PASSWORDS = PasswordHash.recommended()
JWT_SECRET = os.getenv("EQUILIBRA_JWT_SECRET", "")
ACCESS_MINUTES = int(os.getenv("ACCESS_TOKEN_MINUTES", "15"))
REFRESH_DAYS = int(os.getenv("REFRESH_TOKEN_DAYS", "30"))
JWT_ALGORITHM = "HS256"


def require_secret() -> str:
    secret = JWT_SECRET
    if not secret and os.getenv("APP_ENV", "development") != "production":
        path = Path(os.getenv("EQUILIBRA_SECRET_FILE", ".equilibra_secret"))
        if path.exists():
            secret = path.read_text(encoding="utf-8").strip()
        else:
            secret = secrets.token_urlsafe(48)
            path.write_text(secret, encoding="utf-8")
            try:
                path.chmod(0o600)
            except OSError:
                pass
    if len(secret) < 32:
        raise RuntimeError("Configure EQUILIBRA_JWT_SECRET com pelo menos 32 caracteres aleatórios.")
    return secret


def hash_password(password: str) -> str:
    return PASSWORDS.hash(password)


def verify_password(password: str, encoded: str) -> bool:
    try:
        return PASSWORDS.verify(password, encoded)
    except Exception:
        return False


def new_refresh_token() -> str:
    return secrets.token_urlsafe(48)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_session_id() -> str:
    return str(uuid.uuid4())


def refresh_expiry() -> datetime:
    return datetime.now(timezone.utc) + timedelta(days=REFRESH_DAYS)


def access_token(user_id: str, session_id: str) -> str:
    now = datetime.now(timezone.utc)
    return jwt.encode({"sub": user_id, "sid": session_id, "iss": "equilibra", "aud": "equilibra-web", "iat": now, "exp": now + timedelta(minutes=ACCESS_MINUTES)}, require_secret(), algorithm=JWT_ALGORITHM)


def decode_access(token: str) -> dict[str, str]:
    payload = jwt.decode(token, require_secret(), algorithms=[JWT_ALGORITHM], issuer="equilibra", audience="equilibra-web", options={"require": ["sub", "sid", "iss", "aud", "exp"]})
    return {"sub": str(payload["sub"]), "sid": str(payload["sid"])}
