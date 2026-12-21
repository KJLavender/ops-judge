"""Answer the cases that no judge was sure about.

  ops-judge review list                      what is waiting
  ops-judge review show 3                    the facts and the log excerpt of one case
  ops-judge review label 3 flaky_test        your answer; the same failure is then decided by it
  ops-judge review import triage.sqlite      add the cases from a GitHub Actions run (its ops-judge-audit artifact)
  ops-judge review export > labels.jsonl     answered cases as JSON lines, for evaluation or calibration
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time

from judge_core import Question, Store


def options(item: dict) -> list[str]:
    return Question.model_validate_json(item["question"]).options


def get(store: Store, item_id: int) -> dict:
    return store.queue_item(item_id) or sys.exit(f"no case #{item_id} (see: ops-judge review list)")


def cmd_list(store: Store, args) -> None:
    items = store.pending()
    if not items:
        print("nothing is waiting for review")
    for it in items:
        ctx, state = json.loads(it["context"] or "{}"), json.loads(it["state"])
        where = " · ".join(str(x) for x in (ctx.get("repo"), ctx.get("job")) if x) or it["policy_id"]
        err = state.get("first_error_line", "") if isinstance(state, dict) else str(state)
        print(f"#{it['id']:<4} {time.strftime('%Y-%m-%d %H:%M', time.localtime(it['ts']))}  {where}\n      {err[:110]}")


def cmd_show(store: Store, args) -> None:
    it = get(store, args.id)
    ctx, state = json.loads(it["context"] or "{}"), json.loads(it["state"])
    print(f"#{it['id']}  {it['policy_id']}  {it['status']}" + (f": {json.loads(it['label'])}" if it["label"] else ""))
    for k, v in ctx.items():
        print(f"  {k}: {v}")
    if isinstance(state, dict):
        print("\nFacts")
        for k, v in state.items():
            if k != "error_excerpt":
                print(f"  {k}: {v}")
        print(f"\nLog excerpt\n{state.get('error_excerpt', '')}")
    else:
        print(f"\n{state}")
    print(f"\nAnswer with: ops-judge review label {it['id']} <{'|'.join(options(it))}>")


def cmd_label(store: Store, args) -> None:
    it = get(store, args.id)
    if args.answer not in options(it):
        sys.exit(f"{args.answer!r} is not one of: {', '.join(options(it))}")
    kind = json.loads(it["question"])["kind"]
    store.label(args.id, {"noul": lambda a: a == "true", "score": int}.get(kind, str)(args.answer))
    print(f"#{args.id} labeled {args.answer}; {len(store.pending())} left")


def cmd_import(store: Store, args) -> None:
    for path in args.files:
        try:
            print(f"{path}: {store.import_queue(path)} new")
        except sqlite3.Error as e:
            sys.exit(f"{path}: not an ops-judge database ({e})")


def cmd_export(store: Store, args) -> None:
    for row in store.export_labels():
        print(json.dumps(row, ensure_ascii=False))


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(prog="ops-judge review", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", help="database to use (default: $OPSJUDGE_DB, else data/triage.sqlite)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list").set_defaults(fn=cmd_list)
    p = sub.add_parser("show")
    p.add_argument("id", type=int)
    p.set_defaults(fn=cmd_show)
    p = sub.add_parser("label")
    p.add_argument("id", type=int)
    p.add_argument("answer")
    p.set_defaults(fn=cmd_label)
    p = sub.add_parser("import")
    p.add_argument("files", nargs="+")
    p.set_defaults(fn=cmd_import)
    sub.add_parser("export").set_defaults(fn=cmd_export)
    args = ap.parse_args(argv)
    from ops_judge.triage import db_path
    args.fn(Store(args.db or db_path()), args)
