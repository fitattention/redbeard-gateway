"""Crypto checkout through Bitcart.

The customer's browser makes the key and sends only its fingerprint (SHA-256), so the raw key never reaches us.
Bitcart watches the chain; when it calls an invoice "complete", the fingerprint gets 30 days (or balance). We never
trust Bitcart's ping itself: every status check asks Bitcart directly. An order row (invoice <-> fingerprint) is
deleted a day after it was made once finished, a week after if unfinished (so support can still credit a late or short
payment with credit(conn, order_id)). Settings: BITCART_API, BITCART_HOST_HEADER, BITCART_TOKEN, BITCART_STORE_ID,
REDBEARD_PUBLIC_BASE.
"""
import os
import re
import secrets
import time

import httpx
from fastapi import APIRouter, Request

import meter
import store

try:
    import alerts  # private: the owner's own sale notice (not part of the public code)
except ImportError:
    alerts = None

PRICES = {"starter": 5000, "power": 10000, "max": 20000}  # cents per 30 days of a monthly plan
# Monthly plans are no longer sold: prepaid packs replaced them (a top-up of $50 or more carries a bonus, see
# meter.TOPUP_BONUS). A key that already has a plan keeps running on it, and the owner can still extend one by hand.
PLANS_FOR_SALE = False
TOPUP_MIN, TOPUP_MAX = 500, 100_000                        # pay-as-you-go top-up, cents ($5 to $1,000)
KEEP_ORDERS = 86400              # a finished order's invoice <-> key link: deleted after a day
KEEP_UNFINISHED = 7 * 86400      # an unfinished one (late or short payment) stays a week so support can fix it
NETWORKS = {"trx": "TRON", "bnb": "BNB Smart Chain", "eth": "Ethereum", "matic": "Polygon", "btc": "Bitcoin",
            "ltc": "Litecoin", "xmr": "Monero"}
FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")
STORE_ID = os.environ.get("BITCART_STORE_ID", "")
PUBLIC_BASE = os.environ.get("REDBEARD_PUBLIC_BASE", "http://127.0.0.1:8041")
router = APIRouter()
_client = None


def gw():
    import app  # the gateway's shared helpers; imported late because app.py includes this router
    return app


def bitcart():
    global _client
    if _client is None:
        _client = httpx.AsyncClient(base_url=os.environ.get("BITCART_API", "http://127.0.0.1:10080"), timeout=30,
                                    headers={"Host": os.environ.get("BITCART_HOST_HEADER", ""),
                                             "Authorization": f"Bearer {os.environ.get('BITCART_TOKEN', '')}"})
    return _client


