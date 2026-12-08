import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sqlagent import guard, tools as T
from sqlagent.agent import SQLAgent
from sqlagent.db import Database, QueryError
from sqlagent.evaluate import results_match, simulated_user
from sqlagent.seed import build
from sqlagent.synth import date_params, fill, generate

from fakes import FakeClient, response, text, tool

ROOT = Path(__file__).resolve().parents[1]
TODAY = dt.date(2026, 12, 8)
TMP = Path(tempfile.mkdtemp())
DB_PATH = build(TMP / "test.db", today=TODAY)
GLOSSARY = T.load_glossary(ROOT / "glossary.json")


def no_ask(c):
    raise AssertionError(f"agent asked unexpectedly: {c.question}")


class GuardTests(unittest.TestCase):
    def test_allows_select_and_cte(self):
        self.assertTrue(guard.check("SELECT 1").ok)
        self.assertTrue(guard.check("with x as (select 1) select * from x;").ok)

    def test_blocks_writes_and_ddl(self):
        for sql in ["DELETE FROM orders", "DROP TABLE orders", "UPDATE orders SET status='x'",
                    "PRAGMA table_info(orders)", "ATTACH 'x.db' AS x", "INSERT INTO regions VALUES (9,'x')"]:
            self.assertFalse(guard.check(sql).ok, sql)

    def test_blocks_stacked_statements(self):
        self.assertFalse(guard.check("SELECT 1; DROP TABLE orders").ok)

    def test_keywords_inside_strings_and_comments_are_ignored(self):
        self.assertTrue(guard.check("SELECT 'drop table; delete' AS note -- update this\n").ok)
        self.assertTrue(guard.check("SELECT reason FROM refunds WHERE reason = 'changed_mind'").ok)

    def test_warnings(self):
        self.assertTrue(guard.check("SELECT * FROM orders").warnings)
        self.assertTrue(guard.check("SELECT 1 FROM a WHERE x NOT IN (SELECT y FROM b)").warnings)


class DatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db = Database(DB_PATH, timeout_s=1.0)

    def test_schema_and_overview(self):
        s = self.db.schema()
        self.assertEqual(set(s), {"regions", "customers", "categories", "products", "orders",
                                  "order_items", "payments", "refunds"})
        self.assertIn("order_id→orders.order_id", self.db.schema_overview())

    def test_describe_includes_comments_constraints_samples(self):
        d = self.db.describe(["orders"])
        self.assertIn("ISO timestamp the order was placed", d)
        self.assertIn("CHECK (status IN", d)
        self.assertIn("Sample rows", d)

    def test_describe_unknown_table_suggests(self):
        out = self.db.describe(["order"])
        self.assertIn("does not exist", out)
        self.assertIn("orders", out.split("Did you mean:")[1])

    def test_profile_and_search(self):
        p = self.db.profile_column("orders", "status")
        self.assertIn("'delivered'", p)
        self.assertIn("customers.country: 'Germany'", self.db.search_values("germ"))
        with self.assertRaises(QueryError):
            self.db.profile_column("orders", "nope")

    def test_authorizer_blocks_writes_even_without_guard(self):
        with self.assertRaises(QueryError):
            self.db._run("DELETE FROM regions")
        with self.assertRaises(QueryError):
            self.db._run("PRAGMA writable_schema = 1")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM regions").rows[0][0], 4)

    def test_connection_is_read_only(self):
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        with self.assertRaises(sqlite3.OperationalError):
            con.execute("DELETE FROM regions")
        con.close()

    def test_timeout(self):
        slow = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) SELECT COUNT(*) FROM c"
        with self.assertRaisesRegex(QueryError, "time limit"):
            self.db.execute(slow)

    def test_row_cap(self):
        r = self.db.execute("SELECT order_id FROM orders", limit=10)
        self.assertEqual(len(r.rows), 10)
        self.assertTrue(r.truncated)
        self.assertIn("10 of 10+ rows", r.as_table(max_rows=10))

    def test_validate(self):
        ok = self.db.validate("SELECT customer_id FROM orders WHERE customer_id = 3")
        self.assertTrue(ok["valid"])
        self.assertTrue(ok["plan"])
        bad = self.db.validate("SELECT nope FROM orders")
        self.assertFalse(bad["valid"])
        self.assertIn("no such column", bad["errors"][0])
        self.assertFalse(self.db.validate("DELETE FROM orders")["valid"])


