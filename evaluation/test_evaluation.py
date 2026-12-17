"""Offline checks and an optional PostgreSQL fixture on tuning data only."""

import os
from copy import deepcopy
from datetime import datetime, timezone
from uuid import UUID

import pytest

from backend.app import worker
from backend.app.catalog import read_taxonomy
from backend.app.classification import ReviewResult, validate_row
from backend.tests.test_runs import start
from backend.tests.test_sessions import scenario

from . import corpus
from .corpus import BASE, KEYS, Label, check, check_overlap, load_split, manifest
from .experiment import capture, score
from .metrics import evaluate
from .review import render


def test_corpus_and_sheet():
    splits = check()
    assert len(splits["tuning"]) == 30 and len(splits["control"]) == 90
    assert manifest()["datasets"]["data/m02.csv"] == {"split": "smoke"}
    assert "smoke" not in corpus.PLAN
    assert (BASE / "review.html").read_text(encoding="utf-8") == render(splits)
    for name, n in (("tuning", 28), ("control", 80)):
        assert sum(not row["label"].duplicate_of for row in splits[name].values()) == n


@pytest.mark.parametrize("split,uid,count,reason", [
    ("tuning", "T021", 1, "outside_taxonomy"),
    ("control", "C034", 2, "outside_taxonomy"),
    ("control", "C017", 2, "ambiguous"),
    ("control", "C018", 2, "ambiguous"),
])
def test_mixed_gold_contract(split, uid, count, reason):
    # Construct a schema fixture from the annotation. No classification takes place.
    i, row = next((i, r) for i, r in load_split(split).items() if r["label"].id == uid)
    label = row["label"]
    assert len(label.evidence) == count and label.reason == reason
    problems = []
    for key, quotes in label.evidence.items():
        category, subcategory, entity = key.split("/")
        problems.append(dict(category=category, subcategory=subcategory, entity=entity, quote=quotes[0]))
    result = ReviewResult.model_validate(dict(row_id=i, problems=problems, reason=reason))
    validate_row(result, row["text"], {key for key, *_ in read_taxonomy().entries()})
    record = dict(status="succeeded", manual=False, validated_output=result.model_dump())
    assert evaluate({i: row}, {i: record})[0]["all_rows"]["exact"]["n"] == 1
    record["validated_output"]["reason"] = None
    scope = evaluate({i: row}, {i: record})[0]["all_rows"]
    assert scope["exact_set"]["n"] == 1 and scope["exact"]["n"] == 0


def test_one_quote_per_key(monkeypatch):
    gold = corpus.read_json(BASE / "gold/control.json")
    row = next(r for r in gold["rows"] if r["id"] == "C014")
    key = "sending/rejected/transfer"
    assert row["evidence"] == {key: ["Каждую попытку отправки банк отклоняет"]}
    row["evidence"][key].append("отправку отклоняют")
    monkeypatch.setattr(corpus, "read_json", lambda path: gold)
    with pytest.raises(ValueError, match="одна цитата на ключ C014"):
        load_split("control")


def test_reject_variation_and_family():
    rows = load_split("tuning")
    left = rows[2]
    right = deepcopy(rows[3])
    right["text"] = left["text"].upper() + "!"
    with pytest.raises(ValueError, match="близкие"):
        check_overlap({2: left}, {2: right})
    right["text"] = "Другие слова"
    right["label"].family = left["label"].family
    with pytest.raises(ValueError, match="семейство"):
        check_overlap({2: left}, {2: right})


def test_freeze_is_explicit_and_versioned(monkeypatch):
    # This fixture never approves the real corpus or writes a lock file.
    row = deepcopy(load_split("tuning")[2])
    row["label"].id = "test"
    monkeypatch.setattr(corpus, "check", lambda base: {"mock": {2: row}})
    version = {"sha256": "fixture", "files": {"mock": "a"}}
    monkeypatch.setattr(corpus, "manifest", lambda base: deepcopy(version))
    decisions = dict(sha256="fixture", decisions={"test": "approved"})
    with pytest.raises(ValueError):
        corpus.freeze(decisions, False)
    with pytest.raises(ValueError):
        corpus.freeze(dict(decisions, decisions={"test": "revise"}), True)
    lock = corpus.freeze(decisions, True)
    assert corpus.verify(lock) <= datetime.now(timezone.utc)
    version["files"]["mock"] = "b"
    with pytest.raises(ValueError):
        corpus.verify(lock)


