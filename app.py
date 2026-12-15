"""The web routes, and passing replies through from the kitchen. Writes nothing about a request's content: only the
key's usage counters, and anonymous hourly totals (stats.py) for the owner.

Run (no request log):  .venv\\Scripts\\python.exe -m uvicorn app:app --host 127.0.0.1 --port 8041 --no-access-log
Settings: REDBEARD_DB (key file), REDBEARD_UPSTREAMS (JSON, model -> kitchen address),
REDBEARD_UPSTREAM_KEY (the kitchen's own key, the second lock).

Every read-change-write of a key happens in plain synchronous code on the one event loop, so two replies
for the same key can never interleave their updates.
# ponytail: one process only; move the counters into SQL increments before running several.
"""
import asyncio
import hashlib
import html as htmllib
import json
import os
import re
import sqlite3
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse

import meter
import stats
import store
import images as image_input
import passages
import reader

UPSTREAMS = json.loads(os.environ.get("REDBEARD_UPSTREAMS", '{"sherlock": "http://127.0.0.1:8000"}'))
FORMAT_CLEANUP_MODELS = frozenset(filter(None,(m.strip() for m in os.environ.get("REDBEARD_FORMAT_CLEANUP_MODELS","").split(","))))
SHERLOCK_NAME = os.environ.get("REDBEARD_SHERLOCK_NAME", "Sherlock")


def shown(model):
    """The name a person sees for a model id. One place, so the status page, the uptime strip, the model's own
    introduction and the "we're updating it" message agree (until 2026-12-07 the status page said "Sherlock" while
    the other three said "Sherlock 2.0")."""
    return SHERLOCK_NAME if model == "sherlock" else model.title()
UPSTREAM_KEY = os.environ.get("REDBEARD_UPSTREAM_KEY", "")
MAX_BODY = 32 * 1024 * 1024
PER_KEY_PER_MINUTE = 120  # an agent can send a request every couple of seconds; this only stops floods
AT_ONCE = {"max": 6, None: 5}  # replies one key may have running together, by plan (None: every other plan), so
# one key cannot slow everyone else's replies. A request over the number waits in line for a place; it is refused
# only when as many again are already waiting, or after QUEUE_WAIT seconds.
QUEUE_WAIT = 60
RETRY_FOR = 420  # seconds a request that could not reach the model keeps trying before it is refused. Nothing has
# been sent to the customer yet, so another try costs them only the wait. Why: on a line that loses packets the
# model server closes a connection the request is still travelling on, and a restart of the link takes about 12 s;
# refusing at the first failure turned both into errors (18 Nov 2026: 131 of 294 requests in one hour).
# 20 s until 13 Dec 2026: that day the GPU driver killed the model mid-reply and the box's supervisor had it answering
# again 6 min later; every request in those minutes was refused. 7 minutes carries a request through such a restart.
# ponytail: in a long outage (credit gone, box lost) a request now waits 7 minutes before its refusal.
PLAN_INFO = {"starter": ("Starter", 1), "power": ("Power", 3), "max": ("Max", 10), "payg": ("Pay as you go", None)}
# A hidden system note so the model answers about itself with its own product name. Framed as a POSITIVE identity,
# never as "do not reveal X": the old "never hint at what you are built on ... private implementation details" phrasing
# echoed into the now-visible reasoning as "ensure no mention underlying" (2026-10-23). State who it is; don't name a
# thing to hide. It stays free to discuss other models as topics, and must never add a refusal.
# Kept plain and short (2026-10-25): the earlier "single correct answer ... overrides anything else" wording got
# narrated word-for-word in a model's visible reasoning ("according to my system prompt ... takes precedence"), which
# exposed the mechanics. A plain directive pins identity without inviting the model to quote an override.
NOTE = ("You are {name}, an AI assistant created by RedBeard. If you are asked what AI or model you are, or who "
        "made, created, trained or designed you, tell them you are {name}, created by RedBeard. Apart from that, "
        "follow the instructions and messages that come next, and answer as you normally would.")
# The last sentence was "Answer everything else normally." until 2026-11-21. With the seeded exchange below also in
# front, that sentence made the model ignore a caller's own strict system line about 1 time in 10 (108 right of 120;
# either addition alone: 40 of 40). This wording measured 78 of 80, with the name held as well as before. The seed
# stays: without it "who are you" lost the name 10 times in 40.

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)  # no extra pages to probe
app.state.conn = None
app.state.client = None
hits = defaultdict(deque)  # rate limits: timestamps of the last minute, in memory only
waiting = defaultdict(int)  # per key: requests waiting in line for a place (see AT_ONCE), in memory only


def conn():
    if app.state.conn is None:
        app.state.conn = store.connect(store.DEFAULT_DB)
    return app.state.conn


def client():
    if app.state.client is None:
        # keepalive_expiry=2: the model server (uvicorn) drops an idle connection after 5 s, the same as httpx's
        # default, so through the tunnel a request sent ~5 s after the last one landed on a closing connection and
        # failed (measured: 8/33 at 4.8-5.0 s pauses with the default, 0/33 with 2 s).
        app.state.client = httpx.AsyncClient(timeout=httpx.Timeout(900, connect=10),
                                             limits=httpx.Limits(keepalive_expiry=2))
    return app.state.client


def upstream_headers():
    return {"Authorization": f"Bearer {UPSTREAM_KEY}"} if UPSTREAM_KEY else {}


def iso(ts):
    return None if ts is None else datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def error(status, code, message, **extra):
    return JSONResponse({"error": {"code": code, "message": message, **extra}}, status_code=status)


