"""Web grounding for Zen. Free layers, all optional except Wikipedia.

Order: Wikipedia first (Arabic wiki for Arabic questions, else English). For time-sensitive questions
(news, prices, scores, "today", "latest"...) or when Wikipedia has nothing useful, the fallbacks run:
Tavily (TAVILY_API_KEY) -> Gemini with Google Search (GEMINI_API_KEY) -> DuckDuckGo (no key, unofficial).
Every layer is wrapped in try/except: a failure never breaks the chat, Zen just answers without it.
Keys live only in Render environment variables."""
import os
import re
import threading
import time
from datetime import datetime, timezone

import requests

import db

TAVILY_KEY = os.environ.get("TAVILY_API_KEY", "")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_SEARCH_MODEL", "gemini-2.5-flash")
SEARCH_ENABLED = os.environ.get("SEARCH_ENABLED", "1") != "0"
PAID_PER_USER_DAY = int(os.environ.get("SEARCH_USER_DAILY", "10"))       # fallback-layer searches per device per day
TAVILY_MONTH_CAP = int(os.environ.get("TAVILY_MONTH_CAP", "900"))        # stay under the free tier
GEMINI_DAY_CAP = int(os.environ.get("GEMINI_DAY_CAP", "200"))
UA = {"User-Agent": "ZenDownServer/1.0 (https://t.me/ZenoX_ToX; zen assistant)"}

_cache = {}
_lock = threading.Lock()
_user = {}      # (iid, day) -> paid searches used
_gem = {"day": "", "n": 0}

AR = re.compile(r"[؀-ۿ]")
FRESH = re.compile(
    r"(اخبار|أخبار|خبر|اليوم|الان|الآن|الحين|حالياً|حاليا|آخر|اخر |أحدث|احدث|جديد|سعر|اسعار|أسعار|نتيجة|نتائج|مباراة|طقس|الطقس|"
    r"ترند|رئيس|وزير|منصب|إصدار|اصدار|2025|2026|2027|"
    r"\b(news|today|now|latest|current|currently|price|prices|score|scores|weather|release|released|new|trending|who is the|ceo of|president)\b)", re.I)
SKIP = re.compile(
    r"(^|\s)(مرحبا|هلا|السلام|شلونك|شخبارك|كيفك|شكرا|شكراً|تسلم|hi|hello|hey|thanks|thank you)(\s|$|[!.؟?])", re.I)
APP = re.compile(
    r"(تحميل|حمّل|حمل|تطبيق|زين|مقطع|رابط|جودة|فيديو|مونتاج|تعديل|فلتر|اعدادات|إعدادات|\[app context\]|download|app|video|clip|quality|edit|trim|filter)", re.I)


def _today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def is_fresh(q):
    return bool(FRESH.search(q))


def should_search(q):
    """Cheap gate: skip greetings, very short chit-chat and app/how-to questions (Zen's prompt already covers those)."""
    q = (q or "").strip()
    if not SEARCH_ENABLED or len(q) < 8 or "[app context]" in q:
        return False
    if SKIP.search(q) and len(q) < 30:
        return False
    if APP.search(q) and not is_fresh(q):
        return False
    return True


def build_query(msgs):
    """Last user message; a short follow-up ('how old is he?') gets the previous user message prepended."""
    users = [m["content"] for m in msgs if m["role"] == "user"]
    q = re.sub(r"\s+", " ", users[-1]).strip()[:300]
    if len(q) < 28 and len(users) > 1:
        q = (re.sub(r"\s+", " ", users[-2]).strip()[:200] + " " + q).strip()
    return q


def _cget(key):
    with _lock:
        v = _cache.get(key)
        if v and time.time() - v[0] < 600:
            return v[1]
    return None


def _cput(key, val):
    with _lock:
        if len(_cache) > 300:
            for k in sorted(_cache, key=lambda x: _cache[x][0])[:100]:
                _cache.pop(k, None)
        _cache[key] = (time.time(), val)


# ---------- layers ----------
def wikipedia(q, lang):
    out = []
    for lg in ([lang, "en" if lang == "ar" else "ar"]):
        r = requests.get(f"https://{lg}.wikipedia.org/w/api.php", headers=UA, timeout=6, params={
            "action": "query", "format": "json", "generator": "search", "gsrsearch": q, "gsrlimit": 3,
            "prop": "extracts", "exintro": 1, "explaintext": 1, "exlimit": 3, "exchars": 900, "redirects": 1})
        pages = (r.json().get("query") or {}).get("pages") or {}
        for p in sorted(pages.values(), key=lambda p: p.get("index", 9))[:2]:
            ext = (p.get("extract") or "").strip()
            if ext:
                out.append({"title": p.get("title", ""), "text": ext,
                            "url": f"https://{lg}.wikipedia.org/wiki/" + p.get("title", "").replace(" ", "_")})
        if out:
            break          # only fall to the other-language wiki if the first had nothing
    return out, "ويكيبيديا"


