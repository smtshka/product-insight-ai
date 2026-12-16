from fastapi import Request
from fastapi.responses import JSONResponse


class ApiError(Exception):
    def __init__(self, code: str, message: str, status: int = 422, *, field=None,
                 row=None, limit=None, actual=None, retry_after=None, current_revision=None):
        super().__init__(code)
        self.status = status
        self.retry_after = retry_after
        self.details = dict(code=code, message=message, field=field, source_row=row,
                            limit=limit, actual=actual, current_revision=current_revision)


async def api_error(request: Request, exc: ApiError):
    headers = {"Cache-Control": "no-store"}
    if exc.retry_after:
        headers["Retry-After"] = str(exc.retry_after)
    return JSONResponse({"mode": request.app.state.mode, "error": exc.details}, status_code=exc.status,
                        headers=headers)
