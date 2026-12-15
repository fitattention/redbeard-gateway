"""The runnable check. Run: .venv\\Scripts\\python.exe test_gateway.py  (prints PASS lines, exits 1 on a failure)."""
import calendar
import sqlite3

import meter
import store

SUN = calendar.timegm((2026, 10, 18, 0, 0, 0))  # a Sunday, 00:00 UTC
HOUR, DAY = 3600, 86400


def plan_key(plan="starter", paid_days=30, now=SUN):
    k = store.Key(key_hash="x", plan=plan, paid_until=now + paid_days * DAY)
    meter.refresh(k, now)
    return k


def test_week_start():
    assert meter.week_start(SUN) == SUN
    assert meter.week_start(SUN + 4 * DAY + 12 * HOUR) == SUN          # Thursday noon
    assert meter.week_start(SUN - 1) == SUN - 7 * DAY                   # Saturday 23:59:59


def test_blocked_and_windows():
    now = SUN + 10 * HOUR
    assert meter.blocked(plan_key(paid_days=0), now)[0] == "expired"     # paid_until == now: ran out
    k = store.Key(key_hash="x", plan="starter")                          # never paid
    meter.refresh(k, now)
    assert meter.blocked(k, now) == ("expired", None)
    k = plan_key()
    assert meter.blocked(k, now) is None
    limits = meter.PLANS["starter"]
    meter.charge(k, prompt_tokens=8_000, completion_tokens=limits["five_hour"] - 800, now=now)  # 8,000 read = 800
    assert (k.fh_start, k.fh_used, k.wk_used) == (now, limits["five_hour"], limits["five_hour"])
    assert meter.blocked(k, now + HOUR) == ("five_hour", now + 5 * HOUR)
    meter.refresh(k, now + 5 * HOUR)                                       # window over
    assert (k.fh_start, k.fh_used, k.wk_used) == (None, 0, limits["five_hour"])
    assert meter.blocked(k, now + 5 * HOUR) is None
    k.wk_used = limits["weekly"]
    assert meter.blocked(k, now + 5 * HOUR) == ("weekly", SUN + 7 * DAY)
    meter.refresh(k, SUN + 7 * DAY)                                        # new week
    assert k.wk_used == 0 and meter.blocked(k, SUN + 7 * DAY) is None


def test_payg():
    k = store.Key(key_hash="x", plan="payg", balance_micros=5_000_000)    # $5
    assert meter.blocked(k, SUN) is None
    meter.charge(k, prompt_tokens=1_000, completion_tokens=100, now=SUN)
    assert k.balance_micros == 5_000_000 - 100 * 5 - 1_000 // 2               # $5 per million written, $0.50 read
    meter.charge(k, prompt_tokens=1_000_000, completion_tokens=0, now=SUN, cached_tokens=1_000_000)
    assert k.balance_micros == 5_000_000 - 1_000 - 50_000                   # re-read from the cache: $0.05 a million
    meter.charge(k, prompt_tokens=1, completion_tokens=0, now=SUN)
    assert k.balance_micros == 5_000_000 - 51_000 - 1                       # half a millionth rounds up, never down
    assert meter.counted(100, 10, cached_tokens=500) == 10 + 100 // 100    # more cached than read: capped at read
    assert (k.fh_used, k.wk_used) == (0, 0)                                # pay-as-you-go has no windows
    k.balance_micros = 0
    assert meter.blocked(k, SUN) == ("balance", None)


def test_extra_usage():
    now = SUN + 10 * HOUR
    limits = meter.PLANS["starter"]
    k = plan_key()
    k.balance_micros = k.balance_cap = 3_000_000                           # a Starter key holding $3 of credit
    meter.charge(k, prompt_tokens=800, completion_tokens=900, now=now)     # within the allowance: the plan pays
    assert k.balance_micros == 3_000_000 and k.fh_used == 980              # 900 + 800 / 10
    k.fh_used = limits["five_hour"]                                        # 5-hour allowance used up
    assert meter.plan_stop(k, now + HOUR) == ("five_hour", now + 5 * HOUR)
    assert meter.blocked(k, now + HOUR) is None                            # ...but the credit carries on
    meter.charge(k, prompt_tokens=1_000, completion_tokens=100, now=now + HOUR)
    assert k.balance_micros == 3_000_000 - 100 * 5 - 1_000 // 2 and k.fh_used == limits["five_hour"]  # credit paid
    k.balance_micros = 0
    assert meter.blocked(k, now + HOUR) == ("five_hour", now + 5 * HOUR)   # no credit left: wait for the window
    k.balance_micros = -500                                                # a reply that cost more than was left
    assert meter.blocked(k, now + HOUR) == ("five_hour", now + 5 * HOUR)
    k = plan_key(paid_days=0)                                              # the plan has ended...
    assert meter.blocked(k, now) == ("expired", SUN)
    k.balance_micros = 2_000_000                                           # ...with $2 of credit left: it works
    assert meter.blocked(k, now) is None
    meter.charge(k, prompt_tokens=0, completion_tokens=1_000, now=now)
    assert k.balance_micros == 2_000_000 - 5_000 and (k.fh_used, k.wk_used) == (0, 0)


def test_extend():
    k = store.Key(key_hash="x", plan="power")
    meter.extend(k, SUN)
    assert k.paid_until == SUN + 30 * DAY
    meter.extend(k, SUN + DAY)                                             # paid again early: stacks
    assert k.paid_until == SUN + 60 * DAY
    meter.extend(k, SUN + 90 * DAY)                                        # paid after running out: from today
    assert k.paid_until == SUN + 120 * DAY


def test_store():
    raw = store.new_raw_key()
    assert raw.startswith("rb_") and len(raw) == 46 and raw != store.new_raw_key()
    conn = store.connect(":memory:")
    k = store.Key(key_hash=store.hash_key(raw), plan="max", paid_until=SUN)
    store.put(conn, k)
    assert store.get(conn, store.hash_key(raw)) == k
    assert store.get(conn, store.hash_key(raw + "x")) is None
    k.fh_used = 7
    store.put(conn, k)                                                     # writing again replaces, not duplicates
    assert store.get(conn, k.key_hash).fh_used == 7
    assert conn.execute("SELECT count(*) FROM keys").fetchone()[0] == 1
    assert raw not in str(conn.execute("SELECT * FROM keys").fetchall())  # the raw key is never stored
    try:
        store.put(conn, store.Key(key_hash="y", plan="free"))
        raise AssertionError("an unknown plan was accepted")
    except sqlite3.IntegrityError:
        pass
    import os, tempfile                                                     # a key file from before balance_cap
    path = os.path.join(tempfile.mkdtemp(), "old.db")
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE keys (key_hash TEXT PRIMARY KEY, plan TEXT NOT NULL, paid_until INTEGER, balance_micros"
                " INTEGER NOT NULL, fh_start INTEGER, fh_used INTEGER NOT NULL, wk_start INTEGER NOT NULL,"
                " wk_used INTEGER NOT NULL, revoked INTEGER NOT NULL)")
    old.execute("INSERT INTO keys VALUES ('z', 'payg', NULL, 5000000, NULL, 0, 0, 0, 0)")
    old.commit(); old.close()
    for opened in range(2):                                                 # opened twice: added once, kept
        conn = store.connect(path)
        k = store.get(conn, "z")
        assert k.balance_micros == 5_000_000 and k.balance_cap == 0 and k.paid_micros == 7_000_000 * opened
        assert (k.month_micros, k.month_until) == (9_000_000 * opened, SUN * opened)  # the monthly columns arrive too
        k.paid_micros, k.month_micros, k.month_until = 7_000_000, 9_000_000, SUN
        store.put(conn, k)
        assert store.get(conn, "z").paid_micros == 7_000_000
        conn.close()


