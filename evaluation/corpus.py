"""Check both partitions against the application's importer and taxonomy."""

import csv
import json
import re
from collections import Counter
from datetime import datetime, timezone
from difflib import SequenceMatcher
from hashlib import sha256
from io import StringIO
from pathlib import Path
from typing import Literal

from backend.app.catalog import ROOT, demo_examples, read_taxonomy
from backend.app.classification import BatchResult, StrictModel
from backend.app.imports import Options, normalize, preview

BASE = Path(__file__).parent
KEYS = tuple(k for k, *_ in read_taxonomy().entries())
PLAN = {
    "tuning": dict(single=14, multiple=4, ambiguous=3, no_complaint=3, outside_taxonomy=4, duplicate=2),
    "control": dict(single=30, multiple=20, ambiguous=10, no_complaint=10, outside_taxonomy=10, duplicate=10),
}


class Label(StrictModel):
    id: str
    family: str
    stratum: str
    duplicate_of: str | None
    reason: Literal["ambiguous", "no_complaint", "outside_taxonomy"] | None
    evidence: dict[str, list[str]]


class Gold(StrictModel):
    version: Literal["transfers.gold.v1"]
    status: Literal["preliminary"]
    split: Literal["tuning", "control"]
    rows: list[Label]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(data):
    return sha256(data).hexdigest()


def canonical(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "Повтор поля JSON")
    return result


def read_json(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique_object)


def write_json(path, data):
    with path.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(data, out, ensure_ascii=False, indent=2, allow_nan=False)
        out.write("\n")


def load_split(split, base=BASE):
    data = (base / "data" / f"{split}.csv").read_bytes()
    gold = Gold.model_validate(read_json(base / "gold" / f"{split}.json"))
    parsed = list(csv.DictReader(StringIO(data.decode("utf-8"), newline="")))
    require(split == gold.split and len(parsed) == len(gold.rows) == sum(PLAN[split].values()), split)
    require(Counter(g.stratum for g in gold.rows) == PLAN[split], "Неверный состав " + split)
    results = [preview("data.csv", data, Options(column="text", delimiter=",", duplicate_policy=policy))
               for policy in ("first_only", "keep_all")]
    require([r["eligible_count"] for r in results] == [len(parsed)-PLAN[split]["duplicate"], len(parsed)],
            "Неверные знаменатели " + split)
    rows = {}
    for number, (raw, label, first, all_rows) in enumerate(
            zip(parsed, gold.rows, *(result["rows"] for result in results), strict=True), 2):
        uid = label.id
        require(set(raw) == {"id", "text"} and uid == raw["id"] == f"{split[0].upper()}{number-1:03}", uid)
        text = raw["text"]
        require(first["original_text"] == text and first["source_row"] == number, uid)
        require(label.family.strip() and set(label.evidence) <= set(KEYS), uid)
        require((label.reason != "no_complaint") if label.evidence else label.reason is not None, uid)
        for quotes in label.evidence.values():
            require(len(quotes) == 1, "Нужна одна цитата на ключ " + uid)
            quote = quotes[0]
            require(quote.strip() and len(quote) <= 120 and quote in text, "Цитата " + uid)
        parent = first["duplicate_of"]
        require(parent == all_rows["duplicate_of"], uid)
        if parent:
            original = rows[parent]["label"]
            require(label.stratum == "duplicate" and label.duplicate_of == original.id and
                    label.family == original.family and label.reason == original.reason and
                    {k: list(map(normalize, v)) for k, v in label.evidence.items()} ==
                    {k: list(map(normalize, v)) for k, v in original.evidence.items()}, "Копия " + uid)
        else:
            n = len(label.evidence)
            require(label.duplicate_of is None and
                    label.stratum == ("multiple" if n > 1 else "single" if n else label.reason), uid)
        rows[number] = dict(text=text, label=label)
    require({k for r in rows.values() for k in r["label"].evidence} == set(KEYS), split)
    return rows


