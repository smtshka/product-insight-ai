"""One Chat Completions attempt. Scheduling and accounting belong to the queue."""

import json
import os
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256

import httpx
from openai import APIStatusError, APITimeoutError, OpenAI
from pydantic import ValidationError

from .catalog import ROOT, demo_examples, read_taxonomy
from .classification import BatchResult, CallLimits, ReviewResult, validate_row
from .errors import ApiError

MODEL = "openai/gpt-6-luna"
VERSION = "mozg.chat.v1"
BASE_URL = "https://api.mozg.world/v1"
SCHEMA = "review.v1"
ROW_ERRORS = {"invalid_reason", "invalid_key", "duplicate_key", "quote_mismatch"}
REPAIR_CODES = ROW_ERRORS | {"invalid_json", "invalid_response", "missing_id", "duplicate_id",
                             "unknown_category", "invalid_schema", "incomplete"}


@dataclass(frozen=True)
class Dataset:
    version: str
    digest: str
    column: str
    delimiter: str | None
    sheet: str | None = None


M02 = Dataset("m02.smoke", "fc1dc718795e4e99a6b07da0c9a1c8219a53fc1d51230e33f1a477a3c8de126b", "text", ",")


@dataclass
class Outcome:
    usage: tuple[int, int] | None
    error: str | None = None
    accepted: list[ReviewResult] = field(default_factory=list)
    violations: list[dict] = field(default_factory=list)
    retry_after: float = 0

    def reject(self, code, row=None, field_name=None):
        self.violations.append(dict(code=code, review_id=str(row.id) if row else None, field=field_name))
        self.error = "invalid_output"


