"""RedBeard Voice through the gateway, against a fake voice box. Run: .venv\\Scripts\\python.exe test_voice.py
(prints PASS lines, exits 1 on a failure). Covers: keys, every bad input, the price (ordinary and monthly), credit
too low, two requests racing for the same credit, the per-key limit, every box failure given back to the cent, a
customer who left, and that no text or sample reaches any table."""
import asyncio
import base64
import json
import sys
import time

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

import app as gateway
import meter
import stats
import store
import voice

SECRET = "test-secret"
box = FastAPI()
box_seen = []
box_mode = {"status": 200, "slow": 0.0, "code": None}
AUDIO = b"ID3\x04fake-mp3-bytes" * 100
SAMPLE = b"RIFF" + b"\x01" * 3000
TEXT = "This is a sentence to read aloud. " * 3          # 102 characters


@box.get("/healthz")
async def fake_health():
    if box_mode["status"] != 200:
        return JSONResponse({"error": "down"}, status_code=503)
    return {"ok": True, "waiting": 0, "working": 0}


@box.post("/speak")
async def fake_box(request: Request):
    if request.headers.get("x-voice-key") != SECRET:
        return JSONResponse({"error": "bad_secret"}, status_code=401)
    body = await request.json()
    box_seen.append(body)
    await asyncio.sleep(box_mode["slow"])
    if box_mode["status"] != 200:
        return JSONResponse({"error": box_mode["code"] or "failed"}, status_code=box_mode["status"])
    return Response(AUDIO, media_type="audio/mpeg", headers={"X-Audio-Seconds": "7.25", "X-Pieces": "1"})


def fresh():
    gateway.app.state.conn = store.connect(":memory:")
    gateway.app.state.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=box))
    gateway.hits.clear()
    voice.running.clear()
    voice.VOICE_URL, voice.VOICE_KEY, voice.RETRY_FOR = "http://box", SECRET, 0
    box_seen.clear()
    box_mode.update(status=200, slow=0.0, code=None)
    stats._db = stats.connect(":memory:")


def add_key(plan="payg", **fields):
    raw = store.new_raw_key()
    k = store.Key(key_hash=store.hash_key(raw), plan=plan, **fields)
    if plan != "payg" and "paid_until" not in fields:
        meter.extend(k, int(time.time()))
    store.put(gateway.app.state.conn, k)
    return {"Authorization": f"Bearer {raw}"}, k.key_hash


def key(h):
    return store.get(gateway.app.state.conn, h)


def job(**over):
    return {"input": TEXT, "language": "en", "voice_sample": base64.b64encode(SAMPLE).decode(), **over}


def totals():
    row = stats.db().execute("SELECT sum(voice_requests), sum(voice_chars), sum(voice_micros), sum(voice_failed), "
                             "sum(voice_empty), sum(voice_audio_s) FROM hourly").fetchone()
    return tuple(int(x or 0) for x in row)


async def gw():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://gw", timeout=30)


async def test_keys_and_off():
    fresh()
    async with await gw() as c:
        for bad in ({}, {"Authorization": "Bearer rb_wrong"}):
            r = await c.post("/v1/audio/speech", json=job(), headers=bad)
            assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_key"
        auth, h = add_key(balance_micros=1_000_000)
        k = key(h); k.revoked = 1; store.put(gateway.app.state.conn, k)
        assert (await c.post("/v1/audio/speech", json=job(), headers=auth)).status_code == 401   # revoked
        auth, h = add_key(balance_micros=1_000_000)
        voice.VOICE_URL = ""
        r = await c.post("/v1/audio/speech", json=job(), headers=auth)
        assert r.status_code == 503 and r.json()["error"]["code"] == "voice_off"
    assert box_seen == [] and key(h).balance_micros == 1_000_000


