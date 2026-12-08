"""Synthetic evaluation questions for the demo database.

Each case is a natural-language request labelled as clear or ambiguous. Ambiguous
cases carry the interpretation a simulated user will pick, and every case has a
reference SQL query whose result defines the right answer. Date placeholders
({prev_month_start}, ...) are filled in relative to "today" at evaluation time.

    python -m sqlagent.synth --out evals/questions.jsonl
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import random
from pathlib import Path

GROSS = "SUM(oi.quantity * oi.unit_price * (1 - o.discount_pct))"
OK_STATUS = "o.status NOT IN ('cancelled','pending')"


def date_params(today: dt.date) -> dict[str, str]:
    first_this_month = today.replace(day=1)
    prev_month_end = first_this_month
    prev_month_start = (first_this_month - dt.timedelta(days=1)).replace(day=1)
    q = (today.month - 1) // 3
    this_q_start = dt.date(today.year, 3 * q + 1, 1)
    prev_q_start = dt.date(today.year - 1, 10, 1) if q == 0 else dt.date(today.year, 3 * (q - 1) + 1, 1)
    return {
        "today": today.isoformat(),
        "prev_month_start": prev_month_start.isoformat(),
        "prev_month_end": prev_month_end.isoformat(),     # exclusive
        "year_start": dt.date(today.year, 1, 1).isoformat(),
        "prev_year": str(today.year - 1),
        "prev_q_start": prev_q_start.isoformat(),
        "prev_q_end": this_q_start.isoformat(),           # exclusive
    }


def fill(sql: str, today: dt.date) -> str:
    return sql.format(**date_params(today))


def _clear_cases(rng: random.Random) -> list[dict]:
    cases = []
    for country in rng.sample(["Germany", "Japan", "Brazil", "Canada", "India", "France"], 3):
        cases.append({"question": f"How many customers do we have in {country}?",
                      "reference_sql": f"SELECT COUNT(*) FROM customers WHERE country = '{country}'"})
    for status in ["cancelled", "refunded"]:
        cases.append({"question": f"How many orders were {status}?",
                      "reference_sql": f"SELECT COUNT(*) FROM orders WHERE status = '{status}'"})
    n = rng.choice([3, 5, 10])
    cases += [
        {"question": f"List the {n} most expensive products by list price.",
         "reference_sql": f"SELECT name, list_price FROM products ORDER BY list_price DESC LIMIT {n}", "ordered": True},
        {"question": "What is the total refunded amount for each refund reason?",
         "reference_sql": "SELECT reason, ROUND(SUM(amount), 2) FROM refunds GROUP BY reason"},
        {"question": "Which products are discontinued?",
         "reference_sql": "SELECT name FROM products WHERE is_discontinued = 1"},
        {"question": "How many customers are there in each sales region?",
         "reference_sql": "SELECT r.name, COUNT(*) FROM customers c JOIN regions r ON r.region_id = c.region_id GROUP BY r.name"},
        {"question": "How many orders were placed through the mobile channel in calendar year {prev_year}?",
         "reference_sql": "SELECT COUNT(*) FROM orders WHERE channel = 'mobile' AND strftime('%Y', order_date) = '{prev_year}'"},
        {"question": "What is the average order discount, as a percentage, for orders from enterprise customers?",
         "reference_sql": "SELECT ROUND(AVG(o.discount_pct) * 100, 2) FROM orders o JOIN customers c ON c.customer_id = o.customer_id WHERE c.segment = 'enterprise'"},
        {"question": "How much money did we collect by payment method?",
         "reference_sql": "SELECT method, ROUND(SUM(amount), 2) FROM payments GROUP BY method"},
    ]
    for c in cases:
        c.update(kind="clear", ambiguities=[], user_answers={})
    return cases


def _ambiguous_cases() -> list[dict]:
    return [
        {"question": "Show me our top 5 customers last month.",
         "ambiguities": ["ranking metric", "time window"],
         "user_answers": {"metric": ["revenue", "spend", "sales"], "window": ["calendar month", "previous month", "previous calendar"]},
         "intent": "Rank by gross revenue; last month means the previous calendar month.",
         "reference_sql": f"""SELECT c.customer_id, ROUND({GROSS}, 2) AS revenue
