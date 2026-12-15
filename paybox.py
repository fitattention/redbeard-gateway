"""Pay-and-done on BNB Smart Chain: every order gets its OWN USDT address, and whatever lands there is credited to
that order, sent from any wallet or exchange. No "paste the wallet you pay from" step (an exchange sends from its own
address, so that step could never match a payment made from an exchange).

The addresses are made on the owner's PC from the shop wallet's seed and loaded here as a plain list
(load()). This server never holds a key that can move the money; the owner's PC collects it.
Without a loaded list nothing here runs and the checkout is exactly what it was.

Money is read, never trusted from one source: an address's USDT balance at the FINALIZED block (it can no longer be
undone), from two different public providers, and only what both show is credited. Credit rules:
  pay-as-you-go: what actually landed (an exchange that takes its fee out of the amount still gets the buyer a key);
  monthly package: once its full price has landed, in one payment or several; above the price is added as balance;
  later money to the same address (watched for an hour after the first credit): added as balance;
  under $1 is never credited on its own. Everything through checkout.apply(), in one SQLite transaction, exactly once.
"""
import asyncio
import os
import re
import secrets
import sys
import time

import checkout
import store

try:
    import alerts  # private: the owner's Telegram notices (not part of the public code)
except ImportError:
    alerts = None

CHAIN = "bnb"
USDT = "0x55d398326f99059fF775485246999027B3197955"   # USDT on BNB Smart Chain: 18 decimals, read from the chain 2026-12-09
UNIT = 10 ** 16                                        # USDT units per cent
# Measured 2026-12-09 (.verification/paybox-1209/measure_backups.log): these three answer eth_call at a block given by
# number; Binance's own refuses the "finalized" tag itself, so the finalized block's NUMBER is asked first everywhere.
RPCS = ("https://bsc-rpc.publicnode.com", "https://bsc-mainnet.public.blastapi.io", "https://bsc-dataseed.bnbchain.org")
EVERY = 15             # seconds between the watcher's rounds
AFTER = 3600           # an address is watched this long after its first credit (a second, split payment), then closed
MIN_CENTS = 100        # under $1 is never credited on its own
LOW = 500              # addresses left: the owner is told below this
NOTE = "own address"   # tells these sales from ones recorded by hand
EVM_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")
# the main wallet collect.py gathers this money into; read from the
# server's settings, never written here: this code is public and the address would show the shop's takings
MAIN = os.environ.get("REDBEARD_PAYBOX_MAIN", "").strip()
health = {"ok_at": 0, "down_since": 0, "fails": 0, "told_down": 0, "told_low": 0}  # in memory only


def load(conn, lines):
    """Adds `idx,address` lines (the list made on the owner's PC). An index already loaded must carry the same
    address; an address may appear once. Returns how many were added. All or nothing."""
    rows = []
    for n, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        idx, _, address = line.partition(",")
        if not idx.strip().isdigit() or int(idx) < 1 or not EVM_ADDRESS.match(address.strip()):
            raise ValueError(f"line {n} is not 'index,0x address' with an index from 1: {line[:60]}")
        rows.append((int(idx), address.strip()))
    if len({i for i, _ in rows}) != len(rows) or len({a.lower() for _, a in rows}) != len(rows):
        raise ValueError("the list repeats an index or an address")
    conn.execute("BEGIN IMMEDIATE")
    try:
        added = 0
        for idx, address in rows:
            have = conn.execute("SELECT address FROM pay_addresses WHERE idx = ?", (idx,)).fetchone()
            if have:
                if have[0].lower() != address.lower():
                    raise ValueError(f"index {idx} is already loaded with another address")
                continue
            if conn.execute("SELECT 1 FROM pay_addresses WHERE lower(address) = ?", (address.lower(),)).fetchone():
                raise ValueError(f"address of index {idx} is already loaded under another index")
            conn.execute("INSERT INTO pay_addresses (idx, address) VALUES (?, ?)", (idx, address))
            added += 1
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return added


