"""Single-process public demo behind Render's HTTPS terminator."""
import asyncio
import os
import re
import time
from collections import deque
from urllib.parse import unquote, urlsplit

import uvicorn
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from backend import diagnostics
from backend.app import main, worker
from backend.app.catalog import read_taxonomy
from backend.app.database import make_engine
from backend.app.import_api import MAX_BODY
from backend.prepare import prepare

WRITE_LIMIT = 64 * 1024
STORAGE_THRESHOLD = 600 * 1024 * 1024
LIMITS = {"api": 600, "session": 30, "upload": 20, "edit": 60}
HEALTH = {"/health/live", "/health/ready"}


def configure():
    host = os.getenv("RENDER_EXTERNAL_HOSTNAME", "")
    if (not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}\.onrender\.com", host)
            or os.getenv("APP_MODE") != "demo" or os.getenv("SESSION_TTL_HOURS") != "24"
            or os.getenv("PGSSLMODE") != "require"
            or any(key.endswith(("_API_KEY", "_API_TOKEN")) for key in os.environ)):
        raise ValueError("invalid_public_config")
    url = urlsplit(os.environ["DATABASE_URL"])
    if (url.scheme != "postgresql" or not re.fullmatch(r"dpg-[a-z0-9-]+", url.hostname or "")
            or not url.username or not url.password or not re.fullmatch(r"/[\w-]+", url.path)
            or url.query or url.fragment or url.port not in (None, 5432)):
        raise ValueError("invalid_internal_database")
    os.environ.update(APP_ORIGIN="https://" + host, POSTGRES_HOST=url.hostname,
                      POSTGRES_USER=unquote(url.username), POSTGRES_PASSWORD=unquote(url.password),
                      POSTGRES_PORT="5432", POSTGRES_DB=url.path[1:])
    return host


class Windows:
    """Bounded process-wide budgets. Client cookies and forwarding headers are untrusted."""
    def __init__(self):
        self.events = {key: deque() for key in LIMITS}

    def allow(self, category):
        now = time.monotonic()
        for key in ("api", category) if category else ("api",):
            events = self.events[key]
            while events and events[0] <= now - 60:
                events.popleft()
            if len(events) >= LIMITS[key]:
                return False
            events.append(now)
        return True


def storage_full(engine):
    with engine.connect() as conn:
        return conn.scalar(text("SELECT pg_database_size(current_database())")) >= STORAGE_THRESHOLD


def refusal(status, code, message):
    headers = {"Retry-After": "60"} if status == 429 else {}
    return JSONResponse({"mode": "demo", "error": {"code": code, "message": message}},
                        status_code=status, headers=headers)


def public_app(host, engine=None, *, workers=True):
    app = main.create_app(engine, workers=workers)
    limits = Windows()
    uploads = asyncio.Semaphore(1)

    async def dispatch(request, call_next):
        path = request.scope["path"]
        if path in HEALTH:
            return await call_next(request)
        if request.headers.getlist("host") != [host]:
            return refusal(400, "invalid_host", "Проверьте адрес приложения.")
        if path not in ("/", "/transfers-demo.csv") and not path.startswith(("/api/v1/", "/assets/")):
            return refusal(404, "not_found", "Страница не найдена.")
        if not path.startswith("/api/v1/"):
            return await call_next(request)
        method = request.method
        upload = method == "POST"
        category = ("upload" if upload else "edit" if method == "PUT"
                    else "session" if path.rstrip("/") == "/api/v1/session" else None)
        if not limits.allow(category):
            return refusal(429, "public_limit", "Стенд занят. Повторите через минуту.")
        if method in ("POST", "PUT"):
            size = request.headers.get("content-length", "")
            # Uploads are also bounded while streaming by import_api.limited_body.
            if method == "PUT" and (not size or "transfer-encoding" in request.headers):
                return refusal(411, "length_required", "Укажите размер запроса.")
            if size and (not re.fullmatch("[0-9]{1,10}", size)
                         or int(size) > (MAX_BODY if upload else WRITE_LIMIT)):
                return refusal(413, "body_too_large", "Превышен размер запроса.")
            if await asyncio.to_thread(storage_full, app.state.engine):
                return refusal(503, "storage_limit", "Приём данных временно остановлен.")
        if upload:
            if uploads.locked():
                return refusal(429, "public_limit", "Стенд занят. Повторите через минуту.")
            async with uploads:
                try:
                    async with asyncio.timeout(30):
                        return await call_next(request)
                except TimeoutError:
                    return refusal(408, "upload_timeout", "Повторите загрузку файла.")
        return await call_next(request)

    @app.middleware("http")
    async def protect(request, call_next):
        try:
            response = await dispatch(request, call_next)
        except SQLAlchemyError:
            diagnostics.log.warning("request_database_unavailable")
            response = refusal(503, "database_unavailable", "База данных временно недоступна.")
        except Exception:
            diagnostics.log.error("request_internal_error")
            response = refusal(500, "internal_error", "Не удалось выполнить запрос.")
        response.headers.update({
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                       "object-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
                                       "form-action 'self'; connect-src 'self'",
        })
        return response

    return app


def bootstrap():
    host = configure()
    db = make_engine()
    try:
        prepare(db, read_taxonomy())
        # Free instances can sleep before the hourly cleanup ever runs.
        try:
            worker.recover(db)
        except Exception:
            diagnostics.log.error("startup_recovery_failed")
            raise
        diagnostics.log.info("startup_recovery_complete")
        try:
            main.delete_expired(db)
        except Exception:
            diagnostics.log.error("startup_cleanup_failed")
            raise
        diagnostics.log.info("startup_cleanup_complete")
    finally:
        db.dispose()
    return public_app(host)


if __name__ == "__main__":
    diagnostics.configure(worker.log)
    try:
        application = bootstrap()
        port = int(os.getenv("PORT", "10000"))
    except Exception:
        raise SystemExit("public_startup_failed") from None
    uvicorn.run(application, host="0.0.0.0", port=port, proxy_headers=False,
                access_log=False, server_header=False, limit_concurrency=32)
