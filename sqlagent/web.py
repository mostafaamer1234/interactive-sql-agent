"""Local web server for the browser UI, and the static-site build.

    python -m sqlagent.web                 # serve the UI + API on http://127.0.0.1:8765
    python -m sqlagent.web --build-site    # refresh docs/assets (config, demo database)

API (NDJSON streaming, one JSON object per line):
  GET  /api/info                      schema, model, saved preferences
  POST /api/ask      {question, session}  -> stream of events
  POST /api/answer   {id, choice, remember}  resolves a pending clarification
  POST /api/reset    {session}
  POST /api/forget                    clear saved preferences
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import queue
import shutil
import sqlite3
import threading
import uuid
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import agent as A, llm, tools as T
from .db import Database, QueryError

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "docs"


# ---------------------------------------------------------------- site build
def build_site(db_path: Path, glossary_path: Path, site: Path = SITE) -> dict:
    """Export everything the in-browser engine needs, from the same sources the CLI uses."""
    assets = site / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    if not db_path.exists():
        from .seed import build
        build(db_path)
    shutil.copyfile(db_path, assets / "demo.db")
    con = sqlite3.connect(db_path)
    as_of = con.execute("SELECT MAX(date(order_date)) FROM orders").fetchone()[0]
    con.close()
    config = {
        "system_prompt": A.SYSTEM_PROMPT,
        "tools": T.TOOLS,
        "glossary": T.load_glossary(glossary_path),
        "model": llm.DEFAULT_MODEL,
        "effort": "high",
        "max_steps": 30,
        "data_as_of": as_of,
        "suggestions": [
            "Show me our top 5 customers last month",
            "How many orders were cancelled?",
            "What was our revenue last quarter?",
            "Which category brings in the most money?",
            "How many active customers do we have?",
            "Average order value by sales region this year",
        ],
    }
    (assets / "config.json").write_text(json.dumps(config, indent=1))
    return config


# -------------------------------------------------------------- serialization
def _result_payload(res, max_rows: int) -> dict:
    return {"columns": res.columns, "rows": [list(r) for r in res.rows[:max_rows]],
            "row_count": len(res.rows), "truncated": res.truncated or len(res.rows) > max_rows,
            "elapsed_ms": round(res.elapsed_ms, 1)}


def schema_payload(db: Database) -> list[dict]:
    out = []
    for name, info in db.schema().items():
        fks = {f["column"]: f["references"] for f in info["foreign_keys"]}
        out.append({"name": name, "row_count": info["row_count"],
                    "columns": [{"name": c["name"], "type": c["type"], "pk": c["pk"],
                                 "fk": fks.get(c["name"]), "comment": c.get("comment")}
                                for c in info["columns"]]})
    return out


# --------------------------------------------------------------------- server
class Session:
    def __init__(self, app: "App"):
        self.lock = threading.Lock()
        self.stream: queue.Queue | None = None
        self.agent = A.SQLAgent(app.db, ask=self._ask, glossary=app.glossary, memory=app.memory,
                                model=app.model, effort=app.effort, on_event=self._event,
                                client=app.client)
        self.app = app

    def _emit(self, kind: str, **data) -> None:
        if self.stream is not None:
            self.stream.put({"type": kind, **data})

    def _event(self, kind: str, data: dict) -> None:
        if kind == "tool":
            self._emit("tool", name=data["name"], input=data["input"])
        elif kind == "note":
            self._emit("note", text=data["text"])
        elif kind == "query":
            self._emit("query", sql=data["sql"], **_result_payload(data["result"], 10))

    def _ask(self, c: T.Clarification) -> T.Answer:
        cid = uuid.uuid4().hex
        waiter = {"event": threading.Event(), "answer": None}
        self.app.pending[cid] = waiter
        self._emit("clarify", id=cid, question=c.question, ambiguity=c.ambiguity,
                   why=c.why_it_matters, options=c.options)
        waiter["event"].wait(timeout=60 * 30)
        self.app.pending.pop(cid, None)
        return waiter["answer"] or T.Answer("Use your best judgement and state the assumption.")

    def run(self, question: str, stream: queue.Queue) -> None:
        with self.lock:
            self.stream = stream
            try:
                turn = self.agent.ask_question(question)
                if turn.final:
                    final = dict(turn.final)
                    try:
                        final.update(_result_payload(self.app.db.execute(final["sql"], limit=500), 500))
                    except QueryError as e:
                        final["result_error"] = str(e)
                    self._emit("final", answer=final, steps=turn.steps, usage=turn.usage)
                else:
                    self._emit("error", message=turn.error or "No answer.", steps=turn.steps)
            except Exception as e:  # API/auth errors reach the UI instead of killing the thread
                self._emit("error", message=f"{type(e).__name__}: {e}")
            finally:
                stream.put(None)
                self.stream = None


class App:
    def __init__(self, db: Database, glossary: dict, memory: T.Memory, model: str, effort: str, client=None):
        self.db, self.glossary, self.memory = db, glossary, memory
        self.model, self.effort = model, effort
        self.client = client if client is not None else llm.make_client()
        self.sessions: dict[str, Session] = {}
        self.pending: dict[str, dict] = {}

    def session(self, sid: str) -> Session:
        if sid not in self.sessions:
            self.sessions[sid] = Session(self)
        return self.sessions[sid]


def make_handler(app: App, site: Path):
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(site), **k)

        def log_message(self, fmt, *args):  # quiet
            pass

        def _cors(self):
            origin = self.headers.get("Origin", "")
            if origin.startswith(("http://127.0.0.1", "http://localhost")) or origin.endswith(".github.io"):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Private-Network", "true")

        def _json(self, obj, status=HTTPStatus.OK):
            body = json.dumps(obj).encode()
            self.send_response(status)
            self._cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def do_OPTIONS(self):
            self.send_response(HTTPStatus.NO_CONTENT)
            self._cors()
            self.end_headers()

        def do_GET(self):
            if self.path == "/api/info":
                return self._json({"engine": "local", "model": app.model, "database": app.db.path.name,
                                   "schema": schema_payload(app.db), "preferences": app.memory.prefs,
                                   "today": dt.date.today().isoformat()})
            if self.path.startswith("/api/"):
                return self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            return super().do_GET()

        def do_POST(self):
            try:
                body = self._body()
            except json.JSONDecodeError:
                return self._json({"error": "invalid JSON"}, HTTPStatus.BAD_REQUEST)
            if self.path == "/api/ask":
                q = (body.get("question") or "").strip()
                if not q:
                    return self._json({"error": "empty question"}, HTTPStatus.BAD_REQUEST)
                stream: queue.Queue = queue.Queue()
                threading.Thread(target=app.session(body.get("session") or "default").run,
                                 args=(q, stream), daemon=True).start()
                self.send_response(HTTPStatus.OK)
                self._cors()
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                while (item := stream.get()) is not None:
                    try:
                        self.wfile.write((json.dumps(item, default=str) + "\n").encode())
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        break
                return
            if self.path == "/api/answer":
                waiter = app.pending.get(body.get("id", ""))
                if not waiter:
                    return self._json({"error": "no pending question with that id"}, HTTPStatus.NOT_FOUND)
                waiter["answer"] = T.Answer(str(body.get("choice", "")), bool(body.get("remember")))
                waiter["event"].set()
                return self._json({"ok": True})
            if self.path == "/api/reset":
                app.sessions.pop(body.get("session") or "default", None)
                return self._json({"ok": True})
            if self.path == "/api/forget":
                app.memory.prefs.clear()
                if app.memory.path and app.memory.path.exists():
                    app.memory.path.unlink()
                return self._json({"ok": True})
            return self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    return Handler


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Serve the web UI for the SQL agent.")
    ap.add_argument("--db", default="demo.db")
    ap.add_argument("--glossary", default="glossary.json")
    ap.add_argument("--memory", default=".sqlagent_prefs.json")
    ap.add_argument("--model", default=A.MODEL)
    ap.add_argument("--effort", default="high", choices=["low", "medium", "high", "xhigh", "max"])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--build-site", action="store_true", help="refresh docs/assets and exit")
    args = ap.parse_args(argv)

    if args.build_site:
        cfg = build_site(Path(args.db), Path(args.glossary))
        print(f"Wrote {SITE / 'assets'} (data as of {cfg['data_as_of']}).")
        return
    if not Path(args.db).exists():
        from .seed import build
        build(args.db)
    app = App(Database(args.db), T.load_glossary(args.glossary), T.Memory(args.memory), args.model, args.effort)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(app, SITE))
    print(f"SQL agent UI on http://{args.host}:{args.port}  (Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