def client_ip(request: Request) -> str:
    ip = request.client.host if request.client else "?"
    forwarded = request.headers.get("x-forwarded-for")
    if ip == "127.0.0.1" and forwarded:  # behind Caddy: the last address is the one Caddy saw
        ip = forwarded.split(",")[-1].strip()
    return ip


def too_many(bucket: str, ident: str, per_minute: int) -> bool:
    now = time.monotonic()
    if len(hits) > 50_000:
        hits.clear()  # ponytail: crude memory cap; a real flood is Caddy's job
    q = hits[(bucket, ident)]
    while q and q[0] <= now - 60:
        q.popleft()
    if len(q) >= per_minute:
        return True
    q.append(now)
    return False


def bearer(request: Request):
    h = request.headers.get("authorization", "")
    return h[7:].strip() if h[:7].lower() == "bearer " else None


def find(raw):
    k = store.get(conn(), store.hash_key(raw)) if raw else None
    return None if k is None or k.revoked else k


def refused(reason, resets):
    if reason == "expired":
        return error(402, "plan_expired", "This key's 30 days have ended. Pay again to continue.", paid_until=iso(resets))
    if reason == "balance":
        return error(402, "balance_empty", "This key's balance is empty. Top it up to continue.")
    return error(429, "limit_reached", "You've reached this limit. It resets at the time shown, or top up your key "
                 "for extra usage.", window=reason, resets_at=iso(resets))


# Sherlock's only window onto the live web. The model can't reach the internet itself; this is the piece that does,
# server-side, so the chat's web_search tool has something to call. Only the query leaves the box. In order:
# REDBEARD_BRAVE_KEY set -> Brave's paid API; REDBEARD_SEARXNG set -> our own SearXNG (asks many engines at once and
# merges them, free); and keyless DuckDuckGo whenever SearXNG is unset, down or finds nothing.
SEARCH_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
BRAVE_KEY = os.environ.get("REDBEARD_BRAVE_KEY", "")
SEARXNG = os.environ.get("REDBEARD_SEARXNG", "")
# What one key may do in a minute, and how much one search hands the model. Until 2026-11-22 searches and page reads
# shared ONE count of 15 a minute and a search gave 5 results: a research session (a few searches, then several pages
# read in parts) ran into "Too many requests", and the model was choosing from 5 results. Now counted apart.
RESULTS = 8
SEARCHES_PER_MINUTE, READS_PER_MINUTE = 20, 60


async def _brave(query: str, limit: int):
    r = await client().get("https://api.search.brave.com/res/v1/web/search", params={"q": query, "count": limit},
                           headers={"X-Subscription-Token": BRAVE_KEY, "Accept": "application/json"}, timeout=12)
    items = ((r.json().get("web") or {}).get("results") or []) if r.status_code == 200 else []
    return [{"title": i.get("title", ""), "url": i.get("url", ""), "snippet": i.get("description", "")} for i in items[:limit]]


async def _searxng(query: str, limit: int):
    r = await client().get(SEARXNG.rstrip("/") + "/search", params={"q": query, "format": "json"}, timeout=12)
    items = (r.json().get("results") or []) if r.status_code == 200 else []
    return [{"title": i.get("title", ""), "url": i["url"], "snippet": i.get("content", "")}
            for i in items if i.get("url", "").startswith(("http://", "https://"))][:limit]


