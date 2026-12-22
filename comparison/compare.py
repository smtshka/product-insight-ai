"""Offline paired comparison. Run from the repository root with python -m comparison.compare."""
import json
from types import SimpleNamespace

from backend.app import demo, worker
from backend.app.imports import Options, preview
from evaluation.corpus import BASE, digest, load_split, read_json, require, verify
from evaluation.experiment import score
from evaluation.metrics import evaluate


def compare():
    lock = read_json(BASE / "gold.7b.lock.json")
    verify(lock)
    archive = BASE / "results/7b"
    data = (BASE / "data/control.csv").read_bytes()
    parsed = preview("control.csv", data, Options(column="text", delimiter=",", duplicate_policy="first_only"))
    inputs = [SimpleNamespace(source_row=r["source_row"], original_text=r["original_text"])
              for r in parsed["rows"] if r["duplicate_of"] is None]
    require(len(inputs) == parsed["eligible_count"] == 80, "Изменился состав выборки")
    records = {}
    for start in range(0, len(inputs), 5):
        batch = SimpleNamespace(rows=inputs[start:start + 5])
        for item in worker.evaluate(batch).items:
            records[item.row_id] = dict(status="succeeded", manual=False, validated_output=item.model_dump())

    # Classifier input above consists only of original row numbers and texts.
    gold = load_split("control")
    eligible = {i: row for i, row in gold.items() if row["label"].duplicate_of is None}
    require(set(records) == set(eligible) and all(
        r.original_text == eligible[r.source_row]["text"] for r in inputs), "Не совпали строки")
    rules, _ = evaluate(eligible, records)
    snapshot = read_json(archive / "predictions.json")
    require(snapshot["meta"]["policy"] == "first_only" and snapshot["meta"]["mode"] == "live"
            and not any(r["manual"] for r in snapshot["records"].values()), "Неверная серия")
    live, _ = score(snapshot, "control", gold, lock, read_json(archive / "quotes.json"))
    require(live == read_json(archive / "metrics.json"), "Пересчёт не совпал с архивом")

    def summary(report):
        return {key: report[key] for key in ("all_rows", "coverage", "evidence")}

    return dict(bundle=lock["sha256"], policy="first_only", rows=len(eligible),
                row_ids={i: row["label"].id for i, row in eligible.items()},
                demo_version=demo.VERSION, demo_sha256=lock["files"]["backend/app/demo.py"],
                llm_model=live["meta"]["model"], llm_sha256=digest((archive / "predictions.json").read_bytes()),
                demo=summary(rules), llm=summary(live), demo_records=records)


if __name__ == "__main__":
    print(json.dumps(compare(), ensure_ascii=False, indent=2))
