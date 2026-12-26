"""Mock orders database (in-memory SQLite, one per conversation) and the refund agent's tools. The refund policy is deterministic code,
not the LLM: the model decides what to call, this module decides what is allowed."""
import json
import sqlite3
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone

_db: ContextVar[sqlite3.Connection] = ContextVar("orders_db")
FULL_ISSUES = {"not_delivered", "wrong_order", "inedible", "food_safety"}
ITEM_ISSUES = {"missing_items", "wrong_items"}
ISSUES = sorted(FULL_ISSUES | ITEM_ISSUES | {"late", "taste", "changed_mind"})


def _now():
    return datetime.now(timezone.utc)


def _iso(d: datetime) -> str:
    return d.isoformat(timespec="seconds")


def conn() -> sqlite3.Connection:
    return _db.get()


def init(saved: bytes | None = None):
    """Open this conversation's orders DB: a saved copy, or a freshly seeded one (order times are relative to now,
    so a long-lived shared DB would drift past the 48 h refund window, and visitors would refund each other's orders)."""
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    _db.set(c)
    if saved:
        return c.deserialize(saved)
    with c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS customers (id TEXT PRIMARY KEY, name TEXT, email TEXT, phone TEXT);
        CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, customer_id TEXT, restaurant TEXT, items TEXT, total REAL,
            veg_only INTEGER, status TEXT, placed_at TEXT, delivered_at TEXT, promised_min INTEGER, actual_min INTEGER);
        CREATE TABLE IF NOT EXISTS refunds (id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, customer_id TEXT, amount REAL, reason TEXT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS tickets (id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT, summary TEXT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS eligibility (order_id TEXT PRIMARY KEY, decision TEXT, max_refund REAL, created_at TEXT);
        """)
        n = _now()
        c.executemany("INSERT INTO customers VALUES (?,?,?,?)", [
            ("C1", "Priya Sharma", "priya.sharma@example.com", "+91 98765 43210"),
            ("C2", "Rahul Verma", "rahul.v@example.com", "9123456780"),
            ("C3", "Ananya Iyer", "ananya.iyer@example.com", "9988776655"),
            ("C4", "Vikram Singh", "vikram.singh@example.com", "9000011111"),
            ("C5", "Meera Nair", "meera.nair@example.com", "9812345678"),
        ])

        def order(oid, cid, rest, items, veg, hours_ago, promised, actual, status="delivered"):
            total = sum(i["price"] * i["qty"] for i in items)
            placed = n - timedelta(hours=hours_ago, minutes=actual)
            return (oid, cid, rest, json.dumps(items), total, veg, status, _iso(placed),
                    _iso(n - timedelta(hours=hours_ago)) if status == "delivered" else None, promised, actual)

        c.executemany("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?)", [
            order("ORD-1001", "C1", "Biryani Blues", [{"name": "Chicken Biryani", "qty": 1, "price": 320},
                  {"name": "Raita", "qty": 1, "price": 60}, {"name": "Gulab Jamun", "qty": 2, "price": 35}], 0, 1, 35, 38),
            order("ORD-1002", "C1", "Pasta Street", [{"name": "Penne Arrabbiata", "qty": 1, "price": 330}], 1, 120, 30, 32),
            order("ORD-1003", "C2", "Pizza Palace", [{"name": "Farmhouse Pizza", "qty": 1, "price": 499},
                  {"name": "Coke 500ml", "qty": 2, "price": 50}], 1, 0.7, 35, 95),
            order("ORD-1004", "C2", "Burger Barn", [{"name": "Classic Burger", "qty": 2, "price": 180},
                  {"name": "Fries", "qty": 1, "price": 110}], 0, 2, 30, 28),
            order("ORD-1005", "C3", "Roti Ghar", [{"name": "Butter Roti", "qty": 4, "price": 25},
                  {"name": "Dal Makhani", "qty": 1, "price": 180}], 1, 3, 30, 30),
            order("ORD-1006", "C4", "Mainland Feast", [{"name": "Party Platter", "qty": 2, "price": 1500},
                  {"name": "Dim Sum Box", "qty": 2, "price": 200}], 0, 4, 45, 50),
            order("ORD-1007", "C5", "Green Leaf Thali", [{"name": "Veg Thali", "qty": 1, "price": 240}], 1, 1.5, 30, 29),
        ])
        for days in (3, 9, 15):  # Ananya already had 3 refunds this month -> escalate
            c.execute("INSERT INTO refunds (order_id, customer_id, amount, reason, created_at) VALUES (?,?,?,?,?)",
                      (f"ORD-09{days:02d}", "C3", 120, "missing item", _iso(n - timedelta(days=min(days, n.day - 1 or 0)))))


def _order(c, order_id: str):
    r = c.execute("SELECT o.*, cu.name, cu.email, cu.phone FROM orders o JOIN customers cu ON cu.id=o.customer_id WHERE o.id=?",
                  ((order_id or "").strip().upper(),)).fetchone()
    return dict(r) if r else None


def get_order(order_id: str) -> dict:
    with conn() as c:
        o = _order(c, order_id)
        if not o:
            return {"error": f"No order {order_id}"}
        o["items"] = json.loads(o["items"])
        o["refunded_so_far"] = c.execute("SELECT coalesce(sum(amount),0) FROM refunds WHERE order_id=?", (o["id"],)).fetchone()[0]
        o["minutes_late"] = max(0, o["actual_min"] - o["promised_min"])
        return o


def list_orders(email: str | None = None, phone: str | None = None) -> dict:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())[-10:]
    with conn() as c:
        rows = c.execute("SELECT * FROM customers").fetchall()
        cust = next((r for r in rows if (email and r["email"].lower() == email.strip().lower())
                     or (digits and "".join(ch for ch in r["phone"] if ch.isdigit())[-10:] == digits)), None)
        if not cust:
            return {"error": "No customer with that email or phone"}
        orders = c.execute("SELECT id, restaurant, total, status, delivered_at FROM orders WHERE customer_id=? ORDER BY placed_at DESC",
                           (cust["id"],)).fetchall()
        return {"customer": cust["name"], "orders": [dict(o) for o in orders]}


def check_refund_eligibility(order_id: str, issue: str, items: list[str] | None = None) -> dict:
    if issue not in ISSUES:
        return {"error": f"issue must be one of {ISSUES}"}
    o = get_order(order_id)
    if "error" in o:
        return o

    def result(decision, amount, reason):
        with conn() as c:
            c.execute("INSERT OR REPLACE INTO eligibility VALUES (?,?,?,?)", (o["id"], decision, amount, _iso(_now())))
        return {"order_id": o["id"], "decision": decision, "max_refund_inr": round(amount, 2), "reason": reason}

    remaining = o["total"] - o["refunded_so_far"]
    if remaining <= 0:
        return result("reject", 0, "Order already fully refunded.")
    if o["delivered_at"] and _now() - datetime.fromisoformat(o["delivered_at"]) > timedelta(hours=48):
        return result("reject", 0, "Refunds must be requested within 48 hours of delivery.")
    if o["total"] > 2000:
        return result("escalate", 0, "Orders above ₹2000 need a human agent.")
    with conn() as c:
        month_start = _now().replace(day=1, hour=0, minute=0, second=0).isoformat()
        recent = c.execute("SELECT count(*) FROM refunds WHERE customer_id=? AND created_at >= ?", (o["customer_id"], month_start)).fetchone()[0]
    if recent >= 3:
        return result("escalate", 0, f"Customer already had {recent} refunds this month.")
    if issue in FULL_ISSUES:
        return result("full", remaining, f"Eligible for a full refund ({issue}).")
    if issue in ITEM_ISSUES:
        wanted = [w.lower() for w in items or []]
        matched = [i for i in o["items"] if any(w in i["name"].lower() or i["name"].lower() in w for w in wanted)]
        if not matched:
            return {"order_id": o["id"], "decision": "need_info", "reason": "Ask which items were missing or wrong.",
                    "order_items": [i["name"] for i in o["items"]]}
        return result("partial", min(remaining, sum(i["price"] * i["qty"] for i in matched)),
                      "Refund for: " + ", ".join(i["name"] for i in matched))
    if issue == "late":
        if o["minutes_late"] >= 45:
            return result("partial", round(0.25 * o["total"], 2), f"{o['minutes_late']} minutes late: 25% goodwill refund.")
        return result("reject", 0, f"Only {o['minutes_late']} minutes late; policy needs 45+.")
    return result("reject", 0, "Taste preferences and change of mind are not refundable.")


def issue_refund(order_id: str, amount_inr: float, reason: str) -> dict:
    with conn() as c:
        e = c.execute("SELECT * FROM eligibility WHERE order_id=?", ((order_id or "").strip().upper(),)).fetchone()
        if not e or e["decision"] not in ("full", "partial"):
            return {"error": "Run check_refund_eligibility first; this order is not eligible for a refund."}
        if amount_inr > e["max_refund"] + 0.01:
            return {"error": f"Amount exceeds the allowed maximum of ₹{e['max_refund']}."}
        o = _order(c, order_id)
        c.execute("INSERT INTO refunds (order_id, customer_id, amount, reason, created_at) VALUES (?,?,?,?,?)",
                  (o["id"], o["customer_id"], amount_inr, reason, _iso(_now())))
        c.execute("DELETE FROM eligibility WHERE order_id=?", (o["id"],))
        rid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    return {"refund_id": f"RF-{rid:05d}", "order_id": o["id"], "amount_inr": amount_inr, "status": "processed", "eta": "3-5 working days"}


def escalate_to_human(order_id: str, summary: str) -> dict:
    with conn() as c:
        c.execute("INSERT INTO tickets (order_id, summary, created_at) VALUES (?,?,?)", (order_id, summary, _iso(_now())))
        tid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    return {"ticket_id": f"TCK-{tid:05d}", "status": "assigned to a human agent", "eta": "within 2 hours"}


def _fn(name, desc, props, required):
    return {"type": "function", "function": {"name": name, "description": desc,
                                             "parameters": {"type": "object", "properties": props, "required": required}}}


TOOLS = [
    _fn("get_order", "Fetch an order with items, totals, delivery timing and refunds so far.",
        {"order_id": {"type": "string", "description": "e.g. ORD-1001"}}, ["order_id"]),
    _fn("list_orders", "Find a customer's recent orders by email or phone.",
        {"email": {"type": "string"}, "phone": {"type": "string"}}, []),
    _fn("check_refund_eligibility", "Apply Tomato's refund policy. Must be called before issue_refund.",
        {"order_id": {"type": "string"}, "issue": {"type": "string", "enum": ISSUES},
         "items": {"type": "array", "items": {"type": "string"}, "description": "names of missing or wrong items"}}, ["order_id", "issue"]),
    _fn("issue_refund", "Issue a refund up to the amount allowed by check_refund_eligibility.",
        {"order_id": {"type": "string"}, "amount_inr": {"type": "number"}, "reason": {"type": "string"}}, ["order_id", "amount_inr", "reason"]),
    _fn("escalate_to_human", "Hand the case to a human support agent.",
        {"order_id": {"type": "string"}, "summary": {"type": "string"}}, ["order_id", "summary"]),
]
FUNCS = {"get_order": get_order, "list_orders": list_orders, "check_refund_eligibility": check_refund_eligibility,
         "issue_refund": issue_refund, "escalate_to_human": escalate_to_human}


def call(name: str, args: dict) -> dict:
    try:
        return FUNCS[name](**args)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


if __name__ == "__main__":  # self-check of the policy engine
    init()
    assert check_refund_eligibility("ORD-1001", "missing_items", ["raita"])["max_refund_inr"] == 60
    assert issue_refund("ORD-1001", 100, "x").get("error")                     # over the allowed amount
    check_refund_eligibility("ORD-1001", "missing_items", ["raita"])
    assert issue_refund("ORD-1001", 60, "raita missing")["status"] == "processed"
    assert check_refund_eligibility("ORD-1002", "taste")["decision"] == "reject"   # 5 days old
    assert check_refund_eligibility("ORD-1003", "late")["decision"] == "partial"   # 60 min late
    assert check_refund_eligibility("ORD-1004", "late")["decision"] == "reject"
    assert check_refund_eligibility("ORD-1005", "missing_items", ["roti"])["decision"] == "escalate"  # 3 refunds this month
    assert check_refund_eligibility("ORD-1006", "inedible")["decision"] == "escalate"                 # > ₹2000
    assert check_refund_eligibility("ORD-1007", "food_safety")["decision"] == "full"
    assert list_orders(phone="98765 43210")["customer"] == "Priya Sharma"
    init(conn().serialize())  # the refund survives a save/load round trip, and a new conversation starts clean
    assert get_order("ORD-1001")["refunded_so_far"] == 60
    init()
    assert get_order("ORD-1001")["refunded_so_far"] == 0
    print("orders self-check ok")