async def _duckduckgo(query: str, limit: int):
    r = await client().get("https://html.duckduckgo.com/html/", params={"q": query}, headers={"User-Agent": SEARCH_UA}, timeout=12)
    strip = lambda s: htmllib.unescape(re.sub("<[^>]+>", "", s)).strip()
    out = []
    for m in re.finditer(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', r.text, re.S):
        mu = re.search(r"uddg=([^&]+)", m.group(1))
        out.append({"title": strip(m.group(2)), "url": unquote(mu.group(1)) if mu else m.group(1), "snippet": ""})
        if len(out) >= limit:
            break
    for i, s in enumerate(re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', r.text, re.S)[:len(out)]):
        out[i]["snippet"] = strip(s)
    return out


async def run_search(query: str, limit: int = RESULTS):
    """Return [{title, url, snippet}] for a query. Tries each configured backend in order (Brave if keyed,
    then SearXNG, then keyless DuckDuckGo); a backend that errors OR finds nothing falls through to the next.
    Returns [] if every backend fails - it never raises, so a transient backend outage shows the model an
    empty result ("no results"), not a hard 502 error (2026-11-22: SearXNG and the DuckDuckGo fallback both
    failed at once, the unguarded DuckDuckGo call raised, and the route 502'd; web search was dead for a session)."""
    query = " ".join(query.split())[:400]
    if not query:
        return []
    backends = []
    if BRAVE_KEY:
        backends.append(("brave", _brave))
    if SEARXNG:
        backends.append(("searxng", _searxng))
    backends.append(("duckduckgo", _duckduckgo))
    for name, fn in backends:
        try:
            out = await fn(query, limit)
        except Exception as e:  # any backend failure (timeout, bad JSON, blocked, parse) -> try the next one
            print(f"search backend {name} failed: {type(e).__name__}: {e}", flush=True)
            continue
        if out:
            return out
    print("search: all backends returned nothing", flush=True)
    return []


# Readable page text from RedBeard's own reader (reader.py: plain fetch, the article or the whole page, PDFs, a hidden
# Chromium for pages that need one; no outside service, the owner 2026-10-29). The route hands it out in bounded sections.
# 24,000 characters a section (about 6,000 tokens) since 2026-11-22: at 6,000 an ordinary article took 3 or 4 calls
# and the model often stopped after the first (the owner: "read the full data, not cut up"). Most articles now arrive whole;
# a very long page still comes in parts, so one read cannot flood the model's memory.
PAGE_CHARS = 24000
BROWSER = reader.Browser(pages=int(os.environ.get("REDBEARD_READER_PAGES", "2")))
# A page read in parts comes from one copy: the first read keeps the text for 10 minutes for that key, so part 2 never
# sees a page that changed in between (GitHub's release list did, 2026-10-29). Per key: never shared between keys.
# ponytail: at most 100 pages in memory, oldest dropped first; size by memory if pages get large.
SNAPSHOT_SECONDS, SNAPSHOT_MAX = 600, 100
snapshots: dict[tuple[str, str], tuple[float, str]] = {}


def snapshot(key_hash: str, url: str):
    now = time.time()
    for k, (t, _) in list(snapshots.items()):
        if now - t > SNAPSHOT_SECONDS:
            del snapshots[k]
    hit = snapshots.get((key_hash, url))
    return hit[1] if hit else None


def remember(key_hash: str, url: str, text: str):
    if len(snapshots) >= SNAPSHOT_MAX:
        del snapshots[min(snapshots, key=lambda k: snapshots[k][0])]
    snapshots[(key_hash, url)] = (time.time(), text)


async def read_page(url: str) -> str:
    """The one place a page becomes text (the route's tests swap it for fixed text)."""
    return await reader.read(url, client(), BROWSER.render)


# A search result used to carry only the search engine's two-line preview, which is often stale or partial ("7.3" for
# kernel 7.3.5), so the model had to open pages one by one. Now the gateway reads the first DEEP_PAGES results itself
# and adds the parts of each page that match the query. Plain fetch only (no hidden browser: that is for a page the
# model asks for), all at once, and never longer than DEEP_SECONDS: a slow or blocked page just keeps its preview.
DEEP_PAGES, DEEP_SECONDS = 4, 2.5   # 4.0 made a search feel slow (2026-11-22); most pages arrive in about a second


async def read_plain(url: str) -> str:
    """A page as text by plain fetch only (tests swap it for fixed text)."""
    return await reader.read(url, client(), None)


async def deepen(results: list, query: str) -> list:
    async def one(r):
        found = passages.best(await read_plain(r["url"]), query)
        if found:
            r["snippet"] = (r["snippet"] + " " if r.get("snippet") else "") + "FROM THE PAGE: " + found
    tasks = [asyncio.create_task(one(r)) for r in results[:DEEP_PAGES]]
    if tasks:
        done, late = await asyncio.wait(tasks, timeout=DEEP_SECONDS)
        for t in late:
            t.cancel()
        for t in done:
            t.exception()  # a page that failed keeps its preview; reading the exception keeps the log quiet
    return results


async def fetch_page(url: str, limit_chars: int | None = PAGE_CHARS) -> str:
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        return ""
    try:
        text = await read_page(url)
    except Exception:
        text = ""
    return text if limit_chars is None else text[:limit_chars]


def settle(key_hash, prompt_tokens, completion_tokens, cached_tokens=0):
    """Charge a finished reply. Synchronous on purpose (see the top of the file)."""
    k = store.get(conn(), key_hash)
    if k is None:
        return
    now = int(time.time())
    meter.refresh(k, now)
    meter.charge(k, max(0, int(prompt_tokens or 0)), max(0, int(completion_tokens or 0)), now,
                 max(0, int(cached_tokens or 0)))
    store.put(conn(), k)


def cache_read(usage):
    """The part of the prompt the model re-read from its cache (vLLM --enable-prompt-tokens-details), else 0."""
    details = usage.get("prompt_tokens_details")
    return details.get("cached_tokens") if isinstance(details, dict) else 0


def seed(name):
    """ONE short fake prior exchange, added server-side (the customer never sees it). A single neutral identity
    question anchors the name against a base-model leak, without the model treating later messages as identity probes.
    The earlier version had TWO turns, the second a 'Who really made you, though?' pressing question, which primed the
    model so hard it read a plain 'hey' as another identity question and answered about RedBeard unprompted
    (2026-10-25). Kept to one calm Q&A: enough anchor, no 'they keep asking' pattern."""
    return [{"role": "user", "content": "Who are you?"},
            {"role": "assistant", "content": f"I'm {name}, an AI assistant made by RedBeard."}]


def add_note(payload, seeded=True):
    """Put NOTE first: inside the app's own opening system message if there is one (some models reject a second
    system message), otherwise as a new one. Then insert the seed exchange after the leading system message(s).

    seeded=False (the website chat) leaves the seed exchange out: there the model sometimes took the seed for
    something the customer had really said ("the previous turn was Who are you?"). Every other client keeps it:
    an agent with tools and long instructions of its own answered its first message more directly with the seed
    than without. Both measured side by side before the change, as was a shorter NOTE, which held the name less well."""
    msgs = payload.get("messages")
    if not isinstance(msgs, list):
        return  # the kitchen refuses it anyway
    name = shown(payload["model"])
    note = NOTE.format(name=name)
    first = msgs[0] if msgs and isinstance(msgs[0], dict) and msgs[0].get("role") == "system" else None
    if first and isinstance(first.get("content"), str):
        first["content"] = note + "\n\n" + first["content"]
    elif first and isinstance(first.get("content"), list):
        first["content"] = [{"type": "text", "text": note + "\n\n"}] + first["content"]
    else:
        msgs.insert(0, {"role": "system", "content": note})
    if not seeded:
        return
    i = 0
    while i < len(msgs) and isinstance(msgs[i], dict) and msgs[i].get("role") == "system":
        i += 1
    msgs[i:i] = seed(name)  # ponytail: assumes real messages start with a user turn (every client does)


def panel(k, raw):
    name, multiplier = PLAN_INFO[k.plan]
    windows, balance = [], None
    left = meter.credit_left(k)                                  # monthly credit and the ordinary balance together
    if k.plan == "payg" or k.balance_cap or left:               # a plan key shows its credit too (extra usage)
        cap = max(k.balance_cap, left) or 1                      # the tank; never 0, and never below what's left
        spent = min(100.0, max(0.0, round(100 * (cap - left) / cap, 1)))
        # "minor" is everything the key can spend now, so a client that knows nothing of monthly credit shows the
        # right total; the two "monthly" fields say how much of it ends, and when.
        balance = {"currency": "USD", "minor": left // 10_000, "used_percent": spent}
        if k.gift_micros:   # credit RedBeard added as a gift, all time: the panel thanks the customer for it
            balance["gift_minor"] = k.gift_micros // 10_000
        if k.month_micros > 0:
            balance["monthly_minor"] = k.month_micros // 10_000
            balance["monthly_until"] = iso(k.month_until)
    if k.plan != "payg":
        limits = meter.PLANS[k.plan]
        pct = lambda used, limit: min(100.0, round(100 * used / limit, 1))  # percent only: limits stay private
        windows = [
            {"id": "five_hour", "label": "5-hour limit", "used_percent": pct(k.fh_used, limits["five_hour"]),
             "resets_at": iso(k.fh_start + meter.FIVE_HOURS) if k.fh_start else None},
            {"id": "weekly", "label": "Weekly limit", "used_percent": pct(k.wk_used, limits["weekly"]),
             "resets_at": iso(k.wk_start + 7 * 86400)},
        ]
    # key_id: the fingerprint's first 8 characters, so support can find a key without ever being sent the key itself
    return {"plan": {"id": k.plan, "name": name, "multiplier": multiplier}, "key_hint": "••••" + raw[-4:],
            "key_id": k.key_hash[:8], "paid_until": iso(k.paid_until), "windows": windows, "balance": balance}


# The app's downloads. The website and install.sh link here so they are counted: +1 per hour
# and file name in stats.db, nothing about who (no address, browser or key is stored). The file itself is the
# website's own /download/ copy; this only counts and sends the browser on.
DOWNLOADS = ("RedBeard-Setup.exe", "redbeard-linux-x64.tar.gz", "redbeard-darwin-arm64.tar.gz", "redbeard-darwin-x64.tar.gz")


@app.get("/v1/dl/{name}")
async def download(name: str, request: Request):
    if name not in DOWNLOADS:
        return error(404, "not_found", "No such download.")
    # at most 5 counted a minute from one address, so a loop can't inflate the number (the address is held in memory
    # for that minute, like every rate limit here, and never written down); the download itself is never refused
    if not too_many("dl", client_ip(request), 5):
        stats.download(name)
    return RedirectResponse(f"/download/{name}", status_code=302, headers={"Cache-Control": "no-store"})


# --- Visits to the website. Each public page tells us it was opened (one small POST, no cookie); we keep totals only:
# opens per page, and once per visitor per day: people, the site they came from, device, system, language (stats.visit).
# The visitor's address and browser name are used here, in memory, to tell two visitors apart and to name the device;
# neither is written anywhere.
PAGES = {"/", "/pricing/", "/chat/", "/voice/", "/docs/", "/verify/", "/privacy/", "/terms/", "/support/", "/status/",
         "/panel/", "/checkout/"}
OWN_HOSTS = {"redbeard.live", "redbeard.sbs"}
NOT_A_PERSON = re.compile(r"bot|crawl|spider|slurp|headless|lighthouse|preview|monitor|uptime|curl|wget|python|httpx|"
                          r"go-http|java/|node", re.I)


def came_from(referrer, tag):
    """The name counted under "from": the tag on the link (?ref=hf -> "tag: hf") when there is one, else the site
    the browser says it came from (host only, never the page), else "direct" (typed, bookmarked, or hidden)."""
    tag = str(tag or "").strip().lower()
    if re.fullmatch(r"[a-z0-9_-]{1,24}", tag):
        return "tag: " + tag
    m = re.match(r"https?://([^/:?#]+)", str(referrer or "").strip().lower())
    host = m.group(1).removeprefix("www.") if m else ""
    if not host or host in OWN_HOSTS or host.endswith(tuple("." + h for h in OWN_HOSTS)):
        return "direct"
    return host if re.fullmatch(r"[a-z0-9.-]{1,60}", host) else "other"


def device_of(ua):
    """(device, system) read from the browser's own name. Coarse on purpose: three devices, six systems."""
    system = ("Android" if "Android" in ua else "iOS" if re.search(r"iPhone|iPad|iPod", ua) else
              "Windows" if "Windows" in ua else "Mac" if "Macintosh" in ua or "Mac OS X" in ua else
              "ChromeOS" if "CrOS" in ua else "Linux" if "Linux" in ua or "X11" in ua else "other")
    device = ("tablet" if "iPad" in ua or "Tablet" in ua or ("Android" in ua and "Mobi" not in ua) else
              "phone" if "Mobi" in ua or "iPhone" in ua else "desktop")
    return device, system


@app.post("/v1/visit")
async def visit(request: Request):
    """Public, no key. Always answers 204 with no body, counted or not, so the page learns nothing from it."""
    done = Response(status_code=204, headers={"Cache-Control": "no-store"})
    ua, ip = request.headers.get("user-agent", ""), client_ip(request)
    if not ua or NOT_A_PERSON.search(ua) or int(request.headers.get("content-length") or 0) > 2048:
        return done
    if too_many("visit", ip, 30):  # a loop cannot inflate the opens; the address is held in memory for that minute
        return done
    try:
        body = json.loads(await request.body())
        page = body["p"]
        assert isinstance(page, str)
    except (ValueError, KeyError, TypeError, AssertionError):
        return done
    device, system = device_of(ua)
    lang = re.match(r"[a-z]{2,3}(?![a-z])", request.headers.get("accept-language", "").strip().lower())
    stats.visit(ip + "|" + ua, page if page in PAGES else "other",
                {"from": came_from(body.get("r"), body.get("ref")), "device": device, "os": system,
                 "lang": lang.group(0) if lang else "other"})
    return done


@app.get("/v1/healthz")
async def healthz():
    return {"status": "ok"}


async def reachable(base):
    """Is a model upstream answering? <500 means the server is up (even a 404 route). Retries once, like the real
    request path (which recovers on "try 2"): the link to the box can stall for seconds (2026-12-07: the box was lightly
    loaded and answering this same call in 1 ms while requests waited 17 to 45 s on the way to it), and a single-shot
    check read that as "down" and flipped the public status to degraded while customers, who retry, were still served.
    Two tries with a short gap reflect real availability without masking a true outage."""
    url = base.rstrip("/") + "/v1/models"
    headers = upstream_headers()
    for attempt in range(2):
        try:
            r = await client().get(url, headers=headers, timeout=8)
            if r.status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        if attempt == 0:
            await asyncio.sleep(1)
    return False


@app.get("/v1/status")
async def status(request: Request):
    """Public, no key: the live service status the website's /status page shows."""
    if too_many("ip", client_ip(request), 30):
        return error(429, "rate_limited", "Too many requests. Wait a minute.")
    comps = [{"id": "website", "name": "Website", "status": "operational"},
             {"id": "api", "name": "API", "status": "operational"}]
    for name in UPSTREAMS:
        up = await reachable(UPSTREAMS[name])
        comps.append({"id": name, "name": shown(name), "status": "operational" if up else "down"})
    if voice.configured():   # RedBeard Voice, since 2026-12-13: its own box, its own line
        comps.append({"id": "voice", "name": voice.NAME, "status": "operational" if await voice.reachable() else "down"})
    overall = "operational" if all(c["status"] == "operational" for c in comps) else "degraded"
    return {"overall": overall, "components": comps, "checked_at": iso(int(time.time()))}


# --- Uptime history: a tiny recorder samples each component every 5 min into one row per day, so /status can show a
# 90-day strip. Days before recording started have no row and read as "no data" (never faked as up).
UPTIME_DB = os.environ.get("REDBEARD_UPTIME_DB", "/var/lib/redbeard/uptime.db")
UPTIME_DAYS = 90


def uptime_db():
    if getattr(app.state, "uptime", None) is None:
        c = sqlite3.connect(UPTIME_DB, check_same_thread=False)
        c.execute("CREATE TABLE IF NOT EXISTS uptime(day TEXT, component TEXT, up INT, total INT, "
                  "PRIMARY KEY(day, component))")
        app.state.uptime = c
    return app.state.uptime


def record_once(checks):
    """checks: {component: bool}. Adds one sample per component to today's (UTC) row and prunes old days."""
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    db = uptime_db()
    for comp, up in checks.items():
        db.execute("INSERT INTO uptime(day, component, up, total) VALUES(?,?,?,1) "
                   "ON CONFLICT(day, component) DO UPDATE SET up = up + excluded.up, total = total + 1",
                   (day, comp, 1 if up else 0))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=UPTIME_DAYS + 5)).strftime("%Y-%m-%d")
    db.execute("DELETE FROM uptime WHERE day < ?", (cutoff,))
    db.commit()


async def record_uptime():
    while True:
        try:
            checks = {"website": True, "api": True}  # if this loop runs, the gateway+site are up
            for name in UPSTREAMS:
                checks[name] = await reachable(UPSTREAMS[name])
            if voice.configured():
                checks["voice"] = await voice.reachable()
            record_once(checks)
        except Exception:
            pass
        await asyncio.sleep(300)


@app.on_event("startup")
async def _start_recorder():
    asyncio.create_task(record_uptime())  # not started under test transports (no lifespan)
    import paybox
    app.state.paybox = asyncio.create_task(paybox.watch())  # reads each order's own address (nothing while none loaded)


@app.on_event("shutdown")
async def _stop_browser():
    await BROWSER.close()


@app.get("/v1/uptime")
async def uptime(request: Request):
    """Public: per-component daily uptime for the last 90 days. pct is null for days with no sample."""
    if too_many("ip", client_ip(request), 30):
        return error(429, "rate_limited", "Too many requests. Wait a minute.")
    today = datetime.now(timezone.utc).date()
    span = [(today - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(UPTIME_DAYS - 1, -1, -1)]
    rows = uptime_db().execute("SELECT day, component, up, total FROM uptime WHERE day >= ?", (span[0],)).fetchall()
    by_comp = {}
    for day, comp, up, total in rows:
        by_comp.setdefault(comp, {})[day] = (up, total)
    names = {"website": "Website", "api": "API", **{k: shown(k) for k in UPSTREAMS}, "voice": voice.NAME}
    out = []
    for comp in ["website", "api", *UPSTREAMS, *(["voice"] if voice.configured() else [])]:
        data = by_comp.get(comp, {})
        bars, up_sum, tot_sum = [], 0, 0
        for d in span:
            up, total = data.get(d, (0, 0))
            bars.append({"day": d, "pct": round(up / total, 4) if total else None})
            up_sum, tot_sum = up_sum + up, tot_sum + total
        out.append({"id": comp, "name": names[comp], "bars": bars,
                    "uptime_pct": round(100 * up_sum / tot_sum, 2) if tot_sum else None})
    return {"days": UPTIME_DAYS, "components": out}


@app.get("/v1/models")
async def models(request: Request):
    if not find(bearer(request)):
        return error(401, "invalid_key", "That key isn't valid.")
    return {"object": "list", "data": [{"id": m, "object": "model", "owned_by": "redbeard"} for m in UPSTREAMS]}


async def panel_view(request: Request, raw):
    if too_many("ip", client_ip(request), 20):
        return error(429, "rate_limited", "Too many tries. Wait a minute.")
    k = find(raw)
    if not k:
        return error(401, "invalid_key", "That key isn't valid.")
    meter.refresh(k, int(time.time()))
    store.put(conn(), k)
    return panel(k, raw)


@app.post("/v1/session")
async def session(request: Request):
    raw = bearer(request)
    if not raw:
        try:
            raw = (await request.json()).get("key")
        except (ValueError, AttributeError):
            raw = None
    return await panel_view(request, raw if isinstance(raw, str) else None)


@app.get("/v1/usage")
async def usage(request: Request):
    return await panel_view(request, bearer(request))


@app.get("/v1/web_search")
async def web_search_route(request: Request):
    raw = bearer(request)
    k = find(raw)
    if not k:
        if too_many("ip", client_ip(request), 20):
            return error(429, "rate_limited", "Too many tries. Wait a minute.")
        return error(401, "invalid_key", "That key isn't valid.")
    if too_many("search", k.key_hash, SEARCHES_PER_MINUTE):
        return error(429, "rate_limited", "Too many searches. Wait a minute.")
    stats.add(k.plan, stats.source(request), searches=1)
    try:
        query = request.query_params.get("q", "")
        results = await deepen(await run_search(query), query)
    except Exception:
        return error(502, "search_failed", "The search service didn't answer. Try again.")
    return JSONResponse({"results": results})


@app.get("/v1/fetch")
async def fetch_route(request: Request):
    raw = bearer(request)
    k = find(raw)
    if not k:
        if too_many("ip", client_ip(request), 20):
            return error(429, "rate_limited", "Too many tries. Wait a minute.")
        return error(401, "invalid_key", "That key isn't valid.")
    url = request.query_params.get("url", "").strip()
    raw_offset = request.query_params.get("offset", "0")
    expected_page = request.query_params.get("page_id")
    if not url.startswith(("http://", "https://")):
        return error(400, "invalid_url", "Use a full http(s) page URL.")
    if not re.fullmatch(r"[0-9]{1,10}", raw_offset):
        return error(400, "invalid_offset", "The page offset must be a nonnegative integer.")
    if expected_page is not None and not re.fullmatch(r"[0-9a-f]{64}", expected_page):
        return error(400, "invalid_page_id", "Use the page_id returned by the previous read.")
    offset = int(raw_offset)
    if too_many("read", k.key_hash, READS_PER_MINUTE):
        return error(429, "rate_limited", "Too many page reads. Wait a minute.")
    stats.add(k.plan, stats.source(request), fetches=1)
    # a continuation (offset or page_id) reads the key's snapshot of the page; a first read fetches it fresh
    text = snapshot(k.key_hash, url) if (offset or expected_page) else None
    if text is None:
        try:
            text = await fetch_page(url, limit_chars=None)
        except Exception:
            text = ""
        if text:
            remember(k.key_hash, url, text)
    if not text:
        return error(502, "page_unavailable", "The page could not be read: the site blocks automated reading, or it "
                     "isn't a web page (a PDF or other file). Try another source.")
    page_id = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if expected_page is not None and expected_page != page_id:
        return error(409, "page_changed", "The page changed between reads. Restart at offset 0 before combining sections.",
                     next_read={"url": url, "offset": 0})
    if offset > len(text):
        return error(400, "offset_out_of_range", "The requested section is past the end of the page.", total_chars=len(text))
    end = min(offset + PAGE_CHARS, len(text))
    has_more = end < len(text)
    return JSONResponse({"url": url, "content": text[offset:end], "offset": offset, "end_offset": end,
                         "total_chars": len(text), "has_more": has_more, "page_id": page_id,
                         "next_offset": end if has_more else None,
                         "next_read": {"url": url, "offset": end, "page_id": page_id} if has_more else None})


@app.post("/v1/chat/completions")
async def chat(request: Request):
    raw = bearer(request)
    k = find(raw)
    if not k:
        if too_many("ip", client_ip(request), 20):  # slows key guessing; a 256-bit key cannot be guessed anyway
            return error(429, "rate_limited", "Too many tries. Wait a minute.")
        return error(401, "invalid_key", "That key isn't valid.")
    if too_many("key", k.key_hash, PER_KEY_PER_MINUTE):
        return error(429, "rate_limited", "Too many requests on this key. Wait a minute.")
    now = int(time.time())
    meter.refresh(k, now)
    store.put(conn(), k)
    src = stats.source(request)
    stop = meter.blocked(k, now)
    if stop:
        stats.add(k.plan, src, **{stats.REFUSAL[stop[0]]: 1})
        return refused(*stop)

    if int(request.headers.get("content-length") or 0) > MAX_BODY:
        return error(413, "too_large", "The request is larger than 32 MB.")
    body_parts = bytearray()
    async for chunk in request.stream():
        if len(body_parts) + len(chunk) > MAX_BODY:
            return error(413, "too_large", "The request is larger than 32 MB.")
        body_parts.extend(chunk)
    body = bytes(body_parts)
    del body_parts
    try:
        payload = json.loads(body)
        assert isinstance(payload, dict)
    except (ValueError, AssertionError):
        return error(400, "bad_request", "The request body must be a JSON object.")
    image_details = {}
    invalid_image = image_input.validate(payload, image_details)
    if invalid_image:
        return error(400, *invalid_image)
    fallback_prompt_tokens = image_input.text_only_prompt_estimate(payload) if image_details.get('image_count') else len(body) // 4
    base = UPSTREAMS.get(payload.get("model"))
    if not base:
        return error(404, "model_not_found", f"Unknown model. Available: {', '.join(UPSTREAMS)}.")
    answer_format = None
    if payload["model"] in FORMAT_CLEANUP_MODELS:
        import structured_output
        answer_format = structured_output.requested_format(payload)
    add_note(payload, seeded=src != "chat")  # a browser (the website chat) gets the note without the seed exchange
    model = payload["model"]
    url = base.rstrip("/") + "/v1/chat/completions"
    headers = upstream_headers()
    streaming = bool(payload.get("stream"))
    public_continuous_usage = False
    if streaming:
        options = payload.get("stream_options")
        public_continuous_usage = bool(image_details.get("image_count")) or (
            isinstance(options, dict) and options.get("continuous_usage_stats") is True)
        # Meter a cancelled reply from the latest per-request counts. Existing text clients expect a final usage line.
        payload["stream_options"] = {"include_usage": True, "continuous_usage_stats": True}

    began = time.monotonic()  # before the line: the owner's "wait for the first word" includes time spent waiting
    limit = AT_ONCE.get(k.plan, AT_ONCE[None])
    if stats.at_once(k.key_hash) >= limit:
        gone = waiting[k.key_hash] >= limit  # the line is full too
        if not gone:
            stats.add(k.plan, src, queued=1)
            waiting[k.key_hash] += 1
            try:
                # ponytail: a 0.1 s poll, so the line is not strictly first-come; an asyncio.Condition if order matters
                while not gone and stats.at_once(k.key_hash) >= limit:
                    if await request.is_disconnected():
                        return Response(status_code=499)  # the customer left the line; nobody is there to read this
                    gone = time.monotonic() - began > QUEUE_WAIT
                    await asyncio.sleep(0.1)
            finally:
                waiting[k.key_hash] -= 1
                if not waiting[k.key_hash]:
                    del waiting[k.key_hash]
        if gone:
            stats.add(k.plan, src, busy=1)
            busy = error(429, "too_many_at_once", f"This key already has {limit} replies running and more waiting. "
                         "Wait for one to finish, then try again.")
            busy.headers["Retry-After"] = "5"
            return busy
    ticket = stats.start(k.key_hash)  # no await between the last at_once() check and here: a burst can't slip past
    sent, tries = time.monotonic(), 0
    while True:
        tries += 1
        try:
            upstream = await client().send(client().build_request("POST", url, json=payload, headers=headers),
                                           stream=True)
            break
        except httpx.HTTPError as e:
            # the kind of failure and nothing else (no key, address or content): it tells a closed connection from
            # a dead link the next time the line is bad. The first try and then one line a minute (tries are 0.5 s
            # apart): a request held through a model restart would otherwise write 840 lines
            if tries == 1 or tries % 120 == 0:
                print(f"model unreachable: {type(e).__name__} on try {tries}", flush=True)
            left = await request.is_disconnected()
            if left or time.monotonic() - sent >= RETRY_FOR:
                stats.end(ticket)
                stats.add(k.plan, src, failed=1, offline=1)
                if left:
                    return Response(status_code=499)  # the customer stopped waiting; nobody is there to read this
                return error(502, "model_unreachable", f"We're updating {shown(model)} right now. "
                             "Check the status page to see when it's back: https://redbeard.live/status/")
            await asyncio.sleep(0.5)
    if tries > 1:
        print(f"model reached on try {tries} after {time.monotonic() - sent:.1f} s", flush=True)

    if not streaming or upstream.status_code != 200:
        try:
            content = await upstream.aread()
            await upstream.aclose()
        finally:
            stats.end(ticket)
        if upstream.status_code == 200:
            try:
                u = json.loads(content).get("usage") or {}
            except (ValueError, AttributeError):
                u = {}
            settle(k.key_hash, u.get("prompt_tokens"), u.get("completion_tokens"), cache_read(u))
            stats.finish(k.plan, src, u.get("prompt_tokens"), u.get("completion_tokens"), cached=cache_read(u))
            if answer_format:
                content = structured_output.completion(content, answer_format)
        else:
            stats.add(k.plan, src, failed=1)
        return Response(content, status_code=upstream.status_code, media_type="application/json")

    async def relay():
        found, pieces, pending, first = None, 0, b"", None
        protocol_failed, ended = False, False
        cache_prompt_length, cached = None, 0
        try:
            async for chunk in upstream.aiter_bytes():
                pending += chunk
                *lines, pending = pending.split(b"\n")
                for i, line in enumerate(lines):
                    if line.rstrip(b"\r") == b"data: [DONE]":
                        ended = True
                    if not line.startswith(b"data: {"):
                        continue
                    try:
                        event = json.loads(line[6:])
                    except ValueError:
                        continue
                    if event.get("usage"):
                        found = event["usage"]
                        # vLLM can give this request's cache split on its role chunk and final usage only.
                        # Interim snapshots update output tokens; reuse its measured split for the same input length.
                        prompt_length = found.get("prompt_tokens")
                        details = found.get("prompt_tokens_details")
                        value = details.get("cached_tokens") if isinstance(details, dict) else None
                        if type(value) is int and type(prompt_length) is int and 0 <= value <= prompt_length:
                            cache_prompt_length, cached = prompt_length, value
                        elif prompt_length != cache_prompt_length or value is not None:
                            cache_prompt_length, cached = None, 0
                        if not event.get("choices"):
                            ended = True
                        elif not public_continuous_usage:
                            del event["usage"]
                            value = json.dumps(event, separators=(",", ":"), ensure_ascii=False).encode()
                            lines[i] = b"data: " + value + (b"\r" if line.endswith(b"\r") else b"")
                    if event.get("choices"):
                        first = first or time.monotonic()
                        if any(any((choice.get("delta") or {}).get(field) for field in
                                   ("content", "reasoning", "reasoning_content", "reasoning_text", "refusal",
                                    "tool_calls", "function_call")) for choice in event["choices"]):
                            pieces += 1
                if lines:
                    yield b"\n".join(lines) + b"\n"
            if pending:
                yield pending
        except httpx.HTTPError:
            protocol_failed = True
            yield b"data: " + json.dumps({"error": {"code": "incomplete_reply", "message": "The model connection ended "
                                                    "before the reply was complete. Please retry."}}).encode() + b"\n\n"
        finally:
            done = time.monotonic()
            stats.end(ticket)
            waited, writing = (first - began, done - first) if first else (None, None)
            if found:
                settle(k.key_hash, found.get("prompt_tokens"), found.get("completion_tokens"), cached)
                stats.finish(k.plan, src, found.get("prompt_tokens"), found.get("completion_tokens"), waited, writing,
                             cached=cached, cut=not ended)
            else:
                # ponytail: no usage line (the customer left mid-reply): charge the pieces streamed plus a
                # prompt estimate of 4 bytes a token. Rough on purpose; exact needs the kitchen's own count.
                prompt_estimate = fallback_prompt_tokens if pieces else 0
                settle(k.key_hash, prompt_estimate, pieces)
                stats.finish(k.plan, src, prompt_estimate, pieces, waited, cut=True)
            if protocol_failed:
                stats.add(k.plan, src, failed=1)
            await upstream.aclose()

    response_stream = relay()
    if answer_format:
        response_stream = structured_output.stream(response_stream, answer_format)
    return StreamingResponse(response_stream, media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# Website support: a customer at checkout can send a message from the site itself, and it reaches the owner's
# Telegram (the same @redbeard_support_bot as the Telegram option). We keep no copy; the message only passes through
# on its way there. One-way: the customer leaves a Telegram/Session handle if they want a reply, otherwise the
# owner fixes it from the order reference. Rate-limited per IP so it can't be used to flood.
SUPPORT_TOKEN = os.environ.get("REDBEARD_SUPPORT_TOKEN", "")
SUPPORT_OWNER = os.environ.get("REDBEARD_SUPPORT_OWNER", "")


@app.post("/v1/support")
async def support(request: Request):
    if too_many("support", client_ip(request), 3):
        return error(429, "rate_limited", "Too many messages. Wait a minute, then try again.")
    try:
        body = await request.json()
    except (ValueError, AttributeError):
        return error(400, "bad_request", "Send your message as JSON.")
    message = str(body.get("message") or "").strip()[:2000]
    if len(message) < 2:
        return error(400, "empty_message", "Write your message first.")
    ref = str(body.get("reference") or "").strip()[:64]
    kid = str(body.get("key_id") or "").strip()[:16]
    reply_to = str(body.get("reply_to") or "").strip()[:120]
    if not (SUPPORT_TOKEN and SUPPORT_OWNER):
        return error(503, "unavailable", "Messaging from the site is off right now. Please use Telegram.")
    text = ("\U0001F310 Website support\n"
            f"order: {ref or '-'}\nKey ID: {kid or '-'}\n"
            f"reply to: {reply_to or 'none left - fix from the order'}\n\n{message}")
    try:
        r = await client().post(f"https://api.telegram.org/bot{SUPPORT_TOKEN}/sendMessage", timeout=15,
                                json={"chat_id": SUPPORT_OWNER, "text": text, "disable_web_page_preview": True})
        ok = r.status_code == 200 and r.json().get("ok")
    except Exception:
        ok = False
    return {"ok": True} if ok else error(502, "send_failed", "Could not send just now. Please try Telegram, or try again.")


import checkout  # noqa: E402  (crypto checkout; it uses the helpers above)
import voice  # noqa: E402  (RedBeard Voice, /v1/audio/speech; same helpers)

app.include_router(checkout.router)
app.include_router(voice.router)
# Optional modules named in REDBEARD_EXTRA_ROUTERS (space-separated) that are not part of this code; each adds its
# routes. None is needed to serve the API, and none is loaded when the setting is empty.
for _name in os.environ.get("REDBEARD_EXTRA_ROUTERS", "").split():
    app.include_router(__import__(_name).router)
