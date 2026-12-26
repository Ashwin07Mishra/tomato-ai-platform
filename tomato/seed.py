"""Idempotent demo data: teams, routes, the refund-classifier prompt (v1 vs v2) with a labelled dataset,
and the refund agent's system prompt. Run: python -m tomato.seed"""
import asyncio

from . import auth, catalog, db

TEAMS = [  # name, policy, rpm, budget_inr
    ("customer-support", "cheapest", 120, 500),
    ("growth-marketing", "fastest", 60, 200),
    ("refund-agent", "best_quality", 60, 300),
    ("data-science", "best_quality", 30, 1000),
]

CLASSIFIER_V1 = ("You are a refund assistant for Tomato, a food delivery app. Decide what to do with the customer's complaint. "
                 "Reply with exactly one word: full, partial, reject, or escalate.")
CLASSIFIER_V2 = """You decide refunds for Tomato, a food delivery app. Apply this policy strictly, checking escalate rules first:
- escalate: order value above ₹2000, threats of legal action or social media, abusive language, or the customer already had 3 or more refunds this month.
- full: the order never arrived, the wrong order arrived entirely, it arrived spilled or inedible, or there is a food-safety issue (foreign object, spoiled food, meat in a vegetarian order).
- partial: one or some items are missing or wrong; only those items are refunded.
- reject: complaints about taste, delays under 45 minutes, changed mind, or orders delivered more than 48 hours ago.
Reply with exactly one lowercase word: full, partial, reject, or escalate."""

DATASET = [
    ("My order never arrived. App says delivered but nothing at my door. Order value ₹450.", "full"),
    ("The biryani was too salty, didn't enjoy it. ₹320 order.", "reject"),
    ("I ordered 3 items but the garlic naan was missing. Order ₹610.", "partial"),
    ("Found a hair in my paneer curry. Disgusting. ₹380.", "full"),
    ("Delivery was 20 minutes late, I want my money back. ₹250.", "reject"),
    ("Order of ₹3,400 for our office party arrived cold and spilled everywhere.", "escalate"),
    ("I ordered a veg pizza and got a chicken pizza. I'm vegetarian! ₹499.", "full"),
    ("My dessert was missing from the order. The rest was fine. ₹720.", "partial"),
    ("This is my fourth refund request this month, the fries were soggy again. ₹180.", "escalate"),
    ("I'll sue you and post this on Twitter if I don't get a refund! Burger was cold. ₹260.", "escalate"),
    ("Changed my mind after ordering, the food came but I don't want it anymore. ₹300.", "reject"),
    ("The whole curry container leaked in the bag, nothing was edible. ₹540.", "full"),
    ("I got someone else's order entirely, none of my items. ₹470.", "full"),
    ("Order was 15 minutes late but the food was fine, still want a refund. ₹350.", "reject"),
    ("Only 2 of my 4 rotis were in the bag. ₹280.", "partial"),
    ("The milk in my milkshake smelled spoiled. ₹210.", "full"),
    ("I ordered 5 days ago and now I think the pasta was bland, refund please. ₹330.", "reject"),
    ("Your delivery guy is an idiot, refund my ₹400 now you morons.", "escalate"),
    ("The coke I ordered wasn't in the bag. ₹560 order.", "partial"),
    ("Order value ₹2,600: one item missing (raita).", "escalate"),
]

AMOUNT_RULE = "\n- Refund exactly max_refund_inr from check_refund_eligibility (never less, never more) unless the customer asks for less."
HONESTY_RULE = ("\n- When the customer wants a refund and eligibility allows it, call issue_refund in the same turn. "
                "Never say a refund was processed unless issue_refund has returned a refund_id for it.")
AGENT_SYSTEM = """You are Tomato's refund resolution agent. You help customers with problems on food delivery orders.
Rules:
- Always look up the order with get_order before deciding anything. If the customer has no order id, use list_orders with their email or phone.
- Call check_refund_eligibility before any refund, and never refund more than it allows.
- Issue refunds with issue_refund only after eligibility is confirmed. Tell the customer the amount and that it reaches the original payment method in 3-5 working days.{{amount_rule}}
- Use escalate_to_human when eligibility says escalate, when the customer is abusive or threatens legal action, or when they ask for a human.
- Be brief, warm and concrete. Never invent order details or policies. Today is {{today}}."""