def view(inv, order, done=False, mine=None):
    """What the checkout page needs: never the key, never the fingerprint. `inv` is Bitcart's invoice (None when
    there is none or Bitcart can't be read); `mine` the order's own BNB Smart Chain address (paybox.own), if any."""
    inv = inv or {}
    status = inv.get("status")
    open_mine = bool(mine and not mine["closed"])
    shown = ("paid" if done else "confirming" if status in ("paid", "confirmed", "complete")
             else "waiting" if open_mine   # its own address takes a payment until it closes, whatever Bitcart says
             else "expired" if status in ("expired", "invalid", "refunded") or mine else "waiting")
    methods = []
    if open_mine:   # first: the page opens on it. Nothing to type: whatever lands here is this order's
        methods.append({"name": "USDT · BNB Smart Chain", "network": "BNB Smart Chain", "chain": "bnb", "symbol": "USDT",
                        "amount": f"{order['cents'] / 100:.2f}", "address": mine["address"], "uri": None, "token": True,
                        "sender": None, "own": True, "received": mine["seen_cents"] / 100})
    bitcart_open = status not in ("expired", "invalid", "refunded")
    for p in inv.get("payments") or [] if bitcart_open or not open_mine else []:
        if not p.get("payment_address"):
            continue
        if open_mine and str(p.get("currency") or "").lower() == "bnb":
            continue   # one BNB Smart Chain choice: its own address, not Bitcart's (which needs the sender typed)
        chain = str(p.get("currency") or "").lower()          # the chain a token rides on, e.g. "trx" for USDT on TRON
        network = NETWORKS.get(chain, chain.upper())
        symbol = str(p.get("symbol") or chain).upper()
        token = bool(p.get("contract"))
        methods.append({"name": f"{symbol} · {network}" if token else (p.get("name") or symbol), "network": network,
                        "chain": chain, "symbol": symbol, "amount": p.get("amount"),
                        "address": p.get("payment_address"), "uri": p.get("payment_url"), "token": token,
                        "sender": p.get("user_address")})  # TRON/BNB: Bitcart only credits payments FROM this address
    methods.sort(key=lambda m: (not m.get("own"), m["chain"] == "trx"))  # its own address first, TRON last (the page
    # opens on the first): sending on TRON costs the customer about $1 to $3 in network fees, the other networks cents.
    return {"status": shown, "underpaid": inv.get("exception_status") == "paid_partial",
            "time_left": inv.get("time_left"), "price_usd": order["cents"] / 100,
            # what lands on the key: a top-up of $50 or more, and every monthly package, is worth more than it costs
            "credit_usd": (meter.topup_micros(order["cents"]) / 1_000_000 if order["kind"] == "topup"
                           else meter.MONTHLY[order["plan"]][1] / 100 if order["kind"] == "monthly" else None),
            # a monthly package's credit is good this many days from the payment; other credit never ends
            "valid_days": meter.DAYS_PER_PAYMENT if order["kind"] == "monthly" else None,
            "kind": order["kind"], "plan": order["plan"], "methods": [] if done else methods}


def get_order(conn, order_id):
    row = conn.execute("SELECT order_id, key_hash, kind, plan, cents, invoice_id, created, done FROM orders"
                       " WHERE order_id = ?", (order_id,)).fetchone()
    keys = ("order_id", "key_hash", "kind", "plan", "cents", "invoice_id", "created", "done")
    return dict(zip(keys, row)) if row else None


def credit(conn, order_id):
    """Give the key what was paid for, exactly once. Synchronous, in one SQLite transaction. True only for the call
    that did the crediting (so a sale is announced once, however many pings and polls race to credit it)."""
    credited = False
    conn.execute("BEGIN IMMEDIATE")
    try:
        o = get_order(conn, order_id)
        if o and not o["done"]:
            credited = True
            apply(conn, o, int(time.time()))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return credited


def apply(conn, o, now):
    """Puts order `o` on its key and marks it done. Only inside a transaction that has just read it as not done
    (credit() here, paybox.settle())."""
    # a new key is pay-as-you-go unless a plan was bought: a monthly package is credit, not a plan
    k = store.get(conn, o["key_hash"]) or store.Key(key_hash=o["key_hash"],
                                                   plan=o["plan"] if o["kind"] == "plan" else "payg")
    meter.refresh(k, now)
    if o["kind"] == "plan":
        k.plan = o["plan"]  # paying for another plan switches to it; the days still stack
        meter.extend(k, now)
    elif o["kind"] == "monthly":
        meter.add_month(k, o["plan"], now)                   # its credit, good for 30 days from now
        k.balance_cap = meter.credit_left(k)
    else:
        k.balance_micros += meter.topup_micros(o["cents"])   # the money paid plus its bonus
        k.balance_cap = meter.credit_left(k)   # a top-up fills the tank: the panel bar reads full again
    k.paid_micros += o["cents"] * 10_000   # money only: a bonus is not a payment
    store.put(conn, k)
    conn.execute("UPDATE orders SET done = 1 WHERE order_id = ?", (o["order_id"],))