async def test_bad_input_never_reaches_the_box():
    fresh()
    auth, h = add_key(balance_micros=1_000_000)
    big = base64.b64encode(b"RIFF" + b"\0" * voice.MAX_SAMPLE).decode()
    cases = [("bad_request", None, b"{nope"), ("bad_request", None, b"[1]"),
             ("model_not_found", {"model": "sherlock"}, None),
             ("empty_input", {"input": ""}, None), ("empty_input", {"input": "   "}, None),
             ("empty_input", {"input": 12}, None), ("empty_input", {"input": ["a"]}, None),
             ("input_too_long", {"input": "a" * 20_001}, None),
             ("bad_language", {"language": "fr"}, None), ("bad_language", {"language": ["en"]}, None),
             ("bad_language", {"language": None}, None),
             ("bad_format", {"response_format": "flac"}, None), ("bad_format", {"response_format": {"a": 1}}, None),
             ("bad_voice_sample", {"voice_sample": "%%% not base64"}, None),
             ("no_voice_sample", {"voice_sample": ""}, None), ("no_voice_sample", {"voice_sample": None}, None),
             ("no_voice_sample", {"voice_sample": 5}, None),
             ("voice_sample_too_large", {"voice_sample": big}, None)]
    async with await gw() as c:
        for code, over, raw in cases:
            if raw is not None:
                r = await c.post("/v1/audio/speech", content=raw, headers={**auth, "Content-Type": "application/json"})
            else:
                r = await c.post("/v1/audio/speech", json=job(**over), headers=auth)
            assert r.json()["error"]["code"] == code and r.status_code in (400, 404), (code, r.status_code, r.text[:200])
        r = await c.post("/v1/audio/speech", content=b"x", headers={**auth, "Content-Length": str(33 * 1024 * 1024)})
        assert r.status_code == 413
    assert box_seen == [] and key(h).balance_micros == 1_000_000 and totals() == (0,) * 6


async def test_price_and_what_the_box_gets():
    fresh()
    auth, h = add_key(balance_micros=1_000_000)
    async with await gw() as c:
        r = await c.post("/v1/audio/speech", json=job(response_format="mp3", model="redbeard-voice"), headers=auth)
    assert r.status_code == 200 and r.content == AUDIO and r.headers["content-type"] == "audio/mpeg"
    assert r.headers["x-charged-usd"] == "0.00204" and r.headers["x-characters"] == "102"   # $20 a million: 102 x 20
    assert r.headers["x-audio-seconds"] == "7.25" and r.headers["cache-control"] == "no-store"
    assert key(h).balance_micros == 1_000_000 - 102 * 20
    assert box_seen == [{"text": TEXT, "language": "en", "format": "mp3",
                         "sample": base64.b64encode(SAMPLE).decode()}]
    assert totals() == (1, 102, 2040, 0, 0, 7)


async def test_monthly_half_price_spent_first():
    fresh()
    now = int(time.time())
    auth, h = add_key(balance_micros=500_000, month_micros=3_000_000, month_until=now + 86400)
    async with await gw() as c:
        r = await c.post("/v1/audio/speech", json=job(language="ar", input="مرحبا بكم. " * 10), headers=auth)
    k = key(h)
    assert r.status_code == 200 and r.headers["x-charged-usd"] == "0.0011"           # 110 characters x 10
    assert (k.month_micros, k.balance_micros) == (3_000_000 - 1100, 500_000)
    # a monthly package that has ended no longer halves the price
    auth, h = add_key(balance_micros=500_000, month_micros=0, month_until=now - 1)
    async with await gw() as c:
        r = await c.post("/v1/audio/speech", json=job(), headers=auth)
    assert r.headers["x-charged-usd"] == "0.00204" and key(h).balance_micros == 500_000 - 2040


