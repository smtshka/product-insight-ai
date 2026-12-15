import pytest
from pydantic import ValidationError

from backend.app.catalog import demo_examples, read_taxonomy
from backend.app.classification import CallLimits
from backend.app.demo import classify


def test_all_examples():
    for n, sample in enumerate(demo_examples(), 2):
        result = classify(n, sample["text"])
        assert [f"{p.category}/{p.subcategory}/{p.entity}" for p in result.problems] == sample["keys"], n
        assert result.reason == sample["reason"], n
        assert all(p.quote in sample["text"] for p in result.problems)


def test_seven_keys_reproducible():
    original = ("По номеру получатель не найден. Нет нужного банка. Код не приходит. "
                "До отправки не вижу комиссию. Перевод отклонён. После отправки статус неясен. "
                "Чек не скачивается. Не могу скачать чек.")
    result = classify(50, original)
    assert result == classify(50, original)
    assert len(result.problems) == 7
    assert {f"{p.category}/{p.subcategory}/{p.entity}" for p in result.problems} == {
        key for key, *_ in read_taxonomy().entries()}
    assert result.problems[-1].quote == "Чек не скачивается"


def test_reasons_and_status_boundary():
    for s in ["С переводом что-то не так", "Статус неясен", "Не отправил перевод, не вижу статус"]:
        assert classify(2, s).reason == "ambiguous"
        assert not classify(2, s).problems
    for s, reason in [("Хочу запланировать перевод", "outside_taxonomy"),
                      ("Что-то не так", "ambiguous")]:
        result = classify(2, s + ". А ещё не могу скачать чек.")
        assert result.reason == reason and len(result.problems) == 1
    assert classify(3, "Всё прошло отлично.").reason == "no_complaint"


def test_call_limits_can_only_be_reduced(monkeypatch):
    monkeypatch.delenv("LLM_CALLS_PER_RUN", raising=False)
    monkeypatch.delenv("LLM_CALLS_PER_DAY", raising=False)
    assert CallLimits.from_env().model_dump() == {"per_run": 120, "per_day": 480}
    for key, maximum in (("LLM_CALLS_PER_RUN",120), ("LLM_CALLS_PER_DAY",480)):
        monkeypatch.setenv(key, str(maximum+1))
        with pytest.raises(ValidationError):
            CallLimits.from_env()
        monkeypatch.setenv(key, "0")
    assert CallLimits.from_env() == CallLimits(per_run=0, per_day=0)