async def check(order_id):
    import paybox
    g = gw()
    o = get_order(g.conn(), order_id)
    if not o:
        return g.error(404, "unknown_order", "That order doesn't exist or has been cleared.")
    inv = None
    if o["invoice_id"]:   # empty: Bitcart was down when the order was made, so it has only its own address
        try:
            r = await bitcart().get(f"/invoices/{o['invoice_id']}")
            r.raise_for_status()
            inv = r.json()
            assert isinstance(inv, dict)
        except (httpx.HTTPError, ValueError, AssertionError):
            inv = None
    mine = paybox.own(g.conn(), order_id)
    if inv is None and not mine:
        return g.error(502, "payments_unavailable", "We can't reach the payment service right now. Your payment is safe.")
    if inv and inv.get("status") == "complete" and credit(g.conn(), order_id) and alerts:
        alerts.sale(get_order(g.conn(), order_id), inv)   # the owner's notice: never delays or touches the payment
    # its own address is read by paybox.watch() every 15 s, never from here: a slow chain provider must not hold the page
    o = get_order(g.conn(), order_id)
    return view(inv, o, done=bool(o["done"]), mine=mine)


@router.post("/v1/checkout")
async def create(request: Request):
    g = gw()
    if g.too_many("checkout", g.client_ip(request), 10):
        return g.error(429, "rate_limited", "Too many checkouts. Wait a minute.")
    try:
        body = await request.json()
        assert isinstance(body, dict)
    except (ValueError, AssertionError):
        return g.error(400, "bad_request", "The request body must be a JSON object.")
    key_hash, plan = str(body.get("key_hash", "")).lower(), body.get("plan")
    if not isinstance(plan, str):   # a list or a number here is not a product (and a list cannot be looked up below)
        plan = ""
    if not FINGERPRINT.match(key_hash):
        return g.error(400, "bad_fingerprint", "The key fingerprint must be 64 hex characters.")
    existing = store.get(g.conn(), key_hash)
    if existing and existing.revoked:
        return g.error(400, "key_revoked", "This key can't be renewed.")
    # Any key can take either: a plan on a pay-as-you-go key keeps its credit as extra usage, and a top-up on a plan
    # key adds extra usage (meter.blocked: the plan pays first, the credit when the plan can't).
    if plan in PRICES and not PLANS_FOR_SALE:
        return g.error(400, "plans_closed", "Monthly plans are no longer sold. Top up your key instead: "
                       "$50 or more comes with extra credit.")
    if plan in PRICES:
        kind, cents = "plan", PRICES[plan]
    elif plan in meter.MONTHLY:
        kind, cents = "monthly", meter.MONTHLY[plan][0]
    elif plan == "payg":
        try:
            cents = round(float(body.get("amount_usd")) * 100)
        except (TypeError, ValueError):
            cents = 0
        if not TOPUP_MIN <= cents <= TOPUP_MAX:
            return g.error(400, "bad_amount", "Top up between $5 and $1,000.")
        kind = "topup"
    else:
        return g.error(400, "bad_plan", "Choose payg, monthly or monthly_plus.")

    now = int(time.time())
    g.conn().execute("DELETE FROM orders WHERE (done = 1 AND created < ?) OR created < ?",  # no lasting invoice <-> key link
                     (now - KEEP_ORDERS, now - KEEP_UNFINISHED))
    import paybox
    order_id = secrets.token_urlsafe(16)
    address = paybox.assign(g.conn(), order_id, now)   # its own BNB Smart Chain address; None when none are loaded
    inv = None
    try:
        r = await bitcart().post("/invoices", json={
            "price": f"{cents / 100:.2f}", "store_id": STORE_ID, "order_id": order_id,
            "notification_url": f"{PUBLIC_BASE}/v1/checkout/{order_id}/notify",
            # what was bought, and whether it renewed an existing key (never which)
            # "plan" stays payg for a monthly package: it is prepaid credit, counted with the top-ups
            "metadata": {"kind": kind, "plan": plan if kind == "plan" else "payg", "renewal": existing is not None,
                         **({"package": plan} if kind == "monthly" else {})}})
        if r.status_code == 422 and "No wallet linked" in r.text and not address:  # Bitcart's words, no wallet
            return g.error(503, "payments_not_open",
                           "USDT payments open very soon: our wallets aren't connected yet. Nothing was charged.")
        r.raise_for_status()
        inv = r.json()
        assert inv.get("id")
    except (httpx.HTTPError, ValueError, AssertionError, AttributeError):
        inv = None
        if not address:   # its own address alone is enough to pay: the other networks wait for Bitcart
            return g.error(502, "payments_unavailable", "Payments are temporarily unavailable. Try again shortly.")
    g.conn().execute("INSERT INTO orders (order_id, key_hash, kind, plan, cents, invoice_id, created) VALUES"
                     " (?, ?, ?, ?, ?, ?, ?)", (order_id, key_hash, kind, plan if kind != "topup" else None, cents,
                                                inv["id"] if inv else "", now))
    return {"order_id": order_id, **view(inv, get_order(g.conn(), order_id), mine=paybox.own(g.conn(), order_id))}


