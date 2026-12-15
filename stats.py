"""Anonymous hourly totals for the whole service. No key, no fingerprint, no word of
content: a row is one hour x plan x source (the website chat or the API) and holds only counts and sums. App
downloads are counted the same way: one hour x file name, a count. So are visits to the website: one hour x kind x
name, a count (see visit()).

Written as things happen (one small UPSERT, like the key counters). "At once" (replies streaming at the same moment)
and "keys" (how many different keys were active in the hour) are worked out in memory and stored as numbers only.
A stats failure never costs a customer a reply: every write swallows its own errors.
File: REDBEARD_STATS_DB (default /var/lib/redbeard/stats.db), a separate file from the keys. Rows older than
KEEP_DAYS are deleted.
"""
import hashlib
import os
import sqlite3
import time

PATH = os.environ.get("REDBEARD_STATS_DB", "/var/lib/redbeard/stats.db")
KEEP_DAYS = 400
SPEED_BAR = 40          # tokens a second per reply: the owner's line for "fast"; slower replies are counted as slow
MIN_FOR_SPEED = 20      # replies shorter than this give no fair speed reading
STALE = 900             # a reply open longer than the gateway's read timeout is gone, whatever happened to it
COUNTS = ("requests", "prompt_tokens", "completion_tokens", "gen_tokens", "gen_ms", "timed", "wait_ms", "waited", "slow",
          "cut", "failed", "limit_5h", "limit_week", "expired", "empty", "searches", "fetches", "upstream_micros",
          "offline", "cached_tokens", "queued", "busy",
          "voice_requests", "voice_chars", "voice_audio_s", "voice_micros", "voice_failed", "voice_empty")
# voice_*: RedBeard Voice (voice.py, 2026-12-13): readings made, characters read, seconds of audio made, money charged
# (millionths of a dollar), readings that failed (refunded), refused for too little credit. Totals only, as above.
# offline: someone asked while the model server wasn't
# reachable (counted in failed too); cached_tokens: the part of prompt_tokens the model re-read from its cache (zero
# for hours before it); queued: waited in line because that key already had its full number of replies running (the
# gateway's AT_ONCE); busy: refused for that reason (the line was full, or the wait passed the gateway's QUEUE_WAIT)
REFUSAL = {"five_hour": "limit_5h", "weekly": "limit_week", "expired": "expired", "balance": "empty"}

_db = None
_hour, _keys, _open, _next = 0, set(), {}, 0   # memory only: this hour's keys, and the replies streaming right now


