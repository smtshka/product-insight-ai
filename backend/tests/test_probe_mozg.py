import json
import logging
import sys
from decimal import Decimal

import httpx
import pytest

from backend import probe_mozg as probe
from backend.app.catalog import demo_examples
from backend.app.classification import BatchResult

MARKER = "private-test-marker"
APPROVAL = dict(approved_live=True, accept_no_precount=True, confirmed_key_limit=Decimal("1"))


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    monkeypatch.setenv("MOZG_API_KEY", MARKER)
    monkeypatch.setenv("LLM_API_KEY", "wrong")
    monkeypatch.setenv("OPENAI_API_KEY", "wrong")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://test.invalid")


@pytest.fixture
def model():
    return {"id": "openai/gpt-6-luna", "supported_endpoints": ["chat.completions"],
            "max_output_tokens": 1200, "capabilities": {"tools": True}}


@pytest.fixture
def row():
    return {"row_id": 2, "reason": None, "problems": [
        {"category": "recipient", "subcategory": "not_found",
         "entity": "phone", "quote": "получателя по нему приложение не находит"}
    ]}


@pytest.fixture
def reply(row):
    return {"object": "chat.completion", "model": probe.MODEL,
            "usage": {"prompt_tokens": 2000, "completion_tokens": 1200, "total_tokens": 3200},
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": json.dumps({"items": [row]})}}]}


def simulate(model, reply, options=None):
    calls = []

    def respond(request):
        assert request.url.host == "api.mozg.world" and request.url.scheme == "https"
        assert request.headers["authorization"] == "Bearer " + MARKER
        calls.append(request)
        if request.method == "GET":
            assert request.url.path == "/v1/models"
            return httpx.Response(200, json={"object": "list", "data": [model]})
        assert request.url.path == "/v1/chat/completions" and request.method == "POST"
        if isinstance(reply, int):
            return httpx.Response(reply, json={"error": {"message": MARKER}},
                                  headers={"location": "https://test.invalid"})
        if reply is None:
            raise httpx.ReadTimeout(MARKER)
        return httpx.Response(200, json=reply)

    result = probe.run(transport=httpx.MockTransport(respond),
                       **(APPROVAL if options is None else options))
    assert MARKER not in json.dumps(result)
    return result, calls


@pytest.mark.parametrize(("options", "code"), [
    ({}, "not_authorized"),
    ({"approved_live": True}, "precount_unavailable"),
    ({"approved_live": True, "accept_no_precount": True}, "key_limit_not_confirmed"),
    ({**APPROVAL, "confirmed_key_limit": Decimal("0")}, "key_limit_not_confirmed"),
    ({**APPROVAL, "confirmed_key_limit": Decimal("NaN")}, "key_limit_not_confirmed"),
    ({**APPROVAL, "catalog_only": True}, "not_authorized"),
])
def test_gates_before_network(model, options, code):
    result, calls = simulate(model, None, options)
    assert result["code"] == code and not calls


def test_never_uses_another_key(monkeypatch, model):
    monkeypatch.delenv("MOZG_API_KEY")
    result, calls = simulate(model, None)
    assert result["code"] == "missing_key" and not calls


def test_catalog_is_read_only(model):
    model.update(context_length=32000, efforts=["low"])
    result, calls = simulate(model, None, {"catalog_only": True})
    assert result["code"] == "catalog_ok" and len(calls) == 1
    assert result["parameters_listed"] is False
    assert result["strict_verified"] is False
    assert result["context_length"] == 32000 and not result["supports_reasoning_none"]


@pytest.mark.parametrize(("change", "code"), [
    ({"id": "other-model"}, "model_unavailable"),
    ({"supported_endpoints": ["messages"]}, "chat_unavailable"),
    ({"max_output_tokens": 1199}, "output_limit_unavailable"),
    ({"capabilities": {}}, "invalid_capabilities"),
    ({"capabilities": {"tools": True, "json_schema": False}}, "schema_unavailable"),
    ({"supported_parameters": ["max_tokens", "tool_choice"]}, "parameters_unavailable"),
])
def test_catalog_blocks_incompatible_requests(model, change, code):
    result, calls = simulate({**model, **change}, None)
    assert result["code"] == code and len(calls) == 1


def test_modified_input_is_never_sent(monkeypatch, model):
    monkeypatch.setattr(probe, "demo_examples", lambda: [{"text": MARKER}])
    result, calls = simulate(model, None)
    assert result["code"] == "dataset_not_allowed" and len(calls) == 1


def test_sdk_request_and_evidence(model, row, reply):
    model["supported_parameters"] = ["response_format", "max_tokens", "tool_choice"]
    result, calls = simulate(model, reply)
    assert [r.method for r in calls] == ["GET", "POST"]
    sent = json.loads(calls[1].content)
    assert sent["model"] == "openai/gpt-6-luna"
    assert sent["max_tokens"] == 1200 and sent["stream"] is False
    assert "tools" not in sent and sent["tool_choice"] == "none"
    assert sent["response_format"] == {"type": "json_schema", "json_schema": {
        "name": "batch_result", "strict": True, "schema": BatchResult.model_json_schema(),
    }}
    original = demo_examples()[0]["text"]
    assert json.loads(sent["messages"][1]["content"]) == [{"row_id": 2, "text": original}]
    assert result["code"] == "sample_ok" and result["key"] == "recipient/not_found/phone"
    assert result["usage"] == reply["usage"]
    assert result["precount_available"] is False and result["strict_verified"] is False
    quote = row["problems"][0]["quote"]
    assert original[result["quote_start"]:result["quote_end"]] == quote
    assert quote not in json.dumps(result, ensure_ascii=False)


@pytest.mark.parametrize(("status", "code"), [
    (400, "invalid_request"), (401, "unauthorized"), (402, "payment_required"),
    (403, "forbidden"), (404, "not_found"), (429, "rate_limited"),
    (500, "provider_error"), (307, "provider_error"), (None, "transport_error"),
])
def test_no_retry_redirect_fallback_or_error_leak(model, status, code, capsys):
    result, calls = simulate(model, status)
    assert len(calls) == 2 and result["code"] == code
    assert result["stage"] == "generation"
    if status:
        assert result["http_status"] == status
    captured = capsys.readouterr()
    assert not captured.out and not captured.err


@pytest.mark.parametrize(("change", "code"), [
    ({"model": "other"}, "model_mismatch"),
    ({"usage": None}, "usage_unknown"),
    ({"usage": {"prompt_tokens": 100}}, "usage_unknown"),
    ({"usage": {"prompt_tokens": True, "completion_tokens": 10, "total_tokens": 11}}, "usage_unknown"),
    ({"usage": {"prompt_tokens": 100, "completion_tokens": 1201, "total_tokens": 1301}}, "invalid_usage"),
    ({"usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 90}}, "invalid_usage"),
    ({"choices": []}, "invalid_response"),
    ({"choices": [{"index": 0, "finish_reason": "length"}]}, "incomplete"),
    ({"choices": [{"index": 1, "finish_reason": "stop"}]}, "invalid_response"),
    ({"object": "chat.completion.chunk"}, "invalid_response"),
])
def test_response_validation(model, reply, change, code):
    result, calls = simulate(model, {**reply, **change})
    assert result["code"] == code and len(calls) == 2


@pytest.mark.parametrize("failure", ["wrong_entity", "extra_problem", "missing", "ambiguous",
                                       "quote", "foreign_id", "refusal", "tool", "raw"])
def test_rejects_unexpected_result(model, row, reply, failure):
    message = reply["choices"][0]["message"]
    problem = row["problems"][0]
    if failure == "wrong_entity":
        problem["entity"] = "bank"
    elif failure == "extra_problem":
        row["problems"].append({**problem, "entity": "bank"})
    elif failure == "missing":
        row.update(reason="no_complaint", problems=[])
    elif failure == "ambiguous":
        row["reason"] = "ambiguous"
    elif failure == "quote":
        problem["quote"] = MARKER
    elif failure == "foreign_id":
        row["row_id"] = 3
    elif failure == "refusal":
        message["refusal"] = MARKER
    elif failure == "tool":
        message["tool_calls"] = [{"name": MARKER}]
    message["content"] = MARKER if failure == "raw" else json.dumps({"items": [row]})
    result, calls = simulate(model, reply)
    assert len(calls) == 2 and result["usage"] == reply["usage"]
    if failure in ("wrong_entity", "extra_problem", "missing", "ambiguous"):
        assert result["code"] == "unexpected_classification"
    else:
        assert result["code"] in ("invalid_message", "invalid_output")


def test_cli_hides_unrecognized_arguments(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["probe", "--key", MARKER])
    # The standalone CLI disables logging for its process, shared here by pytest.
    previous = logging.root.manager.disable
    try:
        with pytest.raises(SystemExit) as exc:
            probe.main()
    finally:
        logging.disable(previous)
    assert exc.value.code == 2
    assert MARKER not in capsys.readouterr().err


@pytest.mark.parametrize("reason", [*probe.PAYMENT_REASONS, MARKER])
def test_catalog_payment_error_only_returns_known_reasons(reason):
    calls = []

    def reject(request):
        calls.append(request.method)
        return httpx.Response(402, json={"error": {"code": reason, "message": MARKER}})

    result = probe.run(**APPROVAL, transport=httpx.MockTransport(reject))
    assert calls == ["GET"]
    assert result["stage"] == "catalog" and result["code"] == "payment_required"
    assert result.get("payment_reason") == (None if reason == MARKER else reason)
    assert MARKER not in json.dumps(result)