def assign(conn, order_id, now):
    """The next never-used address, now this order's for good (an address is never given twice). None when the list
    is empty or used up: the order then goes through Bitcart alone, as before."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT idx, address FROM pay_addresses WHERE assigned IS NULL ORDER BY idx LIMIT 1").fetchone()
        if row:
            conn.execute("UPDATE pay_addresses SET order_id = ?, assigned = ? WHERE idx = ?", (order_id, now, row[0]))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return row[1] if row else None


def own(conn, order_id):
    """This order's address row, or None: {idx, address, credited_cents, seen_cents, closed}."""
    row = conn.execute("SELECT idx, address, credited_cents, seen_cents, closed FROM pay_addresses WHERE order_id = ?",
                       (order_id,)).fetchone()
    return dict(zip(("idx", "address", "credited_cents", "seen_cents", "closed"), row)) if row else None


async def _rpc(url, method, params):
    r = await checkout.gw().client().post(url, timeout=10, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                                                  "params": params})
    r.raise_for_status()
    body = r.json()
    if not isinstance(body, dict) or "error" in body or not isinstance(body.get("result"), (str, dict)):
        raise ValueError("bad answer")
    return body["result"]


async def _one(url, address):
    """USDT units at `address` at that provider's finalized block."""
    block = await _rpc(url, "eth_getBlockByNumber", ["finalized", False])
    number = block["number"] if isinstance(block, dict) else None
    if not isinstance(number, str) or not re.fullmatch(r"0x[0-9a-f]+", number):
        raise ValueError("bad block")
    raw = await _rpc(url, "eth_call", [{"to": USDT, "data": "0x70a08231" + address[2:].lower().rjust(64, "0")}, number])
    if not re.fullmatch(r"0x[0-9a-fA-F]{64}", raw):
        raise ValueError("bad balance")
    units = int(raw, 16)
    if units >= 10 ** 30:   # a trillion dollars: an answer to distrust, not a payment
        raise ValueError("unbelievable balance")
    return units


async def balance(address):
    """USDT units both of two providers agree are there (the smaller of their two answers), or None when fewer than
    two answered. One provider alone never moves money."""
    got = []
    for url in RPCS:
        try:
            got.append(await _one(url, address))
        except Exception:
            continue
        if len(got) == 2:
            return min(got)
    return None


def _extra(conn, o, cents, now, address):
    """A further top-up on the same key (money above a package's price, or a later payment): its own order row, so
    it is credited, booked and announced exactly like any other."""
    ref = secrets.token_urlsafe(16)
    conn.execute("INSERT INTO orders (order_id, key_hash, kind, plan, cents, invoice_id, created) VALUES (?, ?, 'topup',"
                 " NULL, ?, ?, ?)", (ref, o["key_hash"], cents, "own:" + address, now))
    return checkout.get_order(conn, ref)


def settle(conn, order_id, units, now):
    """Credits what has landed at this order's address and was not credited yet. `units` is the agreed balance.
    One SQLite transaction; the credited total is read again inside it, so two callers can never credit twice.
    Returns [(order, was_new_key)] for what was credited."""
    got = units // UNIT
    out = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        a = conn.execute("SELECT idx, address, credited_cents, closed FROM pay_addresses WHERE order_id = ?",
                         (order_id,)).fetchone()
        o = checkout.get_order(conn, order_id)
        if a and o:
            idx, address, credited, closed = a
            conn.execute("UPDATE pay_addresses SET seen_cents = ? WHERE idx = ?", (got, idx))
            pieces = []
            if closed:
                pass   # the owner's PC may be collecting it: what lands now is listed for the owner, never credited here
            elif not o["done"]:
                if o["kind"] == "topup" and got >= MIN_CENTS:
                    conn.execute("UPDATE orders SET cents = ? WHERE order_id = ?", (got, order_id))  # what landed
                    pieces.append(checkout.get_order(conn, order_id))
                elif o["kind"] in ("monthly", "plan") and got >= o["cents"]:
                    pieces.append(o)
                    if got > o["cents"]:
                        pieces.append(_extra(conn, o, got - o["cents"], now, address))
            elif got - credited >= MIN_CENTS:
                pieces.append(_extra(conn, o, got - credited, now, address))
            for p in pieces:
                new_key = store.get(conn, p["key_hash"]) is None
                checkout.apply(conn, p, now)
                # the sale row: never the Key ID nor the address, which together would tie a key to a public payment
                # for good (alerts.py keeps sales apart from keys the same way); the index is the owner's own lookup
                store.add_manual_sale(conn, now, p["cents"] / 100, p["kind"], p["plan"] if p["kind"] == "plan" else "payg",
                                      None, p["cents"] / 100, CHAIN, None, f"{NOTE} #{idx}")
                out.append((checkout.get_order(conn, p["order_id"]), new_key))
            if pieces:
                conn.execute("UPDATE pay_addresses SET credited_cents = ?, first_credit = COALESCE(first_credit, ?)"
                             " WHERE idx = ?", (got, now, idx))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return out