def connect(path):
    c = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    c.execute("CREATE TABLE IF NOT EXISTS hourly (hour INTEGER NOT NULL, plan TEXT NOT NULL, source TEXT NOT NULL, "
              + ", ".join(f"{n} INTEGER NOT NULL DEFAULT 0" for n in COUNTS) + ", PRIMARY KEY (hour, plan, source))")
    c.execute("CREATE TABLE IF NOT EXISTS load (hour INTEGER PRIMARY KEY, at_once INTEGER NOT NULL, keys INTEGER NOT NULL)")
    # downloads of the RedBeard app: an hour, a file name, a count. Nothing about who downloaded.
    c.execute("CREATE TABLE IF NOT EXISTS downloads (hour INTEGER NOT NULL, file TEXT NOT NULL, "
              "count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (hour, file))")
    # visits to the website: an hour, a kind, a name, a count. "opens": how many times a page was opened (name = the
    # page). Counted once per visitor per UTC day: "people" (name empty), "from" (the site they came from, or the
    # tag on the link), "device", "os", "lang". Totals only: no row is about one visitor.
    c.execute("CREATE TABLE IF NOT EXISTS visits (hour INTEGER NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, "
              "count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (hour, kind, name))")
    columns = {row[1] for row in c.execute("PRAGMA table_info(hourly)")}
    for name in COUNTS:  # a counter added later joins an older file as a new column, zero for the hours before it
        if name not in columns:
            c.execute(f"ALTER TABLE hourly ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
    return c


def db():
    global _db
    if _db is None:
        _db = connect(PATH)
    return _db


def hour_of(ts):
    return int(ts) // 3600 * 3600


def source(request):
    """A browser sends Origin on a POST; API clients (opencode, scripts) don't. Used only to split the totals."""
    return "chat" if request.headers.get("origin") else "api"


def add(plan, src, now=None, **counts):
    try:
        h = hour_of(now if now is not None else time.time())
        names = [n for n in counts if n in COUNTS]
        db().execute(f"INSERT INTO hourly (hour, plan, source, {', '.join(names)}) VALUES (?, ?, ?{', ?' * len(names)})"
                     f" ON CONFLICT(hour, plan, source) DO UPDATE SET {', '.join(f'{n} = {n} + excluded.{n}' for n in names)}",
                     (h, plan, src, *(int(counts[n]) for n in names)))
    except (sqlite3.Error, TypeError, ValueError):
        pass


def start(key_hash, now=None):
    """A reply began. Returns a ticket for end()."""
    global _hour, _next
    now = time.time() if now is None else now
    h = hour_of(now)
    if h != _hour:
        _hour = h
        _keys.clear()
        try:
            db().execute("DELETE FROM hourly WHERE hour < ?", (h - KEEP_DAYS * 86400,))
            db().execute("DELETE FROM load WHERE hour < ?", (h - KEEP_DAYS * 86400,))
        except sqlite3.Error:
            pass
    _keys.add(key_hash)
    for t in [t for t, (began, _) in _open.items() if began < now - STALE]:  # self-heal a reply that never reported back
        del _open[t]
    _next += 1
    _open[_next] = (now, key_hash)
    try:
        db().execute("INSERT INTO load (hour, at_once, keys) VALUES (?, ?, ?) ON CONFLICT(hour) DO UPDATE SET"
                     " at_once = max(at_once, excluded.at_once), keys = max(keys, excluded.keys)",
                     (h, len(_open), len(_keys)))
    except sqlite3.Error:
        pass
    return _next


def end(ticket):
    _open.pop(ticket, None)


def at_once(key_hash, now=None):
    """How many replies this key has running right now. One that never reported back stops counting after STALE."""
    fresh = (time.time() if now is None else now) - STALE
    return sum(1 for began, k in _open.values() if k == key_hash and began >= fresh)


def finish(plan, src, prompt, completion, waited=None, writing=None, cut=False, now=None, cached=0):
    """One reply done. waited: seconds to its first piece; writing: seconds from the first piece to the end;
    cached: how much of prompt the model re-read from its cache."""
    prompt, completion = max(0, int(prompt or 0)), max(0, int(completion or 0))
    c = {"requests": 1, "prompt_tokens": prompt, "completion_tokens": completion, "cut": int(cut),
         "cached_tokens": min(prompt, max(0, int(cached or 0)))}
    if waited is not None:
        c.update(wait_ms=round(waited * 1000), waited=1)
    if writing and writing > 0 and completion >= MIN_FOR_SPEED and not cut:
        c.update(gen_tokens=completion, gen_ms=round(writing * 1000), timed=1, slow=int(completion / writing < SPEED_BAR))
    add(plan, src, now, **c)


def download(file, now=None):
    """One download of the app began (app.py's /v1/dl). Stores the hour and the file name only."""
    try:
        h = hour_of(now if now is not None else time.time())
        db().execute("INSERT INTO downloads (hour, file, count) VALUES (?, ?, 1)"
                     " ON CONFLICT(hour, file) DO UPDATE SET count = count + 1", (h, file))
        db().execute("DELETE FROM downloads WHERE hour < ?", (h - KEEP_DAYS * 86400,))
    except sqlite3.Error:
        pass


def downloads(since):
    return [dict(zip(("hour", "file", "count"), r))
            for r in db().execute("SELECT hour, file, count FROM downloads WHERE hour >= ? ORDER BY hour", (since,))]


VISIT_NAMES = 40        # different names kept per kind in one hour; more are counted as "other", so a flood of made-up
# names cannot grow the table without limit
VISIT_PEOPLE = 200_000  # ponytail: marks held for one day; past this, new visitors that day are not counted as people
_vday, _vsalt, _vseen = 0, b"", set()   # memory only: today's random salt and the marks of today's visitors


def visit(person, page, facts, now=None):
    """A page of the website was opened (app.py's /v1/visit). Always adds one to that page's opens for the hour.
    The first time a visitor is seen in a UTC day it also adds one to "people" and to each of `facts` (kind: name).

    person: whatever tells one visitor from another (address and browser). It is never stored: it is scrambled with
    a random salt that exists only in this process's memory and is replaced every UTC day, and only that scramble is
    held, in memory, until the day ends. So a restart of the gateway forgets today's visitors and counts them again
    (the people number can only read too high from that, never too low). Returns True for a first visit today."""
    global _vday, _vsalt
    now = time.time() if now is None else now
    day = int(now) // 86400
    if day != _vday:
        _vday, _vsalt = day, os.urandom(16)
        _vseen.clear()
    mark = hashlib.blake2b(person.encode("utf-8", "replace"), key=_vsalt, digest_size=8).digest()
    new = mark not in _vseen and len(_vseen) < VISIT_PEOPLE
    if new:
        _vseen.add(mark)
    try:
        h = hour_of(now)
        for kind, name in [("opens", page)] + ([("people", "")] + sorted(facts.items()) if new else []):
            known = {n for (n,) in db().execute("SELECT name FROM visits WHERE hour = ? AND kind = ?", (h, kind))}
            if name not in known and len(known) >= VISIT_NAMES:
                name = "other"
            db().execute("INSERT INTO visits (hour, kind, name, count) VALUES (?, ?, ?, 1)"
                         " ON CONFLICT(hour, kind, name) DO UPDATE SET count = count + 1", (h, kind, name))
        db().execute("DELETE FROM visits WHERE hour < ?", (h - KEEP_DAYS * 86400,))
    except sqlite3.Error:
        pass
    return new


def visits(since):
    return [dict(zip(("hour", "kind", "name", "count"), r))
            for r in db().execute("SELECT hour, kind, name, count FROM visits WHERE hour >= ? ORDER BY hour", (since,))]


def visits_began():
    """The first hour with a counted visit, or None: since when the numbers exist."""
    return db().execute("SELECT MIN(hour) FROM visits").fetchone()[0]


def monthly(since):
    """Totals per UTC month ('2026-10': {...}): replies, tokens and past outside-AI cost."""
    out = {}
    for month, requests, tokens, micros in db().execute(
            "SELECT strftime('%Y-%m', hour, 'unixepoch'), SUM(requests), SUM(prompt_tokens + completion_tokens),"
            " SUM(upstream_micros) FROM hourly WHERE hour >= ? GROUP BY 1", (since,)):
        out[month] = {"requests": requests, "tokens": tokens, "upstream_micros": micros}
    return out


def rows(since):
    cols = ("hour", "plan", "source", *COUNTS)
    hourly = [dict(zip(cols, r)) for r in db().execute(f"SELECT {', '.join(cols)} FROM hourly WHERE hour >= ?"
                                                       " ORDER BY hour", (since,))]
    load = [dict(zip(("hour", "at_once", "keys"), r))
            for r in db().execute("SELECT hour, at_once, keys FROM load WHERE hour >= ? ORDER BY hour", (since,))]
    return hourly, load
