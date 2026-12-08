"""Interactive terminal front end.

    python -m sqlagent.cli --db demo.db
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import tools as T
from .agent import MODEL, SQLAgent
from .db import Database, QueryError

BOLD, DIM, CYAN, YELLOW, GREEN, RED, RESET = (
    ("\033[1m", "\033[2m", "\033[36m", "\033[33m", "\033[32m", "\033[31m", "\033[0m")
    if sys.stdout.isatty() else ("",) * 7)

HELP = """Commands:
  :prefs        show saved clarification preferences
  :forget       clear saved preferences
  :reset        start a fresh conversation (forget follow-up context)
  :run          re-run the last SQL and show up to 100 rows
  :schema       show the table overview
  :quit         exit
Anything else is treated as a question about the data."""


def ask_in_terminal(c: T.Clarification) -> T.Answer:
    print(f"\n{YELLOW}{BOLD}? {c.question}{RESET}")
    print(f"{DIM}  ({c.ambiguity}: {c.why_it_matters}){RESET}")
    for i, o in enumerate(c.options, 1):
        print(f"  {BOLD}{i}{RESET}. {o['label']} {DIM}- {o['interpretation']}{RESET}")
    print(f"  {DIM}Type a number, or describe what you mean. Add ! to remember (e.g. 1!).{RESET}")
    while True:
        raw = input(f"{YELLOW}> {RESET}").strip()
        if not raw:
            continue
        remember = raw.endswith("!")
        raw = raw.rstrip("!").strip()
        if raw.isdigit() and 1 <= int(raw) <= len(c.options):
            return T.Answer(c.options[int(raw) - 1]["label"], remember)
        return T.Answer(raw, remember)


def make_printer(verbose: bool):
    def on_event(kind: str, data: dict) -> None:
        if kind == "tool" and data["name"] != "ask_user":
            arg = next(iter(data["input"].values()), "")
            arg = ", ".join(arg) if isinstance(arg, list) else str(arg)
            arg = " ".join(arg.split())
            print(f"{DIM}  · {data['name']}({arg[:90]}{'…' if len(arg) > 90 else ''}){RESET}")
        elif kind == "note" and verbose:
            print(f"{DIM}  {data['text']}{RESET}")
    return on_event


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Ask questions about a SQLite database in plain English.")
    ap.add_argument("--db", default="demo.db")
    ap.add_argument("--glossary", default="glossary.json")
    ap.add_argument("--memory", default=".sqlagent_prefs.json", help="where resolved clarifications are saved")
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--effort", default="high", choices=["low", "medium", "high", "xhigh", "max"])
    ap.add_argument("-v", "--verbose", action="store_true", help="show the model's notes between tool calls")
    ap.add_argument("-q", "--question", help="answer one question and exit")
    args = ap.parse_args(argv)

    if not Path(args.db).exists():
        from .seed import build
        print(f"{DIM}{args.db} not found - building the synthetic demo database...{RESET}")
        build(args.db)

    db = Database(args.db)
    agent = SQLAgent(db, ask=ask_in_terminal, glossary=T.load_glossary(args.glossary),
                     memory=T.Memory(args.memory), model=args.model, effort=args.effort,
                     on_event=make_printer(args.verbose))
    last_sql: str | None = None

    def handle(q: str) -> None:
        nonlocal last_sql
        turn = agent.ask_question(q)
        if turn.error or not turn.final:
            print(f"{RED}✗ {turn.error or 'No answer.'}{RESET}")
            return
        f = turn.final
        last_sql = f["sql"]
        print(f"\n{GREEN}{BOLD}✓ {f['summary']}{RESET}")
        print(f"{BOLD}Interpretation:{RESET} {f['interpretation']}")
        if f["assumptions"]:
            print(f"{BOLD}Assumptions:{RESET}")
            for a in f["assumptions"]:
                print(f"  - {a}")
        print(f"{BOLD}Confidence:{RESET} {f['confidence']}\n")
        print(f"{CYAN}{f['sql'].strip()}{RESET}\n")
        try:
            print(db.execute(f["sql"], limit=100).as_table(max_rows=15))
        except QueryError as e:
            print(f"{RED}{e}{RESET}")
        u = turn.usage
        print(f"{DIM}\n{turn.steps} steps · {u['input_tokens']:,} in / {u['output_tokens']:,} out tokens"
              f" · {u['cache_read_input_tokens']:,} cached{RESET}")

    if args.question:
        handle(args.question)
        return

    print(f"{BOLD}SQL agent{RESET} on {args.db} ({args.model}). Ask a question, or :help.")
    while True:
        try:
            q = input(f"\n{BOLD}you>{RESET} ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not q:
            continue
        if q in (":q", ":quit", ":exit"):
            break
        if q == ":help":
            print(HELP)
        elif q == ":prefs":
            print(agent.memory.render())
        elif q == ":forget":
            agent.memory.prefs.clear()
            if agent.memory.path and agent.memory.path.exists():
                agent.memory.path.unlink()
            print("Preferences cleared.")
        elif q == ":reset":
            agent.reset()
            print("Conversation reset.")
        elif q == ":schema":
            print(db.schema_overview())
        elif q == ":run":
            print(db.execute(last_sql, limit=100).as_table(max_rows=100) if last_sql else "No query yet.")
        else:
            try:
                handle(q)
            except KeyboardInterrupt:
                print(f"\n{RED}Interrupted.{RESET}")
            except Exception as e:  # surface API errors without killing the session
                print(f"{RED}Error: {type(e).__name__}: {e}{RESET}")


if __name__ == "__main__":
    main()