def test_monthly():
    """A monthly package: credit good for 30 days, spent before the ordinary balance, carried over only by renewing."""
    paid, got = meter.MONTHLY["monthly"]
    assert all(credit > cents > 0 for cents, credit in meter.MONTHLY.values())      # each gives more than it costs
    k = store.Key(key_hash="x", plan="payg")
    meter.refresh(k, SUN)
    assert meter.blocked(k, SUN) == ("balance", None)                               # an empty key
    meter.add_month(k, "monthly", SUN)
    assert (k.month_micros, k.month_until, k.balance_micros) == (got * 10_000, SUN + 30 * DAY, 0)
    assert meter.credit_left(k) == 30_000_000 and meter.blocked(k, SUN) is None
    meter.charge(k, prompt_tokens=0, completion_tokens=1_000, now=SUN)              # $0.005: off the monthly credit
    assert (k.month_micros, k.balance_micros) == (30_000_000 - 5_000, 0)
    k.balance_micros = 5_000_000                                                    # also $5 from a pack
    meter.charge(k, prompt_tokens=0, completion_tokens=1_000, now=SUN + DAY)
    assert (k.month_micros, k.balance_micros) == (30_000_000 - 10_000, 5_000_000)   # monthly first, the pack untouched
    k.month_micros = 3_000                                                          # less monthly left than a reply
    meter.charge(k, prompt_tokens=0, completion_tokens=1_000, now=SUN + DAY)        # costs: the rest comes off the pack
    assert (k.month_micros, k.balance_micros) == (0, 5_000_000 - 2_000)
    meter.charge(k, prompt_tokens=0, completion_tokens=1_000, now=SUN + DAY)        # monthly at zero: the pack pays
    assert (k.month_micros, k.balance_micros) == (0, 5_000_000 - 7_000)
    # the 30 days end: the monthly credit is gone, the pack balance is not
    k = store.Key(key_hash="x", plan="payg", balance_micros=2_000_000)
    meter.add_month(k, "monthly", SUN)
    meter.refresh(k, SUN + 30 * DAY - 1)
    assert k.month_micros == 30_000_000                                             # one second before the end
    meter.refresh(k, SUN + 30 * DAY)
    assert (k.month_micros, k.month_until, k.balance_micros) == (0, 0, 2_000_000)
    meter.refresh(k, SUN + 31 * DAY)                                                # again: nothing more happens
    assert (k.month_micros, k.month_until, k.balance_micros) == (0, 0, 2_000_000)
    k.balance_micros = 0
    assert meter.blocked(k, SUN + 31 * DAY) == ("balance", None)
    # renewing before the end carries what is left into the new 30 days (counted from the renewal, not stacked)
    k = store.Key(key_hash="x", plan="payg")
    meter.add_month(k, "monthly", SUN)
    k.month_micros = 10_000_000
    meter.add_month(k, "monthly_plus", SUN + 20 * DAY)
    assert (k.month_micros, k.month_until) == (10_000_000 + 75_000_000, SUN + 50 * DAY)
    # renewing after the end: the old remainder is NOT brought back
    k = store.Key(key_hash="x", plan="payg")
    meter.add_month(k, "monthly", SUN)
    meter.add_month(k, "monthly", SUN + 30 * DAY)                                   # exactly at the end counts as ended
    assert (k.month_micros, k.month_until) == (30_000_000, SUN + 60 * DAY)
    # a pack balance a few cents under zero does not block a key that holds monthly credit, and stays as it was
    k = store.Key(key_hash="x", plan="payg", balance_micros=-20_000)
    meter.add_month(k, "monthly", SUN)
    assert meter.blocked(k, SUN) is None
    meter.charge(k, prompt_tokens=0, completion_tokens=1_000, now=SUN)
    assert (k.month_micros, k.balance_micros) == (30_000_000 - 5_000, -20_000)
    k.month_micros = 10_000                                                         # 1 cent of monthly, 2 cents owed
    assert meter.blocked(k, SUN) == ("balance", None)                               # nothing spendable in all
    # a key with an old plan: the plan pays while it can, then the monthly credit carries on like any credit
    now = SUN + 10 * HOUR
    k = plan_key()
    meter.add_month(k, "monthly", now)
    meter.charge(k, prompt_tokens=0, completion_tokens=900, now=now)
    assert k.month_micros == 30_000_000 and k.fh_used == 900                        # the plan paid
    k.fh_used = meter.PLANS["starter"]["five_hour"]
    assert meter.blocked(k, now + HOUR) is None
    meter.charge(k, prompt_tokens=0, completion_tokens=1_000, now=now + HOUR)
    assert k.month_micros == 30_000_000 - 5_000 and k.balance_micros == 0
    for bad in ("max", "", None):                                                   # not a monthly package
        try:
            meter.add_month(store.Key(key_hash="x", plan="payg"), bad, SUN)
            raise AssertionError(f"accepted {bad!r}")
        except KeyError:
            pass


# ---------- end to end: a fake kitchen behind the real gateway ----------
import asyncio
import json
import threading
import time

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

import app as gateway
import stats

kitchen = FastAPI()
seen = []                       # what the kitchen received
kitchen_mode = {"usage": True, "slow": 0.0}


@kitchen.post("/v1/chat/completions")
async def fake_kitchen(request: Request):
    body = await request.json()
    seen.append(body)
    if not body.get("stream"):
        await asyncio.sleep(kitchen_mode["slow"])
        return {"choices": [{"message": {"content": "Hello"}}],  # 60 of the 80 read were in the model's cache
                "usage": {"prompt_tokens": 80, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 60}}}

    async def pieces():
        for word in ["Hel", "lo"] + ["."] * (40 if kitchen_mode["slow"] else 0):
            yield "data: " + json.dumps({"choices": [{"delta": {"content": word}}]}) + "\n\n"
            await asyncio.sleep(kitchen_mode["slow"])
        if kitchen_mode["usage"] and body.get("stream_options", {}).get("include_usage"):
            written = 1000 if kitchen_mode["slow"] else 2  # big when slow, so a full charge is easy to tell apart
            yield ('data: {"choices":[],"usage":{"prompt_tokens":80,"completion_tokens":%d,'
                   '"prompt_tokens_details":{"cached_tokens":60}}}\n\n' % written)
        yield "data: [DONE]\n\n"
    return StreamingResponse(pieces(), media_type="text/event-stream")


def fresh_gateway():
    """In-memory keys, the fake kitchen as the only model, rate limits cleared."""
    gateway.app.state.conn = store.connect(":memory:")
    gateway.UPSTREAMS = {"sherlock": "http://kitchen"}
    gateway.hits.clear()
    gateway.waiting.clear()
    gateway.RETRY_FOR = 0           # refuse at the first failure, as before; test_tries_again sets its own
    seen.clear()
    kitchen_mode.update(usage=True, slow=0.0)
    stats._db = stats.connect(":memory:")
    stats._hour, stats._keys, stats._open = 0, set(), {}


def add_key(plan="starter", **fields):
    raw = store.new_raw_key()
    k = store.Key(key_hash=store.hash_key(raw), plan=plan, **fields)
    if plan != "payg" and "paid_until" not in fields:
        meter.extend(k, int(time.time()))
    store.put(gateway.app.state.conn, k)
    return raw, k.key_hash


def used(key_hash):
    return store.get(gateway.app.state.conn, key_hash)