class ToolTests(unittest.TestCase):
    def ctx(self, ask=no_ask, memory=None):
        return T.ToolContext(db=Database(DB_PATH), glossary=GLOSSARY, ask=ask, memory=memory or T.Memory(None))

    def test_tool_schemas_are_strict(self):
        def check(schema):
            if schema.get("type") == "object":
                self.assertFalse(schema["additionalProperties"])
                self.assertEqual(set(schema["required"]), set(schema["properties"]))
                for p in schema["properties"].values():
                    check(p.get("items", p))
        for t in T.TOOLS:
            check(t["input_schema"])

    def test_glossary_alias(self):
        out, err = T.execute("lookup_glossary", {"term": "GMV"}, self.ctx())
        self.assertFalse(err)
        self.assertEqual(json.loads(out)["term"], "gross revenue")
        out, _ = T.execute("lookup_glossary", {"term": "churn"}, self.ctx())
        self.assertIn("not defined", out)

    def test_submit_requires_verified_sql(self):
        c = self.ctx()
        args = {"sql": "SELECT COUNT(*) FROM orders", "summary": "s", "interpretation": "i",
                "assumptions": [], "confidence": "high"}
        out, err = T.execute("submit_answer", args, c)
        self.assertTrue(err)
        T.execute("run_query", {"sql": "select count(*)  from orders;", "purpose": "verify"}, c)
        out, err = T.execute("submit_answer", args, c)
        self.assertFalse(err)
        self.assertEqual(c.final["sql"], args["sql"])

    def test_sql_errors_are_tool_errors(self):
        out, err = T.execute("run_query", {"sql": "DROP TABLE orders", "purpose": "explore"}, self.ctx())
        self.assertTrue(err)
        out, err = T.execute("run_query", {"sql": "SELECT x FROM nowhere", "purpose": "explore"}, self.ctx())
        self.assertTrue(err)
        self.assertIn("no such table", out)

    def test_ask_user_and_memory(self):
        path = TMP / "prefs.json"
        mem = T.Memory(path)
        c = self.ctx(ask=lambda q: T.Answer("By revenue", remember=True), memory=mem)
        out, err = T.execute("ask_user", {
            "question": "Rank by?", "ambiguity": "Ranking metric", "why_it_matters": "x",
            "options": [{"label": "By orders", "interpretation": "count of orders"},
                        {"label": "By revenue", "interpretation": "gross revenue"}]}, c)
        self.assertIn("gross revenue", out)
        self.assertEqual(json.loads(path.read_text()), {"ranking metric": "gross revenue"})
        self.assertIn("ranking metric: gross revenue", T.Memory(path).render())
        self.assertEqual(c.clarifications[0]["answer"], "gross revenue")

    def test_ask_user_free_text(self):
        c = self.ctx(ask=lambda q: T.Answer("only Europe please"))
        out, _ = T.execute("ask_user", {"question": "q", "ambiguity": "a", "why_it_matters": "w",
                                        "options": [{"label": "A", "interpretation": "a"}]}, c)
        self.assertIn("only Europe please", out)


SQL_COUNT = "SELECT COUNT(*) AS cancelled_orders FROM orders WHERE status = 'cancelled'"


class AgentLoopTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(DB_PATH)

    def assert_valid_transcript(self, messages):
        """Roles alternate, and every tool_use is answered in the very next user message."""
        roles = [m["role"] for m in messages]
        self.assertEqual(roles[0], "user")
        for a, b in zip(roles, roles[1:]):
            self.assertNotEqual(a, b)
        for i, m in enumerate(messages):
            if m["role"] == "assistant":
                ids = {b.id for b in m["content"] if b.type == "tool_use"}
                if ids and i + 1 < len(messages):
                    nxt = messages[i + 1]["content"]
                    got = {b["tool_use_id"] for b in nxt if isinstance(b, dict) and b.get("type") == "tool_result"}
                    self.assertEqual(ids, got)

    def test_clear_request_no_clarification(self):
        client = FakeClient([
            response(tool("describe_tables", tables=["orders"]), tool("profile_column", table="orders", column="status")),
            response(tool("validate_sql", sql=SQL_COUNT)),
            response(tool("run_query", sql=SQL_COUNT, purpose="verify")),
            response(tool("submit_answer", sql=SQL_COUNT, summary="131 orders were cancelled.",
                          interpretation="count of status=cancelled", assumptions=[], confidence="high")),
        ])
        events = []
        agent = SQLAgent(self.db, ask=no_ask, glossary=GLOSSARY, client=client, today=TODAY,
                         on_event=lambda k, d: events.append(k))
        turn = agent.ask_question("How many orders were cancelled?")
        self.assertIsNone(turn.error)
        self.assertEqual(turn.final["sql"], SQL_COUNT)
        self.assertEqual(turn.steps, 4)
        self.assertEqual(turn.usage["input_tokens"], 400)
        self.assertIn("query", events)
        self.assert_valid_transcript(agent.messages)
        # parallel tool calls answered together in one user message
        self.assertEqual(len(client.requests[1]["messages"][-1]["content"]), 2)

    def test_request_shape(self):
        client = FakeClient([response(tool("run_query", sql=SQL_COUNT, purpose="verify")),
                             response(tool("submit_answer", sql=SQL_COUNT, summary="s", interpretation="i",
                                           assumptions=[], confidence="high"))])
        SQLAgent(self.db, ask=no_ask, client=client, today=TODAY).ask_question("q")
        req = client.requests[0]
        self.assertEqual(req["model"], "claude-opus-5-5")
        self.assertEqual(req["thinking"], {"type": "adaptive"})
        self.assertEqual(req["output_config"], {"effort": "high"})
        self.assertNotIn("tool_choice", req)
        self.assertTrue(all(t["strict"] for t in req["tools"]))
        self.assertEqual(req["fallbacks"], "default")
        # Volatile context (date, prefs) stays out of the cached system prompt
        self.assertNotIn("2026-12-08", json.dumps(req["system"]))
        self.assertIn("Today is 2026-12-08 (Tuesday)", req["messages"][0]["content"][0]["text"])
        # System prompt is byte-identical across requests (cache friendly)
        self.assertEqual(client.requests[0]["system"], client.requests[1]["system"])

    def test_ambiguous_request_clarifies_then_answers(self):
        sql = "SELECT customer_id, COUNT(*) AS n FROM orders GROUP BY 1 ORDER BY n DESC LIMIT 5"
        asked = []

        def ask(c):
            asked.append(c)
            return T.Answer("By number of orders")

        def after_answer(req):
            last = req["messages"][-1]["content"][-1]
            assert "User answered: count distinct orders" in last["content"], last
            return response(text("Ranking by order count."), tool("run_query", sql=sql, purpose="verify"))

        client = FakeClient([
            response(tool("lookup_glossary", term="top customers")),
            response(tool("ask_user", question="Top by what?", ambiguity="ranking metric",
                          why_it_matters="Different customers come out on top.",
                          options=[{"label": "By revenue", "interpretation": "gross revenue"},
                                   {"label": "By number of orders", "interpretation": "count distinct orders"}])),
            after_answer,
            response(tool("submit_answer", sql=sql, summary="Top 5 by orders.", interpretation="order count",
                          assumptions=["all time"], confidence="medium")),
        ])
        agent = SQLAgent(self.db, ask=ask, client=client, today=TODAY)
        turn = agent.ask_question("Show me our top 5 customers")
        self.assertEqual(len(asked), 1)
        self.assertEqual(turn.final["clarifications"][0]["answer"], "count distinct orders")
        self.assert_valid_transcript(agent.messages)

    def test_follow_up_keeps_context(self):
        client = FakeClient([
            response(tool("run_query", sql=SQL_COUNT, purpose="verify")),
            response(tool("submit_answer", sql=SQL_COUNT, summary="s", interpretation="i", assumptions=[], confidence="high")),
            response(tool("run_query", sql="SELECT 1", purpose="verify")),
            response(tool("submit_answer", sql="SELECT 1", summary="s", interpretation="i", assumptions=[], confidence="high")),
        ])
        agent = SQLAgent(self.db, ask=no_ask, client=client, today=TODAY)
        agent.ask_question("How many cancelled?")
        agent.ask_question("And refunded?")
        msgs = client.requests[2]["messages"]
        self.assert_valid_transcript(msgs)
        last = msgs[-1]["content"]
        self.assertEqual(last[0]["type"], "tool_result")       # submit result from turn 1
        self.assertIn("And refunded?", last[-1]["text"])         # new question in the same user message
        agent.reset()
        self.assertEqual(agent.messages, [])

    def test_nudges_when_model_stops_without_submitting(self):
        client = FakeClient([
            response(text("I think it's 131.")),
            response(tool("run_query", sql=SQL_COUNT, purpose="verify")),
            response(tool("submit_answer", sql=SQL_COUNT, summary="s", interpretation="i", assumptions=[], confidence="high")),
        ])
        agent = SQLAgent(self.db, ask=no_ask, client=client, today=TODAY)
        turn = agent.ask_question("q")
        self.assertIsNotNone(turn.final)
        self.assertIn("Continue", client.requests[1]["messages"][-1]["content"][-1]["text"])
        self.assert_valid_transcript(agent.messages)

    def test_submit_without_verification_is_bounced(self):
        client = FakeClient([
            response(tool("submit_answer", sql=SQL_COUNT, summary="s", interpretation="i", assumptions=[], confidence="high")),
            response(tool("run_query", sql=SQL_COUNT, purpose="verify")),
            response(tool("submit_answer", sql=SQL_COUNT, summary="s", interpretation="i", assumptions=[], confidence="high")),
        ])
        agent = SQLAgent(self.db, ask=no_ask, client=client, today=TODAY)
        turn = agent.ask_question("q")
        self.assertEqual(turn.steps, 3)
        bounced = client.requests[1]["messages"][-1]["content"][0]
        self.assertTrue(bounced["is_error"])

    def test_refusal_max_tokens_and_step_budget(self):
        agent = SQLAgent(self.db, ask=no_ask, client=FakeClient([response(stop_reason="refusal")]), today=TODAY)
        self.assertIn("declined", agent.ask_question("q").error)
        agent = SQLAgent(self.db, ask=no_ask, client=FakeClient([response(stop_reason="max_tokens")]), today=TODAY)
        self.assertIn("max_tokens", agent.ask_question("q").error)
        loop = [response(tool("profile_column", table="orders", column="status")) for _ in range(3)]
        agent = SQLAgent(self.db, ask=no_ask, client=FakeClient(loop), today=TODAY, max_steps=3)
        turn = agent.ask_question("q")
        self.assertIsNone(turn.final)
        self.assertIn("3 steps", turn.error)

    def test_saved_preferences_are_sent(self):
        mem = T.Memory(None)
        mem.remember("time window", "previous calendar month")
        client = FakeClient([response(stop_reason="refusal")])
        SQLAgent(self.db, ask=no_ask, client=client, memory=mem, today=TODAY).ask_question("q")
        self.assertIn("time window: previous calendar month", client.requests[0]["messages"][0]["content"][0]["text"])


class SyntheticDataTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(DB_PATH)

    def test_seed_is_deterministic_and_realistic(self):
        other = build(TMP / "again.db", today=TODAY)
        a = self.db.execute("SELECT COUNT(*), SUM(quantity*unit_price) FROM order_items").rows
        b = Database(other).execute("SELECT COUNT(*), SUM(quantity*unit_price) FROM order_items").rows
        self.assertEqual(a, b)
        statuses = {r[0] for r in self.db.execute("SELECT DISTINCT status FROM orders").rows}
        self.assertEqual(statuses, {"pending", "paid", "shipped", "delivered", "cancelled", "refunded"})
        future = self.db.execute(f"SELECT COUNT(*) FROM orders WHERE date(order_date) > '{TODAY}'").rows[0][0]
        self.assertEqual(future, 0)
        orphan = self.db.execute("SELECT COUNT(*) FROM order_items oi LEFT JOIN orders o ON o.order_id = oi.order_id "
                                 "WHERE o.order_id IS NULL").rows[0][0]
        self.assertEqual(orphan, 0)

    def test_rankings_differ_so_ambiguity_is_real(self):
        by_rev = self.db.execute("SELECT o.customer_id FROM orders o JOIN order_items oi ON oi.order_id=o.order_id "
                                 "GROUP BY 1 ORDER BY SUM(oi.quantity*oi.unit_price) DESC LIMIT 5").rows
        by_cnt = self.db.execute("SELECT customer_id FROM orders GROUP BY 1 ORDER BY COUNT(*) DESC, 1 LIMIT 5").rows
        self.assertNotEqual(by_rev, by_cnt)

    def test_question_set(self):
        cases = generate()
        self.assertEqual(len({c["id"] for c in cases}), len(cases))
        self.assertGreaterEqual(sum(c["kind"] == "ambiguous" for c in cases), 5)
        for c in cases:
            r = self.db.execute(fill(c["reference_sql"], TODAY), limit=1000)
            self.assertTrue(r.rows, c["id"])
            if c["kind"] == "ambiguous":
                self.assertTrue(c["user_answers"] and c["intent"], c["id"])

    def test_date_params(self):
        p = date_params(dt.date(2026, 1, 15))
        self.assertEqual((p["prev_month_start"], p["prev_month_end"]), ("2025-12-01", "2026-01-01"))
        self.assertEqual((p["prev_q_start"], p["prev_q_end"]), ("2025-10-01", "2026-01-01"))
        p = date_params(TODAY)
        self.assertEqual((p["prev_month_start"], p["prev_q_start"], p["prev_q_end"]),
                         ("2026-11-01", "2026-07-01", "2026-10-01"))

    def test_results_match(self):
        ref = "SELECT status, COUNT(*) FROM orders GROUP BY status"
        self.assertTrue(results_match(self.db, "SELECT COUNT(*) AS n, status AS s, 1 AS extra FROM orders GROUP BY status ORDER BY n", ref, False))
        self.assertFalse(results_match(self.db, "SELECT status, COUNT(*) FROM orders WHERE status<>'paid' GROUP BY status", ref, False))
        self.assertFalse(results_match(self.db, "SELECT nope", ref, False))
        ordered = "SELECT name FROM products ORDER BY list_price DESC LIMIT 3"
        self.assertTrue(results_match(self.db, ordered, ordered, True))
        self.assertFalse(results_match(self.db, "SELECT name FROM products ORDER BY list_price ASC LIMIT 3", ordered, True))

    def test_simulated_user(self):
        case = next(c for c in generate() if c["question"].startswith("How many active"))
        ask = simulated_user(case)
        c = T.Clarification("Which active?", "active definition", "x",
                            [{"label": "Ordered recently", "interpretation": "has a non-cancelled order"},
                             {"label": "Open account", "interpretation": "is_active = 1"}])
        self.assertEqual(ask(c).choice, "Open account")
        c.options = [{"label": "Foo", "interpretation": "bar"}]
        self.assertEqual(ask(c).choice, case["intent"])


