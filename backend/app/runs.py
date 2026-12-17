"""Atomic admission and session-scoped, consistent reads."""

from contextlib import contextmanager
from decimal import Decimal
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from sqlalchemy import text

from . import demo, mozg, sessions
from .catalog import Taxonomy, read_taxonomy
from .database import transaction
from .errors import ApiError

router = APIRouter(prefix="/api/v1/runs")
STATUSES = ("pending", "processing", "succeeded", "failed", "budget_exceeded")


def receipt(row):
    return dict(mode=row.mode, run_id=row.id, status=row.status, revision=row.revision,
                eligible_count=row.eligible_count)


def create_run(engine, owner, proof, result, provider=None, dataset=None):
    with transaction(engine) as conn:
        # Serialize only the short admission transaction, never file parsing or classification.
        conn.execute(text("SELECT pg_advisory_xact_lock(31001)"))
        sessions.check_session(conn, owner)
        args = {"owner": owner, "request": proof.request_id}
        prior = conn.execute(text("""
            SELECT * FROM runs WHERE session_id=:owner AND request_id=:request
        """), args).one_or_none()
        if prior:
            if prior.fingerprint != proof.fingerprint or prior.mode != result["mode"]:
                raise ApiError("request_conflict", "Этот запрос уже связан с другим файлом или настройками.", 409)
            return receipt(prior)

        active = conn.execute(text("""
            SELECT count(*) AS total, bool_or(session_id=:owner) AS mine
            FROM runs WHERE status IN ('queued','running')
        """), args).one()
        if active.mine or active.total >= 10:
            message = ("У вас уже есть активный запуск. Откройте историю." if active.mine else
                       "Очередь заполнена. Повторите отправку позже.")
            raise ApiError("queue_limit", message, 429, retry_after=2)
        taxonomy = read_taxonomy()
        saved = conn.execute(text("SELECT * FROM taxonomies WHERE version=:v FOR SHARE"),
                             {"v": taxonomy.version}).one_or_none()
        if (not saved or saved.checksum != taxonomy.checksum()
                or saved.content_json != taxonomy.model_dump()
                or (not provider and set(demo.RULES) != {key for key, *_ in taxonomy.entries()})
                or (provider and provider.taxonomy.checksum() != taxonomy.checksum())):
            raise ApiError("configuration_unavailable", "Справочник временно недоступен.", 503)

        run = conn.execute(text("""
            INSERT INTO runs(id,session_id,request_id,fingerprint,format,sheet,column_name,
                             delimiter,journey,period_from,period_to,duplicate_policy,eligible_count,
                             mode,taxonomy_version,rules_version,schema_version,
                             model_version,prompt_version,dataset_version,dataset_hash,call_limit)
            VALUES (:id,:owner,:request,:fp,:format,:sheet,:column,:delimiter,:journey,:start,:end,
                    :policy,:total,:mode,:taxonomy,:rules,:schema,:model,:prompt,:dataset,:digest,:limit)
            RETURNING *
        """), dict(args, id=uuid4(), fp=proof.fingerprint,
                   format="xlsx" if result["sheet"] else "csv", sheet=result["sheet"],
                   column=proof.column, delimiter=result["delimiter"], journey=proof.journey,
                   start=proof.period_from, end=proof.period_to, policy=proof.duplicate_policy,
                   total=result["eligible_count"], taxonomy=taxonomy.version,
                   mode="live" if provider else "demo", rules=mozg.VERSION if provider else demo.VERSION,
                   model=mozg.MODEL if provider else None,
                   schema=mozg.SCHEMA if provider else demo.SCHEMA, prompt=provider.version if provider else None,
                   dataset=dataset.version if dataset else None, digest=dataset.digest if dataset else None,
                   limit=provider.limits.per_run if provider else None)).one()
        conn.execute(text("""
            INSERT INTO issues(id,run_id,category,subcategory,entity)
            VALUES (:id,:run,:category,:sub,:entity)
        """), [dict(id=uuid4(), run=run.id, category=c.id, sub=s.id, entity=e.id)
               for _, c, s, e in taxonomy.entries()])
        ids = {row["source_row"]: uuid4() for row in result["rows"]}
        conn.execute(text("""
            INSERT INTO reviews(id,run_id,source_row,original_text,duplicate_of,exclusion_reason,status)
            VALUES (:id,:run,:source_row,:original_text,:duplicate_of,:exclusion_reason,:status)
        """), [dict(row, id=ids[row["source_row"]], run=run.id,
                   duplicate_of=ids.get(row["duplicate_of"]),
                   status="pending" if row["status"] == "eligible" else row["status"])
               for row in result["rows"]])
        sessions.check_session(conn, owner)
        return receipt(run)


