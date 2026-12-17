"""Local database operator commands only. No HTTP endpoint or provider access."""

import argparse
import json
from datetime import date
from decimal import Decimal, InvalidOperation
from uuid import UUID

from psycopg.types.json import Jsonb
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from backend.app.database import make_engine


class Refused(Exception):
    pass


def credits(value, *, positive=False):
    if (not isinstance(value, Decimal) or not value.is_finite() or value < 0
            or (positive and value == 0) or value.adjusted() > 15 or value.as_tuple().exponent < -12):
        raise Refused("invalid_credits")
    return format(value.normalize(), "f")


def parse_amount(value):
    try:
        return Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("Укажите сумму в кредитах.") from None


def status(engine):
    with engine.connect() as conn:
        return dict(conn.execute(text("""
            SELECT unresolved,review_required,payment_required,reconciliation,releases FROM usage_hold
        """)).mappings().one())


def resolve(engine, claim_id: UUID, charged: Decimal, tokens: int | None, *, checked=False):
    if not checked:
        raise Refused("provider_check_required")
    if tokens is not None and (type(tokens) is not int or not 0 <= tokens <= 2**31-1):
        raise Refused("invalid_tokens")
    amount = credits(charged)
    key = str(claim_id)
    with engine.begin() as conn:
        hold = conn.execute(text("SELECT * FROM usage_hold FOR UPDATE")).one()
        entry = hold.reconciliation.get(key)
        if not entry:
            raise Refused("call_not_reconcilable")
        late = entry.get("late_usage")
        if late is not None:
            if tokens is not None and tokens != sum(late):
                raise Refused("conflicting_resolution")
            tokens = sum(late)
        if entry["resolved_at"]:
            if (entry["credits"], entry["tokens"]) != (amount, tokens):
                raise Refused("conflicting_resolution")
            return "already_resolved"
        day = date.fromisoformat(entry["day"])
        args = dict(day=day, claim=claim_id, tokens=tokens)
        if not hold.unresolved or not conn.scalar(text(
                "SELECT day_utc FROM daily_usage WHERE day_utc=:day FOR UPDATE"), args):
            raise Refused("call_not_reconcilable")
        increment = 0 if late is not None else tokens
        # The call and run may have been deleted. Cleanup takes the same hold first.
        run_id = conn.scalar(text("SELECT run_id FROM calls WHERE claim_id=:claim"), args)
        if not run_id and entry.get("run_id") and conn.scalar(text(
                "SELECT id FROM runs WHERE id=:id FOR UPDATE"), {"id": UUID(entry["run_id"])}):
            raise Refused("call_not_reconcilable")
        if run_id:
            if entry.get("run_id", str(run_id)) != str(run_id):
                raise Refused("call_not_reconcilable")
            args["run"] = run_id
            if not conn.scalar(text("SELECT id FROM runs WHERE id=:run FOR UPDATE"), args):
                raise Refused("call_not_reconcilable")
            if not conn.scalar(text("""
                SELECT claim_id FROM calls WHERE claim_id=:claim AND state='closed'
                  AND run_id=:run AND sent_or_possible AND usage_unknown AND budget_day=:day FOR UPDATE
            """), args):
                raise Refused("call_not_reconcilable")
            if increment:
                conn.execute(text("""
                    UPDATE runs SET confirmed_tokens=confirmed_tokens+:tokens,revision=revision+1 WHERE id=:run
                """), args)
        if increment:
            conn.execute(text("""
                UPDATE daily_usage SET confirmed_tokens=confirmed_tokens+:tokens WHERE day_utc=:day
            """), args)
        entry = dict(entry, credits=amount, tokens=tokens,
                     resolved_at=conn.scalar(text("SELECT clock_timestamp()")).isoformat())
        conn.execute(text("""
            UPDATE usage_hold SET reconciliation=reconciliation || :update,unresolved=unresolved-1
        """), {"update": Jsonb({key: entry})})
        return "resolved"


def release(engine, available: Decimal, *, approved=False):
    if not approved:
        raise Refused("owner_approval_required")
    amount = credits(available, positive=True)
    with engine.begin() as conn:
        hold = conn.execute(text("SELECT * FROM usage_hold FOR UPDATE")).one()
        conn.execute(text("SELECT pg_advisory_xact_lock(31001)"))
        if hold.unresolved or any(not item["resolved_at"] for item in hold.reconciliation.values()):
            raise Refused("unresolved_usage")
        if not hold.payment_required and not hold.review_required:
            raise Refused("no_hold")
        if conn.scalar(text("""
            SELECT EXISTS (SELECT FROM runs WHERE mode='live' AND
                (status IN ('queued','running') OR reserved_calls>0))
        """)):
            raise Refused("active_runs")
        event = dict(released_at=conn.scalar(text("SELECT clock_timestamp()")).isoformat(),
                     available_credits=amount, payment_required=hold.payment_required,
                     resolved_count=len(hold.reconciliation))
        conn.execute(text("""
            UPDATE usage_hold SET payment_required=false,review_required=false,releases=releases || :event
        """), {"event": Jsonb([event])})
        return "released"


def main():
    parser = argparse.ArgumentParser(description="Сверка расходов оператором БД")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("status")
    check = commands.add_parser("resolve")
    check.add_argument("claim_id", type=UUID)
    check.add_argument("--charged-credits", required=True, type=parse_amount)
    evidence = check.add_mutually_exclusive_group(required=True)
    evidence.add_argument("--tokens", type=int)
    evidence.add_argument("--tokens-unavailable", action="store_true")
    check.add_argument("--provider-checked", action="store_true", required=True)
    unlock = commands.add_parser("release")
    unlock.add_argument("--available-credits", required=True, type=parse_amount)
    unlock.add_argument("--owner-approved", action="store_true", required=True)
    args = parser.parse_args()
    engine = make_engine()
    try:
        if args.action == "status":
            print(json.dumps(status(engine), indent=2))
        elif args.action == "resolve":
            print(resolve(engine, args.claim_id, args.charged_credits, args.tokens, checked=args.provider_checked))
        else:
            print(release(engine, args.available_credits, approved=args.owner_approved))
    except Refused as exc:
        parser.exit(1, str(exc) + "\n")
    except SQLAlchemyError:
        parser.exit(1, "accounting_unavailable\n")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
