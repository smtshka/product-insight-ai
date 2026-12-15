"""Research cards, transactional invalidation and consistent text exports."""

from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import PlainTextResponse
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator
from sqlalchemy import text

from . import runs, sessions
from .errors import ApiError

router = APIRouter(prefix="/api/v1/runs/{run_id}/cards")


class CardChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: StrictInt = Field(ge=0)
    hypothesis: str = Field(max_length=500)
    question: str = Field(max_length=500)
    selected_review_ids: list[UUID] = Field(max_length=500)
    state: Literal["draft", "verified"]

    @field_validator("hypothesis", "question")
    @classmethod
    def clean(cls, value):
        if "\x00" in value:
            raise ValueError("invalid_text")
        return value


def invalidate(conn, run_id, review_id, affected):
    if not affected:
        return [], []
    params = dict(run=run_id, review=review_id, affected=affected)
    # Capture selections before deleting the link, which also cascades to card_quotes.
    old = conn.execute(text("""
        SELECT c.issue_id,c.state,c.verified_at,c.verified_revision,q.review_id AS removed_review_id
        FROM cards c LEFT JOIN card_quotes q ON (q.run_id,q.issue_id)=(c.run_id,c.issue_id)
            AND q.review_id=:review
        WHERE c.run_id=:run AND c.issue_id=ANY(:affected)
          AND (c.state='verified' OR q.review_id IS NOT NULL)
        ORDER BY c.issue_id
    """), params).mappings().all()
    if not old:
        return [], []
    conn.execute(text("""
        DELETE FROM card_quotes WHERE run_id=:run AND review_id=:review AND issue_id=ANY(:affected)
    """), params)
    conn.execute(text("""
        UPDATE cards SET state='draft',verified_at=NULL,verified_revision=NULL
        WHERE run_id=:run AND issue_id=ANY(:affected) AND state='verified'
    """), params)
    return [dict(row) for row in old], [
        dict(issue_id=row["issue_id"], state="draft", verified_at=None,
             verified_revision=None, removed_review_id=row["removed_review_id"]) for row in old
    ]


def evidence(conn, params):
    rows = conn.execute(text("""
        SELECT r.id AS review_id,r.source_row,r.original_text,l.source,l.quote_start,l.quote_end,
               q.review_id IS NOT NULL AS selected
        FROM review_issues l JOIN reviews r ON (r.run_id,r.id)=(l.run_id,l.review_id)
        LEFT JOIN card_quotes q ON (q.run_id,q.issue_id,q.review_id)=(l.run_id,l.issue_id,l.review_id)
        WHERE l.run_id=:run AND l.issue_id=:issue ORDER BY r.source_row
    """), params)
    return [dict(review_id=r.review_id, source_row=r.source_row, original_text=r.original_text,
                 start=r.quote_start, end=r.quote_end, source=r.source, selected=r.selected,
                 quote=r.original_text[r.quote_start:r.quote_end]) for r in rows]


def read_card(conn, run, issue_id):
    params = {"run": run.id, "issue": issue_id}
    row = conn.execute(text("""
        SELECT i.category,i.subcategory,i.entity,c.id AS card_id,c.hypothesis,c.question,
               c.state,c.verified_at,c.verified_revision
        FROM issues i LEFT JOIN cards c ON (c.run_id,c.issue_id)=(i.run_id,i.id)
        WHERE i.run_id=:run AND i.id=:issue
    """), params).one_or_none()
    if not row:
        raise ApiError("not_found", "Группа не найдена.", 404)
    key = f"{row.category}/{row.subcategory}/{row.entity}"
    template = next(e for k, _, _, e in runs.saved_taxonomy(conn, run).entries() if k == key)
    items = evidence(conn, params)
    n = run.eligible_count
    share = f"{runs.percent(len(items), n):.1f}".replace(".", ",")
    observation = f"Проблема «{template.title}» отмечена в {len(items)} из {n} пригодных отзывов ({share} %)."
    totals, = runs.summaries(conn, [run])
    return dict(mode=run.mode, run_id=run.id, issue_id=issue_id, revision=run.revision,
                title=template.title, key=key, eligible_count=n, status=run.status,
                coverage=totals["coverage"], state=row.state or "draft", verified_at=row.verified_at,
                verified_revision=row.verified_revision, observation=observation, evidence=items,
                hypothesis=row.hypothesis if row.card_id else template.hypothesis,
                question=row.question if row.card_id else template.question,
                selected_review_ids=[i["review_id"] for i in items if i["selected"]])


def audit(card):
    fields = ("issue_id", "title", "state", "verified_at", "verified_revision", "hypothesis",
              "question", "selected_review_ids")
    data = {field: card[field] for field in fields}
    data["selected_rows"] = [i["source_row"] for i in card["evidence"] if i["selected"]]
    return Jsonb(jsonable_encoder(data))


@router.get("/{issue_id}")
def get_card(run_id: UUID, issue_id: UUID, request: Request):
    with runs.snapshot(request, run_id) as (conn, run):
        return read_card(conn, run, issue_id)


