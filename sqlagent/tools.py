"""Tool definitions (strict JSON schemas) and their local implementations."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .db import Database, QueryError


def _schema(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props,
            "required": required if required is not None else list(props), "additionalProperties": False}


TOOLS: list[dict] = [
    {"name": "describe_tables",
     "description": "Get columns, types, keys, constraints, column comments and sample rows for one or more tables. "
                    "Call this before writing SQL against any table you have not described yet.",
     "input_schema": _schema({"tables": {"type": "array", "items": {"type": "string"}}})},
    {"name": "profile_column",
     "description": "Get NULL count, distinct count, min/max and most frequent values of a column. Use it to learn "
                    "enum values (e.g. order status), date ranges, and whether filters will match anything.",
     "input_schema": _schema({"table": {"type": "string"}, "column": {"type": "string"}})},
    {"name": "search_values",
     "description": "Find which text columns contain a literal the user mentioned (a country, product, company, "
                    "status...). Use it to map user words to exact stored values instead of guessing spelling.",
     "input_schema": _schema({"term": {"type": "string"}})},
    {"name": "lookup_glossary",
     "description": "Look up the business definition of a term (revenue, active customer, AOV...). Returns the "
                    "canonical definition and SQL hint, or says the term is undefined.",
     "input_schema": _schema({"term": {"type": "string"}})},
    {"name": "ask_user",
     "description": "Ask the user ONE clarifying question when the request has an ambiguity that would change the "
                    "result materially and that neither the glossary nor saved preferences resolve. Offer 2-4 concrete "
                    "options, each with the interpretation you would implement. Blocks until the user answers.",
     "input_schema": _schema({
         "question": {"type": "string", "description": "Plain-language question for a non-technical user."},
         "ambiguity": {"type": "string", "description": "Short label, e.g. 'ranking metric' or 'time window'."},
         "why_it_matters": {"type": "string", "description": "One sentence on how the answer changes the result."},
         "options": {"type": "array", "items": _schema({
             "label": {"type": "string"}, "interpretation": {"type": "string"}})},
     })},
    {"name": "validate_sql",
     "description": "Check a candidate query without running it: safety rules, syntax and the SQLite query plan "
                    "(flags full scans and risky patterns).",
     "input_schema": _schema({"sql": {"type": "string"}})},
    {"name": "run_query",
     "description": "Run a read-only query and get a preview of the results (max 50 rows). Use it to sanity-check "
                    "the final query and to run small exploratory queries.",
     "input_schema": _schema({"sql": {"type": "string"},
                              "purpose": {"type": "string", "description": "'explore' or 'verify'."}})},
    {"name": "submit_answer",
     "description": "Finish: submit the final SQL with a plain-language explanation. Only call after run_query "
                    "verified the exact SQL you submit.",
     "input_schema": _schema({
         "sql": {"type": "string"},
         "summary": {"type": "string", "description": "One or two sentences a non-technical user understands."},
         "interpretation": {"type": "string", "description": "How the request was interpreted, precisely."},
         "assumptions": {"type": "array", "items": {"type": "string"}},
         "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
     })},
]


@dataclass
class Clarification:
    question: str
    ambiguity: str
    why_it_matters: str
    options: list[dict]


@dataclass
class Answer:
    choice: str           # label chosen, or free text
    remember: bool = False


@dataclass
class ToolContext:
    db: Database
    glossary: dict
    ask: Callable[[Clarification], Answer]
    memory: "Memory"
    on_event: Callable[[str, dict], None] = lambda kind, data: None
    final: dict | None = None
    verified_sql: set[str] = field(default_factory=set)
    clarifications: list[dict] = field(default_factory=list)


class Memory:
    """Resolved ambiguities persisted across sessions, so the agent doesn't re-ask."""

    def __init__(self, path: str | Path | None):
        self.path = Path(path) if path else None
        self.prefs: dict[str, str] = {}
        if self.path and self.path.exists():
            self.prefs = json.loads(self.path.read_text())

    def remember(self, ambiguity: str, resolution: str) -> None:
        self.prefs[ambiguity.strip().lower()] = resolution
        if self.path:
            self.path.write_text(json.dumps(self.prefs, indent=2))

    def render(self) -> str:
        if not self.prefs:
            return "(none yet)"
        return "\n".join(f"- {k}: {v}" for k, v in sorted(self.prefs.items()))


def load_glossary(path: str | Path | None) -> dict:
    if not path or not Path(path).exists():
        return {}
    return json.loads(Path(path).read_text()).get("terms", {})


def _norm_sql(sql: str) -> str:
    return " ".join(sql.strip().rstrip(";").split()).lower()


def _glossary(ctx: ToolContext, term: str) -> str:
    t = term.strip().lower()
    for name, entry in ctx.glossary.items():
        if t == name or t in [a.lower() for a in entry.get("aliases", [])]:
            return json.dumps({"term": name, **entry}, indent=1)
    near = [n for n, e in ctx.glossary.items() if t in n or any(t in a for a in e.get("aliases", []))]
    return (f"'{term}' is not defined in the glossary." +
            (f" Related terms: {', '.join(near)}." if near else " Treat it as potentially ambiguous."))


def execute(name: str, args: dict[str, Any], ctx: ToolContext) -> tuple[str, bool]:
    """Run a tool. Returns (content, is_error)."""
    try:
        if name == "describe_tables":
            return ctx.db.describe(args["tables"]), False
        if name == "profile_column":
            return ctx.db.profile_column(args["table"], args["column"]), False
        if name == "search_values":
            return ctx.db.search_values(args["term"]), False
        if name == "lookup_glossary":
            return _glossary(ctx, args["term"]), False
        if name == "ask_user":
            c = Clarification(args["question"], args["ambiguity"], args["why_it_matters"], args["options"])
            ctx.on_event("clarify", {"clarification": c})
            ans = ctx.ask(c)
            chosen = next((o for o in c.options if o["label"].lower() == ans.choice.strip().lower()), None)
            resolution = chosen["interpretation"] if chosen else ans.choice
            ctx.clarifications.append({"ambiguity": c.ambiguity, "question": c.question, "answer": resolution})
            if ans.remember:
                ctx.memory.remember(c.ambiguity, resolution)
            return (f"User answered: {resolution}"
                    + (" (saved as a standing preference)" if ans.remember else "")
                    + ". Re-check the request for any remaining ambiguity before writing SQL."), False
        if name == "validate_sql":
            return json.dumps(ctx.db.validate(args["sql"]), indent=1), False
        if name == "run_query":
            res = ctx.db.execute(args["sql"], limit=50)
            ctx.verified_sql.add(_norm_sql(args["sql"]))
            ctx.on_event("query", {"sql": args["sql"], "result": res})
            note = "" if res.rows else "\nNOTE: zero rows. Check filters/values (profile_column, search_values)."
            return f"{res.as_table(max_rows=50)}\n({res.elapsed_ms:.1f} ms){note}", False
        if name == "submit_answer":
            if _norm_sql(args["sql"]) not in ctx.verified_sql:
                return ("Rejected: run this exact SQL with run_query first and check the result "
                        "is sensible, then submit."), True
            ctx.final = {**args, "clarifications": ctx.clarifications}
            return "Submitted.", False
        return f"Unknown tool '{name}'.", True
    except QueryError as e:
        return f"SQL error: {e}", True
    except KeyError as e:
        return f"Missing argument: {e}", True
