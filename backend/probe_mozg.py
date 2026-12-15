"""Isolated Mozg compatibility experiment. Does not certify M08 or serve app traffic."""

import argparse
import json
import logging
import os
from decimal import Decimal
from hashlib import sha256

import httpx
from openai import APIStatusError, OpenAI, OpenAIError

from backend.app.catalog import ROOT, Taxonomy, demo_examples, read_taxonomy
from backend.app.classification import BatchResult, validate_batch
from backend.probe_m08 import SAMPLE_HASH

BASE_URL = "https://api.mozg.world/v1"
MODEL = "openai/gpt-6-luna"
OUTPUT_LIMIT = 1200
EXPECTED = "recipient/not_found/phone"
HTTP_CODES = {
    400: "invalid_request", 401: "unauthorized", 402: "payment_required",
    403: "forbidden", 404: "not_found", 422: "invalid_request", 429: "rate_limited",
}
PAYMENT_REASONS = ("subscription_required", "insufficient_package", "key_spend_limit")


def inspect_catalog(client: OpenAI) -> dict:
    response = client.models.with_raw_response.list(timeout=10)
    data = response.http_response.json().get("data")
    if not isinstance(data, list):
        return {"code": "invalid_catalog"}
    matches = [item for item in data if isinstance(item, dict) and item.get("id") == MODEL]
    if not matches:
        return {"code": "model_unavailable"}
    if len(matches) != 1:
        return {"code": "invalid_catalog"}
    model = matches[0]
    endpoints = model.get("supported_endpoints")
    if not isinstance(endpoints, list) or "chat.completions" not in endpoints:
        return {"code": "chat_unavailable"}
    ceiling = model.get("max_output_tokens")
    if type(ceiling) is not int or ceiling < OUTPUT_LIMIT:
        return {"code": "output_limit_unavailable"}
    capabilities = model.get("capabilities")
    if not isinstance(capabilities, dict) or type(capabilities.get("tools")) is not bool:
        return {"code": "invalid_capabilities"}
    # A missing parameter list is not evidence that the strict schema is enforced.
    parameters = model.get("supported_parameters")
    required = {"max_tokens", "response_format"}
    if capabilities["tools"]:
        required.add("tool_choice")
    if parameters is not None and (
        not isinstance(parameters, list) or not required.issubset(parameters)
    ):
        return {"code": "parameters_unavailable"}
    if any(capabilities.get(name) is False for name in
           ("response_format", "json_schema", "structured_outputs")):
        return {"code": "schema_unavailable"}
    info = {
        "code": "catalog_ok", "model": MODEL, "chat_completions": True,
        "max_output_tokens": ceiling, "tools_supported": capabilities["tools"],
        "parameters_listed": parameters is not None, "strict_verified": False,
    }
    context = model.get("context_length")
    if type(context) is int and context > 0:
        info["context_length"] = context
    efforts = model.get("efforts")
    if isinstance(efforts, list):
        info["supports_reasoning_none"] = "none" in efforts
    return info


def build_request(taxonomy: Taxonomy, review: str, tools_supported: bool) -> dict:
    prompt = (ROOT / "prompts/classify.v1.txt").read_text(encoding="utf-8")
    keys = [{"key": key, "definition": entity.definition,
             "include": sub.include, "exclude": sub.exclude}
            for key, _, sub, entity in taxonomy.entries()]
    request = {
        "model": MODEL, "max_tokens": OUTPUT_LIMIT, "stream": False,
        "messages": [
            {"role": "system", "content": prompt + "\n" + json.dumps(keys, ensure_ascii=False)},
            {"role": "user", "content": json.dumps(
                [{"row_id": 2, "text": review}], ensure_ascii=False
            )},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "batch_result", "strict": True,
                            "schema": BatchResult.model_json_schema()},
        },
    }
    # Never supply tool definitions. Models without tool support reject tool_choice.
    if tools_supported:
        request["tool_choice"] = "none"
    return request


