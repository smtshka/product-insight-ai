"""Offline commands, independent of the application's HTTP API."""

import argparse
from collections import Counter
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from backend.app.database import make_engine
from backend.app.errors import ApiError

from .corpus import BASE, PLAN, check, digest, freeze, manifest, read_json, require, verify, write_json
from .experiment import capture, score
from .review import render


def main():
    parser = argparse.ArgumentParser(description="Проверка эталона и расчёт метрик без вызовов модели")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("check")
    commands.add_parser("review")
    approval = commands.add_parser("freeze")
    approval.add_argument("decisions", type=Path)
    approval.add_argument("--owner-approved", action="store_true", required=True)
    approval.add_argument("--out", type=Path, required=True)
    locked = commands.add_parser("verify")
    locked.add_argument("lock", type=Path)
    for name in ("capture", "score"):
        sub = commands.add_parser(name)
        sub.add_argument("split", choices=PLAN)
        sub.add_argument("--out", type=Path, required=True)
        sub.add_argument("--lock", type=Path)
        if name == "capture":
            sub.add_argument("run_id", type=UUID)
        else:
            sub.add_argument("snapshot", type=Path)
            sub.add_argument("--judgments", type=Path)
    args = parser.parse_args()
    try:
        splits = check()
        if args.action == "check":
            for split, rows in splits.items():
                print(split, len(rows), dict(Counter(r["label"].stratum for r in rows.values())))
            print("SHA-256 комплекта", manifest()["sha256"])
        elif args.action == "review":
            (BASE / "review.html").write_text(render(splits), encoding="utf-8", newline="\n")
            print("Предварительная разметка · evaluation/review.html")
        elif args.action == "freeze":
            write_json(args.out, freeze(read_json(args.decisions), args.owner_approved))
            print("SHA-256 файла фиксации", digest(args.out.read_bytes()))
        elif args.action == "verify":
            verify(read_json(args.lock))
            print("Комплект совпадает. SHA-256 файла фиксации", digest(args.lock.read_bytes()))
        else:
            lock = read_json(args.lock) if args.lock else None
            if args.split == "control":
                require(lock, "Контроль требует фиксации эталона")
            if lock:
                verify(lock)
            if args.action == "capture":
                engine = make_engine()
                try:
                    snapshot = capture(engine, args.run_id, args.split, splits[args.split], lock)
                finally:
                    engine.dispose()
                write_json(args.out, snapshot)
            else:
                report, audit = score(read_json(args.snapshot), args.split, splits[args.split], lock,
                                      read_json(args.judgments) if args.judgments else None)
                args.out.mkdir(exist_ok=False)
                write_json(args.out / "metrics.json", report)
                write_json(args.out / "quotes.json", audit)
            print("Сохранено", args.out)
    except ValidationError:
        parser.exit(1, "Ошибка схемы входных данных. Проверьте разметку и снимок.\n")
    except (SQLAlchemyError, ApiError, KeyError, TypeError, OSError):
        parser.exit(1, "Проверьте доступ, входные файлы, запуск и новый путь для результата.\n")
    except ValueError as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()