def example():
    def row(n, keys=(), reason=None):
        label = Label(id=f"test{n}", family="fixture", duplicate_of=None, reason=reason,
                      stratum=("multiple" if len(keys) > 1 else "single" if keys else reason),
                      evidence={key: ["Пример"] for key in keys})
        return dict(text="🙂 Пример текста", label=label)

    def answer(n, pairs=(), reason=None, status="succeeded", manual=False):
        items = []
        for key, quote in pairs:
            category, subcategory, entity = key.split("/")
            items.append(dict(category=category, subcategory=subcategory, entity=entity, quote=quote))
        output = dict(row_id=n, problems=items, reason=reason) if status == "succeeded" else None
        return dict(status=status, validated_output=output, manual=manual)

    phone, bank, receipt = KEYS[0], KEYS[1], KEYS[-1]
    rows = {2: row(2, [phone, bank]), 3: row(3, [phone]), 4: row(4, [receipt]),
            5: row(5, reason="no_complaint"), 6: row(6, reason="outside_taxonomy")}
    records = {2: answer(2, [(phone, "Пример")], manual=True),
               3: answer(3, [(phone, "🙂"), (receipt, "Неверная цитата")]),
               4: answer(4, status="failed", manual=True), 5: answer(5, reason="no_complaint"),
               6: answer(6, status="budget_exceeded")}
    return rows, records


def test_precision_recall_exact_and_coverage():
    report, _ = evaluate(*example())
    metrics = report["all_rows"]
    micro = metrics["keys"]["micro"]
    assert [micro[k] for k in ("tp", "fp", "fn")] == [2, 1, 2]
    assert [micro[k]["value"] for k in ("precision", "recall", "f1")] == [2/3, 1/2, 4/7]
    macro = metrics["keys"]["macro"]
    assert [macro[k]["value"] for k in ("precision", "recall", "f1")] == [1/2, 1/3, 1/3]
    assert macro["precision"]["d"] == 2 and macro["recall"]["d"] == 3
    assert metrics["categories"]["groups"]["recipient"]["tp"] == 2
    assert metrics["categories"]["groups"]["recipient"]["fn"] == 0
    receipt = metrics["keys"]["groups"][KEYS[-1]]
    assert receipt["gap"] == 0 and receipt["extra"] == [3] and receipt["missing"] == [4]
    assert len(metrics["keys"]["groups"]) == 7
    assert metrics["exact"]["value"] == 1/5 and metrics["multiple_exact"]["value"] == 0
    assert report["successful_only"]["exact"]["value"] == 1/3
    assert report["successful_only"]["keys"]["micro"]["fn"] == 1
    assert report["coverage"]["unprocessed"]["value"] == 2/5
    assert report["coverage"]["combined"]["n"] == 4
    assert report["coverage"]["corrected"] == report["coverage"]["manual_only"] == 1


def test_manual_evidence_is_separate():
    rows, records = example()
    report, audit = evaluate(rows, records)
    assert report["evidence"]["literal"]["value"] == 2/3 and report["evidence"]["semantic"] is None
    audit["links"][0]["supported"] = True
    assert evaluate(rows, records, audit)[0]["evidence"]["semantic"] is None
    assert evaluate(rows, records, audit)[0]["evidence"]["valid"] is None
    for link in audit["links"][1:]:
        link["supported"] = False
    assert evaluate(rows, records, audit)[0]["evidence"]["semantic"]["value"] == 1/3
    audit["links"][0]["quote"] = "Изменено"
    with pytest.raises(ValueError):
        evaluate(rows, records, audit)


