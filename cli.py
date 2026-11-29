"""Human-friendly operator CLI for the drill (optional, no Flask needed).

Usage:  python cli.py --db data/drill.sqlite3 status
        python cli.py --db data/drill.sqlite3 advance 12
        python cli.py --db data/drill.sqlite3 append w-001 0xabc... 1000
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from drill import DrillError, Store


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rollup withdrawal drill CLI")
    parser.add_argument("--db", default=os.environ.get("DRILL_DB", "data/drill.sqlite3"))
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status")
    p = sub.add_parser("advance")
    p.add_argument("height", type=int)
    p = sub.add_parser("append")
    p.add_argument("withdrawal_id")
    p.add_argument("address")
    p.add_argument("amount")
    p = sub.add_parser("challenge")
    p.add_argument("batch_id", type=int)
    p.add_argument("--reason", default="")
    p = sub.add_parser("resolve")
    p.add_argument("challenge_id", type=int)
    p.add_argument("verdict", choices=["upheld", "rejected"])
    p = sub.add_parser("pay")
    p.add_argument("batch_id", type=int)
    p.add_argument("withdrawal_id")
    p.add_argument("seen_batch", type=int)
    p = sub.add_parser("advance-pay")
    p.add_argument("batch_id", type=int)
    p.add_argument("withdrawal_id")
    p.add_argument("advance_address")
    p.add_argument("advance_amount")
    p = sub.add_parser("import-sample")
    p.add_argument("file")

    args = parser.parse_args(argv)
    store = Store(args.db)
    try:
        if args.command == "status":
            print(json.dumps(store.snapshot(), ensure_ascii=False, indent=2))
            return 0
        if args.command == "advance":
            out = {"height": store.advance_chain(args.height)}
        elif args.command == "append":
            out = store.append_batch(args.withdrawal_id, args.address, args.amount)
        elif args.command == "challenge":
            out = store.open_challenge(args.batch_id, args.reason)
        elif args.command == "resolve":
            out = store.resolve_challenge(args.challenge_id, args.verdict == "upheld")
        elif args.command == "pay":
            out = store.pay(args.batch_id, args.withdrawal_id, args.seen_batch)
        elif args.command == "advance-pay":
            out = store.advance_pay(
                args.batch_id, args.withdrawal_id,
                args.advance_address, args.advance_amount,
            )
        elif args.command == "import-sample":
            with open(args.file, encoding="utf-8") as fh:
                out = store.import_batches(json.load(fh))
        else:  # pragma: no cover
            return 2
    except DrillError as exc:
        print(json.dumps({"ok": False, "error": exc.message, "code": exc.code},
                         ensure_ascii=False))
        return 1
    print(json.dumps({"ok": True, **out}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