async def run_e2e():
    fresh_gateway()
    gateway.app.state.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=kitchen))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://gw") as gw:
        raw, h = add_key()
        auth = {"Authorization": f"Bearer {raw}"}
        ask = {"model": "sherlock", "messages": [{"role": "user", "content": "hi"}]}

        assert (await gw.get("/v1/healthz")).json() == {"status": "ok"}
        assert (await gw.get("/v1/models")).status_code == 401                       # no key
        assert (await gw.get("/v1/models", headers=auth)).json()["data"][0]["id"] == "sherlock"

        s = (await gw.get("/v1/status")).json()                                       # public status page feed
        assert [c["id"] for c in s["components"]][:2] == ["website", "api"]
        assert any(c["id"] == "sherlock" for c in s["components"]) and s["overall"] in ("operational", "degraded")
        # the status page and the uptime strip (test_uptime) must call the model by the same name: they did not until
        # 2026-12-07, when the status page still said "Sherlock" beside an uptime strip saying "Sherlock 2.0"
        assert [c["name"] for c in s["components"]] == ["Website", "API", gateway.shown("sherlock")]
        for bad in ({}, {"Authorization": "Bearer rb_wrong"}, {"Authorization": raw}):
            r = await gw.post("/v1/chat/completions", json=ask, headers=bad)
            assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_key"
        assert seen == []                                                             # nothing reached the kitchen

        r = await gw.post("/v1/chat/completions", json=ask, headers=auth)             # plain reply
        assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "Hello"
        assert used(h).fh_used == 5 + 20 // 10 + 60 // 100                          # written + read + cache
        note = gateway.NOTE.format(name="Sherlock")                                   # the hidden note + seed
        m = seen[-1]["messages"]
        assert m[0] == {"role": "system", "content": note}                            # note first
        assert m[-1] == {"role": "user", "content": "hi"}                             # real message last, untouched
        assert sum(1 for x in m if x["role"] == "system") == 1                        # exactly one system message
        assert [x["role"] for x in m] == ["system", "user", "assistant", "user"]  # one seed exchange between
        assert any("RedBeard" in x["content"] for x in m if x["role"] == "assistant")
        app_sys = {"role": "system", "content": "You are opencode."}
        await gw.post("/v1/chat/completions", json={**ask, "messages": [app_sys, ask["messages"][0]]}, headers=auth)
        m = seen[-1]["messages"]
        assert m[0]["content"] == note + "\n\nYou are opencode."                      # merged into the app's system
        assert sum(1 for x in m if x["role"] == "system") == 1                        # merged, not a second one
        assert m[-1] == {"role": "user", "content": "hi"}
        parts = {"role": "system", "content": [{"type": "text", "text": "You are opencode."}]}
        await gw.post("/v1/chat/completions", json={**ask, "messages": [parts, ask["messages"][0]]}, headers=auth)
        assert seen[-1]["messages"][0]["content"] == [{"type": "text", "text": note + "\n\n"}, parts["content"][0]]
        assert "Sherlock" in note and "RedBeard" in note

        r = await gw.post("/v1/chat/completions", json={**ask, "stream": True}, headers=auth)
        assert r.status_code == 200 and "Hel" in r.text and '"usage"' in r.text
        assert seen[-1]["stream_options"] == {"include_usage": True, "continuous_usage_stats": True}
        assert used(h).fh_used == 3 * 7 + 2 + 2                                      # 3 plain replies so far

        kitchen_mode["usage"] = False                                                 # kitchen forgets usage
        before = used(h).fh_used
        r = await gw.post("/v1/chat/completions", json={**ask, "stream": True}, headers=auth)
        assert r.status_code == 200 and used(h).fh_used > before                      # estimate still charged
        kitchen_mode["usage"] = True

        r = await gw.post("/v1/chat/completions", json={**ask, "model": "gpt-5"}, headers=auth)
        assert r.status_code == 404
        for junk in (b"not json", b"[1, 2]", b""):
            r = await gw.post("/v1/chat/completions", content=junk, headers=auth)
            assert r.status_code == 400, junk

        n = len(seen)
        k = used(h); k.fh_used = meter.PLANS["starter"]["five_hour"]; store.put(gateway.app.state.conn, k)  # 5-hour full
        r = await gw.post("/v1/chat/completions", json=ask, headers=auth)
        assert r.status_code == 429 and r.json()["error"]["window"] == "five_hour"
        raw2, _ = add_key(paid_until=int(time.time()) - 1)                           # 30 days over
        r = await gw.post("/v1/chat/completions", json=ask, headers={"Authorization": f"Bearer {raw2}"})
        assert r.status_code == 402 and r.json()["error"]["code"] == "plan_expired"
        raw3, _ = add_key("payg", balance_micros=0)                                    # empty balance
        r = await gw.post("/v1/chat/completions", json=ask, headers={"Authorization": f"Bearer {raw3}"})
        assert r.status_code == 402 and r.json()["error"]["code"] == "balance_empty"
        raw4, h4 = add_key(revoked=1)                                                  # revoked
        r = await gw.post("/v1/chat/completions", json=ask, headers={"Authorization": f"Bearer {raw4}"})
        assert r.status_code == 401
        assert len(seen) == n                                                          # none reached the kitchen

        raw5, h5 = add_key("payg", balance_micros=5_000_000)                           # pay-as-you-go
        r = await gw.post("/v1/chat/completions", json=ask, headers={"Authorization": f"Bearer {raw5}"})
        assert r.status_code == 200 and used(h5).balance_micros == 5_000_000 - (25 + 10 + 3)  # 5, 20, 60 cached

        r = await gw.post("/v1/session", json={"key": raw5})                         # the panel
        assert r.status_code == 200 and r.json()["balance"] == {"currency": "USD", "minor": 499, "used_percent": 0.0}
        assert r.json()["key_hint"] == "••••" + raw5[-4:]
        assert r.json()["key_id"] == store.hash_key(raw5)[:8]                         # what support looks up
        raw6, _ = add_key("payg", balance_micros=2_000_000, balance_cap=5_000_000)    # $2 left of a $5 tank
        r = await gw.post("/v1/session", json={"key": raw6})                          # bar reads 60% spent
        assert r.json()["balance"] == {"currency": "USD", "minor": 200, "used_percent": 60.0}
        k6 = store.get(gateway.app.state.conn, store.hash_key(raw6))                 # a $5 gift on that key
        k6.balance_micros += 5_000_000; k6.gift_micros += 5_000_000
        k6.balance_cap = max(k6.balance_cap, k6.balance_micros); store.put(gateway.app.state.conn, k6)
        r = await gw.post("/v1/session", json={"key": raw6})                          # $7 in a $7 tank, and it says so
        assert r.json()["balance"] == {"currency": "USD", "minor": 700, "used_percent": 0.0, "gift_minor": 500}
        k = used(h); k.balance_micros = k.balance_cap = 1_000_000; store.put(gateway.app.state.conn, k)  # + $1 extra
        r = await gw.post("/v1/chat/completions", json=ask, headers=auth)            # 5-hour window still full
        assert r.status_code == 200 and used(h).balance_micros == 1_000_000 - (25 + 10 + 3)
        assert used(h).fh_used == meter.PLANS["starter"]["five_hour"]                # the plan's counters untouched
        r = await gw.post("/v1/session", json={"key": raw})                          # the panel: plan AND credit
        assert len(r.json()["windows"]) == 2 and r.json()["balance"]["minor"] == 99
        r = await gw.get("/v1/usage", headers={"Authorization": f"Bearer {raw}"})
        assert [w["used_percent"] for w in r.json()["windows"]] == [100.0, round(100 * used(h).wk_used / meter.PLANS["starter"]["weekly"], 1)]
        assert '"limit"' not in r.text and '"used"' not in r.text                    # token numbers stay private
        assert (await gw.post("/v1/session", json={"key": "rb_nope"})).status_code == 401
        assert (await gw.post("/v1/session", content=b"junk")).status_code == 401

        gateway.hits.clear()
        codes = [(await gw.post("/v1/session", json={"key": "rb_nope"})).status_code for _ in range(21)]
        assert codes[:20] == [401] * 20 and codes[20] == 429                           # guessing slowed

        gateway.hits.clear()
        raw6, _ = add_key("max")
        n = gateway.PER_KEY_PER_MINUTE
        codes = [(await gw.post("/v1/chat/completions", json=ask,
                                headers={"Authorization": f"Bearer {raw6}"})).status_code for _ in range(n + 1)]
        assert codes[:n] == [200] * n and codes[n] == 429                              # flood on one key

        gateway.hits.clear()                                                          # kitchen down
        gateway.app.state.client = httpx.AsyncClient()
        gateway.UPSTREAMS = {"sherlock": "http://127.0.0.1:9"}
        r = await gw.post("/v1/chat/completions", json=ask, headers={"Authorization": f"Bearer {raw6}"})
        assert r.status_code == 502 and r.json()["error"]["code"] == "model_unreachable"
        assert r.json()["error"]["message"].startswith("We're updating Sherlock") and "redbeard.live/status/" in r.json()["error"]["message"]

    tables = [t for (t,) in gateway.app.state.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    assert tables == ["keys", "orders", "manual_sales", "pay_addresses"]               # nothing else is kept
    cols = [c[1] for c in gateway.app.state.conn.execute("PRAGMA table_info(pay_addresses)")]   # an address per order:
    assert cols == ["idx", "address", "order_id", "assigned", "credited_cents", "seen_cents", "first_credit", "closed"]
    assert "hi" not in str(gateway.app.state.conn.execute("SELECT * FROM keys").fetchall())


def test_end_to_end():
    asyncio.run(run_e2e())


def test_checkout_lists_tron_last():
    """The checkout page opens on the first network listed: TRON, the dear one to send on, goes last, the others
    keep the payment processor's order. An invoice with no TRON, or only TRON, is left as it is."""
    import checkout
    pay = lambda chain: {"payment_address": "a-" + chain, "currency": chain, "symbol": "usdt", "contract": "c"}
    order = {"cents": 500, "kind": "topup", "plan": None}
    chains = lambda given: [m["chain"] for m in checkout.view({"status": "new", "payments": [pay(c) for c in given]}, order)["methods"]]
    assert chains(["trx", "bnb", "matic", "eth"]) == ["bnb", "matic", "eth", "trx"]
    assert chains(["bnb", "trx", "eth"]) == ["bnb", "eth", "trx"]
    assert chains(["matic", "eth"]) == ["matic", "eth"] and chains(["trx"]) == ["trx"] and chains([]) == []


def test_note_without_seed():
    """The website chat's requests get the identity note and no seed exchange; every other client keeps both.
    With or without instructions of the client's own, the real message stays last and untouched."""
    note = gateway.NOTE.format(name="Sherlock")
    for own in (None, "You are the chat."):
        for seeded in (True, False):
            msgs = ([{"role": "system", "content": own}] if own else []) + [{"role": "user", "content": "hi"}]
            payload = {"model": "sherlock", "messages": msgs}
            gateway.add_note(payload, seeded=seeded)
            sent = payload["messages"]
            assert [m["role"] for m in sent] == (["system", "user", "assistant", "user"] if seeded else ["system", "user"])
            assert sent[0]["content"] == (note + "\n\n" + own if own else note)
            assert sent[-1] == {"role": "user", "content": "hi"}
    payload = {"model": "sherlock", "messages": "junk"}                # the kitchen refuses it; nothing to add to
    gateway.add_note(payload, seeded=False)
    assert payload["messages"] == "junk"
    payload = {"model": "sherlock", "messages": []}
    gateway.add_note(payload, seeded=False)
    assert [m["role"] for m in payload["messages"]] == ["system"]


def test_stats():
    """The owner's anonymous hourly totals: split by plan and source, refusals by type, speed against the bar, no key
    and no content stored, and a broken stats file never costs a customer a reply."""
    async def run():
        fresh_gateway()
        gateway.app.state.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=kitchen))
        real_search = gateway.run_search
        async def fake_search(q, limit=5):
            return [{"title": "t", "url": "https://example.com", "snippet": ""}]
        gateway.run_search = fake_search
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://gw") as gw:
                raw, h = add_key("power")
                auth = {"Authorization": f"Bearer {raw}"}
                browser = {**auth, "Origin": "https://redbeard.live"}
                ask = {"model": "sherlock", "messages": [{"role": "user", "content": "secret words"}]}
                assert (await gw.post("/v1/chat/completions", json=ask, headers=auth)).status_code == 200
                assert (await gw.post("/v1/chat/completions", json={**ask, "stream": True}, headers=browser)).status_code == 200
                sent = seen[-1]["messages"]                          # a browser: the note, and no seed exchange
                assert [x["role"] for x in sent] == ["system", "user"] and sent[0]["content"] == gateway.NOTE.format(name="Sherlock")
                assert (await gw.get("/v1/web_search?q=secret", headers=browser)).status_code == 200
                k = used(h); k.fh_used = meter.PLANS["power"]["five_hour"]; store.put(gateway.app.state.conn, k)
                assert (await gw.post("/v1/chat/completions", json=ask, headers=auth)).status_code == 429
                raw2, _ = add_key("max", paid_until=int(time.time()) - 1)
                await gw.post("/v1/chat/completions", json=ask, headers={"Authorization": f"Bearer {raw2}"})

                hourly, load = stats.rows(0)
                by = {(r["plan"], r["source"]): r for r in hourly}
                api, chat = by[("power", "api")], by[("power", "chat")]
                assert (api["requests"], api["prompt_tokens"], api["completion_tokens"], api["limit_5h"]) == (1, 80, 5, 1)
                assert api["cached_tokens"] == 60                                # the remembered part
                assert (chat["requests"], chat["completion_tokens"], chat["waited"], chat["cut"]) == (1, 2, 1, 0)
                assert chat["searches"] == 1 and chat["gen_tokens"] == 0          # 2 tokens: too short for a speed
                assert by[("max", "api")]["expired"] == 1 and by[("max", "api")]["requests"] == 0
                assert len(load) == 1 and load[0]["at_once"] == 1 and load[0]["keys"] == 1
                dump = str(stats.db().execute("SELECT * FROM hourly").fetchall() + load)
                assert h not in dump and raw not in dump and "secret" not in dump   # no key, no content
                assert [r[1] for r in stats.db().execute("PRAGMA table_info(hourly)")] == ["hour", "plan", "source", *stats.COUNTS]

                stats.finish("max", "api", 10, 100, waited=0.5, writing=5.0)     # 20 tokens a second: slow
                stats.finish("max", "api", 10, 400, waited=0.5, writing=5.0)     # 80 a second: fast
                r = {(x["plan"], x["source"]): x for x in stats.rows(0)[0]}[("max", "api")]
                assert (r["gen_tokens"], r["gen_ms"], r["timed"], r["slow"], r["wait_ms"], r["waited"]) == (500, 10_000, 2, 1, 1000, 2)

                t1, t2 = stats.start("a"), stats.start("b")                      # two replies at once
                stats.end(t1); stats.end(t2); stats.end(t2)                      # ending twice is harmless
                assert stats.rows(0)[1][0]["at_once"] == 2 and stats.rows(0)[1][0]["keys"] == 3
                stats.start("c", now=time.time() - 2 * stats.STALE)              # a reply that never reported back...
                stats.start("d")
                assert len(stats._open) == 1                                     # ...is dropped, not counted forever

                stats._db = sqlite3.connect(":memory:")                          # broken stats file: no tables
                raw3, h3 = add_key("power")
                for stream in (True, False):
                    r = await gw.post("/v1/chat/completions", json={**ask, "stream": stream},
                                      headers={"Authorization": f"Bearer {raw3}", "Origin": "x"})
                    assert r.status_code == 200 and "Hel" in r.text              # the customer still gets the reply
                assert used(h3).fh_used > 0                                      # and is still charged
        finally:
            gateway.run_search = real_search
    asyncio.run(run())