def test_valid_quote_needs_literal_and_support_but_not_gold_wording():
    rows, records = example()
    # One different literal span, one irrelevant literal span, one nonliteral span.
    records[2]["validated_output"]["problems"][0]["quote"] = "Пример текста"
    _, audit = evaluate(rows, records)
    for link, supported in zip(audit["links"], [True, False, True], strict=True):
        link["supported"] = supported
    evidence = evaluate(rows, records, audit)[0]["evidence"]
    assert evidence["literal"]["value"] == evidence["semantic"]["value"] == 2/3
    assert evidence["valid"] == {"n": 1, "d": 3, "value": 1/3}


def test_reason_and_empty_denominators():
    rows, records = example()
    records[5]["validated_output"]["reason"] = "ambiguous"
    report, _ = evaluate(rows, records)
    assert report["all_rows"]["exact"]["value"] == 0
    assert report["all_rows"]["exact_set"]["value"] == 1/5
    report, _ = evaluate({6: rows[6]}, {6: records[6]})
    assert report["all_rows"]["exact"]["value"] == 0
    assert report["all_rows"]["keys"]["micro"]["recall"]["value"] is None
    assert report["successful_only"]["exact"]["value"] is None
    assert report["evidence"]["semantic"]["value"] is None
    with pytest.raises(ValueError):
        evaluate(rows, {})


def test_control_gate():
    meta = dict(split="control", sha256=manifest()["sha256"], mode="demo", policy="first_only")
    with pytest.raises(ValueError, match="фиксации"):
        score({"meta": meta}, "control", {})


@pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="requires dedicated PostgreSQL")
@pytest.mark.parametrize("policy,size", [("first_only", 28), ("keep_all", 30)])
def test_tuning_capture(scenario, policy, size):
    async def case(a, b, db):
        path = await start(a, (BASE / "data/tuning.csv").read_bytes(), "tuning.csv", policy)
        while worker.process_one(db):
            pass
        rows = load_split("tuning")
        snapshot = capture(db, UUID(path.split("/")[-1]), "tuning", rows, None)
        report, audit = score(snapshot, "tuning", rows)
        assert report["coverage"]["machine"]["d"] == size
        assert report["meta"]["mode"] == "demo" and report["usage"]["used_calls"] == 0
        assert report["usage"]["processing_seconds"] >= 0
        assert report["evidence"]["semantic"] is None and audit["links"]
        assert report["snapshot_sha256"] == audit["snapshot_sha256"]
        other = deepcopy(snapshot)
        other["meta"]["revision"] += 1
        with pytest.raises(ValueError, match="Чужая"):
            score(other, "tuning", rows, judgments=audit)
        del snapshot["records"]["2"]
        with pytest.raises(ValueError, match="знаменатель"):
            score(snapshot, "tuning", rows)
    scenario(case)


@pytest.mark.skipif(os.getenv("RUN_DB_TESTS") != "1", reason="requires dedicated PostgreSQL")
def test_unknown_usage_capture(scenario, monkeypatch):
    import httpx

    from backend.app.mozg import Dataset
    from backend.tests.test_live import item, response, setup, start as live_start

    monkeypatch.setenv("MOZG_API_KEY", "synthetic-only")
    data = (BASE / "data/tuning.csv").read_bytes()
    answers = [item(n, problems=[], reason="no_complaint") for n in range(2, 7)]
    provider, requests = setup(response(answers), httpx.ReadTimeout("synthetic"))
    provider.datasets = (Dataset("test.v1", corpus.digest(data), "text", ","),)

    async def case(a, b, db):
        path = await live_start(a, data)
        for _ in range(2):
            worker.process_one(db, provider)
        rows = load_split("tuning")
        snapshot = capture(db, UUID(path.split("/")[-1]), "tuning", rows, None)
        report, _ = score(snapshot, "tuning", rows)
        assert report["meta"]["transport"] == "unverified"
        assert report["coverage"]["unprocessed"]["value"] == 23/28
        usage = report["usage"]
        assert usage["used_calls"] == len(requests) == 2
        assert usage["confirmed_tokens"] == 1029 and usage["unknown_calls"] == 1
        assert usage["total_tokens"] is None

    scenario(case, provider)
