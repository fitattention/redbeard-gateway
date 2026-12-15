"""The few parts of a page that match a search query best. Used by the gateway so a search result carries the page's
own words on the question, not only a search engine's two-line preview (2026-11-22: on 16 questions with checkable
answers the model got 15 right against 14, with fewer steps and 39% less text to read; test bench in
.verification/tool-eval-1122). Plain BM25 over paragraphs: no model, no dependency."""
import math
import re

WORD = re.compile(r"\w+", re.UNICODE)


def best(text: str, query: str, count: int = 3, chars: int = 700) -> str:
    """Up to `count` parts of `text` (each about `chars` long, in page order) that share words with `query`.
    "" when the page is empty or shares no word with the query."""
    lines = []
    for line in (l.strip() for l in text.splitlines()):
        while len(line) > chars:                       # a page with no line breaks: cut at a space
            cut = line.rfind(" ", 0, chars)
            cut = cut if cut > 0 else chars
            lines.append(line[:cut])
            line = line[cut:].strip()
        lines.append(line)
    parts, cur = [], ""
    for line in lines:
        if not line:
            continue
        if cur and len(cur) + len(line) > chars:
            parts.append(cur)
            cur = ""
        cur = (cur + " " + line).strip()
    if cur:
        parts.append(cur)
    terms = set(WORD.findall(query.lower()))
    if not parts or not terms:
        return ""
    docs = [WORD.findall(p.lower()) for p in parts]
    avg = sum(map(len, docs)) / len(docs) or 1
    df = {t: sum(1 for d in docs if t in d) for t in terms}

    def score(d):
        s = 0.0
        for t in terms:
            f = d.count(t)
            if f:
                s += math.log(1 + (len(docs) - df[t] + 0.5) / (df[t] + 0.5)) * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * len(d) / avg))
        return s

    scored = [(score(d), i) for i, d in enumerate(docs)]
    keep = sorted(i for s, i in sorted(scored, reverse=True)[:count] if s > 0)
    return " [...] ".join(parts[i][:chars + 200] for i in keep)
