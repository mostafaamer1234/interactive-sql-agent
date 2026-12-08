"""The agent loop: understand -> inspect schema -> check ambiguity -> clarify (human
in the loop) -> generate SQL -> validate -> verify by running -> submit.

Runs on the Claude Messages API with a manual tool loop so the app keeps full
control of the clarification gate, the SQL sandbox and the step budget.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any, Callable

from . import tools as T
from .db import Database

MODEL = "claude-opus-5-5"

SYSTEM_PROMPT = """You are a careful data analyst who turns questions from non-technical people into correct SQLite queries.

How you work, every time:
1. Understand the request. Identify the metric, the entities, filters, grouping, ordering, limit and time window it implies.
2. Inspect before writing. Call describe_tables for every table you will use. Use profile_column to learn enum values and date ranges, and search_values to map words the user typed (a country, a product, a status) to the exact stored values. Use lookup_glossary for business terms.
3. Check for ambiguity. A request is ambiguous when two reasonable readings would return materially different results. Typical cases:
   - ranking metric ("top", "best", "biggest": by revenue, order count, units, margin?)
   - money definition (gross vs net of refunds, with or without shipping, which order statuses count)
   - time window ("last month" = previous calendar month or last 30 days; "this year" = calendar year to date; which date column)
   - entity grain (customer vs company; product vs category; top-level vs sub-category)
   - inclusion rules (cancelled orders, closed accounts, discontinued products)
   - ties and limits.
   Resolve an ambiguity yourself, without asking, when the glossary defines the term, when a saved preference covers it, or when the difference would not change the answer. Otherwise call ask_user with ONE question about the ambiguity that matters most, offering 2-4 concrete options. Ask again only if a different, still-material ambiguity remains; never ask more than 3 questions per request, and never ask about things the schema can tell you.
4. Write the SQL. Use explicit column lists, table aliases, explicit JOIN ... ON, ISO date comparisons on text dates (date(), datetime(), strftime()), and readable column aliases (snake_case). Round money to 2 decimals. Prefer CTEs over deeply nested subqueries. Add ORDER BY whenever the user expects ordering and LIMIT for "top N".
5. Validate with validate_sql, fix any error, then run_query with purpose "verify" and sanity-check the result (row count, NULLs, magnitudes, empty results). If something looks wrong, investigate and fix it.
6. Call submit_answer with the exact verified SQL, a short summary in plain language, your precise interpretation, and every assumption you made without asking.

Never write data. Never invent tables or columns. Keep questions to the user short and free of jargon."""


@dataclass
class Turn:
    question: str
    final: dict | None
    steps: int
    usage: dict = field(default_factory=dict)
    error: str | None = None


class SQLAgent:
    def __init__(self, db: Database, *, ask: Callable[[T.Clarification], T.Answer],
                 glossary: dict | None = None, memory: T.Memory | None = None,
                 client: Any = None, model: str = MODEL, effort: str = "high",
                 max_steps: int = 30, today: dt.date | None = None,
                 on_event: Callable[[str, dict], None] | None = None):
        self.db = db
        self.ask = ask
        self.glossary = glossary or {}
        self.memory = memory or T.Memory(None)
        self.model = model
        self.effort = effort
        self.max_steps = max_steps
        self.today = today
        self.on_event = on_event or (lambda kind, data: None)
        if client is None:
            import anthropic  # imported lazily so tests run without the SDK
            client = anthropic.Anthropic()
        self.client = client
        self.messages: list[dict] = []  # kept across questions so follow-ups have context
        self._system = [
            {"type": "text", "text": SYSTEM_PROMPT},
            {"type": "text", "text": "Database: SQLite (read-only).\nTables:\n" + db.schema_overview()
             + "\n\nGlossary terms available: " + (", ".join(sorted(self.glossary)) or "(none)")},
        ]

    # ------------------------------------------------------------------ public
    def ask_question(self, question: str) -> Turn:
        today = self.today or dt.date.today()
        context = (f"Today is {today.isoformat()} ({today.strftime('%A')}).\n"
                   f"Saved preferences from earlier clarifications (apply them, do not re-ask):\n{self.memory.render()}\n\n"
                   f"Request: {question}")
        self._append_user([{"type": "text", "text": context}])
        ctx = T.ToolContext(db=self.db, glossary=self.glossary, ask=self.ask, memory=self.memory,
                            on_event=self.on_event)
        usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0}

        for step in range(1, self.max_steps + 1):
            response = self._call()
            for k in usage:
                usage[k] += getattr(response.usage, k, 0) or 0
            self.messages.append({"role": "assistant", "content": response.content})

            if response.stop_reason == "refusal":
                return Turn(question, None, step, usage, error="The model declined this request.")
            if response.stop_reason == "max_tokens":
                return Turn(question, None, step, usage, error="Response hit max_tokens.")

            for block in response.content:
                if block.type == "text" and block.text.strip():
                    self.on_event("note", {"text": block.text})

            calls = [b for b in response.content if b.type == "tool_use"]
            if not calls:
                # The model stopped without submitting: nudge it once more within the budget.
                self._append_user([{"type": "text", "text":
                                    "Continue: either ask_user about a material ambiguity or finish with submit_answer."}])
                continue

            results = []
            for call in calls:
                self.on_event("tool", {"name": call.name, "input": call.input})
                content, is_error = T.execute(call.name, dict(call.input), ctx)
                results.append({"type": "tool_result", "tool_use_id": call.id,
                                "content": content, **({"is_error": True} if is_error else {})})
            self._append_user(results)
            if ctx.final:
                return Turn(question, ctx.final, step, usage)

        return Turn(question, None, self.max_steps, usage, error=f"No answer within {self.max_steps} steps.")

    def reset(self) -> None:
        self.messages.clear()

    # ----------------------------------------------------------------- private
    def _append_user(self, blocks: list[dict]) -> None:
        # Tool results and the next request text must share one user message.
        if self.messages and self.messages[-1]["role"] == "user":
            self.messages[-1]["content"].extend(blocks)
        else:
            self.messages.append({"role": "user", "content": list(blocks)})

    def _call(self):
        return self.client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            system=self._system,
            tools=[{**t, "strict": True} for t in T.TOOLS],
            messages=self.messages,
            thinking={"type": "adaptive"},
            output_config={"effort": self.effort},
            cache_control={"type": "ephemeral"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",  # re-run on a fallback model if a safety classifier declines
        )