@router.get("/v1/checkout/{order_id}")
async def status(order_id: str):
    return await check(order_id)


EVM_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")
SENDER_FORMAT = {"trx": re.compile(r"^T[1-9A-HJ-NP-Za-km-z]{33}$"), "bnb": EVM_ADDRESS, "matic": EVM_ADDRESS,
                 "eth": EVM_ADDRESS}


@router.post("/v1/checkout/{order_id}/sender")
async def sender(order_id: str, request: Request):
    """The address the customer will pay FROM. On TRON and BNB Smart Chain Bitcart matches a payment to an invoice by
    its sender (verified in Bitcart's genericprocessor.py), so without this nothing is ever credited. Set once."""
    g = gw()
    if g.too_many("sender", g.client_ip(request), 20):
        return g.error(429, "rate_limited", "Too many tries. Wait a minute.")
    o = get_order(g.conn(), order_id)
    if not o:
        return g.error(404, "unknown_order", "That order doesn't exist or has been cleared.")
    try:
        body = await request.json()
        chain, address = str(body.get("chain", "")).lower(), str(body.get("address", "")).strip()
    except (ValueError, AttributeError):
        return g.error(400, "bad_request", "The request body must be a JSON object.")
    if chain in SENDER_FORMAT and not SENDER_FORMAT[chain].match(address):
        return g.error(400, "bad_address", "That doesn't look like a wallet address on this network.")
    try:
        r = await bitcart().get(f"/invoices/{o['invoice_id']}")
        r.raise_for_status()
        inv = r.json()
        method = next((p for p in inv.get("payments") or [] if str(p.get("currency", "")).lower() == chain), None)
        if method is None:
            return g.error(400, "bad_network", "This order can't be paid on that network.")
        r = await bitcart().patch(f"/invoices/{o['invoice_id']}/details", json={"id": method["id"], "address": address})
    except (httpx.HTTPError, ValueError, KeyError):
        return g.error(502, "payments_unavailable", "We can't reach the payment service right now. Try again shortly.")
    if r.status_code == 422 and "once set" in r.text:
        return g.error(409, "sender_already_set", "The paying address for this order is already set.")
    if r.status_code == 422:
        return g.error(400, "bad_address", "That address isn't valid on this network, or this order is no longer open.")
    if r.status_code >= 400:
        return g.error(502, "payments_unavailable", "We can't reach the payment service right now. Try again shortly.")
    return await check(order_id)


@router.post("/v1/checkout/{order_id}/notify")
async def notify(order_id: str):
    """Bitcart's ping. Its content is ignored: check() asks Bitcart for the real status."""
    result = await check(order_id)
    return result if not isinstance(result, dict) else {"ok": True}