@router.put("/{issue_id}")
def put_card(run_id: UUID, issue_id: UUID, change: CardChange, request: Request):
    sessions.check_origin(request)
    with request.app.state.engine.begin() as conn:
        owner = runs.session_owner(conn, request)
        run = runs.lock_run(conn, owner, run_id)
        runs.check_revision(run, change.expected_revision)
        before = read_card(conn, run, issue_id)
        selected = set(change.selected_review_ids)
        if (len(selected) != len(change.selected_review_ids) or
                not selected.issubset({item["review_id"] for item in before["evidence"]})):
            raise ApiError("invalid_selection", "Выберите разные отзывы из этой группы.")
        changed_text = (change.hypothesis, change.question) != (before["hypothesis"], before["question"])
        changed_quotes = selected != set(before["selected_review_ids"])
        state = change.state
        if state == "verified":
            if len(selected) < 2 or not change.hypothesis.strip() or not change.question.strip():
                raise ApiError("incomplete_card", "Нужны две цитаты из разных строк, гипотеза и вопрос.")
            # Changed text or edits to a verified selection require a separate confirmation.
            if changed_text or (before["state"] == "verified" and changed_quotes):
                state = "draft"
        card = before
        if changed_text or changed_quotes or state != before["state"]:
            run = conn.execute(text("UPDATE runs SET revision=revision+1 WHERE id=:id RETURNING *"),
                               {"id": run.id}).one()
            params = dict(id=uuid4(), run=run.id, issue=issue_id, state=state,
                          hypothesis=change.hypothesis, question=change.question,
                          verified=run.revision if state == "verified" else None)
            target = conn.scalar(text("""
                INSERT INTO cards(id,run_id,issue_id,hypothesis,question,state,verified_at,verified_revision)
                VALUES (:id,:run,:issue,:hypothesis,:question,:state,
                        CASE WHEN :state='verified' THEN clock_timestamp() END,:verified)
                ON CONFLICT (run_id,issue_id) DO UPDATE SET hypothesis=excluded.hypothesis,
                    question=excluded.question,state=excluded.state,verified_at=excluded.verified_at,
                    verified_revision=excluded.verified_revision RETURNING id
            """), params)
            if changed_quotes:
                conn.execute(text("DELETE FROM card_quotes WHERE run_id=:run AND issue_id=:issue"), params)
                if selected:
                    conn.execute(text("""
                        INSERT INTO card_quotes(run_id,issue_id,review_id) VALUES (:run,:issue,:review)
                    """), [dict(run=run.id, issue=issue_id, review=r) for r in selected])
            card = read_card(conn, run, issue_id)
            conn.execute(text("""
                INSERT INTO edits(id,run_id,revision,target_type,target_id,before_json,after_json,actor_session_id)
                VALUES (:id,:run,:revision,'card',:target,:before,:after,:owner)
            """), dict(id=uuid4(), run=run.id, revision=run.revision, target=target,
                       before=audit(before), after=audit(card), owner=owner))
        result = dict(mode=run.mode, revision=run.revision, card=card, summary=runs.run_detail(conn, run))
        sessions.check_session(conn, owner)
    return result


@router.get("/{issue_id}/export", response_class=PlainTextResponse)
def export_card(run_id: UUID, issue_id: UUID, revision: int, request: Request):
    with runs.snapshot(request, run_id) as (conn, run):
        runs.check_revision(run, revision)
        card = read_card(conn, run, issue_id)
        if card["state"] != "verified":
            raise ApiError("not_verified", "Сначала подтвердите карточку.", 409, current_revision=run.revision)
        duplicates = conn.scalar(text("""
            SELECT count(*) FROM reviews WHERE run_id=:run AND duplicate_of IS NOT NULL
        """), {"run": run.id})
        created = conn.scalar(text("SELECT transaction_timestamp() AT TIME ZONE 'UTC'"))
        content = render_report(run, card, duplicates, created)
    return PlainTextResponse(content, headers={
        "Content-Disposition": f'attachment; filename="insight-{issue_id}-v{revision}.txt"',
        "X-Run-Revision": str(revision), "X-Processing-Mode": run.mode,
    })


def render_report(run, card, duplicates, created):
    c = card["coverage"]
    policy = "только первые совпадения" if run.duplicate_policy == "first_only" else "все строки"
    mode = "demo · Демо-режим, не реальная работа модели" if run.mode == "demo" else "live"
    lines = [
        f"Product Insight AI · {card['title']}", "Переводы по номеру телефона",
        f"Период отзывов — {run.period_from} — {run.period_to}",
        f"Дата выгрузки — {created:%Y-%m-%d %H:%M:%S} UTC",
        f"Запуск {run.id} · версия {run.revision} · подтверждение в версии {card['verified_revision']}",
        f"Режим — {mode}", f"Справочник — {run.taxonomy_version} · {card['key']}",
        f"Дубликаты — {policy} ({run.duplicate_policy}). Найдено копий — {duplicates}.",
        f"Автоматическая обработка — {run.status}. Причина остановки — {run.stop_reason or 'нет'}.",
        f"Машинное покрытие — {c['machine_count']}/{run.eligible_count} ({c['machine_pct']} %)",
        f"Общее покрытие — {c['total_count']}/{run.eligible_count} ({c['total_pct']} %)",
        f"Вручную — {c['manual_count']}. Без решения — {c['remaining_count']}.",
    ]
    if c["machine_count"] < run.eligible_count:
        lines.append("Внимание! Автоматическая обработка неполная. Учитывайте пропуски и ручные решения.")
    lines.extend(["", "Наблюдение", card["observation"], "", "Выбранные цитаты"])
    for item in card["evidence"]:
        if item["selected"]:
            lines.append(f"Строка {item['source_row']} · {item['source']} · «{item['quote']}»")
    lines.extend(["", "Исследовательская гипотеза", card["hypothesis"],
                  "", "Вопрос для исследования", card["question"], "", "Все отзывы группы"])
    for item in card["evidence"]:
        lines.extend([f"Строка {item['source_row']} · {item['source']}", item["original_text"], ""])
    return "\n".join(lines)
