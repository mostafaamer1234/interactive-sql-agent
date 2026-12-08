"""Static SQL safety checks. The database layer adds a SQLite authorizer and a
read-only connection on top, so this is the first of three layers, not the only one."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

FORBIDDEN = {
    "INSERT", "UPDATE", "DELETE", "REPLACE", "UPSERT", "MERGE", "DROP", "CREATE", "ALTER",
    "TRUNCATE", "ATTACH", "DETACH", "PRAGMA", "VACUUM", "REINDEX", "ANALYZE", "GRANT", "REVOKE",
    "BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE", "LOAD_EXTENSION",
}
_STRING_OR_COMMENT = re.compile(r"""('([^']|'')*')|("([^"]|"")*")|(--[^\n]*)|(/\*.*?\*/)""", re.S)


@dataclass
class GuardResult:
    ok: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _strip(sql: str) -> str:
    """Blank out string literals and comments so keyword checks can't be fooled."""
    def repl(m: re.Match) -> str:
        text = m.group(0)
        if text.startswith('"'):
            return text  # quoted identifier: keep, it is a name not data
        return " "
    return _STRING_OR_COMMENT.sub(repl, sql)


def check(sql: str) -> GuardResult:
    res = GuardResult(ok=True)
    if not sql or not sql.strip():
        return GuardResult(False, ["Empty query."])
    bare = _strip(sql).strip().rstrip(";").strip()
    if ";" in bare:
        res.errors.append("Only a single statement is allowed.")
    first = re.match(r"\s*(\w+)", bare)
    if not first or first.group(1).upper() not in {"SELECT", "WITH"}:
        res.errors.append("Query must start with SELECT or WITH.")
    words = {w.upper() for w in re.findall(r"[A-Za-z_]+", bare)}
    bad = sorted(words & FORBIDDEN)
    if bad:
        res.errors.append(f"Forbidden keyword(s): {', '.join(bad)}.")
    upper = bare.upper()
    if re.search(r"SELECT\s+\*", upper):
        res.warnings.append("SELECT * returns every column; list the columns the user needs.")
    if " JOIN " in f" {upper} " and " ON " not in upper and " USING" not in upper:
        res.warnings.append("JOIN without ON/USING may produce a cartesian product.")
    if re.search(r"\bNOT\s+IN\s*\(\s*SELECT", upper):
        res.warnings.append("NOT IN (subquery) returns no rows if the subquery yields NULL; prefer NOT EXISTS.")
    res.ok = not res.errors
    return res
