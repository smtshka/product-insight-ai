from secrets import compare_digest
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from . import sessions
from .errors import ApiError
from .imports import MAX_FILE, Options, check_limit, preview
from .runs import create_run

router = APIRouter(prefix="/api/v1")
router.add_api_route("/session", sessions.session, methods=["GET"])
MAX_BODY = MAX_FILE + 65536


class Confirmation(Options):
    column: str
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    request_id: UUID
    expected_mode: Literal["demo", "live"]
    data_confirmed: Literal["true"]
    journey: Literal["phone_transfer"]


class MemoryForm(MultiPartParser):
    # The entire request is bounded below the spool threshold, including chunked uploads.
    spool_max_size = MAX_BODY + 1


async def limited_body(request):
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY:
            raise ApiError("file_too_large", "Превышен размер запроса. Файл должен быть до 5 МиБ.",
                           413, limit=MAX_FILE)
        yield chunk


async def read_upload(request):
    if request.headers.get("content-type", "").split(";")[0].strip() != "multipart/form-data":
        raise ApiError("multipart_required", "Отправьте файл через форму загрузки.", 415)
    try:
        form = await MemoryForm(request.headers, limited_body(request), max_files=1,
                                max_fields=12, max_part_size=8192).parse()
    except (MultiPartException, ValueError, KeyError):
        raise ApiError("invalid_form", "Не удалось прочитать форму загрузки.", 400) from None
    try:
        file = form.get("file")
        if (len(form.multi_items()) != len(form) or not isinstance(file, UploadFile)
                or not file.filename):
            raise ApiError("invalid_file", "Выберите один файл CSV или XLSX.", 400)
        data = await file.read()
        check_limit(len(data), MAX_FILE, "file_too_large", "Файл превышает 5 МиБ")
        return file.filename, data, {k: v for k, v in form.items() if k != "file"}
    finally:
        await form.close()


def process(engine, owner, upload, confirm, provider=None):
    mode = "live" if provider else "demo"
    filename, data, params = upload
    try:
        if confirm:
            proof = Confirmation.model_validate(params)
            sessions.require_preview(engine, owner, proof.fingerprint)
            if proof.expected_mode != mode:
                raise ApiError("mode_changed", "Режим изменился. Повторите предпросмотр.", 409)
            options = Options.model_validate(proof.model_dump(include=set(Options.model_fields)))
        else:
            options = Options.model_validate(params)
    except ValidationError:
        raise ApiError("invalid_options", "Проверьте параметры, даты и подтверждение данных.") from None

    if provider and not provider.configured():
        raise ApiError("configuration_unavailable", "Нет ключа для обработки.", 503)
    result = preview(filename, data, options, mode=mode)
    dataset = provider.approve(data, options.column, result) if provider else None
    if not confirm:
        sessions.record_preview(engine, owner, result["fingerprint"])
        return result

    if not compare_digest(proof.fingerprint, result["fingerprint"]):
        raise ApiError("preview_changed", "Файл или настройки изменились. Повторите предпросмотр.", 409)
    if not result["eligible_count"]:
        raise ApiError("no_eligible_rows", "Нет пригодных отзывов для подтверждения.")
    if not result["can_confirm"]:
        raise ApiError("period_required", "Укажите начало и конец периода в предпросмотре.")
    return create_run(engine, owner, proof, result, provider, dataset)


def form_schema(confirm):
    model = Confirmation if confirm else Options
    schema = model.model_json_schema(mode="validation")
    schema["properties"]["file"] = {"type": "string", "format": "binary"}
    schema["required"] = [*schema.get("required", []), "file"]
    return {"requestBody": {"required": True, "content": {"multipart/form-data": {"schema": schema}}}}


@router.post("/preview", openapi_extra=form_schema(False))
async def preview_file(request: Request, response: Response, owner=Depends(sessions.authorize_upload)):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(process, request.app.state.engine, owner, await read_upload(request), False,
                                   request.app.state.provider)


@router.post("/runs", status_code=202, openapi_extra=form_schema(True))
async def start_run(request: Request, response: Response, owner=Depends(sessions.authorize_upload)):
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(process, request.app.state.engine, owner, await read_upload(request), True,
                                   request.app.state.provider)