def percent(n, total):
    return float(round(Decimal(100 * n) / total, 1))


def check_revision(run, expected):
    if expected != run.revision:
        raise ApiError("revision_conflict", "Данные изменились. Сравните актуальную версию.",
                       409, current_revision=run.revision)


def lock_run(conn, owner, run_id):
    run = conn.execute(text("""
        SELECT * FROM runs WHERE id=:run AND session_id=:owner FOR UPDATE
    """), {"run": run_id, "owner": owner}).one_or_none()
    if not run:
        raise ApiError("not_found", "Запуск не найден.", 404)
    sessions.check_session(conn, owner)
    if run.status not in ("completed", "partial", "failed"):
        raise ApiError("run_active", "Дождитесь окончания обработки.", 409,
                       current_revision=run.revision)
    return run


def session_owner(conn, request):
    token = request.cookies.get(sessions.COOKIE, "")
    owner = conn.scalar(text("""
        SELECT id FROM sessions WHERE token_hash=:hash AND expires_at>clock_timestamp()
    """), {"hash": sessions.token_hash(token)})
    if not owner:
        raise sessions.expired()
    return owner


@contextmanager
def snapshot(request, run_id=None):
    with request.app.state.engine.begin() as conn:
        conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        owner = session_owner(conn, request)
        if run_id is None:
            yield conn, owner
            return
        run = conn.execute(text("""
            SELECT * FROM runs WHERE id=:id AND session_id=:owner
        """), {"id": run_id, "owner": owner}).one_or_none()
        if not run:
            raise ApiError("not_found", "Запуск не найден.", 404)
        yield conn, run


def summary(run, counts, manual, total):
    n = run.eligible_count
    m = counts.get("succeeded", 0)
    return dict(receipt(run), period_from=run.period_from, period_to=run.period_to,
                created_at=run.created_at, finished_at=run.finished_at, stop_reason=run.stop_reason,
                duplicate_policy=run.duplicate_policy,
                counts={status: counts.get(status, 0) for status in STATUSES},
                excluded_counts={s: counts.get(s, 0) for s in ("invalid", "excluded_duplicate")},
                coverage=dict(machine_count=m, manual_count=manual, total_count=total,
                              remaining_count=n-total, machine_pct=percent(m, n), total_pct=percent(total, n)))


def summaries(conn, runs):
    # Count each eligible row once even when both manual and machine decisions exist.
    counts, manual, total = {}, {}, {}
    for row in conn.execute(text("""
        SELECT run_id,status,count(*) AS n,
               count(*) FILTER (WHERE manual_at IS NOT NULL) AS edited,
               count(*) FILTER (WHERE status='succeeded' OR manual_at IS NOT NULL) AS covered
        FROM reviews WHERE run_id=ANY(:ids) GROUP BY run_id,status
    """), {"ids": [r.id for r in runs]}):
        counts.setdefault(row.run_id, {})[row.status] = row.n
        manual[row.run_id] = manual.get(row.run_id, 0) + row.edited
        total[row.run_id] = total.get(row.run_id, 0) + row.covered
    return [summary(r, counts[r.id], manual[r.id], total[r.id]) for r in runs]


@router.get("")
def history(request: Request):
    with snapshot(request) as (conn, owner):
        runs = conn.execute(text("""
            SELECT * FROM runs WHERE session_id=:owner ORDER BY created_at DESC,id
        """), {"owner": owner}).all()
        return dict(mode=request.app.state.mode, items=summaries(conn, runs) if runs else [])


@router.get("/{run_id}")
def detail(run_id: UUID, request: Request):
    with snapshot(request, run_id) as (conn, run):
        return run_detail(conn, run)


