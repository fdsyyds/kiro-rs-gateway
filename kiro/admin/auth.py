# -*- coding: utf-8 -*-
"""
Admin authentication.

Password hashing uses PBKDF2-HMAC-SHA256 (stdlib, no extra deps).
Sessions are random tokens stored in admin_sessions; clients receive
an HttpOnly cookie named `kg_admin_session`.
"""

import hashlib
import hmac
import secrets
import time
from typing import Optional, Tuple

import aiosqlite
from fastapi import Cookie, HTTPException, Request, Response, status

from kiro.admin import db


SESSION_COOKIE_NAME = "kg_admin_session"
PBKDF2_ITERATIONS = 200_000
SALT_BYTES = 16


def hash_password(password: str, salt: Optional[str] = None) -> Tuple[str, str]:
    """
    Hash a password with PBKDF2-HMAC-SHA256.

    Args:
        password: Plaintext password.
        salt: Optional existing hex salt (for verification). If None, a new
              random salt is generated.

    Returns:
        Tuple of (salt_hex, hash_hex).
    """
    if salt is None:
        salt_bytes = secrets.token_bytes(SALT_BYTES)
        salt = salt_bytes.hex()
    else:
        salt_bytes = bytes.fromhex(salt)

    derived = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt_bytes,
        PBKDF2_ITERATIONS,
    )
    return salt, derived.hex()


def verify_password(password: str, salt_hex: str, expected_hash_hex: str) -> bool:
    """Constant-time password verification."""
    _, actual_hash_hex = hash_password(password, salt_hex)
    return hmac.compare_digest(actual_hash_hex, expected_hash_hex)


async def authenticate(username: str, password: str) -> Optional[dict]:
    """
    Check credentials. Returns user dict on success, None on failure.

    User dict: {id, username, must_change_password}
    """
    row = await db.fetch_one(
        "SELECT id, username, password_hash, password_salt, must_change_password "
        "FROM admin_users WHERE username = ?",
        (username,),
    )
    if not row:
        return None

    if not verify_password(password, row["password_salt"], row["password_hash"]):
        return None

    await db.execute(
        "UPDATE admin_users SET last_login_at = ? WHERE id = ?",
        (int(time.time()), row["id"]),
    )

    return {
        "id": row["id"],
        "username": row["username"],
        "must_change_password": bool(row["must_change_password"]),
    }


async def create_session(user_id: int, ttl_seconds: int) -> Tuple[str, int]:
    """
    Create a session token for user_id.

    Returns:
        Tuple of (token, expires_at_unix).
    """
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    expires_at = now + ttl_seconds

    await db.execute(
        "INSERT INTO admin_sessions (token, user_id, created_at, expires_at) "
        "VALUES (?, ?, ?, ?)",
        (token, user_id, now, expires_at),
    )
    return token, expires_at


async def lookup_session(token: str) -> Optional[dict]:
    """
    Load active session + user for a token, or None if invalid/expired.

    Returns:
        {user_id, username, must_change_password, expires_at} or None.
    """
    now = int(time.time())
    row = await db.fetch_one(
        "SELECT s.user_id, s.expires_at, u.username, u.must_change_password "
        "FROM admin_sessions s "
        "JOIN admin_users u ON u.id = s.user_id "
        "WHERE s.token = ? AND s.expires_at > ?",
        (token, now),
    )
    if not row:
        return None

    return {
        "user_id": row["user_id"],
        "username": row["username"],
        "must_change_password": bool(row["must_change_password"]),
        "expires_at": row["expires_at"],
    }


async def destroy_session(token: str) -> None:
    await db.execute("DELETE FROM admin_sessions WHERE token = ?", (token,))


async def change_password(user_id: int, new_password: str) -> None:
    """Update the password for user_id and clear must_change_password flag."""
    salt, pwd_hash = hash_password(new_password)
    await db.execute(
        "UPDATE admin_users "
        "SET password_hash = ?, password_salt = ?, must_change_password = 0 "
        "WHERE id = ?",
        (pwd_hash, salt, user_id),
    )


def set_session_cookie(response: Response, token: str, ttl_seconds: int) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=ttl_seconds,
        httponly=True,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")


async def require_session(
    request: Request,
    session_cookie: Optional[str] = Cookie(None, alias=SESSION_COOKIE_NAME),
) -> dict:
    """
    FastAPI dependency: require a valid session.

    Raises:
        401 if missing/invalid session.

    Note: Does NOT block users whose must_change_password=1. The frontend
    is responsible for redirecting them to the change-password page; the
    /me and /change-password endpoints must remain accessible.
    """
    if not session_cookie:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
        )

    session = await lookup_session(session_cookie)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session expired or invalid",
        )

    return session


async def require_password_current(
    session: dict = None,  # will be injected in routes
) -> dict:
    """
    FastAPI dependency variant that also rejects users with must_change_password=1.

    Apply this on endpoints that should be off-limits until the user has
    completed the forced password change.
    """
    if session and session.get("must_change_password"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Password change required before accessing this endpoint",
        )
    return session