def signature(value):
    return " ".join(re.findall(r"\w+", normalize(value).replace("ё", "е")))


def check_overlap(tuning, control):
    known = [(r["label"].id, r["text"]) for r in tuning.values()]
    known += [("prompt", e["text"]) for e in demo_examples()]
    with (ROOT / "frontend/public/transfers-demo.csv").open(encoding="utf-8-sig", newline="") as stream:
        known += [("demo", r["Отзыв"]) for r in csv.DictReader(stream) if r["Отзыв"].strip()]
    families = {r["label"].family for r in tuning.values()}
    known = [(uid, signature(value)) for uid, value in known]
    for row in control.values():
        label = row["label"]
        require(label.family not in families, "Общее семейство " + label.id)
        value = signature(row["text"])
        for uid, other in known:
            require(value != other and SequenceMatcher(None, value, other, autojunk=False).ratio() < 0.80,
                    f"Проверить близкие формулировки {uid} и {label.id}")


def check(base=BASE):
    splits = {name: load_split(name, base) for name in PLAN}
    with (base / "data/m02.csv").open(encoding="utf-8", newline="") as stream:
        require(list(csv.DictReader(stream)) == [
            dict(id=r["label"].id, text=r["text"]) for r in list(splits["tuning"].values())[5:8]
        ], "Проба M02 должна содержать только T006–T008")
    check_overlap(**splits)
    return splits


def manifest(base=BASE):
    files = {f"{folder}/{s}.{ext}": digest((base / folder / f"{s}.{ext}").read_bytes())
             for s in PLAN for folder, ext in (("data", "csv"), ("gold", "json"))}
    files["data/m02.csv"] = digest((base / "data/m02.csv").read_bytes())
    for path in ("taxonomy/transfers.v1.json", "samples/demo/transfers.v1.json", "prompts/classify.v1.txt",
                 "prompts/repair.v1.txt", "backend/app/imports.py", "backend/app/classification.py",
                 "backend/app/mozg.py", "backend/app/worker.py", "backend/app/budget.py",
                 "backend/app/database.py", "backend/app/main.py", "backend/app/runs.py",
                 "backend/m02.py", "backend/migrations/versions/0008_m02.py",
                 "backend/reconcile.py", "backend/migrations/versions/0009_control.py",
                 "evaluation/control.py", "compose.control.yaml",
                 "evaluation/corpus.py", "evaluation/metrics.py", "evaluation/experiment.py",
                 "evaluation/__main__.py", "backend/app/demo.py", "backend/app/queue_state.py"):
        files[path] = digest((ROOT / path).read_bytes())
    files["json_schema"] = digest(canonical(BatchResult.model_json_schema()))
    datasets = {f"data/{name}.csv": {"split": name} for name in PLAN}
    datasets["data/m02.csv"] = {"split": "smoke"}
    bundle = dict(files=files, datasets=datasets)
    return dict(bundle, sha256=digest(canonical(bundle)))


def approval(decisions, base=BASE):
    splits = check(base)
    current = manifest(base)
    expected = {r["label"].id: "approved" for rows in splits.values() for r in rows.values()}
    require(decisions == {"sha256": current["sha256"], "decisions": expected},
            "Требуется проверка всех строк текущей версии владельцем")
    return current


def freeze(decisions, owner_approved, base=BASE):
    require(owner_approved, "Требуется подтверждение владельца")
    return dict(approval(decisions, base), approved=decisions,
                frozen_at=datetime.now(timezone.utc).isoformat())


def verify(lock, base=BASE):
    expected = approval(lock["approved"], base)
    require(all(lock.get(k) == v for k, v in expected.items()),
            "Состав эксперимента изменился")
    when = datetime.fromisoformat(lock["frozen_at"])
    require(when.tzinfo is not None and when <= datetime.now(timezone.utc), "Неверное время фиксации")
    return when
