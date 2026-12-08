"""Builds a realistic demo e-commerce SQLite database.

The data is deliberately full of the traps that make natural-language questions
ambiguous: gross vs. net revenue, cancelled and refunded orders, several date
columns, customer segments, regions, and a product hierarchy.

    python -m sqlagent.seed --path demo.db
"""
from __future__ import annotations

import argparse
import datetime as dt
import random
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE regions (
    region_id   INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE
);
CREATE TABLE customers (
    customer_id INTEGER PRIMARY KEY,
    first_name  TEXT NOT NULL,
    last_name   TEXT NOT NULL,
    email       TEXT NOT NULL UNIQUE,
    company     TEXT,
    segment     TEXT NOT NULL CHECK (segment IN ('consumer','smb','enterprise')),
    country     TEXT NOT NULL,
    region_id   INTEGER NOT NULL REFERENCES regions(region_id),
    signup_date TEXT NOT NULL,            -- ISO date
    is_active   INTEGER NOT NULL DEFAULT 1 -- 0 = account closed
);
CREATE TABLE categories (
    category_id INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    parent_id   INTEGER REFERENCES categories(category_id)
);
CREATE TABLE products (
    product_id       INTEGER PRIMARY KEY,
    sku              TEXT NOT NULL UNIQUE,
    name             TEXT NOT NULL,
    category_id      INTEGER NOT NULL REFERENCES categories(category_id),
    list_price       REAL NOT NULL,
    unit_cost        REAL NOT NULL,
    is_discontinued  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE orders (
    order_id      INTEGER PRIMARY KEY,
    customer_id   INTEGER NOT NULL REFERENCES customers(customer_id),
    order_date    TEXT NOT NULL,          -- ISO timestamp the order was placed
    shipped_date  TEXT,                   -- ISO timestamp, NULL if not shipped
    status        TEXT NOT NULL CHECK (status IN ('pending','paid','shipped','delivered','cancelled','refunded')),
    channel       TEXT NOT NULL CHECK (channel IN ('web','mobile','sales_rep')),
    discount_pct  REAL NOT NULL DEFAULT 0, -- 0..0.3 applied to item subtotal
    shipping_fee  REAL NOT NULL DEFAULT 0
);
CREATE TABLE order_items (
    order_item_id INTEGER PRIMARY KEY,
    order_id      INTEGER NOT NULL REFERENCES orders(order_id),
    product_id    INTEGER NOT NULL REFERENCES products(product_id),
    quantity      INTEGER NOT NULL CHECK (quantity > 0),
    unit_price    REAL NOT NULL           -- price actually charged per unit, before order discount
);
CREATE TABLE payments (
    payment_id  INTEGER PRIMARY KEY,
    order_id    INTEGER NOT NULL REFERENCES orders(order_id),
    paid_at     TEXT NOT NULL,
    amount      REAL NOT NULL,
    method      TEXT NOT NULL CHECK (method IN ('card','paypal','invoice','bank_transfer'))
);
CREATE TABLE refunds (
    refund_id    INTEGER PRIMARY KEY,
    order_id     INTEGER NOT NULL REFERENCES orders(order_id),
    refunded_at  TEXT NOT NULL,
    amount       REAL NOT NULL,
    reason       TEXT NOT NULL
);
CREATE INDEX idx_orders_customer ON orders(customer_id);
CREATE INDEX idx_orders_date ON orders(order_date);
CREATE INDEX idx_items_order ON order_items(order_id);
CREATE INDEX idx_items_product ON order_items(product_id);
CREATE INDEX idx_payments_order ON payments(order_id);
CREATE INDEX idx_refunds_order ON refunds(order_id);
"""

REGIONS = {"North America": ["United States", "Canada", "Mexico"],
           "Europe": ["Germany", "France", "United Kingdom", "Netherlands", "Spain"],
           "Asia Pacific": ["Japan", "Australia", "Singapore", "India"],
           "Latin America": ["Brazil", "Argentina", "Chile"]}
FIRST = ["Ava", "Liam", "Noah", "Emma", "Olivia", "Mateo", "Sofia", "Yuki", "Hiro", "Lena",
         "Jonas", "Amara", "Ravi", "Priya", "Lucas", "Chloe", "Omar", "Layla", "Ethan", "Mia",
         "Diego", "Valentina", "Kenji", "Aisha", "Felix", "Nora", "Hugo", "Elif", "Arjun", "Zoe"]
LAST = ["Smith", "Garcia", "Müller", "Martin", "Tanaka", "Silva", "Patel", "Kim", "Rossi", "Nguyen",
        "Johnson", "Dubois", "Schmidt", "Lopez", "Sato", "Khan", "Brown", "Novak", "Costa", "Ali"]
COMPANIES = ["Acme Corp", "Globex", "Initech", "Umbrella Ltd", "Stark Industries", "Wayne Enterprises",
             "Hooli", "Vandelay Imports", "Soylent Co", "Tyrell Corp", "Cyberdyne", "Wonka Industries"]
CATEGORY_TREE = {"Electronics": ["Laptops", "Phones", "Audio"],
                 "Home": ["Kitchen", "Furniture"],
                 "Office": ["Stationery", "Software"]}
PRODUCTS = {"Laptops": [("Pro 14 Laptop", 1899), ("Air 13 Laptop", 1199), ("Workstation 16", 2899)],
            "Phones": [("Phone X", 999), ("Phone Mini", 699), ("Phone Lite", 399)],
            "Audio": [("Noise-Cancel Headphones", 349), ("Wireless Earbuds", 179), ("Studio Speaker", 499)],
            "Kitchen": [("Espresso Machine", 649), ("Chef Knife Set", 229), ("Blender Pro", 189)],
            "Furniture": [("Ergo Chair", 899), ("Standing Desk", 749), ("Bookshelf", 259)],
            "Stationery": [("Notebook Pack", 24), ("Fountain Pen", 89), ("Desk Organizer", 39)],
            "Software": [("Office Suite License", 149), ("Antivirus 1yr", 59), ("Design Tool Seat", 399)]}
REFUND_REASONS = ["damaged", "late_delivery", "wrong_item", "changed_mind"]


def build(path: str | Path, *, today: dt.date | None = None, seed: int = 7,
          n_customers: int = 400, days_of_history: int = 540) -> Path:
    """Create (or overwrite) the demo database at ``path``."""
    path = Path(path)
    if path.exists():
        path.unlink()
    rng = random.Random(seed)
    today = today or dt.date.today()
    start = today - dt.timedelta(days=days_of_history)

    con = sqlite3.connect(path)
    con.executescript(SCHEMA)

    # Regions
    region_ids = {}
    for i, name in enumerate(REGIONS, 1):
        con.execute("INSERT INTO regions VALUES (?,?)", (i, name))
        region_ids[name] = i

    # Categories + products
    cat_id = 0
    product_rows = []
    pid = 0
    for parent, children in CATEGORY_TREE.items():
        cat_id += 1
        parent_id = cat_id
        con.execute("INSERT INTO categories VALUES (?,?,NULL)", (parent_id, parent))
        for child in children:
            cat_id += 1
            con.execute("INSERT INTO categories VALUES (?,?,?)", (cat_id, child, parent_id))
            for name, price in PRODUCTS[child]:
                pid += 1
                cost = round(price * rng.uniform(0.45, 0.7), 2)
                product_rows.append((pid, f"SKU-{pid:04d}", name, cat_id, float(price), cost,
                                     1 if rng.random() < 0.08 else 0))
    con.executemany("INSERT INTO products VALUES (?,?,?,?,?,?,?)", product_rows)

    # Customers: a few "whales" so that rankings by revenue and by order count differ.
    customers = []
    for cid in range(1, n_customers + 1):
        region = rng.choice(list(REGIONS))
        country = rng.choice(REGIONS[region])
        segment = rng.choices(["consumer", "smb", "enterprise"], [0.65, 0.25, 0.10])[0]
        first, last = rng.choice(FIRST), rng.choice(LAST)
        company = rng.choice(COMPANIES) if segment != "consumer" else None
        signup = start - dt.timedelta(days=rng.randint(0, 400)) + dt.timedelta(days=rng.randint(0, days_of_history))
        signup = min(signup, today)
        customers.append((cid, first, last, f"{first.lower()}.{last.lower()}{cid}@example.com".replace("ü", "u"),
                          company, segment, country, region_ids[region], signup.isoformat(),
                          0 if rng.random() < 0.07 else 1))
    con.executemany("INSERT INTO customers VALUES (?,?,?,?,?,?,?,?,?,?)", customers)

    # Orders
    oid = item_id = pay_id = ref_id = 0
    for c in customers:
        cid, segment, signup = c[0], c[5], dt.date.fromisoformat(c[8])
        frequency = {"consumer": rng.randint(0, 6), "smb": rng.randint(2, 14), "enterprise": rng.randint(1, 8)}[segment]
        for _ in range(frequency):
            span = (today - max(signup, start)).days
            if span <= 0:
                continue
            day = max(signup, start) + dt.timedelta(days=rng.randint(0, span))
            ts = dt.datetime.combine(day, dt.time(rng.randint(0, 23), rng.randint(0, 59)))
            age = (today - day).days
            status = rng.choices(
                ["delivered", "shipped", "paid", "pending", "cancelled", "refunded"],
                [0.70, 0.08, 0.05, 0.03, 0.08, 0.06])[0]
            if age < 3 and status == "delivered":
                status = "paid"
            channel = "sales_rep" if segment == "enterprise" and rng.random() < 0.6 else rng.choice(["web", "web", "mobile"])
            discount = round(rng.choice([0, 0, 0, 0.05, 0.1, 0.15, 0.2]) if segment != "consumer" else rng.choice([0, 0, 0.05]), 2)
            shipping = 0.0 if segment == "enterprise" else rng.choice([0.0, 4.99, 9.99])
            shipped = None
            if status in ("shipped", "delivered", "refunded"):
                shipped = (ts + dt.timedelta(days=rng.randint(1, 4))).isoformat(sep=" ")
            oid += 1
            con.execute("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?)",
                        (oid, cid, ts.isoformat(sep=" "), shipped, status, channel, discount, shipping))
            subtotal = 0.0
            qty_scale = {"consumer": 1, "smb": 3, "enterprise": 12}[segment]
            for _ in range(rng.randint(1, 4)):
                p = rng.choice(product_rows)
                qty = rng.randint(1, qty_scale)
                unit_price = round(p[4] * rng.uniform(0.9, 1.0), 2)
                item_id += 1
                con.execute("INSERT INTO order_items VALUES (?,?,?,?,?)", (item_id, oid, p[0], qty, unit_price))
                subtotal += qty * unit_price
            total = round(subtotal * (1 - discount) + shipping, 2)
            if status not in ("pending", "cancelled"):
                pay_id += 1
                method = "invoice" if segment == "enterprise" else rng.choice(["card", "card", "paypal", "bank_transfer"])
                con.execute("INSERT INTO payments VALUES (?,?,?,?,?)",
                            (pay_id, oid, (ts + dt.timedelta(minutes=rng.randint(1, 600))).isoformat(sep=" "), total, method))
            if status == "refunded":
                ref_id += 1
                amount = total if rng.random() < 0.7 else round(total * rng.uniform(0.2, 0.6), 2)
                con.execute("INSERT INTO refunds VALUES (?,?,?,?,?)",
                            (ref_id, oid, (ts + dt.timedelta(days=rng.randint(5, 20))).isoformat(sep=" "),
                             amount, rng.choice(REFUND_REASONS)))
    con.commit()
    con.close()
    return path


def main() -> None:
    ap = argparse.ArgumentParser(description="Build the demo e-commerce database.")
    ap.add_argument("--path", default="demo.db")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    p = build(args.path, seed=args.seed)
    con = sqlite3.connect(p)
    counts = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("customers", "products", "orders", "order_items", "payments", "refunds")}
    print(f"Built {p}: " + ", ".join(f"{k}={v}" for k, v in counts.items()))


if __name__ == "__main__":
    main()
