"""Read-only database access: schema introspection, profiling, value search and
sandboxed query execution for SQLite.

Defence in depth for anything the model writes:
  1. guard.check()  – static: single SELECT/WITH statement, no DDL/DML keywords
  2. read-only URI  – the connection is opened with mode=ro
  3. authorizer     – SQLite itself refuses every action except SELECT/READ/FUNCTION
  4. budget         – progress handler aborts queries past a time limit; rows are capped
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import guard

_ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
                    getattr(sqlite3, "SQLITE_RECURSIVE", 33)}
_DENIED_FUNCTIONS = {"load_extension", "writefile", "readfile", "edit", "fts3_tokenizer"}


class QueryError(Exception):
    pass


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[tuple]
    truncated: bool
    elapsed_ms: float

    def as_table(self, max_rows: int = 20, max_width: int = 28) -> str:
        """Plain-text table for model and terminal consumption."""
        def cell(v: Any) -> str:
            s = "NULL" if v is None else (f"{v:,.2f}" if isinstance(v, float) else str(v))
            return s if len(s) <= max_width else s[: max_width - 1] + "…"
        rows = [[cell(v) for v in r] for r in self.rows[:max_rows]]
        widths = [max([len(c)] + [len(r[i]) for r in rows]) for i, c in enumerate(self.columns)]
        line = lambda vals: " | ".join(v.ljust(w) for v, w in zip(vals, widths))
        out = [line(self.columns), "-+-".join("-" * w for w in widths), *(line(r) for r in rows)]
        shown = min(len(self.rows), max_rows)
        more = len(self.rows) - shown
        if more > 0 or self.truncated:
            out.append(f"... ({shown} of {len(self.rows)}{'+' if self.truncated else ''} rows shown)")
        return "\n".join(out)


class Database:
    def __init__(self, path: str | Path, *, timeout_s: float = 5.0, max_rows: int = 500):
        self.path = Path(path)
        if not self.path.exists():
            raise FileNotFoundError(self.path)
        self.timeout_s = timeout_s
        self.max_rows = max_rows
        uri = f"file:{self.path.resolve()}?mode=ro"
        # Trusted connection: our own introspection (needs PRAGMA).
        self._meta = sqlite3.connect(uri, uri=True, check_same_thread=False)
        # Sandboxed connection: everything the model writes.
        self._sandbox = sqlite3.connect(uri, uri=True, check_same_thread=False)
        self._sandbox.set_authorizer(self._authorize)
        self._schema_cache: dict[str, dict] | None = None

    # ------------------------------------------------------------------ safety
    @staticmethod
    def _authorize(action, arg1, arg2, dbname, source):
        if action not in _ALLOWED_ACTIONS:
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in _DENIED_FUNCTIONS:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def _run(self, sql: str, params: tuple = (), *, limit: int | None = None) -> QueryResult:
        deadline = time.monotonic() + self.timeout_s
        self._sandbox.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
        t0 = time.perf_counter()
        try:
            cur = self._sandbox.execute(sql, params)
            cap = limit or self.max_rows
            rows = cur.fetchmany(cap + 1)
        except sqlite3.OperationalError as e:
            if "interrupted" in str(e):
                raise QueryError(f"Query exceeded the {self.timeout_s:.0f}s time limit. Add filters or aggregate earlier.") from e
            if "not authorized" in str(e):
                raise QueryError("Blocked by read-only sandbox: only SELECT queries are permitted.") from e
            raise QueryError(str(e)) from e
        except sqlite3.DatabaseError as e:
            raise QueryError(str(e)) from e
        finally:
            self._sandbox.set_progress_handler(None, 0)
        cols = [d[0] for d in (cur.description or [])]
        return QueryResult(cols, rows[:cap], len(rows) > cap, (time.perf_counter() - t0) * 1000)

    # ------------------------------------------------------------- introspection
    def schema(self) -> dict[str, dict]:
        if self._schema_cache is not None:
            return self._schema_cache
        out: dict[str, dict] = {}
        tables = [r[0] for r in self._meta.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        for t in tables:
            cols = [{"name": r[1], "type": r[2] or "ANY", "nullable": not r[3], "pk": bool(r[5])}
                    for r in self._meta.execute(f'PRAGMA table_info("{t}")')]
            fks = [{"column": r[3], "references": f"{r[2]}.{r[4]}"}
                   for r in self._meta.execute(f'PRAGMA foreign_key_list("{t}")')]
            ddl = self._meta.execute("SELECT sql FROM sqlite_master WHERE name=?", (t,)).fetchone()[0] or ""
            comments = {}
            for line in ddl.splitlines():
                if "--" in line:
                    name = line.strip().split()[0] if line.strip() else ""
                    comments[name] = line.split("--", 1)[1].strip()
            for c in cols:
                if c["name"] in comments:
                    c["comment"] = comments[c["name"]]
            checks = [line.strip().rstrip(",") for line in ddl.splitlines() if "CHECK" in line]
            n = self._meta.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            out[t] = {"columns": cols, "foreign_keys": fks, "row_count": n, "constraints": checks}
        self._schema_cache = out
        return out

    def schema_overview(self) -> str:
        """Compact one-line-per-table summary for the system context."""
        lines = []
        for t, info in self.schema().items():
            cols = ", ".join(c["name"] + ("*" if c["pk"] else "") for c in info["columns"])
            fk = "; ".join(f"{f['column']}→{f['references']}" for f in info["foreign_keys"])
            lines.append(f"- {t} ({info['row_count']:,} rows): {cols}" + (f"  [FK {fk}]" if fk else ""))
        return "\n".join(lines)

    def describe(self, tables: list[str], sample_rows: int = 3) -> str:
        schema = self.schema()
        parts = []
        for t in tables:
            if t not in schema:
                close = [n for n in schema if t.lower().rstrip("s") in n.lower()]
                parts.append(f"Table '{t}' does not exist." + (f" Did you mean: {', '.join(close)}?" if close else ""))
                continue
            info = schema[t]
            col_lines = []
            for c in info["columns"]:
                flags = [c["type"]] + (["PK"] if c["pk"] else []) + ([] if c["nullable"] else ["NOT NULL"])
                col_lines.append(f"  {c['name']}: {' '.join(flags)}" + (f"  -- {c['comment']}" if c.get("comment") else ""))
            fk = "\n".join(f"  {f['column']} → {f['references']}" for f in info["foreign_keys"]) or "  (none)"
            sample = self._meta.execute(f'SELECT * FROM "{t}" LIMIT {int(sample_rows)}')
            res = QueryResult([d[0] for d in sample.description], sample.fetchall(), False, 0)
            parts.append(f"## {t} ({info['row_count']:,} rows)\nColumns:\n" + "\n".join(col_lines)
                         + f"\nForeign keys:\n{fk}"
                         + ("\nConstraints:\n  " + "\n  ".join(info["constraints"]) if info["constraints"] else "")
                         + f"\nSample rows:\n{res.as_table()}")
        return "\n\n".join(parts)

    def profile_column(self, table: str, column: str, top_k: int = 12) -> str:
        schema = self.schema()
        if table not in schema or column not in {c["name"] for c in schema[table]["columns"]}:
            raise QueryError(f"Unknown column {table}.{column}.")
        q = f'"{table}"."{column}"'
        total, nulls, distinct, lo, hi = self._meta.execute(
            f'SELECT COUNT(*), SUM({q} IS NULL), COUNT(DISTINCT {q}), MIN({q}), MAX({q}) FROM "{table}"').fetchone()
        lines = [f"{table}.{column}: {total:,} rows, {nulls or 0:,} NULL, {distinct:,} distinct, min={lo!r}, max={hi!r}"]
        if distinct <= 50 or top_k:
            top = self._meta.execute(
                f'SELECT {q}, COUNT(*) c FROM "{table}" GROUP BY 1 ORDER BY c DESC LIMIT ?', (top_k,)).fetchall()
            lines.append("Most frequent values: " + ", ".join(f"{v!r} ({c})" for v, c in top))
        return "\n".join(lines)

    def search_values(self, term: str, limit_per_column: int = 5) -> str:
        """Find which text columns contain a literal the user mentioned (value linking)."""
        hits = []
        for t, info in self.schema().items():
            for c in info["columns"]:
                if "CHAR" not in c["type"].upper() and "TEXT" not in c["type"].upper():
                    continue
                rows = self._meta.execute(
                    f'SELECT DISTINCT "{c["name"]}" FROM "{t}" WHERE "{c["name"]}" LIKE ? COLLATE NOCASE LIMIT ?',
                    (f"%{term}%", limit_per_column)).fetchall()
                if rows:
                    hits.append(f"{t}.{c['name']}: " + ", ".join(repr(r[0]) for r in rows))
        return "\n".join(hits) if hits else f"No text column contains '{term}'."

    # --------------------------------------------------------------- execution
    def validate(self, sql: str) -> dict:
        g = guard.check(sql)
        if not g.ok:
            return {"valid": False, "errors": g.errors, "warnings": g.warnings}
        try:
            plan = self._run(f"EXPLAIN QUERY PLAN {sql.strip().rstrip(';')}")
        except QueryError as e:
            return {"valid": False, "errors": [str(e)], "warnings": g.warnings}
        steps = [r[-1] for r in plan.rows]
        warnings = list(g.warnings)
        scans = [s for s in steps if s.startswith("SCAN ") and "USING" not in s]
        if scans:
            warnings.append("Full table scan(s): " + "; ".join(scans))
        return {"valid": True, "errors": [], "warnings": warnings, "plan": steps}

    def execute(self, sql: str, limit: int | None = None) -> QueryResult:
        g = guard.check(sql)
        if not g.ok:
            raise QueryError(" ".join(g.errors))
        return self._run(sql.strip().rstrip(";"), limit=limit)

    def close(self) -> None:
        self._meta.close()
        self._sandbox.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass
