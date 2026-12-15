import json
import sys
from unittest.mock import Mock

import httpx
import pytest
from openai import OpenAI

from backend import probe_m08 as probe
from backend.app.catalog import demo_examples, read_taxonomy
from backend.app.classification import validate_batch


def synthetic_result():
    return {"items": [{"row_id": 2, "reason": None, "problems": [{
        "category": "recipient", "subcategory": "not_found",
        "entity": "phone", "quote": "получателя по нему приложение не находит",
    }]}]}


def test_all_demo_labels_conform():
    taxonomy = read_taxonomy()
    for example in demo_examples():
        problems = []
        for key in example["keys"]:
            category, subcategory, entity = key.split("/")
            problems.append({"category": category, "subcategory": subcategory,
                             "entity": entity, "quote": example["text"]})
        batch = {"items": [{"row_id": 2, "reason": example["reason"], "problems": problems}]}
        validate_batch(json.dumps(batch), {2: example["text"]}, taxonomy)


@pytest.mark.parametrize("error", ["id", "invalid_key", "duplicate", "quote", "reason", "extra"])
def test_domain_constraints(error):
    batch = synthetic_result()
    row = batch["items"][0]
    problem = row["problems"][0]
    if error == "id":
        row["row_id"] = 3
    elif error == "invalid_key":
        problem["entity"] = "sms"
    elif error == "duplicate":
        row["problems"].append(problem)
    elif error == "quote":
        problem["quote"] = "invented"
    elif error == "reason":
        row["reason"] = "no_complaint"
    elif error == "extra":
        row["extra"] = True
    with pytest.raises(ValueError):
        validate_batch(json.dumps(batch), {2: demo_examples()[0]["text"]}, read_taxonomy())


@pytest.mark.parametrize(("args", "code"), [
    ([], "not_authorized"),
    (["--approved-live", "--token-budget", "5001"], "invalid_budget"),
    (["--approved-live", "--token-budget", "5000"], "missing_key"),
])
def test_probe_refuses_before_client(monkeypatch, capsys, args, code):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", ["probe", *args])
    client = Mock()
    monkeypatch.setattr(probe, "OpenAI", client)
    assert probe.main() == 2
    assert json.loads(capsys.readouterr().out) == {"code": code}
    client.assert_not_called()


@pytest.mark.parametrize(("count", "reported", "expected"), [
    (3801, None, "budget_exceeded"),
    (3800, 3800, "ok"),
    (1000, 1010, "usage_mismatch"),
])
def test_probe_sdk_offline(count, reported, expected):
    calls = []

    def respond(request):
        calls.append((request.url.path, json.loads(request.content)))
        if len(calls) == 1:
            return httpx.Response(200, json={"object": "response.input_tokens", "input_tokens": count})
        return httpx.Response(200, json={
            "id": "test", "status": "completed", "model": probe.MODEL,
            "usage": {"input_tokens": reported, "output_tokens": 70, "total_tokens": reported + 70},
            "output": [{"type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "annotations": [],
                                     "text": json.dumps(synthetic_result())}]}],
        })

    transport = httpx.MockTransport(respond)
    with OpenAI(api_key="unused", max_retries=0, base_url="https://test.invalid/v1",
                http_client=httpx.Client(transport=transport)) as client:
        result = probe.check(client, 5000)
    assert result["code"] == expected
    assert calls[0][0] == "/v1/responses/input_tokens"
    payload = calls[0][1]
    assert payload["text"]["format"]["strict"] is True
    assert len(json.loads(payload["input"])) == 1
    assert len(calls) == (1 if reported is None else 2)
    if reported is not None:
        path, generation = calls[1]
        assert path == "/v1/responses"
        assert generation == {**payload, "max_output_tokens": 1200, "store": False}


def test_failure_hides_invalid_model_output():
    client = Mock()
    client.responses.input_tokens.count.return_value.input_tokens = 500
    response = client.responses.create.return_value
    response.model = probe.MODEL
    response.status = "completed"
    response.usage.input_tokens = 500
    response.usage.output_tokens = 30
    response.output_text = "invalid-private-marker"
    result = probe.check(client, 1700)
    assert result["code"] == "invalid_output"
    assert "invalid-private-marker" not in json.dumps(result)
    client.responses.create.assert_called_once()
