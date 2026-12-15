"""RedBeard Voice: text read aloud in a voice copied from a short sample, on the same keys and credit as Sherlock.

  POST /v1/audio/speech   Authorization: Bearer <key>
  {"input": "text, at most 20,000 characters", "language": "ar" | "en",
   "voice_sample": "<base64 of a recording of one speaker, WAV/MP3/FLAC/OGG/M4A/WEBM, 2 s to 20 MB; the first 10 s count>",
   "response_format": "mp3" (default) | "wav", "model": "redbeard-voice" (optional)}
  -> 200 the audio; headers X-Audio-Seconds, X-Characters, X-Charged-USD

Price (2026-12-13): $20 per million characters, half while a monthly package runs (meter.voice_price); paid
from credit only. The price is taken BEFORE the voice box starts (so two requests cannot spend the same credit) and
given back if no audio reaches the customer: the box failed, was busy, or the customer had already gone.

Nothing about a request is written: not the text, not the sample. Only the key's credit and the anonymous hourly
totals (stats.py voice_*). The voice box (its own GPU box, never Sherlock's) is reached through the gateway server's private
tunnel at REDBEARD_VOICE_UPSTREAM with the shared secret REDBEARD_VOICE_KEY; either unset = the address answers 503.
"""
import base64
import binascii
import json
import os
import time
from collections import defaultdict

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import Response

import meter
import stats
import store

VOICE_URL = os.environ.get("REDBEARD_VOICE_UPSTREAM", "")
VOICE_KEY = os.environ.get("REDBEARD_VOICE_KEY", "")
MAX_TEXT, MAX_SAMPLE, MAX_BODY = 20_000, 20 * 1024 * 1024, 32 * 1024 * 1024   # the box's own limits, checked first here
LANGUAGES = ("ar", "en")
FORMATS = {"mp3": "audio/mpeg", "wav": "audio/wav"}
AT_ONCE, PER_MINUTE = 2, 20      # readings one key may have running together / start in a minute
RETRY_FOR = 20                   # seconds to keep trying to REACH the box (nothing has started on it yet)
BOX_TIMEOUT = 900                # a 20,000-character reading takes about a minute alone; this covers a full line
running = defaultdict(int)       # per key: readings in progress, memory only

# What the box's refusals mean to a customer (the box sends a code only)
BOX_SAYS = {"sample_unreadable": "The voice sample could not be read as audio.",
            "sample_too_short": "The voice sample must hold at least 2 seconds of sound.",
            "sample_format": "Send the voice sample as WAV, MP3, FLAC, OGG, M4A or WEBM."}

router = APIRouter()


NAME = "RedBeard Voice"   # how the status page names it


def configured() -> bool:
    return bool(VOICE_URL and VOICE_KEY)


async def reachable() -> bool:
    """Does the voice box answer through its link with its model loaded? Two tries, like app.reachable for Sherlock
    (a lone stall must not flip the public status). For the status page and the uptime record."""
    import asyncio
    import app as gw
    for attempt in range(2):
        try:
            r = await gw.client().get(VOICE_URL.rstrip("/") + "/healthz", timeout=8)
            if r.status_code == 200 and r.json().get("ok") is True:
                return True
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
        if attempt == 0:
            await asyncio.sleep(1)
    return False


def usd(micros: int) -> str:
    return f"{micros / 1_000_000:.6f}".rstrip("0").rstrip(".")


async def drain(request: Request, response):
    """Read the rest of the upload (thrown away, at most MAX_BODY) BEFORE answering an early refusal. A voice request
    carries a recording of several MB: answering while it was still arriving reset the customer's connection instead
    of showing the refusal (live test with no key, 2026-12-13: "connection forcibly closed"). Over MAX_BODY, stop
    reading and close."""
    seen = 0
    if int(request.headers.get("content-length") or 0) <= MAX_BODY:
        async for chunk in request.stream():
            seen += len(chunk)
            if seen > MAX_BODY:
                break
    if seen > MAX_BODY or int(request.headers.get("content-length") or 0) > MAX_BODY:
        response.headers["Connection"] = "close"
    return response