def _month():
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _tavily_used():
    try:
        rows = db.q("SELECT v FROM kv WHERE k = ?", ["tavily_" + _month()])
        return int(rows[0][0]) if rows else 0
    except Exception:
        return 0


def tavily(q):
    if not TAVILY_KEY or _tavily_used() >= TAVILY_MONTH_CAP:
        return [], ""
    r = requests.post("https://api.tavily.com/search", timeout=12,
                      headers={"Authorization": "Bearer " + TAVILY_KEY},
                      json={"query": q, "max_results": 4, "search_depth": "basic", "include_answer": False})
    if r.status_code != 200:
        print("tavily status", r.status_code)
        return [], ""
    try:
        db.q("INSERT INTO kv (k, v) VALUES (?, '1') ON CONFLICT(k) DO UPDATE SET v = CAST(v AS INTEGER) + 1", ["tavily_" + _month()])
    except Exception:
        pass
    res = [{"title": x.get("title", ""), "text": (x.get("content") or "")[:700], "url": x.get("url", "")}
           for x in (r.json().get("results") or [])]
    return res, "الويب"


def gemini(q):
    if not GEMINI_KEY:
        return [], ""
    with _lock:
        if _gem["day"] != _today():
            _gem.update(day=_today(), n=0)
        if _gem["n"] >= GEMINI_DAY_CAP:
            return [], ""
        _gem["n"] += 1
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
        headers={"x-goog-api-key": GEMINI_KEY}, timeout=20,
        json={"contents": [{"parts": [{"text": "Search the web and give a concise, factual summary (max 150 words) with the key facts and dates for: " + q}]}],
              "tools": [{"google_search": {}}]})
    if r.status_code != 200:
        print("gemini status", r.status_code)
        return [], ""
    c = (r.json().get("candidates") or [{}])[0]
    txt = "".join(p.get("text", "") for p in (c.get("content") or {}).get("parts", [])).strip()
    return ([{"title": "Google Search", "text": txt[:1200], "url": ""}] if txt else []), "الويب"


def duckduckgo(q):
    try:
        from ddgs import DDGS          # optional dependency
    except Exception:
        try:
            from duckduckgo_search import DDGS
        except Exception:
            return [], ""
    with DDGS() as d:
        rs = list(d.text(q, max_results=4))
    res = [{"title": x.get("title", ""), "text": (x.get("body") or "")[:600], "url": x.get("href", "")} for x in rs]
    return res, "الويب"


def _allow_paid(iid):
    key = (iid, _today())
    with _lock:
        n = _user.get(key, 0)
        if n >= PAID_PER_USER_DAY:
            return False
        if len(_user) > 5000:
            _user.clear()
        _user[key] = n + 1
    return True


def lookup(msgs, iid=""):
    """Returns (context_text, fresh_failed). context_text is '' when nothing useful was found."""
    users = [m for m in msgs if m["role"] == "user"]
    if not users or not should_search(users[-1]["content"]):
        return "", False
    q = build_query(msgs)
    fresh = is_fresh(users[-1]["content"])
    key = q.lower()
    hit = _cget(key)
    if hit is not None:
        return hit, (fresh and not hit)
    lang = "ar" if AR.search(q) else "en"
    items, src = [], ""
    layers = []
    if not fresh:
        layers.append(lambda: wikipedia(q, lang))
    layers += [lambda: tavily(q), lambda: gemini(q), lambda: duckduckgo(q)]
    if fresh:
        layers.append(lambda: wikipedia(q, lang))      # last resort for fresh topics: better old context than none
    for i, fn in enumerate(layers):
        is_wiki = (not fresh and i == 0) or (fresh and i == len(layers) - 1)
        if not is_wiki and not _allow_paid(iid):
            continue
        try:
            items, src = fn()
        except Exception as e:
            print("search layer error:", type(e).__name__, e)
            continue
        if items:
            break
    if not items:
        _cput(key, "")
        return "", fresh
    lines = []
    for n, it in enumerate(items[:4], 1):
        lines.append(f"[{n}] {it['title']}: {it['text']}" + (f" ({it['url']})" if it.get("url") else ""))
    ctx = "\n".join(lines)[:3200]
    ctx = f"SOURCE: {src}\n" + ctx
    if fresh and src == "ويكيبيديا":
        ctx += "\nNOTE: this is an encyclopedia page and may be outdated for current events; say so."
    _cput(key, ctx)
    return ctx, False