async def test_not_enough_credit():
    fresh()
    async with await gw() as c:
        auth, h = add_key(balance_micros=2039)                       # one millionth short
        r = await c.post("/v1/audio/speech", json=job(), headers=auth)
        assert r.status_code == 402 and r.json()["error"]["code"] == "balance_empty"
        assert r.json()["error"]["cost_usd"] == "0.00204" and "$0.002039" in r.json()["error"]["message"]
        assert key(h).balance_micros == 2039
        auth, _ = add_key(plan="starter")                            # a plan with no credit: voice needs credit
        r = await c.post("/v1/audio/speech", json=job(), headers=auth)
        assert r.status_code == 402
        auth, h = add_key(balance_micros=2040)                       # exactly enough
        assert (await c.post("/v1/audio/speech", json=job(), headers=auth)).status_code == 200
        assert key(h).balance_micros == 0
    assert len(box_seen) == 1 and totals()[4] == 2


async def test_race_for_the_same_credit():
    """Two readings at the same moment, credit for one: exactly one runs, the other is refused, nothing goes under."""
    fresh()
    box_mode["slow"] = 0.3
    auth, h = add_key(balance_micros=3000)
    async with await gw() as c:
        a, b = await asyncio.gather(*(c.post("/v1/audio/speech", json=job(), headers=auth) for _ in range(2)))
    assert sorted((a.status_code, b.status_code)) == [200, 402], (a.status_code, b.status_code)
    assert key(h).balance_micros == 3000 - 2040 and len(box_seen) == 1


async def test_at_once_limit():
    fresh()
    box_mode["slow"] = 0.3
    auth, h = add_key(balance_micros=1_000_000)
    async with await gw() as c:
        rs = await asyncio.gather(*(c.post("/v1/audio/speech", json=job(), headers=auth) for _ in range(3)))
    codes = sorted(r.status_code for r in rs)
    assert codes == [200, 200, 429] and key(h).balance_micros == 1_000_000 - 2 * 2040, codes
    assert voice.running == {}


async def test_every_failure_gives_back_to_the_cent():
    for status, code, want_status, want_code in ((503, "busy", 503, "voice_busy"),
                                                 (400, "sample_unreadable", 400, "sample_unreadable"),
                                                 (400, "sample_too_short", 400, "sample_too_short"),
                                                 (500, "failed", 502, "voice_failed"),
                                                 (401, "bad_secret", 502, "voice_failed")):
        fresh()
        now = int(time.time())
        auth, h = add_key(balance_micros=700_000, month_micros=1000, month_until=now + 86400)
        box_mode.update(status=status, code=code)
        async with await gw() as c:
            r = await c.post("/v1/audio/speech", json=job(), headers=auth)
        k = key(h)
        assert r.status_code == want_status and r.json()["error"]["code"] == want_code, (status, r.status_code, r.text)
        assert "Nothing was charged" in r.json()["error"]["message"]
        assert (k.month_micros, k.balance_micros) == (1000, 700_000), (status, k.month_micros, k.balance_micros)
        assert totals()[3] == 1 and voice.running == {}
    fresh()                                                          # the box cannot be reached at all
    def down(request):
        raise httpx.ConnectError("no route")
    gateway.app.state.client = httpx.AsyncClient(transport=httpx.MockTransport(down))
    auth, h = add_key(balance_micros=700_000)
    async with await gw() as c:
        r = await c.post("/v1/audio/speech", json=job(), headers=auth)
    assert r.status_code == 502 and r.json()["error"]["code"] == "voice_unreachable" and key(h).balance_micros == 700_000
    fresh()                                                          # a read timeout: the box may be stuck
    def stuck(request):
        raise httpx.ReadTimeout("slow")
    gateway.app.state.client = httpx.AsyncClient(transport=httpx.MockTransport(stuck))
    auth, h = add_key(balance_micros=700_000)
    async with await gw() as c:
        r = await c.post("/v1/audio/speech", json=job(), headers=auth)
    assert r.status_code == 502 and key(h).balance_micros == 700_000