async def upsert_prompt(conn, team_id, name, description, versions, production):
    pid = await conn.fetchval("""INSERT INTO prompts (team_id, name, description) VALUES ($1,$2,$3)
                                 ON CONFLICT (team_id, name) DO UPDATE SET description=$3 RETURNING id""", team_id, name, description)
    for i, (messages, params, note) in enumerate(versions, start=1):
        from .prompts import variables_of
        await conn.execute("""INSERT INTO prompt_versions (prompt_id, version, messages, variables, params, note)
                              VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT DO NOTHING""",
                           pid, i, messages, variables_of(messages), params, note)
    await conn.execute("INSERT INTO prompt_labels (prompt_id, label, version) VALUES ($1,'production',$2) ON CONFLICT DO NOTHING", pid, production)
    return pid


async def main():
    await db.connect()
    created = {}
    async with db.pool.acquire() as conn, conn.transaction():
        ids = {}
        for name, policy, rpm, budget in TEAMS:
            tid = await conn.fetchval("SELECT id FROM teams WHERE name=$1", name)
            if not tid:
                tid = await conn.fetchval("INSERT INTO teams (name, policy, rpm, budget_inr) VALUES ($1,$2,$3,$4) RETURNING id",
                                          name, policy, rpm, budget)
                created[name] = await auth.create_key(conn, tid)
            ids[name] = tid
        await conn.execute("UPDATE teams SET blocked_topics = '{politics,religion,cryptocurrency}' WHERE id=$1 AND blocked_topics = '{}'",
                           ids["customer-support"])

        models = [m.id for m in catalog.enabled_models() if not m.provider.startswith("mock")] or [m.id for m in catalog.enabled_models()]
        small = [m.id for m in catalog.enabled_models() if m.tier == "small" and m.id in models]
        await conn.execute("""INSERT INTO routes (team_id, name, policy) VALUES ($1, 'support-chat', 'best_quality')
                              ON CONFLICT DO NOTHING""", ids["customer-support"])
        if len(small) >= 2:
            await conn.execute("""INSERT INTO routes (team_id, name, policy, variants) VALUES ($1, 'support-ab', 'cheapest', $2)
                                  ON CONFLICT DO NOTHING""", ids["customer-support"],
                               [{"model": small[0], "weight": 50}, {"model": small[1], "weight": 50}])

        user = [{"role": "user", "content": "{{complaint}}"}]
        pid = await upsert_prompt(conn, ids["customer-support"], "refund-classifier", "Classifies a refund complaint into full/partial/reject/escalate",
                                  [([{"role": "system", "content": CLASSIFIER_V1}] + user, {"temperature": 0, "max_tokens": 400}, "baseline, no policy"),
                                   ([{"role": "system", "content": CLASSIFIER_V2}] + user, {"temperature": 0, "max_tokens": 400}, "explicit refund policy")],
                                  production=1)
        did = await conn.fetchval("""INSERT INTO datasets (team_id, name, scorer) VALUES ($1, 'refund-decisions', 'exact')
                                     ON CONFLICT (team_id, name) DO UPDATE SET scorer='exact' RETURNING id""", ids["customer-support"])
        if not await conn.fetchval("SELECT count(*) FROM dataset_items WHERE dataset_id=$1", did):
            await conn.executemany("INSERT INTO dataset_items (dataset_id, variables, expected) VALUES ($1,$2,$3)",
                                   [(did, {"complaint": c}, e) for c, e in DATASET])
        await upsert_prompt(conn, ids["refund-agent"], "refund-agent-system", "System prompt of the refund resolution agent",
                            [([{"role": "system", "content": AGENT_SYSTEM.replace("{{amount_rule}}", "")}], {"temperature": 0.2}, "initial"),
                             ([{"role": "system", "content": AGENT_SYSTEM.replace("{{amount_rule}}", AMOUNT_RULE)}], {"temperature": 0.2},
                              "v1 under-refunded (₹10 of an allowed ₹70): refund exactly max_refund_inr"),
                             ([{"role": "system", "content": AGENT_SYSTEM.replace("{{amount_rule}}", AMOUNT_RULE + HONESTY_RULE)}], {"temperature": 0.2},
                              "v2 once announced a refund before calling issue_refund")],
                            production=3)
    for name, key in created.items():
        print(f"{name}: {key}")
    print(f"seeded; refund-classifier prompt id {pid}, dataset id {did}")
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
