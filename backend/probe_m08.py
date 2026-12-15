"""One explicitly authorized Responses API compatibility check. Never run on startup."""

import argparse
import json
import logging
import os
from hashlib import sha256

import httpx
from openai import OpenAI, OpenAIError

from backend.app.catalog import ROOT, demo_examples, read_taxonomy
from backend.app.classification import BatchResult, validate_batch

MODEL = "gpt-5.4-mini-2026-03-17"
OUTPUT_LIMIT = 1200
TOTAL_LIMIT = 5000
SAMPLE_HASH = "439ce7bd6b0fef333209461aceb7a711fa156797a4a3bfe5070e3b18b97152da"


def check(client: OpenAI, budget: int) -> dict:
    if not OUTPUT_LIMIT < budget <= TOTAL_LIMIT:
        return {"code": "invalid_budget"}
    review = demo_examples()[0]["text"]
    if sha256(review.encode()).hexdigest() != SAMPLE_HASH:
        return {"code": "dataset_not_allowed"}
    catalog = read_taxonomy()
    prompt = (ROOT / "prompts/classify.v1.txt").read_text(encoding="utf-8")
    keys = [{"key": key, "definition": entity.definition,
             "include": sub.include, "exclude": sub.exclude}
            for key, _, sub, entity in catalog.entries()]
    request = {
        "model": MODEL,
        "instructions": prompt + json.dumps(keys, ensure_ascii=False),
        "input": json.dumps([{"row_id": 2, "text": review}], ensure_ascii=False),
        "reasoning": {"effort": "none"},
        "text": {"format": {"type": "json_schema", "name": "batch_result",
                            "schema": BatchResult.model_json_schema(), "strict": True}},
    }
    count = client.responses.input_tokens.count(**request, timeout=10).input_tokens
    if type(count) is not int or count < 1:
        return {"code": "invalid_count"}
    stats = {"input_count": count, "max_output_tokens": OUTPUT_LIMIT}
    if count + OUTPUT_LIMIT > budget:
        return {**stats, "code": "budget_exceeded"}
    response = client.responses.create(
        **request, max_output_tokens=OUTPUT_LIMIT, store=False, timeout=45,
    )
    if response.model != MODEL:
        return {**stats, "code": "model_mismatch"}
    usage = response.usage
    if usage is None:
        return {**stats, "code": "usage_unknown"}
    if usage.input_tokens != count or not 0 <= usage.output_tokens <= OUTPUT_LIMIT:
        return {**stats, "code": "usage_mismatch"}
    stats.update(output_tokens=usage.output_tokens, model=MODEL)
    if response.status != "completed" or not response.output_text:
        return {**stats, "code": "incomplete_or_refused"}
    try:
        result = validate_batch(response.output_text, {2: review}, catalog)
    except ValueError:
        return {**stats, "code": "invalid_output"}
    if not result.items[0].problems:
        return {**stats, "code": "missing_evidence"}
    return {**stats, "code": "ok"}


def main() -> int:
    parser = argparse.ArgumentParser(description="M08: проверка одного синтетического отзыва")
    parser.add_argument("--approved-live", action="store_true", help="Есть разрешение на расходы")
    parser.add_argument("--token-budget", type=int, help="Согласованный предел токенов")
    args = parser.parse_args()
    if not args.approved_live:
        print('{"code":"not_authorized"}')
        return 2
    if args.token_budget is None or not OUTPUT_LIMIT < args.token_budget <= TOTAL_LIMIT:
        print('{"code":"invalid_budget"}')
        return 2
    key = os.getenv("LLM_API_KEY", "").strip()
    if not key:
        print('{"code":"missing_key"}')
        return 2

    logging.disable(logging.CRITICAL)
    try:
        with OpenAI(api_key=key, base_url="https://api.openai.com/v1", max_retries=0,
                    http_client=httpx.Client(follow_redirects=False)) as client:
            result = check(client, args.token_budget)
    except (OpenAIError, httpx.HTTPError):
        result = {"code": "provider_error"}
    except Exception:
        result = {"code": "probe_error"}
    print(json.dumps(result))
    return 0 if result["code"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