async def test_customer_left_gives_back():
    fresh()
    auth, h = add_key(balance_micros=700_000)
    real = Request.is_disconnected
    async def gone(self):
        return True
    Request.is_disconnected = gone
    try:
        async with await gw() as c:
            r = await c.post("/v1/audio/speech", json=job(), headers=auth)
    finally:
        Request.is_disconnected = real
    assert r.status_code == 499 and key(h).balance_micros == 700_000 and len(box_seen) == 1


async def test_no_text_or_sample_is_stored():
    fresh()
    auth, h = add_key(balance_micros=1_000_000)
    marker_text, marker_sample = "UNIQUEWORDQX7 is read. " * 3, b"RIFF" + b"SAMPLEMARKERZZ9" * 50
    async with await gw() as c:
        r = await c.post("/v1/audio/speech", headers=auth,
                         json=job(input=marker_text, voice_sample=base64.b64encode(marker_sample).decode()))
    assert r.status_code == 200
    for db in (gateway.app.state.conn, stats.db()):
        dump = "\n".join(db.iterdump())
        assert "UNIQUEWORDQX7" not in dump and "SAMPLEMARKERZZ9" not in dump
        assert base64.b64encode(marker_sample).decode()[:40] not in dump
    assert h not in "\n".join(stats.db().iterdump())                    # no key fingerprint in the totals


async def test_status_and_uptime_name_voice():
    fresh()
    real = gateway.UPSTREAMS
    gateway.UPSTREAMS = {}                                             # only voice is looked at here
    gateway.app.state.uptime = None
    import os, tempfile
    gateway.UPTIME_DB = os.path.join(tempfile.mkdtemp(), "uptime.db")
    try:
        async with await gw() as c:
            s = (await c.get("/v1/status")).json()
            assert s["overall"] == "operational" and s["components"][-1] == {"id": "voice", "name": "RedBeard Voice", "status": "operational"}, s
            box_mode["status"] = 503                                   # the voice box stops answering
            s = (await c.get("/v1/status")).json()
            assert s["overall"] == "degraded" and s["components"][-1]["status"] == "down", s
            gateway.record_once({"website": True, "api": True, "voice": False})
            u = (await c.get("/v1/uptime")).json()
            assert [x["id"] for x in u["components"]] == ["website", "api", "voice"] and u["components"][-1]["name"] == "RedBeard Voice"
            assert u["components"][-1]["uptime_pct"] == 0.0
            voice.VOICE_URL = ""                                       # voice not set up: no line at all
            s = (await c.get("/v1/status")).json()
            assert [x["id"] for x in s["components"]] == ["website", "api"] and s["overall"] == "operational"
    finally:
        gateway.UPSTREAMS = real
        gateway.app.state.uptime = None


def test_give_back_after_the_month_ended():
    k = store.Key(key_hash="x", plan="payg", balance_micros=100, month_micros=500, month_until=2000)
    taken = meter.take(k, 700)
    assert (k.month_micros, k.balance_micros, taken) == (0, -100, (500, 200))
    meter.give_back(k, taken, 1000)                                    # package still running
    assert (k.month_micros, k.balance_micros) == (500, 100)
    taken = meter.take(k, 700)
    meter.give_back(k, taken, 3000)                                    # it ended in between: back as ordinary credit
    assert (k.month_micros, k.balance_micros) == (0, 100 + 500)
    assert meter.voice_price(k, 1_000_000, 3000) == 20_000_000         # $20 a million characters (package over)
    assert meter.voice_price(k, 1_000_000, 1999) == 10_000_000         # one second before it ended: still half
    k.month_until = 5000
    assert meter.voice_price(k, 1_000_000, 1000) == 10_000_000         # half with a monthly package


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            asyncio.run(fn()) if asyncio.iscoroutinefunction(fn) else fn()
            print("PASS", name)
        except Exception as e:
            failed += 1
            print("FAIL", name, type(e).__name__, str(e)[:300])
    sys.exit(1 if failed else 0)