def usage_of(body, success):
    usage = body.get("usage")
    if not isinstance(usage, dict):
        return None
    values = [usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens")]
    if any(type(n) is not int or not 0 <= n <= 2**31-1 for n in values):
        return None
    before, after, total = values
    if before + after != total or (success and min(before, after) == 0):
        return None
    return before, after


def parse_items(content, batch, allowed, result):
    try:
        envelope = json.loads(content)
    except (ValueError, RecursionError):
        return Outcome(result.usage, "invalid_json")
    if (not isinstance(envelope, dict) or set(envelope) != {"items"}
            or not isinstance(envelope["items"], list)):
        return Outcome(result.usage, "invalid_response")
    rows = {r.source_row: r for r in batch.rows}
    known = {}
    counts = Counter()
    for item in envelope["items"]:
        key = item.get("row_id") if isinstance(item, dict) else None
        if type(key) is not int or key not in rows:
            result.reject("unexpected_id", field_name="row_id")
            continue
        known[key] = item
        counts[key] += 1
    for key, row in rows.items():
        if counts[key] != 1:
            result.reject("duplicate_id" if key in counts else "missing_id", row, "row_id")
            continue
        try:
            item = ReviewResult.model_validate(known[key])
            validate_row(item, row.original_text, allowed)
        except ValidationError as exc:
            loc = exc.errors(include_input=False, include_context=False)[0]["loc"]
            if loc and loc[-1] == "category":
                result.reject("unknown_category", row, "category")
            else:
                result.reject("invalid_schema", row)
        except ValueError as exc:
            code = str(exc) if str(exc) in ROW_ERRORS else "invalid_schema"
            result.reject(code, row, "quote" if code == "quote_mismatch" else "problems")
        else:
            result.accepted.append(item)
    return result


def decode(body, batch, allowed):
    if not isinstance(body, dict):
        return Outcome(None, "invalid_response")
    usage = usage_of(body, True)
    if body.get("model") != MODEL:
        return Outcome(usage, "model_mismatch")
    choices = body.get("choices")
    if (body.get("object") != "chat.completion" or not isinstance(choices, list)
            or len(choices) != 1 or not isinstance(choices[0], dict) or choices[0].get("index") != 0):
        return Outcome(usage, "invalid_response")
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return Outcome(usage, "invalid_response")
    if message.get("refusal") or choice.get("finish_reason") == "content_filter":
        return Outcome(usage, "refusal")
    if message.get("tool_calls") or message.get("function_call"):
        return Outcome(usage, "unexpected_tool")
    if choice.get("finish_reason") != "stop":
        return Outcome(usage, "incomplete")
    if not isinstance(message.get("content"), str):
        return Outcome(usage, "invalid_response")
    return parse_items(message["content"], batch, allowed, Outcome(usage))


def retry_seconds(value):
    if not value:
        return 0
    try:
        seconds = int(value) if value.isdecimal() else (
            parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        return max(0, min(seconds, 86400))
    except (TypeError, ValueError, OverflowError):
        return 0


def http_failure(exc):
    try:
        body = exc.response.json()
    except (ValueError, RecursionError):
        body = {}
    usage = usage_of(body, False) if isinstance(body, dict) else None
    status = exc.status_code
    if status == 402:
        error = "payment_required"
    elif status == 429:
        error = "rate_limited"
    elif 500 <= status < 600:
        error = "provider_error"
    elif status in (400, 413, 422) and exc.code in ("context_length_exceeded", "input_too_large"):
        error = "input_too_large"
    else:
        error = "configuration_unavailable"
    return Outcome(usage, error, retry_after=retry_seconds(exc.response.headers.get("retry-after")))


class _BorrowedTransport(httpx.BaseTransport):
    """The operator owns the transport across calls. Each SDK client owns only this view."""

    def __init__(self, transport):
        self.transport = transport

    def handle_request(self, request):
        return self.transport.handle_request(request)


class _ChatCompletions:
    def __init__(self, *, transport: httpx.BaseTransport, datasets: tuple[Dataset, ...],
                 limits: CallLimits | None = None, parallelism: int = 2):
        if parallelism not in (1, 2):
            raise ValueError("configuration_unavailable")
        self.transport = transport
        self.datasets = datasets
        ceiling = CallLimits.from_env()
        self.limits = CallLimits(per_run=min(ceiling.per_run, limits.per_run) if limits else ceiling.per_run,
                                 per_day=min(ceiling.per_day, limits.per_day) if limits else ceiling.per_day)
        self.parallelism = parallelism
        self.taxonomy = read_taxonomy()
        self.allowed = {key for key, *_ in self.taxonomy.entries()}
        self.prompts = {name: (ROOT / "prompts" / f"{name}.v1.txt").read_text(encoding="utf-8")
                        for name in ("classify", "repair")}
        self.version = ",".join(f"{name}.v1:{sha256(value.encode()).hexdigest()}"
                                for name, value in self.prompts.items())
        keys = [dict(key=key, definition=entity.definition, include=sub.include, exclude=sub.exclude)
                for key, _, sub, entity in self.taxonomy.entries()]
        self.context = json.dumps(dict(keys=keys, examples=demo_examples()), ensure_ascii=False)

    def configured(self):
        return bool(os.getenv("MOZG_API_KEY", "").strip())

    def approve(self, data, column, result):
        digest = sha256(data).hexdigest()
        for item in self.datasets:
            if (item.digest == digest and item.sheet == result["sheet"] and item.delimiter == result["delimiter"]
                    and column in (None, item.column)):
                return item
        raise ApiError("dataset_not_allowed", "Выберите разрешённый синтетический файл и столбец.")

    def matches(self, run):
        return (self.configured() and run.model_version == MODEL and run.rules_version == VERSION
                and run.schema_version == SCHEMA
                and run.taxonomy_version == self.taxonomy.version and run.prompt_version == self.version
                and Dataset(run.dataset_version, run.dataset_hash, run.column_name, run.delimiter,
                            run.sheet) in self.datasets)

    def payload(self, batch):
        system = self.prompts["classify"] + "\n" + self.context
        code = batch.rows[0].repair_code
        if code:
            if code not in REPAIR_CODES or len(batch.rows) != 1:
                raise ValueError("invalid_repair")
            system += "\n" + self.prompts["repair"] + "\n" + code
        data = [dict(row_id=r.source_row, text=r.original_text) for r in batch.rows]
        return dict(model=MODEL, stream=False, max_tokens=1200*len(data), tool_choice="none",
                    messages=[dict(role="system", content=system),
                              dict(role="user", content=json.dumps(data, ensure_ascii=False))],
                    response_format=dict(type="json_schema", json_schema=dict(
                        name="batch_result", strict=True, schema=BatchResult.model_json_schema())))

    def generate(self, batch, payload):
        try:
            with OpenAI(api_key=os.environ["MOZG_API_KEY"].strip(), base_url=BASE_URL, max_retries=0,
                        http_client=httpx.Client(transport=_BorrowedTransport(self.transport), follow_redirects=False,
                                                 trust_env=False)) as client:
                response = client.chat.completions.with_raw_response.create(**payload, timeout=45)
                return decode(response.http_response.json(), batch, self.allowed)
        except APIStatusError as exc:
            return http_failure(exc)
        except APITimeoutError:
            return Outcome(None, "timeout")
        except Exception:
            # Never include transport exception text, headers or a raw response in diagnostics.
            return Outcome(None, "transport_error")


class Mozg(_ChatCompletions):
    """Only mock providers may be injected into the HTTP application."""

    def __init__(self, *, transport: httpx.MockTransport, **options):
        if not isinstance(transport, httpx.MockTransport):
            raise ValueError("configuration_unavailable")
        super().__init__(transport=transport, **options)
