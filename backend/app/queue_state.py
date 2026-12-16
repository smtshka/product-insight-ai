"""Shared database transitions, called with the run locked."""

from psycopg.types.json import Jsonb
from sqlalchemy import text


def advance(conn, run_id, error=None):
    counts = conn.execute(text("""
        SELECT count(*) FILTER (WHERE status IN ('pending','processing')) AS active,
               count(*) FILTER (WHERE status='succeeded') AS ok
        FROM reviews WHERE run_id=:run
    """), {"run": run_id}).one()
    conn.execute(text("""
        UPDATE runs SET revision=revision+1, stop_reason=coalesce(:error,stop_reason),
          status=CASE WHEN :active>0 THEN 'running' WHEN :ok=eligible_count THEN 'completed'
                      WHEN :ok=0 THEN 'failed' ELSE 'partial' END,
          finished_at=CASE WHEN :active=0 THEN clock_timestamp() END
        WHERE id=:run
    """), dict(run=run_id, active=counts.active, ok=counts.ok, error=error))


def fail_remaining(conn, run_id, error, status='failed'):
    conn.execute(text("""
        UPDATE reviews SET status=:status, error_type=:error, wait_reason=NULL, finished_at=clock_timestamp(),
            lease_until=NULL,claim_id=NULL
        WHERE run_id=:run AND status IN ('pending','processing')
    """), dict(run=run_id, error=error, status=status))
    advance(conn, run_id, error)


def store_results(conn, batch, results, source):
    params = {"run": batch.run_id, "claim": batch.claim_id}
    issues = {(i.category, i.subcategory, i.entity): i.id for i in
              conn.execute(text("SELECT * FROM issues WHERE run_id=:run"), params)}
    rows = {r.source_row: r for r in batch.rows}
    links = []
    for result in results:
        row = rows[result.row_id]
        conn.execute(text("""
            UPDATE reviews SET status='succeeded',validated_output=:output,current_reason=:reason,
                finished_at=clock_timestamp(),claim_id=NULL,lease_until=NULL,error_type=NULL
            WHERE id=:id AND run_id=:run AND claim_id=:claim
        """), dict(params, id=row.id, output=Jsonb(result.model_dump()), reason=result.reason))
        for p in result.problems:
            start = row.original_text.index(p.quote)
            links.append(dict(run=batch.run_id, review=row.id,
                              issue=issues[p.category, p.subcategory, p.entity],
                              start=start, end=start + len(p.quote), source=source))
    if links:
        conn.execute(text("""
            INSERT INTO review_issues(run_id,review_id,issue_id,quote_start,quote_end,source)
            VALUES (:run,:review,:issue,:start,:end,:source)
        """), links)
