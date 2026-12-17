"""Pure calculations on row numbers. No model or database calls."""

from collections import Counter

from backend.app.classification import ReviewResult

from .corpus import KEYS, canonical, digest, require


def rate(numerator, denominator):
    return {"n": numerator, "d": denominator, "value": numerator / denominator if denominator else None}


def prf(tp, fp, fn):
    return dict(tp=tp, fp=fp, fn=fn, precision=rate(tp, tp+fp), recall=rate(tp, tp+fn),
                f1=rate(2*tp, 2*tp+fp+fn))


def aggregate(rows, expected, predicted, categories=False):
    def group(key):
        return key.split("/")[0] if categories else key

    scores = {}
    for key in dict.fromkeys(map(group, KEYS)):
        gold = {i for i in rows if any(group(k) == key for k in expected[i])}
        found = {i for i in rows if any(group(k) == key for k in predicted[i])}
        scores[key] = dict(prf(len(gold & found), len(found-gold), len(gold-found)),
                           expected=len(gold), predicted=len(found), gap=abs(len(gold)-len(found)),
                           missing=sorted(gold-found), extra=sorted(found-gold))
    micro = prf(*(sum(s[k] for s in scores.values()) for k in ("tp", "fp", "fn")))
    macro = {}
    for name in ("precision", "recall", "f1"):
        values = [s[name]["value"] for s in scores.values() if s[name]["value"] is not None]
        macro[name] = rate(sum(values), len(values))
    return dict(micro=micro, macro=macro, groups=scores)


def evaluate(rows, records, judgments=None, *, snapshot_id=None):
    require(set(rows) == set(records), "Не совпали номера строк")
    expected = {i: set(r["label"].evidence) for i, r in rows.items()}
    predictions, reasons, links = {}, {}, []
    succeeded, manual = set(), set()
    for i, record in records.items():
        predictions[i] = set()
        if record["manual"]:
            manual.add(i)
        if record["status"] != "succeeded":
            require(record["status"] in ("failed", "budget_exceeded") and record["validated_output"] is None,
                    f"Неверный статус строки {i}")
            continue
        succeeded.add(i)
        result = ReviewResult.model_validate(record["validated_output"])
        require(result.row_id == i and (result.reason != "no_complaint" if result.problems else result.reason),
                f"Неверный результат строки {i}")
        reasons[i] = result.reason
        for p in result.problems:
            key = f"{p.category}/{p.subcategory}/{p.entity}"
            require(key in KEYS and key not in predictions[i], f"Неверный ключ строки {i}")
            predictions[i].add(key)
            text = rows[i]["text"]
            literal = bool(p.quote.strip()) and p.quote in text
            links.append(dict(row=i, id=rows[i]["label"].id, key=key, text=text, quote=p.quote,
                              literal=literal, supported=None))
    by_status = dict(Counter(r["status"] for r in records.values()))
    exact_sets = {i for i in succeeded if expected[i] == predictions[i]}
    exact = {i for i in exact_sets if reasons[i] == rows[i]["label"].reason}

    def scope(ids):
        strata = {}
        for stratum in ("single", "multiple", "ambiguous", "no_complaint", "outside_taxonomy", "duplicate"):
            subset = {i for i in ids if rows[i]["label"].stratum == stratum}
            strata[stratum] = rate(len(exact & subset), len(subset))
        multi = {i for i in ids if len(expected[i]) > 1}
        return dict(keys=aggregate(ids, expected, predictions),
                    categories=aggregate(ids, expected, predictions, categories=True),
                    exact_set=rate(len(exact_sets & ids), len(ids)), exact=rate(len(exact & ids), len(ids)),
                    multiple_exact=rate(len(exact & multi), len(multi)), strata=strata,
                    mismatched_rows=sorted(ids-exact))

    audit = dict(snapshot_sha256=snapshot_id or digest(canonical(records)), links=links)
    if judgments is not None:
        require(judgments.get("snapshot_sha256") == audit["snapshot_sha256"] and
                len(judgments["links"]) == len(links), "Чужая проверка цитат")
        for link, decision in zip(links, judgments["links"], strict=True):
            require(decision | {"supported": None} == link and "supported" in decision and
                    (decision["supported"] is None or type(decision["supported"]) is bool),
                    "Изменены данные проверки цитат")
            link["supported"] = decision["supported"]
    reviewed = [link for link in links if link["supported"] is not None]
    confirmed = sum(link["supported"] for link in reviewed)
    valid = sum(link["literal"] and link["supported"] for link in reviewed)
    complete = len(reviewed) == len(links)
    evidence = dict(literal=rate(sum(link["literal"] for link in links), len(links)),
                    reviewed=rate(len(reviewed), len(links)), confirmed=confirmed,
                    semantic=rate(confirmed, len(links)) if complete else None,
                    valid=rate(valid, len(links)) if complete else None)
    all_ids = set(rows)
    coverage = dict(statuses=by_status, machine=rate(len(succeeded), len(rows)),
                    unprocessed=rate(len(all_ids-succeeded), len(rows)),
                    uncertain=sum(r in ("ambiguous", "outside_taxonomy") for r in reasons.values()),
                    manual=len(manual), corrected=len(manual & succeeded), manual_only=len(manual-succeeded),
                    combined=rate(len(succeeded | manual), len(rows)),
                    remaining=len(all_ids-(succeeded | manual)))
    return dict(all_rows=scope(all_ids), successful_only=scope(succeeded),
                coverage=coverage, evidence=evidence), audit
