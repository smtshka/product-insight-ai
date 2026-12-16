import math
import os
import secrets
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

from fastapi import Request, Response
from sqlalchemy import text

from .errors import ApiError
from .imports import LIMITS

COOKIE = "insight_session"
HEADER = "X-Product-Insight"


def token_hash(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def configured_origin(request: Request) -> str:
    return os.getenv("APP_ORIGIN", "").rstrip("/") or str(request.base_url).rstrip("/")


def session(request: Request, response: Response):
    ttl = int(os.getenv("SESSION_TTL_HOURS", "24"))
    if ttl <= 0:
        raise ApiError("configuration_unavailable", "Проверьте срок действия сессии.", 503)
    response.headers["Cache-Control"] = "no-store"
    with request.app.state.engine.begin() as conn:
        token = request.cookies.get(COOKIE, "")
        expires_at = conn.scalar(text(
            "SELECT expires_at FROM sessions WHERE token_hash=:hash "
            "AND expires_at > clock_timestamp()"
        ), {"hash": token_hash(token)}) if token else None
        if not expires_at:
            token = secrets.token_urlsafe(32)
            expires_at = conn.scalar(text(
                "INSERT INTO sessions(id, token_hash, created_at, expires_at) "
                "VALUES (:id, :hash, now(), now()+:ttl) RETURNING expires_at"
            ), {"id": uuid4(), "hash": token_hash(token), "ttl": timedelta(hours=ttl)})
            response.set_cookie(COOKIE, token, max_age=ttl * 3600, httponly=True,
                                samesite="lax", path="/",
                                secure=request.url.scheme == "https" or
                                configured_origin(request).startswith("https://"))
    provider = request.app.state.provider
    return dict(mode=request.app.state.mode, expires_at=expires_at, limits={**LIMITS, "uploads_per_minute": 5},
                journeys=["phone_transfer"], allowed_datasets=[d.version for d in provider.datasets] if provider else [])


def check_origin(request: Request):
    if (request.headers.get("origin") != configured_origin(request)
            or request.headers.get(HEADER) != "1"):
        raise ApiError("invalid_origin", "Обновите страницу и повторите отправку.", 403)


def authorize_upload(request: Request):
    check_origin(request)
    token = request.cookies.get(COOKIE, "")
    with request.app.state.engine.begin() as conn:
        row = conn.execute(text(
            "SELECT id, uploads, expires_at FROM sessions WHERE token_hash=:hash FOR UPDATE"
        ), {"hash": token_hash(token)}).one_or_none()
        now = conn.scalar(text("SELECT clock_timestamp()"))
        if not row or row.expires_at <= now:
            raise expired()
        recent = [t for t in row.uploads if t > now - timedelta(minutes=1)]
        if len(recent) >= 5:
            wait = math.ceil((recent[0] + timedelta(minutes=1) - now).total_seconds())
            raise ApiError("upload_limit", f"Не более пяти загрузок в минуту. Повторите через {wait} с.",
                           429, retry_after=wait)
        conn.execute(text("UPDATE sessions SET uploads=:times WHERE id=:id"),
                     {"times": [*recent, now], "id": row.id})
        return row.id


def expired():
    return ApiError("session_expired", "Сессия истекла. Начните новый предпросмотр.", 401)


def check_session(conn, session_id):
    if not conn.scalar(text(
        "SELECT 1 FROM sessions WHERE id=:id AND expires_at > clock_timestamp()"
    ), {"id": session_id}):
        raise expired()


def record_preview(engine, session_id, fingerprint):
    with engine.begin() as conn:
        check_session(conn, session_id)
        if fingerprint:
            conn.execute(text(
                "INSERT INTO import_previews(session_id, fingerprint) VALUES (:id,:fp) "
                "ON CONFLICT DO NOTHING"
            ), {"id": session_id, "fp": fingerprint})


def require_preview(engine, session_id, fingerprint):
    with engine.begin() as conn:
        check_session(conn, session_id)
        found = conn.scalar(text(
            "SELECT 1 FROM import_previews WHERE session_id=:id AND fingerprint=:fp"
        ), {"id": session_id, "fp": fingerprint})
        if not found:
            raise ApiError("preview_not_found", "Предпросмотр не найден. Проверьте файл заново.", 404)