FROM orders o JOIN order_items oi ON oi.order_id = o.order_id JOIN customers c ON c.customer_id = o.customer_id
WHERE {OK_STATUS} AND o.order_date >= '{{prev_month_start}}' AND o.order_date < '{{prev_month_end}}'
GROUP BY c.customer_id ORDER BY revenue DESC LIMIT 5""", "ordered": True},
        {"question": "What was our revenue last quarter?",
         "ambiguities": ["gross vs net"],
         "user_answers": {"money": ["net", "after refunds", "minus refunds"], "window": ["calendar quarter", "previous quarter"]},
         "intent": "Net revenue (gross minus refunds) for the previous calendar quarter, by order date.",
         "reference_sql": f"""WITH g AS (SELECT o.order_id, {GROSS} AS gross FROM orders o JOIN order_items oi ON oi.order_id = o.order_id
  WHERE {OK_STATUS} AND o.order_date >= '{{prev_q_start}}' AND o.order_date < '{{prev_q_end}}' GROUP BY o.order_id),
r AS (SELECT order_id, SUM(amount) AS refunded FROM refunds GROUP BY order_id)
SELECT ROUND(SUM(g.gross) - COALESCE(SUM(r.refunded), 0), 2) FROM g LEFT JOIN r ON r.order_id = g.order_id"""},
        {"question": "How many active customers do we have?",
         "ambiguities": ["active definition"],
         "user_answers": {"active": ["open account", "is_active", "account", "not closed"]},
         "intent": "Customers whose account is open (is_active = 1).",
         "reference_sql": "SELECT COUNT(*) FROM customers WHERE is_active = 1"},
        {"question": "What's our best selling product this year?",
         "ambiguities": ["ranking metric"],
         "user_answers": {"metric": ["units", "quantity", "items sold"]},
         "intent": "Most units sold since January 1 this year, excluding cancelled and pending orders.",
         "reference_sql": f"""SELECT p.name, SUM(oi.quantity) AS units FROM order_items oi JOIN orders o ON o.order_id = oi.order_id
JOIN products p ON p.product_id = oi.product_id WHERE {OK_STATUS} AND o.order_date >= '{{year_start}}'
GROUP BY p.product_id ORDER BY units DESC LIMIT 1"""},
        {"question": "Which category brings in the most money?",
         "ambiguities": ["category level"],
         "user_answers": {"grain": ["top-level", "top level", "parent", "department", "electronics"]},
         "intent": "Top-level category (Electronics/Home/Office) by gross revenue, all time.",
         "reference_sql": f"""SELECT parent.name, ROUND({GROSS}, 2) AS revenue FROM order_items oi JOIN orders o ON o.order_id = oi.order_id
JOIN products p ON p.product_id = oi.product_id JOIN categories child ON child.category_id = p.category_id
JOIN categories parent ON parent.category_id = child.parent_id WHERE {OK_STATUS}
GROUP BY parent.category_id ORDER BY revenue DESC LIMIT 1"""},
        {"question": "Who are our biggest customers?",
         "ambiguities": ["ranking metric", "limit"],
         "user_answers": {"metric": ["number of orders", "order count", "orders"], "limit": ["10", "top 10", "ten"]},
         "intent": "Top 10 customers by number of non-cancelled orders.",
         "reference_sql": """SELECT o.customer_id, COUNT(*) AS n FROM orders o WHERE o.status <> 'cancelled'
GROUP BY o.customer_id ORDER BY n DESC, o.customer_id LIMIT 10"""},
    ]


def generate(seed: int = 11) -> list[dict]:
    rng = random.Random(seed)
    cases = _clear_cases(rng) + [{**c, "kind": "ambiguous"} for c in _ambiguous_cases()]
    for i, c in enumerate(cases, 1):
        c["id"] = f"q{i:02d}"
        c.setdefault("ordered", False)
        c.setdefault("intent", "")
    return cases


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="evals/questions.jsonl")
    args = ap.parse_args()
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    cases = generate()
    out.write_text("\n".join(json.dumps(c) for c in cases) + "\n")
    print(f"Wrote {len(cases)} cases to {out} "
          f"({sum(c['kind'] == 'clear' for c in cases)} clear, {sum(c['kind'] == 'ambiguous' for c in cases)} ambiguous)")


if __name__ == "__main__":
    main()