def validate_response(body: dict, taxonomy: Taxonomy, review: str) -> dict:
    usage = body.get("usage")
    fields = ("prompt_tokens", "completion_tokens", "total_tokens")
    if not isinstance(usage, dict) or any(type(usage.get(k)) is not int for k in fields):
        return {"code": "usage_unknown"}
    prompt, completion, total = (usage[k] for k in fields)
    if prompt <= 0 or not 0 < completion <= OUTPUT_LIMIT or prompt + completion != total:
        return {"code": "invalid_usage"}
    stats = {"usage": {k: usage[k] for k in fields}}
    if body.get("model") != MODEL:
        return {**stats, "code": "model_mismatch"}
    choices = body.get("choices")
    if (body.get("object") != "chat.completion" or not isinstance(choices, list)
            or len(choices) != 1 or not isinstance(choices[0], dict)):
        return {**stats, "code": "invalid_response"}
    choice = choices[0]
    message = choice.get("message")
    if choice.get("index") != 0:
        return {**stats, "code": "invalid_response"}
    if choice.get("finish_reason") != "stop":
        return {**stats, "code": "incomplete"}
    if (not isinstance(message, dict) or message.get("role") != "assistant"
            or message.get("refusal") or message.get("tool_calls") or message.get("function_call")
            or not isinstance(message.get("content"), str)):
        return {**stats, "code": "invalid_message"}
    try:
        row = validate_batch(message["content"], {2: review}, taxonomy).items[0]
    except ValueError:
        return {**stats, "code": "invalid_output"}
    keys = [f"{p.category}/{p.subcategory}/{p.entity}" for p in row.problems]
    if keys != [EXPECTED] or row.reason is not None:
        return {**stats, "code": "unexpected_classification"}
    # Expose only offsets into the fixed local sample, never provider-generated text.
    quote = row.problems[0].quote
    start = review.index(quote)
    return {**stats, "code": "sample_ok", "key": EXPECTED,
            "quote_start": start, "quote_end": start + len(quote)}


def run(*, catalog_only: bool = False, approved_live: bool = False,
        accept_no_precount: bool = False, confirmed_key_limit: Decimal | None = None,
        transport: httpx.BaseTransport | None = None) -> dict:
    if catalog_only == approved_live:
        return {"code": "not_authorized"}
    if approved_live:
        if not accept_no_precount:
            return {"code": "precount_unavailable"}
        if (confirmed_key_limit is None or not confirmed_key_limit.is_finite()
                or confirmed_key_limit <= 0):
            return {"code": "key_limit_not_confirmed"}
    key = os.getenv("MOZG_API_KEY", "").strip()
    if not key:
        return {"code": "missing_key"}

    stats = {"stage": "catalog", "precount_available": False}
    try:
        with OpenAI(api_key=key, base_url=BASE_URL, max_retries=0,
                    http_client=httpx.Client(transport=transport, follow_redirects=False,
                                             trust_env=False)) as client:
            info = inspect_catalog(client)
            if info["code"] != "catalog_ok" or catalog_only:
                return {**stats, **info}

            stats["stage"] = "prepare"
            review = demo_examples()[0]["text"]
            if sha256(review.encode()).hexdigest() != SAMPLE_HASH:
                return {**stats, "code": "dataset_not_allowed"}
            taxonomy = read_taxonomy()
            request = build_request(taxonomy, review, info["tools_supported"])
            stats.update(stage="generation", model=MODEL, strict_verified=False)
            response = client.chat.completions.with_raw_response.create(**request, timeout=45)
            result = validate_response(response.http_response.json(), taxonomy, review)
            return {**stats, **result}
    except APIStatusError as exc:
        if exc.status_code == 402 and exc.code in PAYMENT_REASONS:
            stats["payment_reason"] = exc.code
        return {**stats, "code": HTTP_CODES.get(exc.status_code, "provider_error"),
                "http_status": exc.status_code}
    except (OpenAIError, httpx.HTTPError):
        return {**stats, "code": "transport_error"}
    except (ValueError, AttributeError, KeyError, TypeError, IndexError):
        return {**stats, "code": "invalid_data"}
    except Exception:
        return {**stats, "code": "probe_error"}


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, '{"code":"invalid_arguments"}\n')


def main() -> int:
    logging.disable(logging.CRITICAL)
    parser = SafeParser(description="Изолированная проверка Mozg, отдельно от M08",
                        allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--catalog-only", action="store_true", help="Только GET /v1/models")
    mode.add_argument("--approved-live", action="store_true", help="Разрешена одна генерация")
    parser.add_argument("--accept-no-precount", action="store_true",
                        help="Разрешено исключение без предварительного подсчёта только для пробы")
    parser.add_argument("--confirmed-key-limit", help="Уже установленный общий лимит ключа в кредитах")
    args = parser.parse_args()
    try:
        limit = Decimal(args.confirmed_key_limit) if args.confirmed_key_limit else None
    except ArithmeticError:
        parser.error("invalid_limit")
    result = run(catalog_only=args.catalog_only, approved_live=args.approved_live,
                 accept_no_precount=args.accept_no_precount, confirmed_key_limit=limit)
    print(json.dumps(result, allow_nan=False))
    if result["code"] in ("catalog_ok", "sample_ok"):
        return 0
    return 1 if "stage" in result else 2


if __name__ == "__main__":
    raise SystemExit(main())
