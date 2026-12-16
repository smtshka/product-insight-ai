"""Read existing runs in one snapshot. No imports, worker or provider calls."""

import subprocess
from datetime import datetime

from sqlalchemy import text

from backend.app.catalog import ROOT, VERSION
from backend.app.demo import SCHEMA
from backend.app.mozg import MODEL

from .corpus import canonical, digest, manifest, require, verify
from .metrics import evaluate, rate


def git_revision():
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def check_version(meta, split, lock):
    current = manifest()
    require(meta["split"] == split and meta["sha256"] == current["sha256"], "Другая версия выборки")
    require(meta["policy"] in ("first_only", "keep_all") and meta["mode"] in ("demo", "live"),
            "Неверные параметры запуска")
    if split == "control":
        require(lock is not None, "Контроль требует фиксации эталона")
        require(verify(lock) <= datetime.fromisoformat(meta["created_at"]), "Запуск предшествует фиксации")
        require(meta["lock_sha256"] == digest(canonical(lock)), "Другой файл фиксации")


def capture(engine, run_id, split, rows, lock):
    current = manifest()
    args = {"run": run_id}
    with engine.begin() as conn:
        conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        run = conn.execute(text("SELECT * FROM runs WHERE id=:run"), args).one()
        require(run.status in ("completed", "partial", "failed") and not run.reserved_calls,
                "Запуск ещё не завершён")
        require(run.column_name == "text" and run.format == "csv" and run.delimiter == ","
                and run.taxonomy_version == VERSION and run.schema_version == SCHEMA, "Другие настройки импорта")
        if run.mode == "live":
            require(run.dataset_hash == current["files"][f"data/{split}.csv"] and run.model_version == MODEL,
                    "Другой файл или модель")
            prompts = ",".join(f"{p}.v1:{current['files'][f'prompts/{p}.v1.txt']}" for p in ("classify", "repair"))
            require(run.prompt_version == prompts, "Промпты изменились")
        meta = dict(run_id=str(run.id), split=split, sha256=current["sha256"],
                    lock_sha256=digest(canonical(lock)) if lock else None, mode=run.mode,
                    policy=run.duplicate_policy, eligible_count=run.eligible_count,
                    revision=run.revision, status=run.status, stop_reason=run.stop_reason,
                    created_at=run.created_at.isoformat(), started_at=run.started_at.isoformat() if run.started_at else None,
                    finished_at=run.finished_at.isoformat(), taxonomy=run.taxonomy_version,
                    schema=run.schema_version, model=run.model_version, prompt=run.prompt_version,
                    rules=run.rules_version, call_limit=run.call_limit, dataset_version=run.dataset_version,
                    transport="local_rules" if run.mode == "demo" else "unverified",
                    capture_commit=git_revision())
        check_version(meta, split, lock)
        source = conn.execute(text("""
            SELECT source_row, original_text, status, validated_output, manual_at IS NOT NULL AS manual
            FROM reviews WHERE run_id=:run ORDER BY source_row
        """), args).all()
        require(len(source) == len(rows) and all(
            r.source_row in rows and r.original_text == rows[r.source_row]["text"] for r in source),
            "Состав или порядок отзывов не совпал")
        records = {str(r.source_row): dict(status=r.status, validated_output=r.validated_output, manual=r.manual)
                   for r in source if r.status != "excluded_duplicate"}
        calls = conn.execute(text("""
            SELECT count(*) AS used, count(*) FILTER (WHERE is_repair) AS repairs,
                   count(*) FILTER (WHERE usage_unknown) AS unknown,
                   coalesce(sum(input_tokens),0) AS inputs,coalesce(sum(output_tokens),0) AS outputs
            FROM calls WHERE run_id=:run AND sent_or_possible AND state='closed'
        """), args).one()
        require((calls.used, calls.unknown) == (run.used_calls, run.unknown_calls), "Расхождение учёта вызовов")
        usage = dict(used_calls=calls.used, unknown_calls=calls.unknown, repair_share=rate(calls.repairs, calls.used),
                     confirmed_tokens=run.confirmed_tokens, input_known_at_close=int(calls.inputs),
                     output_known_at_close=int(calls.outputs),
                     total_tokens=None if calls.unknown else run.confirmed_tokens,
                     elapsed_seconds=(run.finished_at-run.created_at).total_seconds(),
                     processing_seconds=(run.finished_at-run.started_at).total_seconds() if run.started_at else None)
    return dict(meta=meta, usage=usage, records=records)


def score(snapshot, split, rows, lock=None, judgments=None):
    meta = snapshot["meta"]
    check_version(meta, split, lock)
    eligible = {i: row for i, row in rows.items()
                if meta["policy"] == "keep_all" or row["label"].duplicate_of is None}
    require(meta["eligible_count"] == len(eligible) and set(snapshot["records"]) == {str(i) for i in eligible},
            "Не совпали знаменатель или номера учтённых строк")
    records = {int(i): r for i, r in snapshot["records"].items()}
    identity = digest(canonical(snapshot))
    report, audit = evaluate(eligible, records, judgments, snapshot_id=identity)
    report.update(meta=meta, usage=snapshot["usage"], snapshot_sha256=identity)
    return report, audit