def test_search_order():
    """Web search: our SearXNG first (merged engines); DuckDuckGo when SearXNG is unset, down or finds nothing; only
    http(s) links pass (they become clickable sources in the chat)."""
    ddg_html = ('<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fddg.example%2Fp&amp;rut=x">DDG hit</a>'
                '<a class="result__snippet" href="x">from ddg</a>')
    mode = {"searx": "ok"}

    def handler(request):
        if request.url.host == "searx.local":
            if mode["searx"] == "down":
                raise httpx.ConnectError("searxng down")
            assert request.url.params["format"] == "json" and request.url.params["q"] == "two words"
            results = [] if mode["searx"] == "empty" else [
                {"title": "Merged", "url": "https://merged.example/a", "content": "seen by google and brave"},
                {"title": "Bad", "url": "javascript:alert(1)", "content": "x"}]
            return httpx.Response(200, json={"results": results})
        if request.url.host == "html.duckduckgo.com":
            return httpx.Response(200, text=ddg_html)
        raise AssertionError(f"unexpected request to {request.url}")

    real = (gateway.app.state.client, gateway.SEARXNG, gateway.BRAVE_KEY)
    gateway.app.state.client, gateway.BRAVE_KEY = httpx.AsyncClient(transport=httpx.MockTransport(handler)), ""
    try:
        run = lambda: asyncio.run(gateway.run_search("  two \n words "))
        gateway.SEARXNG = "http://searx.local:18888/"
        assert run() == [{"title": "Merged", "url": "https://merged.example/a", "snippet": "seen by google and brave"}]
        for m in ("empty", "down"):
            mode["searx"] = m
            assert run() == [{"title": "DDG hit", "url": "https://ddg.example/p", "snippet": "from ddg"}], m
        gateway.SEARXNG, mode["searx"] = "", "ok"                    # not configured: DuckDuckGo as before
        assert run()[0]["title"] == "DDG hit"
        assert asyncio.run(gateway.run_search("   ")) == []
    finally:
        gateway.app.state.client, gateway.SEARXNG, gateway.BRAVE_KEY = real


def test_uptime():
    """The /v1/uptime feed: 90 slots, today reflects the samples, days with no sample read as null (never faked up)."""
    import sqlite3
    from datetime import datetime, timezone
    gateway.app.state.uptime = sqlite3.connect(":memory:")
    gateway.app.state.uptime.execute("CREATE TABLE uptime(day TEXT, component TEXT, up INT, total INT, "
                                      "PRIMARY KEY(day, component))")
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    gateway.app.state.uptime.execute("INSERT INTO uptime VALUES(?,?,?,?)", (today, "sherlock", 280, 288))
    gateway.app.state.uptime.commit()
    gateway.hits.clear()

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://gw") as gw:
            j = (await gw.get("/v1/uptime")).json()
            assert j["days"] == 90
            sh = next(c for c in j["components"] if c["id"] == "sherlock")
            assert sh["name"] == gateway.shown("sherlock")           # the same name the status page gives it
            assert len(sh["bars"]) == 90
            assert sh["bars"][-1]["pct"] == round(280 / 288, 4)      # today, from the sample
            assert sh["bars"][0]["pct"] is None                      # 90 days ago, no sample -> blank
            assert sh["uptime_pct"] == round(100 * 280 / 288, 2)
    asyncio.run(run())
    gateway.app.state.uptime.close()
    gateway.app.state.uptime = None


def serve(asgi, port):
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(asgi, host="127.0.0.1", port=port, log_level="error", access_log=False))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    return server


def test_hang_up_mid_reply():
    """Real sockets: the reply streams through piece by piece, and a customer who leaves is still charged."""
    fresh_gateway()
    kitchen_mode["slow"] = 0.05
    gateway.app.state.client = None                                  # a real client, made inside the server
    gateway.UPSTREAMS = {"sherlock": "http://127.0.0.1:18952"}
    servers = [serve(kitchen, 18952), serve(gateway.app, 18951)]
    try:
        raw, h = add_key()
        ask = {"model": "sherlock", "messages": [{"role": "user", "content": "hi"}], "stream": True}
        started = time.time()
        with httpx.stream("POST", "http://127.0.0.1:18951/v1/chat/completions", json=ask,
                          headers={"Authorization": f"Bearer {raw}"}, timeout=10) as r:
            first = next(r.iter_raw())
        assert b"Hel" in first and time.time() - started < 1.5      # arrived before the kitchen finished
        for _ in range(60):                                          # the gateway notices the hang-up
            if used(h).fh_used > 0:
                break
            time.sleep(0.05)
        assert 0 < used(h).fh_used < 100                             # an estimate; the full reply would be 1010
        assert stats.at_once(h) == 0                                 # and the place it held is free again
    finally:
        for s in servers:
            s.should_exit = True


def test_at_once_cap():
    """One key may have 5 replies running together, a Max key 6. A request over the number waits in line and then
    runs; it is refused only when the line is as long again, or after QUEUE_WAIT. A burst that arrives in the same
    instant cannot slip past, other keys are untouched, a refused request never reaches the model, and a reply that
    finished, failed or never reported back does not hold its place."""
    async def run():
        fresh_gateway()
        kitchen_mode["slow"] = 0.01                                            # a streamed reply lasts about 0.4 s
        gateway.app.state.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=kitchen))
        n, big = gateway.AT_ONCE[None], gateway.AT_ONCE["max"]
        assert (n, big) == (5, 6)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://gw") as gw:
            raw, h = add_key("power")
            other, _ = add_key()
            top, _ = add_key("max")

            def count(name):
                return sum(r[name] for r in stats.rows(0)[0])

            def ask(key, stream):
                return gw.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                               json={"model": "sherlock", "messages": [{"role": "user", "content": "hi"}], "stream": stream})

            async def burst(key, size, stream=True):
                replies = await asyncio.gather(*[ask(key, stream) for _ in range(size)])
                return sorted(r.status_code for r in replies), [r for r in replies if r.status_code == 429]

            for stream in (True, False):                                       # 3 over the number: they wait, then run
                replies = await asyncio.gather(*[ask(raw, stream) for _ in range(n + 3)], ask(other, stream))
                assert [r.status_code for r in replies] == [200] * (n + 4)     # the other key's request among them
                assert all("Hel" in r.text for r in replies)
                assert stats.at_once(h) == 0 and not gateway.waiting           # every place and the line are free again
            assert len(seen) == 2 * (n + 4) and (count("queued"), count("busy")) == (6, 0)

            codes, no = await burst(raw, 2 * n + 3)                            # n run, n wait, the line is full for 3
            assert codes == [200] * (2 * n) + [429] * 3, codes
            assert no[0].json()["error"]["code"] == "too_many_at_once" and no[0].headers["retry-after"] == "5"
            assert f"has {n} replies" in no[0].json()["error"]["message"]
            assert len(seen) == 2 * (n + 4) + 2 * n and count("busy") == 3     # the 3 refused never reached the model

            gateway.QUEUE_WAIT = 0.05                                          # shorter than a reply: the wait runs out
            codes, _ = await burst(raw, n + 2)
            assert codes == [200] * n + [429] * 2 and count("busy") == 5, codes
            codes, no = await burst(top, big + 2)                              # a Max key: 6 together
            assert codes == [200] * big + [429] * 2, codes
            assert f"has {big} replies" in no[0].json()["error"]["message"]
            assert stats.at_once(h) == 0 and not gateway.waiting
            gateway.QUEUE_WAIT = 60

            for _ in range(n):                                                 # replies that never reported back...
                stats.start(h, now=time.time() - 2 * stats.STALE)
            assert stats.at_once(h) == 0 and (await ask(raw, False)).status_code == 200   # ...do not lock the key out

            def down(request):
                raise httpx.ConnectError("no box")
            gateway.app.state.client = httpx.AsyncClient(transport=httpx.MockTransport(down))
            codes = [r.status_code for r in await asyncio.gather(*[ask(raw, True) for _ in range(n + 3)])]
            assert codes == [502] * (n + 3) and stats.at_once(h) == 0          # model unreachable: no place is kept
    try:
        asyncio.run(run())
    finally:
        gateway.app.state.client = None
        gateway.QUEUE_WAIT = 60


