"""Run the agent over the synthetic question set with a simulated user.

Scores per case:
  - clarify_ok   asked on ambiguous requests, did not ask on clear ones
  - exec_match   agent's result set matches the reference query's result set
                 (column names, extra columns and float noise ignored)

    python -m sqlagent.evaluate --db eval.db --limit 5
Every case calls the Claude API (billed).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
from collections import Counter
from pathlib import Path

from . import tools as T
from .agent import MODEL, SQLAgent
from .db import Database, QueryError
from .synth import fill, generate


def simulated_user(case: dict):
    keywords = [k.lower() for words in case["user_answers"].values() for k in words]

    def ask(c: T.Clarification) -> T.Answer:
        for o in c.options:
            text = f"{o['label']} {o['interpretation']}".lower()
            if any(k in text for k in keywords):
                return T.Answer(o["label"])
        return T.Answer(case["intent"] or "Use the most common business interpretation.")
    return ask


def _norm(v):
    if isinstance(v, float):
        return round(v, 1)
    return v


def results_match(db: Database, agent_sql: str, ref_sql: str, ordered: bool) -> bool:
    try:
        a = db.execute(agent_sql, limit=5000)
        r = db.execute(ref_sql, limit=5000)
    except QueryError:
        return False
    if len(a.rows) != len(r.rows):
        return False
    a_cols = [[_norm(row[i]) for row in a.rows] for i in range(len(a.columns))]
    for j in range(len(r.columns)):
        ref_col = [_norm(row[j]) for row in r.rows]
        if ordered:
            found = any(col == ref_col for col in a_cols)
        else:
            found = any(Counter(map(repr, col)) == Counter(map(repr, ref_col)) for col in a_cols)
        if not found:
            return False
    return True


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="demo.db")
    ap.add_argument("--glossary", default="glossary.json")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--ids", nargs="*")
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--effort", default="high")
    ap.add_argument("--out", default="evals/results.jsonl")
    args = ap.parse_args()

    db = Database(args.db)
    today = dt.date.today()
    cases = generate()
    if args.ids:
        cases = [c for c in cases if c["id"] in args.ids]
    if args.limit:
        cases = cases[: args.limit]

    rows = []
    for case in cases:
        asked = []
        ask = simulated_user(case)

        def recording_ask(c, _ask=ask):
            asked.append(c.question)
            return _ask(c)

        agent = SQLAgent(db, ask=recording_ask, glossary=T.load_glossary(args.glossary),
                         model=args.model, effort=args.effort, today=today)
        question = fill(case["question"], today)
        turn = agent.ask_question(question)
        sql = (turn.final or {}).get("sql", "")
        clarify_ok = bool(asked) == (case["kind"] == "ambiguous")
        exec_ok = bool(sql) and results_match(db, sql, fill(case["reference_sql"], today), case["ordered"])
        rows.append({"id": case["id"], "kind": case["kind"], "question": question, "asked": asked,
                     "clarify_ok": clarify_ok, "exec_match": exec_ok, "sql": sql,
                     "steps": turn.steps, "usage": turn.usage, "error": turn.error})
        print(f"{case['id']} {case['kind']:<9} clarify={'✓' if clarify_ok else '✗'} "
              f"exec={'✓' if exec_ok else '✗'} questions={len(asked)}  {question}")

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    n = len(rows) or 1
    print(f"\nclarification accuracy: {sum(r['clarify_ok'] for r in rows)}/{len(rows)}"
          f"   execution accuracy: {sum(r['exec_match'] for r in rows)}/{len(rows)}"
          f"   ({100 * sum(r['exec_match'] for r in rows) / n:.0f}%)\nDetails: {args.out}")


if __name__ == "__main__":
    main()
