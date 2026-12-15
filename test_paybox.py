"""Pay-and-done (paybox.py) against a fake chain and a fake Bitcart, through the real gateway.
Run: .venv\\Scripts\\python.exe test_paybox.py   (prints PASS lines, exits 1 on a failure)."""
import asyncio
import json
import time

import httpx
from fastapi import FastAPI, Request

import app as gateway
import checkout
import paybox
import stats
import store

ADDR = [None] + [f"0x{i:040x}" for i in range(1, 30)]          # index -> address (index 0 = the main wallet, never loaded)
UNIT = 10 ** 16                                                  # USDT units per cent

# ---------- a fake chain: three providers, each can be ok, down, garbage, or lying ----------
chain = {"balances": {}, "mode": {url: "ok" for url in paybox.RPCS}, "calls": 0}


def rpc_answer(request):
    chain["calls"] += 1
    url = f"{request.url.scheme}://{request.url.host}"
    mode = chain["mode"].get(url)
    if mode is None:
        return httpx.Response(404)
    if mode == "down":
        raise httpx.ConnectError("down")
    body = json.loads(request.content)
    if mode == "html":
        return httpx.Response(200, text="<html>rate limited</html>")
    if body["method"] == "eth_getBlockByNumber":
        assert body["params"][0] == "finalized"
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"number": "0x83e0f2b"}})
    assert body["method"] == "eth_call" and body["params"][1] == "0x83e0f2b"     # read AT the finalized block
    assert body["params"][0]["to"] == paybox.USDT                                # the real USDT only
    who = "0x" + body["params"][0]["data"][-40:]
    units = chain["balances"].get(who, 0)
    if mode == "lie":
        units += 500 * UNIT
    if mode == "garbage":
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0xzz"})
    if mode == "huge":
        units = 10 ** 31
    if mode == "error":
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "missing trie node"}})
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x" + f"{units:064x}"})


def land(idx, usd):
    """Money arriving at an order's address (adds to what is there)."""
    a = ADDR[idx]
    chain["balances"][a] = chain["balances"].get(a, 0) + round(usd * 100) * UNIT


# ---------- a fake Bitcart ----------
bitcart = FastAPI()
invoices = {}
bitcart_mode = {"down": False}


@bitcart.post("/invoices")
async def make(request: Request):
    body = await request.json()
    iid = f"inv{len(invoices) + 1}"
    invoices[iid] = {"id": iid, "status": "pending", "exception_status": "none", "time_left": 3600, "price": body["price"],
                     "metadata": body["metadata"], "payments": [
                         {"id": f"{iid}-bnb", "name": "USDT", "symbol": "usdt", "currency": "bnb", "amount": body["price"],
                          "payment_address": "0xBitcartShared", "payment_url": None, "contract": "0x55d3",
                          "user_address": None},
                         {"id": f"{iid}-trx", "name": "USDT", "symbol": "usdt", "currency": "trx", "amount": body["price"],
                          "payment_address": "TShared", "payment_url": None, "contract": "TR7N", "user_address": None}]}
    return invoices[iid]


@bitcart.get("/invoices/{iid}")
async def get(iid: str):
    return invoices[iid]


announced = []


def fresh():
    gateway.app.state.conn = store.connect(":memory:")
    gateway.hits.clear()
    stats._db = stats.connect(":memory:")
    gateway.app.state.client = httpx.AsyncClient(transport=httpx.MockTransport(rpc_answer))
    checkout._client = httpx.AsyncClient(transport=httpx.ASGITransport(app=bitcart), base_url="http://bitcart")
    invoices.clear(); chain["balances"].clear(); announced.clear()
    chain["mode"] = {url: "ok" for url in paybox.RPCS}
    paybox.health.update(ok_at=0, down_since=0, fails=0, told_down=0, told_low=0)
    paybox.alerts = type("A", (), {"sale": staticmethod(lambda o, inv: announced.append((o, inv))),
                                   "TOKEN": "t", "CHAT": "c"})
    return gateway.app.state.conn


def loaded(conn, n=20):
    return paybox.load(conn, [f"{i},{ADDR[i]}" for i in range(1, n + 1)])


told = []


async def fake_tell(text):
    told.append(text)


paybox.tell = fake_tell


async def order(gw, key_hash, **body):
    gateway.hits.clear()
    r = await gw.post("/v1/checkout", json={"key_hash": key_hash, **body})
    assert r.status_code == 200, r.text
    return r.json()