def test_leaves_the_line():
    """Real sockets: a customer who hangs up while waiting in line gives the place in line back, and the request
    never reaches the model."""
    fresh_gateway()
    kitchen_mode["slow"] = 0.05                                      # one streamed reply lasts about 2 s
    gateway.app.state.client = None
    gateway.UPSTREAMS = {"sherlock": "http://127.0.0.1:18954"}
    gateway.AT_ONCE[None] = 1
    servers = [serve(kitchen, 18954), serve(gateway.app, 18953)]
    try:
        raw, h = add_key()
        post = dict(url="http://127.0.0.1:18953/v1/chat/completions", headers={"Authorization": f"Bearer {raw}"},
                    json={"model": "sherlock", "messages": [{"role": "user", "content": "hi"}], "stream": True})
        got = []
        first = threading.Thread(target=lambda: got.append(httpx.post(**post, timeout=20).status_code))
        first.start()
        for _ in range(100):                                         # until the first reply holds the only place
            if stats.at_once(h):
                break
            time.sleep(0.02)
        assert stats.at_once(h) == 1
        try:
            httpx.post(**post, timeout=0.5)                          # waits in line; gives up after half a second
            raise AssertionError("the second request should have been waiting in line")
        except httpx.TimeoutException:
            pass
        for _ in range(40):                                          # the gateway notices within its next looks
            if not gateway.waiting:
                break
            time.sleep(0.05)
        assert not gateway.waiting                                   # the place in line is given back
        first.join()
        assert got == [200] and len(seen) == 1 and stats.at_once(h) == 0   # only the first ever reached the model
    finally:
        gateway.AT_ONCE[None] = 5
        for s in servers:
            s.should_exit = True


def test_stats_file_from_before_a_new_counter(tmp_path=None):
    """A stats file written before a counter existed gains its column on start (else every write would silently fail)."""
    import os
    import tempfile
    path = os.path.join(tempfile.mkdtemp(), "old.db")
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE hourly (hour INTEGER NOT NULL, plan TEXT NOT NULL, source TEXT NOT NULL, requests INTEGER "
                "NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (hour, plan, source))")
    old.execute("INSERT INTO hourly (hour, plan, source, requests) VALUES (0, 'max', 'chat', 7)")
    old.commit(); old.close()
    saved = stats._db
    try:
        stats._db = stats.connect(path)
        stats.add("max", "chat", now=0, failed=1, offline=1)
        hourly, _ = stats.rows(0)
        assert hourly[0]["requests"] == 7 and hourly[0]["offline"] == 1 and hourly[0]["upstream_micros"] == 0
    finally:
        stats._db.close()
        stats._db = saved


def test_box_drops_mid_reply():
    """The model server dies partway through a reply: the customer gets an explicit error, and pays only what came."""
    class Dies(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n'
            raise httpx.ReadError("server gone")

    fresh_gateway()
    gateway.app.state.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=Dies())))
    raw, h = add_key()

    async def ask():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://gw") as gw:
            r = await gw.post("/v1/chat/completions", headers={"Authorization": f"Bearer {raw}"},
                              json={"model": "sherlock", "messages": [{"role": "user", "content": "hi"}], "stream": True})
            return r.text
    try:
        text = asyncio.run(ask())
        assert '"Hel"' in text and '"incomplete_reply"' in text
        assert 0 < used(h).fh_used < 100
    finally:
        gateway.app.state.client = None


def hangs_up(port, drops):
    """Real sockets: a model server that reads each request and, for the first `drops` of them, closes without a
    word: what the gateway sees when the model server closed a connection the request was still travelling on.
    After that it answers (a stream when asked for one). Returns its state; state["seen"] counts the chat requests
    it received."""
    state = {"drops": drops, "seen": 0}

    async def handle(reader, writer):
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).lower()
            if b"content-length: " not in head:                      # not a chat request (the uptime recorder's look)
                return
            body = await reader.readexactly(int(head.split(b"content-length: ")[1].split(b"\r\n")[0]))
            state["seen"] += 1
            if state["drops"] > 0:
                state["drops"] -= 1
            else:
                if json.loads(body).get("stream"):
                    kind, out = b"text/event-stream", (b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n'
                                                       b'data: {"choices":[],"usage":{"prompt_tokens":80,"completion_tokens":2}}\n\n'
                                                       b"data: [DONE]\n\n")
                else:
                    kind, out = b"application/json", (b'{"choices":[{"message":{"content":"Hello"}}],'
                                                      b'"usage":{"prompt_tokens":80,"completion_tokens":5}}')
                writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: " + kind + b"\r\ncontent-length: " +
                             str(len(out)).encode() + b"\r\nconnection: close\r\n\r\n" + out)
                await writer.drain()
        finally:
            writer.close()

    def run():
        loop = asyncio.new_event_loop()
        loop.run_until_complete(asyncio.start_server(handle, "127.0.0.1", port))
        state["listening"] = True
        loop.run_forever()
    threading.Thread(target=run, daemon=True).start()
    while not state.get("listening"):
        time.sleep(0.01)
    return state


def test_tries_again():
    """A request that cannot reach the model is tried again for RETRY_FOR seconds before the customer is refused:
    a connection the model server closed, or a link that is down and comes back, costs a wait, not an error. It is
    counted and charged once however many tries it took; when the time runs out the refusal is the same as before;
    and a customer who stops waiting ends the tries."""
    fresh_gateway()
    gateway.app.state.client = None                                  # a real client over real sockets

    def count(name):
        return sum(r[name] for r in stats.rows(0)[0])

    async def ask(port, raw, stream=False):
        gateway.UPSTREAMS = {"sherlock": f"http://127.0.0.1:{port}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://gw") as gw:
            began = time.monotonic()
            r = await gw.post("/v1/chat/completions", headers={"Authorization": f"Bearer {raw}"},
                              json={"model": "sherlock", "messages": [{"role": "user", "content": "hi"}], "stream": stream})
            await gateway.app.state.client.aclose()                  # the client belongs to this event loop
            gateway.app.state.client = None
            return r, time.monotonic() - began
    try:
        raw, h = add_key()
        gateway.RETRY_FOR = 5
        box = hangs_up(18961, drops=2)                               # two tries meet a closed connection
        r, took = asyncio.run(ask(18961, raw))
        assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "Hello" and box["seen"] == 3
        assert (count("requests"), count("failed"), count("offline")) == (1, 0, 0)   # one request, no failure
        assert used(h).fh_used == 5 + 80 // 10 and stats.at_once(h) == 0             # charged once; place given back

        box = hangs_up(18962, drops=1)                               # the same for a streamed reply
        r, _ = asyncio.run(ask(18962, raw, stream=True))
        assert r.status_code == 200 and "Hello" in r.text and '"error"' not in r.text and box["seen"] == 2
        assert (count("requests"), count("failed")) == (2, 0) and stats.at_once(h) == 0

        calls = []                                                   # the link is down, then back (a refused connection;

        def link_restarting(request):                                # not real sockets: Windows waits 2 s on one)
            calls.append(1)
            if len(calls) <= 2:
                raise httpx.ConnectError("refused")
            return httpx.Response(200, json={"choices": [{"message": {"content": "Hello"}}],
                                             "usage": {"prompt_tokens": 80, "completion_tokens": 5}})
        gateway.app.state.client = httpx.AsyncClient(transport=httpx.MockTransport(link_restarting))
        r, took = asyncio.run(ask(18963, raw))
        assert r.status_code == 200 and len(calls) == 3 and 0.9 < took < RETRY_TEST_MAX, (took, calls)
        assert (count("requests"), count("failed")) == (3, 0)

        gateway.RETRY_FOR = 1.2                                      # it never answers: refused when the time is up
        box = hangs_up(18964, drops=10 ** 9)
        r, took = asyncio.run(ask(18964, raw))
        assert r.status_code == 502 and r.json()["error"]["code"] == "model_unreachable"
        assert 1.2 <= took < RETRY_TEST_MAX and box["seen"] >= 2, (took, box["seen"])
        assert (count("requests"), count("failed"), count("offline")) == (3, 1, 1)   # one failure, not one a try
        assert stats.at_once(h) == 0

        gateway.RETRY_FOR = 0                                        # off: the first failure is the answer
        box = hangs_up(18965, drops=10 ** 9)
        r, took = asyncio.run(ask(18965, raw))
        assert r.status_code == 502 and box["seen"] == 1 and (count("failed"), count("offline")) == (2, 2)

        gateway.RETRY_FOR = 30                                       # the customer stops waiting: the tries end
        box = hangs_up(18966, drops=10 ** 9)
        gateway.UPSTREAMS = {"sherlock": "http://127.0.0.1:18966"}
        server = serve(gateway.app, 18967)
        try:
            try:
                httpx.post("http://127.0.0.1:18967/v1/chat/completions", headers={"Authorization": f"Bearer {raw}"},
                           json={"model": "sherlock", "messages": [{"role": "user", "content": "hi"}]}, timeout=0.8)
                raise AssertionError("the request should still have been trying")
            except httpx.TimeoutException:
                pass
            time.sleep(1.5)                                          # the gateway notices at its next failed try
            tries = box["seen"]
            time.sleep(1.5)
            assert box["seen"] == tries and tries >= 1 and stats.at_once(h) == 0, (tries, box["seen"])
        finally:
            server.should_exit = True
    finally:
        gateway.app.state.client = None
        gateway.RETRY_FOR = 0