def run_detail(conn, run):
    params = {"run": run.id}
    totals, = summaries(conn, [run])
    errors = dict(conn.execute(text("""
        SELECT error_type,count(*) FROM reviews WHERE run_id=:run AND error_type IS NOT NULL
        GROUP BY error_type
    """), params).all())
    uncertain = conn.scalar(text("""
        SELECT count(*) FROM reviews WHERE run_id=:run AND current_reason IN ('ambiguous','outside_taxonomy')
    """), params)
    taxonomy = saved_taxonomy(conn, run)
    issues = {(i.category, i.subcategory, i.entity): i.id for i in
              conn.execute(text("SELECT * FROM issues WHERE run_id=:run"), params)}
    directory = [dict(issue_id=issues[c.id, s.id, e.id], key=key, title=e.title,
                      category=c.title, subcategory=s.title, definition=e.definition)
                 for key, c, s, e in taxonomy.entries()]
    sizes = dict(conn.execute(text("""
        SELECT issue_id,count(*) FROM review_issues WHERE run_id=:run GROUP BY issue_id
    """), params).all())
    states = dict(conn.execute(text("SELECT issue_id,state FROM cards WHERE run_id=:run"), params).all())
    groups = [dict(i, count=sizes[i["issue_id"]], card_state=states.get(i["issue_id"], "draft"),
                   share_pct=percent(sizes[i["issue_id"]], run.eligible_count))
              for i in directory if i["issue_id"] in sizes]
    groups.sort(key=lambda i: -i["count"])
    budget = None
    waiting = None
    if run.mode == "live":
        held = conn.scalar(text("SELECT unresolved>0 OR review_required OR payment_required FROM usage_hold"))
        budget = dict(call_limit=run.call_limit, used_calls=run.used_calls, reserved_calls=run.reserved_calls,
                      confirmed_tokens=run.confirmed_tokens, unknown_calls=run.unknown_calls,
                      token_threshold=500_000, on_hold=held)
        waiting = conn.execute(text("""
            SELECT wait_reason,next_attempt_at FROM reviews
            WHERE run_id=:run AND status='pending' AND wait_reason IS NOT NULL
            ORDER BY next_attempt_at LIMIT 1
        """), params).one_or_none()
    return dict(totals, taxonomy_version=run.taxonomy_version,
                rules_version=run.rules_version, issues=directory, groups=groups,
                needs_review_count=uncertain, error_counts=errors,
                budget=budget, wait_reason=waiting and waiting.wait_reason,
                retry_at=waiting and waiting.next_attempt_at)


def saved_taxonomy(conn, run):
    return Taxonomy.model_validate(conn.scalar(text(
        "SELECT content_json FROM taxonomies WHERE version=:v"), {"v": run.taxonomy_version}))


def review_items(conn, run_id, review_id=None):
    row_filter = "AND r.id=:review" if review_id else ""
    link_filter = "AND l.review_id=:review" if review_id else ""
    params = {"run": run_id, "review": review_id}
    rows = conn.execute(text(f"""
        SELECT r.id,r.source_row,r.original_text,r.duplicate_of,d.source_row AS duplicate_row,
               r.status,r.error_type,r.exclusion_reason,r.current_reason AS reason,r.manual_at
        FROM reviews r LEFT JOIN reviews d ON d.id=r.duplicate_of AND r.run_id=d.run_id
        WHERE r.run_id=:run {row_filter} ORDER BY r.source_row
    """), params)
    items = {r["id"]: dict(r, problems=[], classified=r["status"] == "succeeded" or r["manual_at"] is not None,
                           needs_review=r["reason"] in ("ambiguous","outside_taxonomy"))
             for r in rows.mappings()}
    links = conn.execute(text(f"""
        SELECT l.*,i.category,i.subcategory,i.entity FROM review_issues l
        JOIN issues i ON i.id=l.issue_id AND i.run_id=l.run_id
        WHERE l.run_id=:run {link_filter} ORDER BY i.category,i.subcategory,i.entity
    """), params)
    for link in links:
        item = items[link.review_id]
        start, end = link.quote_start, link.quote_end
        item["problems"].append(dict(issue_id=link.issue_id, category=link.category,
                                     subcategory=link.subcategory, entity=link.entity,
                                     start=start, end=end, source=link.source,
                                     quote=item["original_text"][start:end]))
    return items


@router.get("/{run_id}/reviews")
def reviews(run_id: UUID, request: Request, issue_id: UUID | None = None,
            status: str | None = None, needs_review: bool = False, unclassified: bool = False):
    with snapshot(request, run_id) as (conn, run):
        if issue_id and not conn.scalar(text("SELECT 1 FROM issues WHERE id=:id AND run_id=:run"),
                                        {"id": issue_id, "run": run_id}):
            raise ApiError("not_found", "Группа не найдена.", 404)
        items = review_items(conn, run_id)
        selected = [r for r in items.values()
                    if (not issue_id or any(p["issue_id"] == issue_id for p in r["problems"]))
                    and (not status or r["status"] == status)
                    and (not needs_review or r["needs_review"])
                    and (not unclassified or (not r["classified"] and not r["exclusion_reason"]))]
        return dict(mode=run.mode, revision=run.revision, items=selected)