class CLITests(unittest.TestCase):
    def test_terminal_clarification_input(self):
        from sqlagent.cli import ask_in_terminal
        c = T.Clarification("q", "a", "w", [{"label": "A", "interpretation": "a"}, {"label": "B", "interpretation": "b"}])
        with mock.patch("builtins.input", side_effect=["", "2!"]), mock.patch("builtins.print"):
            self.assertEqual(ask_in_terminal(c), T.Answer("B", True))
        with mock.patch("builtins.input", side_effect=["last 30 days"]), mock.patch("builtins.print"):
            self.assertEqual(ask_in_terminal(c), T.Answer("last 30 days", False))

    def test_one_shot_question_end_to_end(self):
        from sqlagent import cli
        client = FakeClient([
            response(tool("run_query", sql=SQL_COUNT, purpose="verify")),
            response(tool("submit_answer", sql=SQL_COUNT, summary="Cancelled orders counted.",
                          interpretation="status = cancelled", assumptions=["all time"], confidence="high")),
        ])
        real = cli.SQLAgent
        out = []
        with mock.patch.object(cli, "SQLAgent", lambda *a, **k: real(*a, client=client, **k)), \
             mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            cli.main(["--db", str(DB_PATH), "--glossary", str(ROOT / "glossary.json"),
                      "--memory", str(TMP / "m.json"), "-q", "How many cancelled orders?"])
        joined = "\n".join(out)
        self.assertIn("Cancelled orders counted.", joined)
        self.assertIn("cancelled_orders", joined)
        self.assertIn("all time", joined)

    def test_interactive_commands(self):
        from sqlagent import cli
        real = cli.SQLAgent
        out = []
        with mock.patch.object(cli, "SQLAgent", lambda *a, **k: real(*a, client=FakeClient([]), **k)), \
             mock.patch("builtins.input", side_effect=[":help", ":schema", ":prefs", ":run", ":reset", ":quit"]), \
             mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a)))):
            cli.main(["--db", str(DB_PATH), "--memory", str(TMP / "m2.json")])
        joined = "\n".join(out)
        for s in ["Commands:", "order_items", "(none yet)", "No query yet.", "Conversation reset."]:
            self.assertIn(s, joined)


if __name__ == "__main__":
    unittest.main()