def announce(credited):
    for o, new_key in credited:
        if alerts:   # the owner's notice in the shape of a Bitcart invoice: never delays or touches the payment
            alerts.sale(o, {"metadata": {"renewal": not new_key}, "sent_amount": o["cents"] / 100, "tx_hashes": [],
                            "payments": [{"is_used": True, "currency": CHAIN, "symbol": "usdt"}]})


async def look(conn, order_id, now=None):
    """Reads this order's address and credits what landed. False when the chain could not be read."""
    a = own(conn, order_id)
    if not a or a["closed"]:
        return True
    units = await balance(a["address"])
    now = now or int(time.time())
    if units is None:
        health["fails"] += 1
        health["down_since"] = health["down_since"] or now
        return False
    health["ok_at"], health["fails"], health["down_since"] = now, 0, 0
    if units // UNIT != a["seen_cents"] or units // UNIT > a["credited_cents"]:
        announce(settle(conn, order_id, units, now))
    return True


def close_old(conn, now):
    """Stops watching an address an hour after its first credit, or once its order is past a week or gone. "Gone"
    only counts 10 minutes after the address was given: checkout.create() gives it BEFORE asking Bitcart and saving
    the order row, and a round in that gap closed a brand-new order's address (found by e2e_checkout.cjs, 9 Dec)."""
    conn.execute("UPDATE pay_addresses SET closed = 1 WHERE closed = 0 AND assigned IS NOT NULL AND ("
                 " first_credit < ? OR assigned < ? OR (assigned < ? AND (order_id IS NULL"
                 " OR order_id NOT IN (SELECT order_id FROM orders))))",
                 (now - AFTER, now - checkout.KEEP_UNFINISHED, now - 600))


def counts(conn):
    """Addresses left, being watched, used; cents credited and last seen on open addresses."""
    left, open_, used = conn.execute(
        "SELECT sum(assigned IS NULL), sum(assigned IS NOT NULL AND closed = 0), sum(assigned IS NOT NULL)"
        " FROM pay_addresses").fetchone()
    return {"left": left or 0, "watching": open_ or 0, "used": used or 0, "ok_at": health["ok_at"],
            "fails": health["fails"]}


async def tell(text):
    if alerts and alerts.TOKEN and alerts.CHAT:
        await alerts._send(text)


async def round_once(conn, now=None):
    now = now or int(time.time())
    close_old(conn, now)
    for (order_id,) in conn.execute("SELECT order_id FROM pay_addresses WHERE assigned IS NOT NULL AND closed = 0"
                                    " ORDER BY assigned").fetchall():
        await look(conn, order_id, now)
    c = counts(conn)
    if c["watching"] and health["down_since"] and now - health["down_since"] >= 600 and now - health["told_down"] > 3600:
        health["told_down"] = now
        await tell("🔴 <b>Pay-and-done can't read BNB Smart Chain</b>\n<i>No two providers have answered for 10 minutes."
                   "</i>\nPayments are safe on their addresses and will be credited when reading works again.")
    if (c["used"] or c["left"]) and c["left"] < LOW and now - health["told_low"] > 86400:
        health["told_low"] = now
        await tell(f"🟠 <b>Pay-and-done: {c['left']} order addresses left</b>\n<i>Make and load more from the PC"
                   " (derive.py, then load them).</i>")


async def watch():
    """The gateway's background reader: every EVERY seconds, every address still watched."""
    while True:
        try:
            await round_once(checkout.gw().conn())
        except Exception as err:
            print(f"paybox round failed: {type(err).__name__}: {err}", file=sys.stderr)
        await asyncio.sleep(EVERY)