RETRY_TEST_MAX = 4.0   # seconds: generous for a slow PC; the waits being checked are 1.2 to 1.5 s


def test_held_through_a_model_restart():
    """13 Dec 2026: the model died mid-reply and was back 6 minutes later; every request in between was refused.
    Several requests from one key, held together while the model is down (connections refused), are ALL answered
    when it comes back, each counted and charged once, and the key's places for replies at once all given back.
    The default wait covers a restart like that one."""
    import re                                                       # the default as written (other tests change it)
    default = int(re.search(r"^RETRY_FOR = (\d+)", open(gateway.__file__, encoding="utf-8").read(), re.M).group(1))
    assert default >= 360, default                                  # longer than the 6-minute restart of 13 Dec
    fresh_gateway()
    raw, h = add_key()
    back_at = time.monotonic() + 1.5                                # the model is "restarting" for 1.5 s
    calls = []

    def restarting(request):
        calls.append(1)
        if time.monotonic() < back_at:
            raise httpx.ReadError("the box refused: no model listening")
        return httpx.Response(200, json={"choices": [{"message": {"content": "Hello"}}],
                                         "usage": {"prompt_tokens": 80, "completion_tokens": 5}})

    async def many(n):
        gateway.UPSTREAMS = {"sherlock": "http://box"}
        gateway.app.state.client = httpx.AsyncClient(transport=httpx.MockTransport(restarting))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://gw") as gw:
            ask = lambda: gw.post("/v1/chat/completions", headers={"Authorization": f"Bearer {raw}"},
                                  json={"model": "sherlock", "messages": [{"role": "user", "content": "hi"}]})
            return await asyncio.gather(*(ask() for _ in range(n)))
    try:
        gateway.RETRY_FOR = 30
        answers = asyncio.run(many(4))
        assert [r.status_code for r in answers] == [200] * 4, [r.text[:80] for r in answers]
        assert all(r.json()["choices"][0]["message"]["content"] == "Hello" for r in answers)
        assert len(calls) > 4                                        # they really were held and tried again
        rows = stats.rows(0)[0]
        assert (sum(r["requests"] for r in rows), sum(r["failed"] for r in rows)) == (4, 0)
        assert used(h).fh_used == 4 * (5 + 80 // 10) and stats.at_once(h) == 0   # charged once each; places back
    finally:
        gateway.app.state.client = None
        gateway.RETRY_FOR = 0


fake_bitcart = FastAPI()
invoices, bitcart_seen = {}, []


bitcart_mode = {"no_wallet": False}


@fake_bitcart.post("/invoices")
async def fake_create_invoice(request: Request):
    from fastapi.responses import JSONResponse
    if bitcart_mode["no_wallet"]:
        return JSONResponse({"detail": "No wallet linked"}, status_code=422)   # real Bitcart's answer, 2026-10-22
    body = await request.json()
    bitcart_seen.append((request.headers.get("authorization"), body))
    iid = f"inv{len(invoices) + 1}"
    invoices[iid] = {"id": iid, "status": "pending", "exception_status": "none", "time_left": 1200,
                     "price": body["price"], "payments": [
                         {"id": f"{iid}-btc", "name": "BTC", "symbol": "btc", "currency": "btc", "amount": "0.0012",
                          "payment_address": "bc1qtest", "payment_url": "bitcoin:bc1qtest?amount=0.0012", "contract": "",
                          "user_address": None},
                         {"id": f"{iid}-trx", "name": "USDT", "symbol": "usdt", "currency": "trx", "amount": "100",
                          "payment_address": "TTest", "payment_url": "tron:TTest", "contract": "TR7NHqje",
                          "user_address": None}]}
    return invoices[iid]


@fake_bitcart.patch("/invoices/{iid}/details")
async def fake_set_sender(iid: str, request: Request):          # mirrors Bitcart's update_payment_details
    from fastapi.responses import JSONResponse
    body = await request.json()
    p = next((p for p in invoices[iid]["payments"] if p["id"] == body["id"]), None)
    if p is None:
        return JSONResponse({"detail": "No such payment method found"}, status_code=404)
    if p["user_address"] is not None:
        return JSONResponse({"detail": "Can't update payment address once set"}, status_code=422)
    p["user_address"] = body["address"]
    return True


@fake_bitcart.get("/invoices/{iid}")
async def fake_get_invoice(iid: str):
    return invoices[iid]


@fake_bitcart.get("/invoices")
async def fake_list_invoices(offset: int = 0, limit: int = 100):
    items = sorted(invoices.values(), key=lambda i: i.get("created", ""), reverse=True)
    return {"count": len(items), "result": items[offset:offset + limit]}


async def run_checkout():
    import checkout
    fresh_gateway()
    invoices.clear(); bitcart_seen.clear()
    checkout.STORE_ID, checkout.PUBLIC_BASE = "store1", "https://rb.example"
    checkout._client = httpx.AsyncClient(transport=httpx.ASGITransport(app=fake_bitcart), base_url="http://bitcart",
                                         headers={"Authorization": "Bearer gw-token"})
    gateway.app.state.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=kitchen))
    conn = gateway.app.state.conn
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://gw") as gw:
        raw = store.new_raw_key()                       # made by the customer's browser; the server sees only its hash
        h = store.hash_key(raw)
        assert checkout.PLANS_FOR_SALE is False                                           # as shipped: plans are closed
        for closed in checkout.PRICES:
            r = await gw.post("/v1/checkout", json={"key_hash": h, "plan": closed})
            assert r.status_code == 400 and r.json()["error"]["code"] == "plans_closed", r.text
        assert not invoices and conn.execute("SELECT count(*) FROM orders").fetchone()[0] == 0   # nothing was opened
        for usd, lands in ((5, 5), (49.99, 49.99), (50, 55), (199.99, 219.989), (200, 240), (1000, 1200)):
            hb = store.hash_key(store.new_raw_key())                                      # a pack's bonus, at each edge
            ob = (await gw.post("/v1/checkout", json={"key_hash": hb, "plan": "payg", "amount_usd": usd})).json()
            assert ob["price_usd"] == usd and ob["credit_usd"] == lands, ob
            invoices[f"inv{len(invoices)}"]["status"] = "complete"
            assert (await gw.get(f"/v1/checkout/{ob['order_id']}")).json()["credit_usd"] == lands
            kb = store.get(conn, hb)
            assert kb.balance_micros == kb.balance_cap == round(lands * 1_000_000)        # what was paid plus the bonus
            assert kb.paid_micros == round(usd * 1_000_000) and kb.gift_micros == 0       # money paid, not gifts

        # monthly packages: bought like a pack, the credit is good for 30 days and the key is pay-as-you-go
        gateway.hits.clear()
        for package, (cents, lands) in meter.MONTHLY.items():
            hm = store.hash_key(store.new_raw_key())
            om = (await gw.post("/v1/checkout", json={"key_hash": hm, "plan": package})).json()
            assert (om["kind"], om["plan"], om["valid_days"]) == ("monthly", package, 30), om
            assert om["price_usd"] == cents / 100 and om["credit_usd"] == lands / 100
            assert bitcart_seen[-1][1]["price"] == f"{cents / 100:.2f}"
            assert bitcart_seen[-1][1]["metadata"] == {"kind": "monthly", "plan": "payg", "renewal": False, "package": package}
            assert store.get(conn, hm) is None                                            # nothing before payment
            invoices[f"inv{len(invoices)}"]["status"] = "complete"
            assert (await gw.get(f"/v1/checkout/{om['order_id']}")).json()["status"] == "paid"
            km = store.get(conn, hm)
            assert (km.plan, km.balance_micros, km.month_micros, km.paid_until) == ("payg", 0, lands * 10_000, None)
            assert abs(km.month_until - (time.time() + 30 * DAY)) < 60 and km.balance_cap == lands * 10_000
            assert km.paid_micros == cents * 10_000 and km.gift_micros == 0               # money only, as for a pack
            for _ in range(3):                                                            # polls + pings: still once
                await gw.get(f"/v1/checkout/{om['order_id']}")
                await gw.post(f"/v1/checkout/{om['order_id']}/notify")
            assert store.get(conn, hm).month_micros == lands * 10_000
            assert checkout.credit(conn, om["order_id"]) is False                         # a second credit: refused
        raw_m = store.new_raw_key()                              # one key: Monthly Plus, then a $5 pack beside it
        hm, auth_m = store.hash_key(raw_m), {"Authorization": f"Bearer {raw_m}"}
        for body in ({"plan": "monthly_plus"}, {"plan": "payg", "amount_usd": 5}):
            ox = (await gw.post("/v1/checkout", json={"key_hash": hm, **body})).json()
            invoices[f"inv{len(invoices)}"]["status"] = "complete"
            await gw.get(f"/v1/checkout/{ox['order_id']}")
        assert bitcart_seen[-1][1]["metadata"]["renewal"] is True
        km = store.get(conn, hm)
        assert (km.month_micros, km.balance_micros, km.balance_cap) == (75_000_000, 5_000_000, 80_000_000)
        bal = (await gw.get("/v1/usage", headers=auth_m)).json()["balance"]               # what every client reads:
        assert bal["minor"] == 8000 and bal["monthly_minor"] == 7500 and bal["used_percent"] == 0   # the total, and
        assert abs(calendar.timegm(time.strptime(bal["monthly_until"], "%Y-%m-%dT%H:%M:%SZ")) - km.month_until) < 2  # the part that ends
        r = await gw.post("/v1/chat/completions", headers=auth_m,                         # a reply comes off the
                          json={"model": "sherlock", "messages": [{"role": "user", "content": "hi"}]})   # monthly part
        assert r.status_code == 200
        km = store.get(conn, hm)
        assert km.month_micros < 75_000_000 and km.balance_micros == 5_000_000
        om2 = (await gw.post("/v1/checkout", json={"key_hash": hm, "plan": "monthly"})).json()   # renewed in time:
        invoices[f"inv{len(invoices)}"]["status"] = "complete"                                   # what is left carries over
        await gw.get(f"/v1/checkout/{om2['order_id']}")
        assert store.get(conn, hm).month_micros == km.month_micros + 30_000_000
        km = store.get(conn, hm)
        km.month_until = int(time.time()) - 1                                             # ...and its 30 days end
        store.put(conn, km)
        bal = (await gw.get("/v1/usage", headers=auth_m)).json()["balance"]
        assert bal["minor"] == 500 and "monthly_minor" not in bal and "monthly_until" not in bal
        km = store.get(conn, hm)
        assert (km.month_micros, km.month_until, km.balance_micros) == (0, 0, 5_000_000)  # the pack balance is untouched
        r = await gw.post("/v1/chat/completions", headers=auth_m,
                          json={"model": "sherlock", "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200 and store.get(conn, hm).balance_micros < 5_000_000    # the pack pays now
        km = store.get(conn, hm)
        km.balance_micros = 0
        store.put(conn, km)
        r = await gw.post("/v1/chat/completions", headers=auth_m,
                          json={"model": "sherlock", "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 402 and r.json()["error"]["code"] == "balance_empty"      # nothing left of either
        gateway.hits.clear()
        for bad in ({"plan": ["monthly"]}, {"plan": {"monthly": 1}}, {"plan": 25}, {"plan": None}, {"plan": "monthly_gold"},
                    {"plan": "Monthly"}, {}):
            r = await gw.post("/v1/checkout", json={"key_hash": hm, **bad})
            assert r.status_code == 400 and r.json()["error"]["code"] == "bad_plan", (bad, r.text)
        conn.execute("DELETE FROM orders"); conn.execute("DELETE FROM keys")
        invoices.clear(); bitcart_seen.clear(); gateway.hits.clear()

        checkout.PLANS_FOR_SALE = True          # the rest walks the plan path, kept for keys that already have a plan
        r = await gw.post("/v1/checkout", json={"key_hash": h, "plan": "power"})
        assert r.status_code == 200, r.text
        o = r.json()
        assert o["status"] == "waiting" and o["price_usd"] == 100 and [m["address"] for m in o["methods"]] == ["bc1qtest", "TTest"]
        assert [m["name"] for m in o["methods"]] == ["BTC", "USDT · TRON"] and o["methods"][1]["network"] == "TRON"

        sender = "TStub1Stub1Stub1Stub1Stub1Stub1Stu"                                    # dummy "pay-from" address
        url = f"/v1/checkout/{o['order_id']}/sender"
        assert (await gw.post(url, json={"chain": "trx", "address": "not-an-address"})).json()["error"]["code"] == "bad_address"
        r = await gw.post(url, json={"chain": "trx", "address": sender})
        assert r.status_code == 200 and r.json()["methods"][1]["sender"] == sender
        assert invoices["inv1"]["payments"][1]["user_address"] == sender                 # Bitcart was told
        assert (await gw.post(url, json={"chain": "trx", "address": sender})).status_code == 409   # set once
        assert (await gw.post(url, json={"chain": "eth", "address": "0x" + "a" * 40})).json()["error"]["code"] == "bad_network"
        assert (await gw.post("/v1/checkout/nope/sender", json={"chain": "trx", "address": sender})).status_code == 404
        assert raw not in r.text and h not in r.text                                      # never echoed back
        auth, sent = bitcart_seen[-1]
        assert auth == "Bearer gw-token" and sent["price"] == "100.00" and sent["store_id"] == "store1"
        assert sent["notification_url"] == f"https://rb.example/v1/checkout/{o['order_id']}/notify"
        assert "buyer_email" not in sent                                                  # no email, ever
        assert sent["metadata"] == {"kind": "plan", "plan": "power", "renewal": False}    # the sale says what it was
        assert h not in json.dumps(sent)                                                  # never which key
        inv = invoices[conn.execute("SELECT invoice_id FROM orders").fetchone()[0]]

        assert (await gw.get(f"/v1/checkout/{o['order_id']}")).json()["status"] == "waiting"
        assert store.get(conn, h) is None                                                 # nothing before payment
        inv["status"] = "paid"                                                            # seen, not yet confirmed
        assert (await gw.get(f"/v1/checkout/{o['order_id']}")).json()["status"] == "confirming"
        assert store.get(conn, h) is None
        assert (await gw.post(f"/v1/checkout/{o['order_id']}/notify", json={"status": "complete"})).json() == {"ok": True}
        assert store.get(conn, h) is None                                                 # a ping alone credits nothing
        inv["status"] = "complete"
        r = await gw.get(f"/v1/checkout/{o['order_id']}")
        assert r.json()["status"] == "paid" and r.json()["methods"] == []
        k = store.get(conn, h)
        first = k.paid_until
        assert k.plan == "power" and abs(first - (time.time() + 30 * DAY)) < 60
        for _ in range(3):                                                                # polls + pings: still once
            await gw.get(f"/v1/checkout/{o['order_id']}")
            await gw.post(f"/v1/checkout/{o['order_id']}/notify")
        assert store.get(conn, h).paid_until == first
        assert checkout.credit(conn, o["order_id"]) is False                              # a second credit: refused

        r = await gw.post("/v1/chat/completions", headers={"Authorization": f"Bearer {raw}"},   # the bought key works
                          json={"model": "sherlock", "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200

        o2 = (await gw.post("/v1/checkout", json={"key_hash": h, "plan": "power"})).json()   # renew early: stacks
        assert bitcart_seen[-1][1]["metadata"]["renewal"] is True
        invoices[f"inv{len(invoices)}"]["status"] = "complete"
        assert (await gw.get(f"/v1/checkout/{o2['order_id']}")).json()["status"] == "paid"
        assert store.get(conn, h).paid_until == first + 30 * DAY

        hp = store.hash_key(store.new_raw_key())                                          # pay-as-you-go top-up
        o3 = (await gw.post("/v1/checkout", json={"key_hash": hp, "plan": "payg", "amount_usd": 20})).json()
        assert o3["price_usd"] == 20 and bitcart_seen[-1][1]["price"] == "20.00"
        assert bitcart_seen[-1][1]["metadata"] == {"kind": "topup", "plan": "payg", "renewal": False}
        invoices[f"inv{len(invoices)}"]["status"] = "complete"
        await gw.get(f"/v1/checkout/{o3['order_id']}")
        assert store.get(conn, hp).plan == "payg" and store.get(conn, hp).balance_micros == 20_000_000
        assert store.get(conn, hp).balance_cap == 20_000_000              # the top-up filled the tank to full
        assert store.get(conn, hp).paid_micros == 20_000_000 and store.get(conn, h).paid_micros == 200_000_000  # 2 x $100

        o4 = (await gw.post("/v1/checkout", json={"key_hash": store.hash_key("rb_x"), "plan": "starter"})).json()
        invoices[f"inv{len(invoices)}"].update(status="expired")                          # never paid
        assert (await gw.get(f"/v1/checkout/{o4['order_id']}")).json()["status"] == "expired"
        assert store.get(conn, store.hash_key("rb_x")) is None
        o5 = (await gw.post("/v1/checkout", json={"key_hash": store.hash_key("rb_y"), "plan": "max"})).json()
        invoices[f"inv{len(invoices)}"].update(status="pending", exception_status="paid_partial")
        r = (await gw.get(f"/v1/checkout/{o5['order_id']}")).json()
        assert r["underpaid"] is True and store.get(conn, store.hash_key("rb_y")) is None

        o6 = (await gw.post("/v1/checkout", json={"key_hash": hp, "plan": "starter"})).json()   # the $20 key buys
        invoices[f"inv{len(invoices)}"]["status"] = "complete"                                 # a plan: same key
        assert (await gw.get(f"/v1/checkout/{o6['order_id']}")).json()["status"] == "paid"
        k = store.get(conn, hp)
        assert k.plan == "starter" and k.paid_until > time.time() + 29 * DAY
        assert k.balance_micros == 20_000_000                                                  # credit kept: extra usage
        o7 = (await gw.post("/v1/checkout", json={"key_hash": h, "plan": "payg", "amount_usd": 5})).json()
        assert bitcart_seen[-1][1]["metadata"] == {"kind": "topup", "plan": "payg", "renewal": True}
        invoices[f"inv{len(invoices)}"]["status"] = "complete"                                 # a plan key adds $5
        assert (await gw.get(f"/v1/checkout/{o7['order_id']}")).json()["status"] == "paid"
        k = store.get(conn, h)
        assert k.plan == "power" and k.paid_until == first + 30 * DAY and k.balance_micros == 5_000_000
        assert k.paid_micros == 205_000_000 and store.get(conn, hp).paid_micros == 70_000_000   # every payment adds up

        gateway.hits.clear()
        bad = [{"key_hash": "abc", "plan": "power"}, {"key_hash": h, "plan": "gold"},
               {"key_hash": hp, "plan": "payg", "amount_usd": 1}, {"key_hash": hp, "plan": "payg", "amount_usd": "x"},
               {"key_hash": hp, "plan": "payg", "amount_usd": 5000}]
        codes = [(await gw.post("/v1/checkout", json=b)).status_code for b in bad]
        assert codes == [400, 400, 400, 400, 400], codes
        assert (await gw.post("/v1/checkout", content=b"junk")).status_code == 400
        assert (await gw.get("/v1/checkout/no-such-order")).status_code == 404

        checkout.credit(conn, o5["order_id"])                                         # support fixes a short payment
        assert store.get(conn, store.hash_key("rb_y")).plan == "max" and checkout.get_order(conn, o5["order_id"])["done"]

        count = lambda done: conn.execute("SELECT count(*) FROM orders WHERE done = ?", (done,)).fetchone()[0]
        unfinished = count(0)                                                             # the expired one (o4)
        gateway.hits.clear()
        conn.execute("UPDATE orders SET created = created - ?", (2 * DAY,))                # 2 days later:
        await gw.post("/v1/checkout", json={"key_hash": store.hash_key("rb_z"), "plan": "starter"})
        assert count(1) == 0 and count(0) == unfinished + 1                               # finished links gone, unfinished kept
        conn.execute("UPDATE orders SET created = created - ?", (8 * DAY,))                # 8 more days: all past a week
        await gw.post("/v1/checkout", json={"key_hash": store.hash_key("rb_w"), "plan": "starter"})
        assert count(1) + count(0) == 1                                                   # only today's order is left
        assert store.get(conn, h).paid_until == first + 30 * DAY                           # the keys stay

        gateway.hits.clear()
        codes = [(await gw.post("/v1/checkout", json={"key_hash": store.hash_key(f"rb_{i}"), "plan": "starter"})).status_code
                 for i in range(11)]
        assert codes[:10] == [200] * 10 and codes[10] == 429                              # invoice spam slowed

        gateway.hits.clear()
        bitcart_mode["no_wallet"] = True                                                  # no wallet connected yet
        r = await gw.post("/v1/checkout", json={"key_hash": store.hash_key("rb_n"), "plan": "starter"})
        bitcart_mode["no_wallet"] = False
        assert r.status_code == 503 and r.json()["error"]["code"] == "payments_not_open"

        checkout._client = httpx.AsyncClient(base_url="http://127.0.0.1:9")               # Bitcart down
        gateway.hits.clear()
        r = await gw.post("/v1/checkout", json={"key_hash": store.hash_key("rb_d"), "plan": "starter"})
        assert r.status_code == 502 and r.json()["error"]["code"] == "payments_unavailable"
    checkout._client = None
    checkout.PLANS_FOR_SALE = False


def test_checkout():
    asyncio.run(run_checkout())




def test_downloads():
    """The app's download counter: counts only real files, sends the browser on to /download/, holds at most 5 a
    minute from one address without ever refusing the download, stores hour + file + count and nothing about who,
    and a broken stats file never stops a download."""

    async def run():
        fresh_gateway()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://gw") as gw:
            r = await gw.get("/v1/dl/secret.txt")
            assert r.status_code == 404 and stats.downloads(0) == []
            for _ in range(8):                                   # one address, eight downloads in a minute
                r = await gw.get("/v1/dl/RedBeard-Setup.exe")
                assert r.status_code == 302 and r.headers["location"] == "/download/RedBeard-Setup.exe"
                assert r.headers["cache-control"] == "no-store"
            gateway.hits.clear()                                 # a new minute
            assert (await gw.get("/v1/dl/redbeard-darwin-arm64.tar.gz")).status_code == 302
            counts = {d["file"]: d["count"] for d in stats.downloads(0)}
            assert counts == {"RedBeard-Setup.exe": 5, "redbeard-darwin-arm64.tar.gz": 1}, counts
            assert [c[1] for c in stats.db().execute("PRAGMA table_info(downloads)")] == ["hour", "file", "count"]
            assert "127.0.0.1" not in str(stats.db().execute("SELECT * FROM downloads").fetchall())
            stats._db.close()                                    # a broken stats file
            gateway.hits.clear()
            assert (await gw.get("/v1/dl/redbeard-linux-x64.tar.gz")).status_code == 302
        stats._db = stats.connect(":memory:")
    asyncio.run(run())


def test_visits():
    """The website's visit counter: every open of a public page adds one to that page; a visitor is counted as a
    person once a day (by address and browser, held in memory only), with where they came from, device, system and
    language; robots, junk, floods and unknown pages cannot distort or break it; and nothing about one visitor is
    ever written."""
    chrome = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36"
    iphone = "Mozilla/5.0 (iPhone; CPU iPhone OS 19_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/19.0 Mobile/15E148 Safari/604.1"
    tablet = "Mozilla/5.0 (Android 15; Tablet; rv:140.0) Gecko/140.0 Firefox/140.0"

    assert gateway.came_from("https://www.HackForums.net/showthread.php?tid=1", "") == "hackforums.net"   # host only
    assert gateway.came_from("https://hackforums.net/x", "HF-sig") == "tag: hf-sig"          # the link's tag wins
    assert gateway.came_from("https://redbeard.live/pricing/", None) == "direct"             # our own pages
    assert gateway.came_from("https://pay.redbeard.live/i/1", "") == "direct"
    assert gateway.came_from("", "") == "direct" and gateway.came_from(None, "bad tag!") == "direct"
    assert gateway.came_from("https://" + "a" * 80 + ".com/", "") == "other" and gateway.came_from(["x"], {"y": 1}) == "direct"
    assert gateway.device_of(chrome) == ("desktop", "Windows") and gateway.device_of(iphone) == ("phone", "iOS")
    assert gateway.device_of(tablet) == ("tablet", "Android") and gateway.device_of("x") == ("desktop", "other")

    async def run():
        fresh_gateway()
        stats._vday = 0                                              # a new day: nobody has been seen yet
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://gw") as gw:
            async def open_page(page, ua=chrome, ip="203.0.113.7", lang="en-US,en;q=0.9", **more):
                r = await gw.post("/v1/visit", json={"p": page, **more},
                                  headers={"User-Agent": ua, "X-Forwarded-For": ip, "Accept-Language": lang})
                assert r.status_code == 204 and r.content == b"" and "set-cookie" not in r.headers
                return r

            def counts(kind):
                return {v["name"]: v["count"] for v in stats.visits(0) if v["kind"] == kind}

            await open_page("/", r="https://hackforums.net/showthread.php?tid=9", ref="")
            await open_page("/pricing/", r="https://hackforums.net/showthread.php?tid=9")   # the same person, 2nd page
            await open_page("/pricing/", ua=iphone, ip="198.51.100.4", lang="ar-LB", ref="hf")
            await open_page("/chat/", ua=tablet, ip="203.0.113.7", lang="")                 # same address, other browser
            assert counts("opens") == {"/": 1, "/pricing/": 2, "/chat/": 1}
            assert counts("people") == {"": 3}                                              # three people, four opens
            assert counts("from") == {"hackforums.net": 1, "tag: hf": 1, "direct": 1}
            assert counts("device") == {"desktop": 1, "phone": 1, "tablet": 1}
            assert counts("os") == {"Windows": 1, "iOS": 1, "Android": 1}
            assert counts("lang") == {"en": 1, "ar": 1, "other": 1}

            before = stats.visits(0)                                 # none of these is counted, none breaks it
            await open_page("/", ua="Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)", ip="66.249.66.1")
            await open_page("/", ua="Mozilla/5.0 (X11; Linux x86_64) HeadlessChrome/141.0", ip="192.0.2.9")
            await open_page("/", ua="", ip="192.0.2.10")
            for junk in (b"not json", b"[1, 2]", b"", b'{"p": 5}', b'{"q": "/"}', b'{"p": "/", "pad": "' + b"x" * 3000 + b'"}'):
                r = await gw.post("/v1/visit", content=junk, headers={"User-Agent": chrome, "X-Forwarded-For": "192.0.2.11"})
                assert r.status_code == 204, junk
            assert stats.visits(0) == before

            await open_page("/not-a-page-0000/", ip="192.0.2.12")                            # not a public page (made up: never a real private path)
            await open_page("/" + "x" * 300 + "/", ip="192.0.2.12")
            assert counts("opens")["other"] == 2 and counts("people") == {"": 4}
            assert all(len(v["name"]) <= 70 for v in stats.visits(0))

            for _ in range(40):                                      # one address in a loop: 30 a minute count
                await open_page("/docs/", ip="192.0.2.50")
            assert counts("opens")["/docs/"] == 30 and counts("people") == {"": 5}
            gateway.hits.clear()

            for i in range(60):                                      # made-up tags cannot grow the table without end
                await open_page("/", ip=f"192.0.2.{100 + i}", ref=f"t{i}")
            assert len(counts("from")) <= stats.VISIT_NAMES + 1 and counts("from")["other"] >= 20
            assert counts("people") == {"": 65}

            cols = [c[1] for c in stats.db().execute("PRAGMA table_info(visits)")]          # what is written: totals
            assert cols == ["hour", "kind", "name", "count"]
            written = str(stats.db().execute("SELECT * FROM visits").fetchall())
            for secret in ("203.0.113.7", "198.51.100.4", "192.0.2", "Chrome", "Mozilla", "showthread", "tid=9"):
                assert secret not in written, secret

            now = int(time.time())

            stats.visit("203.0.113.7|" + chrome, "/", {"from": "direct"}, now=time.time() + 86400)   # the next day:
            assert sum(v["count"] for v in stats.visits(0) if v["kind"] == "people") == 66           # counted again
            stats._vday = 0                                          # a restart forgets today's marks: counted again
            await open_page("/", ip="203.0.113.7")
            assert sum(v["count"] for v in stats.visits(0) if v["kind"] == "people") == 67

            stats._db.close()                                        # a broken stats file never breaks the page
            gateway.hits.clear()
            await open_page("/", ip="192.0.2.77")
        stats._db = stats.connect(":memory:")
        stats._vday = 0
    asyncio.run(run())


if __name__ == "__main__":
    import sys
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            try:
                fn()
                print("PASS", name)
            except Exception as e:  # report every test, not just the first failure
                failed += 1
                print("FAIL", name, type(e).__name__, e)
    sys.exit(1 if failed else 0)
