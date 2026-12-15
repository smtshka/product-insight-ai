"""Versioned replacement of a review's current assignments."""

from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from sqlalchemy import text

from . import runs, sessions
from .errors import ApiError

router = APIRouter(prefix="/api/v1/runs")


class Span(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issue_id: UUID
    start: StrictInt
    end: StrictInt


class Replacement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: StrictInt = Field(ge=0)
    reason: Literal["ambiguous", "no_complaint", "outside_taxonomy"] | None
    problems: list[Span] = Field(max_length=7)


def validate(change, original, allowed):
    if not change.problems and not change.reason:
        raise ApiError("missing_reason", "Укажите причину отсутствия проблем.")
    if change.problems and change.reason == "no_complaint":
        raise ApiError("invalid_reason", "Уберите назначения перед выбором «Без жалобы».")
    spans = {}
    for span in change.problems:
        if span.issue_id not in allowed:
            raise ApiError("unknown_issue", "Выберите проблему из справочника этого запуска.")
        if span.issue_id in spans:
            raise ApiError("duplicate_issue", "Одну проблему можно указать только один раз.")
        if not (0 <= span.start < span.end <= len(original) and span.end - span.start <= 120
                and original[span.start:span.end].strip()):
            raise ApiError("invalid_quote", "Выберите непустой фрагмент от 1 до 120 символов.")
        spans[span.issue_id] = (span.start, span.end)
    return spans


def audit_state(row):
    # Store only the editable state and attribution. Originals stay in reviews.
    return Jsonb(jsonable_encoder({k: row[k] for k in ("source_row", "reason", "problems", "manual_at")}))


def update_links(conn, run_id, review_id, affected, spans):
    for issue_id in affected:
        params = dict(run=run_id, review=review_id, issue=issue_id)
        if issue_id not in spans:
            conn.execute(text("""
                DELETE FROM review_issues WHERE run_id=:run AND review_id=:review AND issue_id=:issue
            """), params)
        else:
            start, end = spans[issue_id]
            conn.execute(text("""
                INSERT INTO review_issues(run_id,review_id,issue_id,quote_start,quote_end,source)
                VALUES (:run,:review,:issue,:start,:end,'manual')
                ON CONFLICT (run_id,review_id,issue_id) DO UPDATE
                SET quote_start=excluded.quote_start,quote_end=excluded.quote_end,source='manual'
            """), dict(params, start=start, end=end))


@router.put("/{run_id}/reviews/{review_id}")
def replace_review(run_id: UUID, review_id: UUID, change: Replacement, request: Request):
    sessions.check_origin(request)
    with request.app.state.engine.begin() as conn:
        owner = runs.session_owner(conn, request)
        params = dict(run=run_id, review=review_id, owner=owner)
        run = conn.execute(text("""
            SELECT * FROM runs WHERE id=:run AND session_id=:owner FOR UPDATE
        """), params).one_or_none()
        if not run:
            raise ApiError("not_found", "Запуск не найден.", 404)
        sessions.check_session(conn, owner)
        before = runs.review_items(conn, run_id, review_id).get(review_id)
        if not before:
            raise ApiError("not_found", "Отзыв не найден.", 404)
        if change.expected_revision != run.revision:
            raise ApiError("revision_conflict", "Данные изменились. Сравните версии перед сохранением.",
                           409, current_revision=run.revision)
        if run.status not in ("completed", "partial", "failed"):
            raise ApiError("run_active", "Дождитесь окончания обработки.", 409,
                           current_revision=run.revision)
        if before["status"] not in ("succeeded", "failed", "budget_exceeded"):
            raise ApiError("excluded_review", "Исключённые строки нельзя редактировать.")

        summary = runs.run_detail(conn, run)
        spans = validate(change, before["original_text"], {i["issue_id"] for i in summary["issues"]})
        previous = {p["issue_id"]: (p["start"], p["end"]) for p in before["problems"]}
        affected = sorted(i for i in previous.keys() | spans.keys() if previous.get(i) != spans.get(i))
        after = before
        if affected or before["reason"] != change.reason:
            update_links(conn, run_id, review_id, affected, spans)
            conn.execute(text("""
                UPDATE reviews SET manual_at=clock_timestamp(),current_reason=:reason
                WHERE id=:review AND run_id=:run
            """), dict(params, reason=change.reason))
            run = conn.execute(text("""
                UPDATE runs SET revision=revision+1 WHERE id=:run RETURNING *
            """), params).one()
            after = runs.review_items(conn, run_id, review_id)[review_id]
            conn.execute(text("""
                INSERT INTO edits(id,run_id,revision,target_type,target_id,before_json,after_json,actor_session_id)
                VALUES (:id,:run,:revision,'review',:review,:before,:after,:owner)
            """), dict(params, id=uuid4(), revision=run.revision,
                       before=audit_state(before), after=audit_state(after)))
            summary = runs.run_detail(conn, run)
        sessions.check_session(conn, owner)
        result = dict(mode=run.mode, revision=run.revision, review=after, summary=summary,
                      affected_issue_ids=affected, affected_cards=[])
    return result


@router.get("/{run_id}/edits")
def history(run_id: UUID, request: Request):
    with runs.snapshot(request, run_id) as (conn, run):
        changes = conn.execute(text("""
            SELECT revision,target_type,target_id,before_json,after_json,created_at
            FROM edits WHERE run_id=:run ORDER BY revision
        """), {"run": run_id})
        return dict(mode=run.mode, revision=run.revision,
                    items=[dict(row, actor="текущая сессия") for row in changes.mappings()])
