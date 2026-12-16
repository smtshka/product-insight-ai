import os
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .catalog import Taxonomy


class CallLimits(BaseModel):
    """Local admission ceilings. These settings never authorize a provider request."""

    model_config = ConfigDict(frozen=True)
    per_run: int = Field(default=120, ge=0, le=120)
    per_day: int = Field(default=480, ge=0, le=480)

    @classmethod
    def from_env(cls):
        return cls.model_validate({
            "per_run": os.getenv("LLM_CALLS_PER_RUN", "120"),
            "per_day": os.getenv("LLM_CALLS_PER_DAY", "480"),
        })


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Problem(StrictModel):
    category: Literal["recipient", "confirmation", "sending", "result"]
    subcategory: Literal["not_found", "missing_code", "unclear_fee", "rejected",
                         "unclear_status", "unavailable"]
    entity: Literal["phone", "bank", "sms", "fee", "transfer", "receipt"]
    quote: str = Field(min_length=1, max_length=120)


class ReviewResult(StrictModel):
    row_id: int
    problems: list[Problem] = Field(max_length=7)
    reason: Literal["no_complaint", "ambiguous", "outside_taxonomy"] | None


class BatchResult(StrictModel):
    items: list[ReviewResult]


def validate_batch(raw: str, inputs: dict[int, str], taxonomy: Taxonomy) -> BatchResult:
    batch = BatchResult.model_validate_json(raw)
    ids = [row.row_id for row in batch.items]
    if len(ids) != len(inputs) or set(ids) != set(inputs):
        raise ValueError("invalid_ids")
    allowed = {key for key, *_ in taxonomy.entries()}
    for row in batch.items:
        validate_row(row, inputs[row.row_id], allowed)
    return batch


def validate_row(row: ReviewResult, original: str, allowed: set[str]):
    if (not row.problems and row.reason is None) or (
        row.problems and row.reason == "no_complaint"
    ):
        raise ValueError("invalid_reason")
    seen = set()
    for problem in row.problems:
        key = f"{problem.category}/{problem.subcategory}/{problem.entity}"
        if key not in allowed:
            raise ValueError("invalid_key")
        if key in seen:
            raise ValueError("duplicate_key")
        seen.add(key)
        if not problem.quote.strip() or problem.quote not in original:
            raise ValueError("quote_mismatch")