def new_hash():
    return store.hash_key(store.new_raw_key())


async def run():
    conn = fresh()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://gw") as gw:
        # 1. nothing loaded: the checkout is exactly what it was (Bitcart only, its BNB choice included)
        o = await order(gw, new_hash(), plan="payg", amount_usd=5)
        assert [m["chain"] for m in o["methods"]] == ["bnb", "trx"] and not any(m.get("own") for m in o["methods"]), o
        assert paybox.own(conn, o["order_id"]) is None
        bitcart_mode["down"] = True
        checkout._client = httpx.AsyncClient(base_url="http://127.0.0.1:9")
        gateway.hits.clear()
        r = await gw.post("/v1/checkout", json={"key_hash": new_hash(), "plan": "payg", "amount_usd": 5})
        assert r.status_code == 502, r.text                                       # and Bitcart down still refuses
        print("ok    nothing loaded: unchanged")

        # 2. loading the list: bad lines, repeats, conflicts, all or nothing, loading twice
        conn = fresh()
        for bad in (["1,0x123"], ["0,0x" + "1" * 40], ["x,0x" + "1" * 40], [f"1,{ADDR[1]}", f"1,{ADDR[2]}"],
                    [f"1,{ADDR[1]}", f"2,{ADDR[1]}"], [f"1,{ADDR[1]}", "2,nope"], ["1;" + ADDR[1]]):
            try:
                paybox.load(conn, bad)
                raise AssertionError(f"loaded a bad list: {bad}")
            except ValueError:
                pass
        assert conn.execute("SELECT count(*) FROM pay_addresses").fetchone()[0] == 0       # nothing half-loaded
        assert loaded(conn) == 20 and loaded(conn) == 0                                      # twice: nothing new
        try:
            paybox.load(conn, [f"3,{ADDR[25]}"])                                             # index 3, another address
            raise AssertionError("an index was loaded with a second address")
        except ValueError:
            pass
        try:
            paybox.load(conn, [f"25,{ADDR[3]}"])                                             # address 3 under index 25
            raise AssertionError("an address was loaded twice")
        except ValueError:
            pass
        assert paybox.load(conn, ["# a comment", "", f"21,{ADDR[21]}"]) == 1
        print("ok    loading: bad lines refused, all or nothing, twice is harmless")

        # 3. a $5 top-up: its own address first, nothing to type, Bitcart's BNB choice hidden
        h1 = new_hash()
        o1 = await order(gw, h1, plan="payg", amount_usd=5)
        m = o1["methods"][0]
        assert m["own"] and m["address"] == ADDR[1] and m["chain"] == "bnb" and m["sender"] is None and m["amount"] == "5.00"
        assert [x["chain"] for x in o1["methods"]] == ["bnb", "trx"] and o1["methods"][1]["address"] == "TShared"
        assert o1["status"] == "waiting" and h1 not in json.dumps(o1)
        assert conn.execute("SELECT * FROM pay_addresses WHERE idx = 1").fetchone().count(h1) == 0   # no key there
        await paybox.round_once(conn)
        assert store.get(conn, h1) is None                                                     # nothing landed
        land(1, 0.5)                                                                           # 50 cents: dust
        await paybox.round_once(conn)
        st = (await gw.get(f"/v1/checkout/{o1['order_id']}")).json()
        assert store.get(conn, h1) is None and st["methods"][0]["received"] == 0.5 and st["status"] == "waiting"
        land(1, 4.49)                                                                          # $4.99 in all
        await paybox.round_once(conn)
        k = store.get(conn, h1)
        assert k and k.balance_micros == 4_990_000 and k.paid_micros == 4_990_000, k             # what landed
        st = (await gw.get(f"/v1/checkout/{o1['order_id']}")).json()
        assert st["status"] == "paid" and st["methods"] == [] and st["price_usd"] == 4.99
        assert len(announced) == 1 and announced[0][0]["cents"] == 499
        assert checkout.credit(conn, o1["order_id"]) is False                                   # never twice
        for _ in range(3):
            await paybox.round_once(conn)
            await gw.get(f"/v1/checkout/{o1['order_id']}")
        assert store.get(conn, h1).balance_micros == 4_990_000 and len(announced) == 1
        row = conn.execute("SELECT key_id, note FROM manual_sales").fetchone()
        assert row == (None, "own address #1") and h1[:8] not in str(row) and ADDR[1] not in str(row)   # no key, no address
        print("ok    top-up: dust waits, what landed is credited once, booked as the shop's own sale")

        # 4. a second payment to the same address within the hour: added; dust after it waits; closed after the hour
        land(1, 3)
        await paybox.round_once(conn)
        assert store.get(conn, h1).balance_micros == 7_990_000 and len(announced) == 2
        land(1, 0.4)
        await paybox.round_once(conn)
        assert store.get(conn, h1).balance_micros == 7_990_000                                 # 40 cents: waits
        later = int(time.time()) + paybox.AFTER + 5
        await paybox.round_once(conn, later)
        assert paybox.own(conn, o1["order_id"])["closed"] == 1
        land(1, 10)
        await paybox.round_once(conn, later + 20)
        assert store.get(conn, h1).balance_micros == 7_990_000                                 # closed: never credited here
        assert paybox.settle(conn, o1["order_id"], chain["balances"][ADDR[1]], later + 30) == []   # closed between a
        assert store.get(conn, h1).balance_micros == 7_990_000                                 # read and its credit: no
        print("ok    later money added within the hour; closed after it, the rest left for the owner")

        # 5. a monthly package: short, then complete; another overpaid
        h2 = new_hash()
        o2 = await order(gw, h2, plan="monthly")
        idx2 = paybox.own(conn, o2["order_id"])["idx"]
        land(idx2, 20)
        await paybox.round_once(conn)
        st = (await gw.get(f"/v1/checkout/{o2['order_id']}")).json()
        assert store.get(conn, h2) is None and st["methods"][0]["received"] == 20 and st["status"] == "waiting"
        land(idx2, 5)
        await paybox.round_once(conn)
        k2 = store.get(conn, h2)
        assert k2.month_micros == 30_000_000 and k2.balance_micros == 0 and k2.paid_micros == 25_000_000
        h3 = new_hash()
        o3 = await order(gw, h3, plan="monthly_plus")
        land(paybox.own(conn, o3["order_id"])["idx"], 62.5)
        await paybox.round_once(conn)
        k3 = store.get(conn, h3)
        assert k3.month_micros == 75_000_000 and k3.balance_micros == 2_500_000 and k3.paid_micros == 62_500_000
        print("ok    monthly: waits for the full price, then credits it; above the price goes to the balance")

        # 6. providers: one lies, one down, garbage, two down
        h4 = new_hash()
        o4 = await order(gw, h4, plan="payg", amount_usd=5)
        i4 = paybox.own(conn, o4["order_id"])["idx"]
        told.clear()
        chain["mode"][paybox.RPCS[0]] = "lie"                                                   # says $500 is there
        await paybox.round_once(conn)
        assert store.get(conn, h4) is None                                                      # one source alone: no
        for bad in ("garbage", "huge", "error", "html", "down"):
            chain["mode"] = {url: "ok" for url in paybox.RPCS}
            chain["mode"][paybox.RPCS[1]] = bad
            chain["mode"][paybox.RPCS[2]] = "down"
            land(i4, 0)
            await paybox.round_once(conn)
            assert store.get(conn, h4) is None and paybox.health["fails"] > 0, bad             # only one answered
        now = int(time.time())
        await paybox.round_once(conn, now + 601)
        down = lambda: sum("can't read" in t for t in told)
        assert down() == 1                                                                      # the owner is told once
        await paybox.round_once(conn, now + 700)
        assert down() == 1
        chain["mode"] = {url: "ok" for url in paybox.RPCS}
        chain["mode"][paybox.RPCS[0]] = "down"                                                  # two of three answer
        land(i4, 5)
        await paybox.round_once(conn)
        assert store.get(conn, h4).balance_micros == 5_000_000 and paybox.health["fails"] == 0
        print("ok    providers: a lying, broken or missing one never credits; two agreeing ones do; owner told once")

        # 7. Bitcart: expired while its own address is open; down at creation; down later; both paid
        chain["mode"] = {url: "ok" for url in paybox.RPCS}
        h5 = new_hash()
        o5 = await order(gw, h5, plan="payg", amount_usd=10)
        invoices[f"inv{len(invoices)}"]["status"] = "expired"
        st = (await gw.get(f"/v1/checkout/{o5['order_id']}")).json()
        assert st["status"] == "waiting" and [m["chain"] for m in st["methods"]] == ["bnb"]       # still payable
        checkout._client = httpx.AsyncClient(base_url="http://127.0.0.1:9")                     # Bitcart down
        st = (await gw.get(f"/v1/checkout/{o5['order_id']}")).json()
        assert st["status"] == "waiting" and st["methods"][0]["own"]
        h6 = new_hash()
        o6 = await order(gw, h6, plan="payg", amount_usd=5)                                     # made while it is down
        assert [m["chain"] for m in o6["methods"]] == ["bnb"] and checkout.get_order(conn, o6["order_id"])["invoice_id"] == ""
        land(paybox.own(conn, o6["order_id"])["idx"], 5)
        await paybox.round_once(conn)
        assert (await gw.get(f"/v1/checkout/{o6['order_id']}")).json()["status"] == "paid"
        checkout._client = httpx.AsyncClient(transport=httpx.ASGITransport(app=bitcart), base_url="http://bitcart")
        h7 = new_hash()
        o7 = await order(gw, h7, plan="payg", amount_usd=5)
        invoices[f"inv{len(invoices)}"]["status"] = "complete"                                  # paid on TRON
        await gw.get(f"/v1/checkout/{o7['order_id']}")
        land(paybox.own(conn, o7["order_id"])["idx"], 5)                                        # and on its address
        await paybox.round_once(conn)
        assert store.get(conn, h7).balance_micros == 10_000_000                                 # both reach the key
        print("ok    Bitcart expired, down or paid too: its own address still works and nothing is lost")

        # 8. racing: the watcher twice at once and the page, on one payment
        h8 = new_hash()
        o8 = await order(gw, h8, plan="payg", amount_usd=5)
        land(paybox.own(conn, o8["order_id"])["idx"], 5)
        await asyncio.gather(paybox.round_once(conn), paybox.round_once(conn), gw.get(f"/v1/checkout/{o8['order_id']}"),
                             paybox.look(conn, o8["order_id"]), paybox.look(conn, o8["order_id"]))
        assert store.get(conn, h8).balance_micros == 5_000_000
        print("ok    racing readers credit once")

        # 9. old and gone orders close; addresses are never given twice; running out falls back to Bitcart
        early = "race-" + new_hash()[:10]                                                       # an address given, its
        paybox.assign(conn, early, int(time.time()))                                            # order row not saved yet
        await paybox.round_once(conn)                                                           # (create() is still
        assert paybox.own(conn, early)["closed"] == 0                                           # asking Bitcart): open
        h9 = new_hash()
        o9 = await order(gw, h9, plan="payg", amount_usd=5)
        conn.execute("DELETE FROM orders WHERE order_id = ?", (o9["order_id"],))
        await paybox.round_once(conn)
        assert paybox.own(conn, o9["order_id"])["closed"] == 0                                  # gone, but only just
        await paybox.round_once(conn, int(time.time()) + 601)
        assert paybox.own(conn, o9["order_id"])["closed"] == 1 and paybox.own(conn, early)["closed"] == 1
        o10 = await order(gw, new_hash(), plan="payg", amount_usd=5)
        await paybox.round_once(conn, int(time.time()) + checkout.KEEP_UNFINISHED + 5)
        assert paybox.own(conn, o10["order_id"])["closed"] == 1
        given = [r[0] for r in conn.execute("SELECT address FROM pay_addresses WHERE assigned IS NOT NULL")]
        assert len(given) == len(set(given))
        while paybox.counts(conn)["left"]:
            await order(gw, new_hash(), plan="payg", amount_usd=5)
        told.clear()
        paybox.health["told_low"] = 0                                                           # a day later
        await paybox.round_once(conn)
        assert any("0 order addresses left" in t for t in told)                                 # the owner is told
        await paybox.round_once(conn)
        assert sum("addresses left" in t for t in told) == 1                                    # once a day
        o_out = await order(gw, new_hash(), plan="payg", amount_usd=5)
        assert not any(m.get("own") for m in o_out["methods"]) and o_out["methods"][0]["chain"] == "bnb"
        print("ok    old and gone orders close, no address twice, running out falls back to Bitcart and tells the owner")

        # 10. the counts
        c = paybox.counts(conn)
        assert c["left"] == 0 and c["used"] == 21 and set(c) >= {"left", "watching", "used", "ok_at", "fails"}
        print("ok    counts:", c)


def test_paybox():
    asyncio.run(run())


if __name__ == "__main__":
    import sys
    try:
        test_paybox()
        print("PASS test_paybox")
    except Exception as e:
        import traceback
        traceback.print_exc()
        print("FAIL test_paybox", type(e).__name__, e)
        sys.exit(1)