@router.post("/v1/audio/speech")
async def speech(request: Request):
    import app as gw  # the gateway's shared helpers; imported late because app.py includes this router
    k = gw.find(gw.bearer(request))
    if not k:
        if gw.too_many("ip", gw.client_ip(request), 20):
            return await drain(request, gw.error(429, "rate_limited", "Too many tries. Wait a minute."))
        return await drain(request, gw.error(401, "invalid_key", "That key isn't valid."))
    if gw.too_many("voice", k.key_hash, PER_MINUTE):
        return await drain(request, gw.error(429, "rate_limited", "Too many voice requests on this key. Wait a minute."))
    if not (VOICE_URL and VOICE_KEY):
        return await drain(request, gw.error(503, "voice_off", "RedBeard Voice is not available right now."))
    if int(request.headers.get("content-length") or 0) > MAX_BODY:
        return await drain(request, gw.error(413, "too_large", "The request is larger than 32 MB."))
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY:
            r = gw.error(413, "too_large", "The request is larger than 32 MB.")
            r.headers["Connection"] = "close"
            return r
        body.extend(chunk)
    try:
        payload = json.loads(bytes(body))
        assert isinstance(payload, dict)
    except (ValueError, AssertionError):
        return gw.error(400, "bad_request", "The request body must be a JSON object.")
    del body

    text, lang = payload.get("input"), payload.get("language")
    fmt, model, sample_b64 = payload.get("response_format", "mp3"), payload.get("model"), payload.get("voice_sample")
    if model not in (None, "redbeard-voice"):
        return gw.error(404, "model_not_found", "Unknown model. Use redbeard-voice, or leave model out.")
    if not isinstance(text, str) or not text.strip():
        return gw.error(400, "empty_input", "Send the text to read in input.")
    if len(text) > MAX_TEXT:
        return gw.error(400, "input_too_long", f"input is {len(text):,} characters; the most is {MAX_TEXT:,} a request. "
                        "Send a long text in parts.")
    if not isinstance(lang, str) or lang not in LANGUAGES:
        return gw.error(400, "bad_language", "Set language to ar or en.")
    if not isinstance(fmt, str) or fmt not in FORMATS:
        return gw.error(400, "bad_format", "Set response_format to mp3 or wav.")
    try:
        sample = base64.b64decode(sample_b64 if isinstance(sample_b64, str) else "", validate=True)
    except (binascii.Error, ValueError):
        return gw.error(400, "bad_voice_sample", "voice_sample must be the recording in base64.")
    if not sample:
        return gw.error(400, "no_voice_sample", "Send a recording of the voice to copy in voice_sample (base64).")
    if len(sample) > MAX_SAMPLE:
        return gw.error(400, "voice_sample_too_large", "The voice sample is over 20 MB. 10 to 15 seconds of one "
                        "speaker is all that is used.")

    # From here to the box call: no await, so nothing else can change this key in between (see app.py's top note).
    k = store.get(gw.conn(), k.key_hash)
    if k is None or k.revoked:
        return gw.error(401, "invalid_key", "That key isn't valid.")
    now = int(time.time())
    meter.refresh(k, now)
    src = stats.source(request)
    cost = meter.voice_price(k, len(text), now)
    if meter.credit_left(k) < cost:
        store.put(gw.conn(), k)
        stats.add(k.plan, src, voice_empty=1)
        return gw.error(402, "balance_empty", f"Reading this costs ${usd(cost)} and the key holds "
                        f"${usd(max(0, meter.credit_left(k)))} of credit. Top it up to continue.",
                        cost_usd=usd(cost))
    if running[k.key_hash] >= AT_ONCE:
        busy = gw.error(429, "too_many_at_once", f"This key already has {AT_ONCE} readings running. Wait for one to "
                        "finish, then try again.")
        busy.headers["Retry-After"] = "10"
        return busy
    taken = meter.take(k, cost)
    store.put(gw.conn(), k)
    running[k.key_hash] += 1
    delivered = False
    try:
        box = await _ask_box(gw.client(), {"text": text, "language": lang, "format": fmt,
                                           "sample": base64.b64encode(sample).decode()})
        if box is None:
            stats.add(k.plan, src, voice_failed=1, offline=1)
            return gw.error(502, "voice_unreachable", "RedBeard Voice is updating right now. Nothing was charged. "
                            "Check https://redbeard.live/status/ and try again shortly.")
        if box.status_code != 200:
            code = _code(box)
            stats.add(k.plan, src, voice_failed=1)
            if box.status_code == 400 and code in BOX_SAYS:
                return gw.error(400, code, BOX_SAYS[code] + " Nothing was charged.")
            if box.status_code == 503:
                r = gw.error(503, "voice_busy", "RedBeard Voice is busy. Nothing was charged. Try again in a minute.")
                r.headers["Retry-After"] = "30"
                return r
            return gw.error(502, "voice_failed", "The reading failed. Nothing was charged. Please try again.")
        if await request.is_disconnected():
            stats.add(k.plan, src, voice_failed=1)
            return Response(status_code=499)          # nobody is there to receive it: given back below
        delivered = True
        seconds = box.headers.get("x-audio-seconds", "0")
        try:
            audio_s = round(float(seconds))
        except ValueError:
            audio_s = 0
        stats.add(k.plan, src, voice_requests=1, voice_chars=len(text), voice_audio_s=audio_s, voice_micros=cost)
        return Response(box.content, media_type=FORMATS[fmt],
                        headers={"X-Audio-Seconds": seconds, "X-Characters": str(len(text)),
                                 "X-Charged-USD": usd(cost), "Cache-Control": "no-store"})
    finally:
        running[k.key_hash] -= 1
        if not running[k.key_hash]:
            del running[k.key_hash]
        if not delivered:
            refund(k.key_hash, taken)


def refund(key_hash, taken):
    """Give back what this request took. Reads the key fresh: other requests may have changed it meanwhile."""
    import app as gw
    k = store.get(gw.conn(), key_hash)
    if k is None:
        return
    now = int(time.time())
    meter.refresh(k, now)
    meter.give_back(k, taken, now)
    store.put(gw.conn(), k)


async def _ask_box(client, job):
    """The box's answer, or None if it could not be reached for RETRY_FOR seconds."""
    began = time.monotonic()
    while True:
        try:
            return await client.post(VOICE_URL.rstrip("/") + "/speak", json=job, headers={"X-Voice-Key": VOICE_KEY},
                                     timeout=httpx.Timeout(BOX_TIMEOUT, connect=10))
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError) as e:
            print(f"voice box unreachable: {type(e).__name__}", flush=True)
            if time.monotonic() - began >= RETRY_FOR:
                return None
            import asyncio
            await asyncio.sleep(1)
        except httpx.HTTPError as e:              # a read timeout or a broken reply: the box may still be working
            print(f"voice box failed: {type(e).__name__}", flush=True)
            return None


def _code(response):
    try:
        return (response.json() or {}).get("error")
    except ValueError:
        return None
