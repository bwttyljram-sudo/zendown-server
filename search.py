"""Web grounding for Zen.

Flow of lookup2():
  1. cheap gate (skip greetings / app questions)
  2. PLANNER: one short call to a small model -> {search?, query, freshness, entity}. If it fails we fall back to simple rules.
  3. LAYERS (each wrapped in try/except, a failure never breaks the chat):
       fresh/dated question : LangSearch -> Tavily (optional) -> DuckDuckGo -> Wikipedia (last resort)
       stable question      : Wikipedia -> LangSearch -> Tavily (optional) -> DuckDuckGo
  4. numbered, trimmed source block for the AI + structured sources + an optional Wikipedia picture for the main entity.
Keys live only in Render environment variables: LANGSEARCH_API_KEY (main), TAVILY_API_KEY (optional).
"""
import json
import os
import re
import threading
import time
from datetime import datetime, timezone

import requests

import db

LANGSEARCH_KEY = os.environ.get("LANGSEARCH_API_KEY", "").strip()
LANGSEARCH_DAY_CAP = int(os.environ.get("LANGSEARCH_DAY_CAP", "400"))      # searches per day, all users
LANGSEARCH_DAY_TOKENS = int(os.environ.get("LANGSEARCH_DAY_TOKENS", "0"))  # LangSearch free plan is metered in TOKENS per UTC day (0 = do not limit by tokens; copy the TPD from its dashboard)
TAVILY_KEY = os.environ.get("TAVILY_API_KEY", "")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_SEARCH = os.environ.get("GEMINI_SEARCH", "0") == "1"                # off by default: Gemini is not used for search now
GEMINI_MODEL = os.environ.get("GEMINI_SEARCH_MODEL", "gemini-2.5-flash")
SEARCH_ENABLED = os.environ.get("SEARCH_ENABLED", "1") != "0"
PLANNER_ENABLED = os.environ.get("SEARCH_PLANNER", "1") != "0"
PLANNER_MODELS = [m.strip() for m in os.environ.get("PLANNER_MODELS", "openai/gpt-oss-20b,qwen/qwen3-32b").split(",") if m.strip()]
PAID_PER_USER_DAY = int(os.environ.get("SEARCH_USER_DAILY", "15"))         # web searches per device per day
TAVILY_MONTH_CAP = int(os.environ.get("TAVILY_MONTH_CAP", "900"))
GEMINI_DAY_CAP = int(os.environ.get("GEMINI_DAY_CAP", "200"))
UA = {"User-Agent": "ZenDownServer/1.0 (https://t.me/ZenoX_ToX; zen assistant)"}

MAX_SOURCES = 4
EXCERPT = 1000          # characters per source sent to the AI
CTX_MAX = 4800          # characters in the whole source block (the free AI quota counts tokens per minute)

_cache = {}
_lock = threading.Lock()
_user = {}      # (iid, day) -> web searches used
_gem = {"day": "", "n": 0}
_ls = {"cool": 0.0}     # LangSearch cool-down after 429
_ask = {"fn": None}     # set by main: the AI call used by the planner


def set_ask(fn):
    _ask["fn"] = fn


AR = re.compile(r"[؀-ۿ]")
FRESH = re.compile(
    r"(اخبار|أخبار|خبر|اليوم|الان|الآن|الحين|حالياً|حاليا|آخر|اخر |أحدث|احدث|جديد|سعر|اسعار|أسعار|نتيجة|نتائج|مباراة|طقس|الطقس|"
    r"ترند|رئيس|وزير|منصب|إصدار|اصدار|ثروة|ثروه|صافي الثروة|ترتيب|عدد سكان|2025|2026|2027|"
    r"\b(news|today|now|latest|current|currently|price|prices|score|scores|weather|release|released|new|trending|who is the|ceo of|president|net worth|worth|ranking|population)\b)", re.I)
SKIP = re.compile(
    r"(^|\s)(مرحبا|هلا|السلام|شلونك|شخبارك|كيفك|شكرا|شكراً|تسلم|hi|hello|hey|thanks|thank you)(\s|$|[!.؟?])", re.I)
APP = re.compile(
    r"(تحميل|حمّل|حمل|تطبيق|زين|مقطع|رابط|جودة|فيديو|مونتاج|تعديل|فلتر|اعدادات|إعدادات|\[app context\]|download|app|video|clip|quality|edit|trim|filter)", re.I)
FRESH_OK = re.compile(r"^(noLimit|oneDay|oneWeek|oneMonth|oneYear|\d{4}-\d{2}-\d{2}(\.\.\d{4}-\d{2}-\d{2})?)$")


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
    """Fallback query: last user message; a short follow-up gets the previous user message prepended."""
    users = [m["content"] for m in msgs if m["role"] == "user"]
    q = re.sub(r"\s+", " ", users[-1]).strip()[:300]
    if len(q) < 28 and len(users) > 1:
        q = (re.sub(r"\s+", " ", users[-2]).strip()[:200] + " " + q).strip()
    return q


def init():
    db.run([
        ("CREATE TABLE IF NOT EXISTS search_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, iid TEXT, q TEXT, fresh TEXT, "
         "layer TEXT, n INTEGER, ms INTEGER, planner INTEGER, img INTEGER, err TEXT)", None),
        ("CREATE INDEX IF NOT EXISTS search_log_ts ON search_log(ts)", None),
    ])


def _log(iid, q, fresh, layer, n, ms, planner, img, err=""):
    try:
        db.q("INSERT INTO search_log (ts, iid, q, fresh, layer, n, ms, planner, img, err) VALUES (?,?,?,?,?,?,?,?,?,?)",
             [int(time.time() * 1000), (iid or "")[:8], q[:160], fresh, layer, n, ms, 1 if planner else 0, 1 if img else 0, (err or "")[:120]])
    except Exception as e:
        print("search_log error:", e)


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


# ---------------------------------------------------------------- planner
PLAN_SYSTEM = (
    "You prepare web searches for an assistant. Read the conversation and answer with ONE JSON object only:\n"
    '{"search":true|false,"query":"...","freshness":"noLimit|oneDay|oneWeek|oneMonth|oneYear|YYYY-MM-DD|YYYY-MM-DD..YYYY-MM-DD","entity":"..."}\n'
    "- search=true when the answer depends on facts that can change or that you cannot be sure of: news, prices, scores, who currently holds a role, "
    "net worth, releases, versions, laws, dates of events, statistics, anything after 2024, or specific facts about a person/place/company/product. "
    "search=false for greetings, thanks, opinions, creative writing, coding, maths, translation, life advice, and questions about how a video-downloading app works.\n"
    "- query: a clean search query (no filler words like 'I have a question'), in the language most likely to find good results "
    "(English for global topics, Arabic for Arabic-world topics). Resolve pronouns/follow-ups from the earlier messages.\n"
    "- freshness: oneDay for 'today/now/latest news', oneWeek for 'this week', oneMonth for 'recent', oneYear for 'this year', "
    "a single date for 'on <date>' and a range for 'between/last N days' (convert relative dates using TODAY). noLimit when time does not matter. "
    "For anything about 'current/now/latest' status, and for values that change over time (net worth, prices, rankings, population, who holds a role, versions), never use noLimit: use oneMonth or oneYear.\n"
    "- entity: the exact English Wikipedia title of ONE well-known person, place, company, animal, landmark or product the question is mainly about "
    "(for a picture), else an empty string."
)


def plan(msgs):
    """Returns dict(search, query, freshness, entity) or None when the planner is unavailable."""
    fn = _ask["fn"]
    if not PLANNER_ENABLED or fn is None:
        return None
    convo = []
    for m in msgs[-4:]:
        convo.append(("USER: " if m["role"] == "user" else "ASSISTANT: ") + re.sub(r"\s+", " ", m["content"])[:350])
    msg = [{"role": "system", "content": PLAN_SYSTEM + "\nTODAY: " + _today()},
           {"role": "user", "content": "\n".join(convo)}]
    try:
        out = fn(msg, PLANNER_MODELS, 700)
    except Exception as e:
        print("planner error:", e)
        return None
    if not out:
        return None
    m = re.search(r"\{.*\}", out, re.S)
    if not m:
        return None
    try:
        j = json.loads(m.group(0))
    except Exception:
        return None
    if not isinstance(j, dict):
        return None
    fr = str(j.get("freshness") or "noLimit").strip()
    if not FRESH_OK.match(fr):
        fr = "noLimit"
    if ".." in fr:                                   # a range: make sure it is valid and not in the future
        a, b = fr.split("..")
        try:
            da, db_ = datetime.strptime(a, "%Y-%m-%d"), datetime.strptime(b, "%Y-%m-%d")
            if da > db_:
                da, db_ = db_, da
            fr = da.strftime("%Y-%m-%d") + ".." + min(db_, datetime.now(timezone.utc).replace(tzinfo=None)).strftime("%Y-%m-%d")
        except Exception:
            fr = "noLimit"
    elif re.match(r"^\d{4}-", fr):
        try:
            datetime.strptime(fr, "%Y-%m-%d")
        except Exception:
            fr = "noLimit"
    q = re.sub(r"\s+", " ", str(j.get("query") or "")).strip()[:200]
    return {"search": bool(j.get("search")), "query": q, "freshness": fr, "entity": str(j.get("entity") or "").strip()[:80]}


# ---------------------------------------------------------------- layers
def wikipedia(q, lang):
    out = []
    for lg in ([lang, "en" if lang == "ar" else "ar"]):
        r = requests.get(f"https://{lg}.wikipedia.org/w/api.php", headers=UA, timeout=6, params={
            "action": "query", "format": "json", "generator": "search", "gsrsearch": q, "gsrlimit": 3,
            "prop": "extracts", "exintro": 1, "explaintext": 1, "exlimit": 3, "exchars": 900, "redirects": 1})
        pages = (r.json().get("query") or {}).get("pages") or {}
        for p in sorted(pages.values(), key=lambda p: p.get("index", 9))[:1]:      # only the best match: the 2nd hit is often unrelated
            ext = (p.get("extract") or "").strip()
            if ext:
                out.append({"title": p.get("title", ""), "text": ext, "date": "",
                            "url": f"https://{lg}.wikipedia.org/wiki/" + p.get("title", "").replace(" ", "_")})
        if out:
            break
    return out, "ويكيبيديا"


def wiki_image(entity):
    """One picture for a well-known entity from Wikipedia (free, with the article link as the credit). Returns dict or None."""
    if not entity:
        return None
    key = "img:" + entity.lower()
    hit = _cget(key)
    if hit is not None:
        return hit or None
    res = None
    try:
        r = requests.get("https://en.wikipedia.org/w/api.php", headers=UA, timeout=6, params={
            "action": "query", "format": "json", "redirects": 1, "titles": entity,
            "prop": "pageimages|info", "piprop": "thumbnail", "pithumbsize": 640, "inprop": "url"})
        pages = (r.json().get("query") or {}).get("pages") or {}
        for p in pages.values():
            th = (p.get("thumbnail") or {}).get("source")
            if th and "missing" not in p:
                res = {"url": th, "title": p.get("title", entity), "page": p.get("fullurl", ""), "credit": "Wikipedia"}
                break
    except Exception as e:
        print("wiki image error:", type(e).__name__, e)
    _cput(key, res or "")
    return res


def _month():
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _kv_count(k):
    try:
        rows = db.q("SELECT v FROM kv WHERE k = ?", [k])
        return int(rows[0][0]) if rows else 0
    except Exception:
        return 0


def _kv_inc(k):
    try:
        db.q("INSERT INTO kv (k, v) VALUES (?, '1') ON CONFLICT(k) DO UPDATE SET v = CAST(v AS INTEGER) + 1", [k])
    except Exception:
        pass


def langsearch(q, freshness="noLimit"):
    """Main web layer. Returns (items, label)."""
    if not LANGSEARCH_KEY or time.time() < _ls["cool"]:
        return [], ""
    if _kv_count("ls_" + _today()) >= LANGSEARCH_DAY_CAP or (LANGSEARCH_DAY_TOKENS and _kv_count("lst_" + _today()) >= LANGSEARCH_DAY_TOKENS * 0.92):
        print("langsearch: daily cap reached")
        return [], ""
    body = {"query": q[:300], "count": 5, "contents": {"text": {"maxCharacters": 1200}}}
    if freshness and freshness != "noLimit":
        body["freshness"] = freshness
    r = requests.post("https://api.langsearch.com/v1/web-search", timeout=14,
                      headers={"Authorization": "Bearer " + LANGSEARCH_KEY, "Content-Type": "application/json"}, json=body)
    if r.status_code == 429:
        _ls["cool"] = time.time() + 60
        print("langsearch 429: cooling down 60s")
        return [], ""
    if r.status_code != 200:
        print("langsearch status", r.status_code, (r.text or "")[:160].replace("\n", " "))
        return [], ""
    _kv_inc("ls_" + _today())
    j = r.json()
    try:                                  # real token usage reported by LangSearch (input + output)
        u = j.get("usage") or {}
        tk = int(u.get("input_tokens") or 0) + int(u.get("output_tokens") or 0)
        if tk > 0:
            db.q("INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = CAST(v AS INTEGER) + ?", ["lst_" + _today(), str(tk), tk])
    except Exception:
        pass
    vals = (((j.get("data") or {}).get("webPages") or {}).get("value")) or []
    out = []
    for x in vals:
        txt = (x.get("text") or x.get("snippet") or "").strip()
        if not txt or not x.get("url"):
            continue
        out.append({"title": (x.get("name") or x.get("displayUrl") or "").strip(), "text": re.sub(r"\s+", " ", txt),
                    "date": str(x.get("datePublished") or "")[:10], "url": x["url"]})
    return out, "الويب"


def tavily(q):
    if not TAVILY_KEY or _kv_count("tavily_" + _month()) >= TAVILY_MONTH_CAP:
        return [], ""
    r = requests.post("https://api.tavily.com/search", timeout=12,
                      headers={"Authorization": "Bearer " + TAVILY_KEY},
                      json={"query": q, "max_results": 4, "search_depth": "basic", "include_answer": False})
    if r.status_code != 200:
        print("tavily status", r.status_code)
        return [], ""
    _kv_inc("tavily_" + _month())
    res = [{"title": x.get("title", ""), "text": (x.get("content") or "")[:700], "date": "", "url": x.get("url", "")}
           for x in (r.json().get("results") or [])]
    return res, "الويب"


def gemini(q):
    if not GEMINI_KEY or not GEMINI_SEARCH:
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
    return ([{"title": "Google Search", "text": txt[:1200], "date": "", "url": ""}] if txt else []), "الويب"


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
    res = [{"title": x.get("title", ""), "text": (x.get("body") or "")[:600], "date": "", "url": x.get("href", "")} for x in rs]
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


# ---------------------------------------------------------------- orchestration
def format_block(items, src, freshness, query):
    lines = []
    for n, it in enumerate(items[:MAX_SOURCES], 1):
        head = f"[{n}] {it['title']}" + (f" · {it['date']}" if it.get("date") else "") + (f" · {it['url']}" if it.get("url") else "")
        lines.append(head + "\n" + it["text"][:EXCERPT])
    body = "\n\n".join(lines)[:CTX_MAX]
    return (f"SOURCE TYPE: {src}\nSEARCH QUERY: {query}" + (f"\nTIME FILTER: {freshness}" if freshness != "noLimit" else "") + "\n" + body)


def _fname(u):
    p = u.split("?")[0].split("/")
    return p[-2] if "/thumb/" in u and len(p) > 1 else p[-1]


def wiki_images(entity, limit=6):
    """Up to `limit` real photographs of a well-known entity: the article's lead picture first, then the other photos used in the
    article (flags, logos, maps, icons and drawings are filtered out). Free, each with the article link as the credit. Returns a list."""
    if not entity:
        return []
    key = "imgs:" + entity.lower()
    hit = _cget(key)
    if hit is not None:
        return hit or []
    out = []
    try:
        lead = wiki_image(entity)
        if lead:
            out.append(lead)
        r = requests.get("https://en.wikipedia.org/w/api.php", headers=UA, timeout=6, params={
            "action": "query", "format": "json", "redirects": 1, "generator": "images", "titles": entity, "gimlimit": 30,
            "prop": "imageinfo", "iiprop": "url|size|mime", "iiurlwidth": 640})
        pages = (r.json().get("query") or {}).get("pages") or {}
        bad = re.compile(r"flag|logo|icon|map|signature|symbol|coat[_ ]of|commons-|wiki|button|stub|ambox|question|edit-|portal|crystal|folder|blank|"
                         r"increase|decrease|steady|pictogram|diagram|chart|graph|locator|svg|seal|emblem|crest|arrow", re.I)
        have = {_fname(x["url"]) for x in out}
        cands = []
        for p in pages.values():
            ii = (p.get("imageinfo") or [{}])[0]
            if ii.get("mime") not in ("image/jpeg", "image/png"):
                continue
            if ii.get("width", 0) < 400 or ii.get("height", 0) < 300:
                continue
            if bad.search(p.get("title", "")):
                continue
            th = ii.get("thumburl") or ii.get("url")
            if not th or _fname(th) in have:
                continue
            cands.append((ii.get("width", 0) * ii.get("height", 0), {"url": th, "title": re.sub(r"^File:|\.\w+$", "", p.get("title", "")),
                                                                    "page": ii.get("descriptionurl", ""), "credit": "Wikipedia"}))
        cands.sort(key=lambda c: -c[0])
        for _, c in cands:
            if len(out) >= limit:
                break
            out.append(c)
    except Exception as e:
        print("wiki images error:", type(e).__name__, e)
    _cput(key, out or "")
    return out


def _images(entity):
    try:
        return wiki_images(entity) if entity else []
    except Exception:
        return []


def lookup2(msgs, iid="", trace=None, force=False):
    """Returns dict: ctx, failed, images, sources. `trace` (a dict) gets debug info for the admin test page.
    force=True: the person chose "search the web" in the app, so the gate and the planner cannot say no."""
    out = {"ctx": "", "failed": False, "images": [], "sources": []}
    users = [m for m in msgs if m["role"] == "user"]
    if not users or (not force and not should_search(users[-1]["content"])):
        if trace is not None:
            trace["decision"] = "gate: no search (greeting / app question / too short)"
        return out
    t0 = time.time()
    last = users[-1]["content"]
    fresh_rule = is_fresh(last)
    pl = plan(msgs) if PLANNER_ENABLED else None
    if pl is not None and not pl["search"] and not fresh_rule and not force:
        if trace is not None:
            trace.update(planner=pl, decision="planner: no search")
        return out
    q = (pl or {}).get("query") or build_query(msgs)
    freshness = (pl or {}).get("freshness") or ("oneMonth" if fresh_rule else "noLimit")
    entity = (pl or {}).get("entity") or ""
    fresh = fresh_rule or freshness != "noLimit"
    key = (q + "|" + freshness).lower()
    hit = _cget(key)
    if hit is not None:
        out.update(ctx=hit["ctx"], failed=hit["failed"], sources=hit["sources"], images=_images(entity))
        if trace is not None:
            trace.update(planner=pl, query=q, freshness=freshness, entity=entity, layer="cache", ms=0)
        return out
    lang = "ar" if AR.search(q) else "en"
    layers = []
    if not fresh:
        layers.append(("wikipedia", lambda: wikipedia(q, lang), False))
    layers += [("langsearch", lambda: langsearch(q, freshness), True), ("tavily", lambda: tavily(q), True),
               ("gemini", lambda: gemini(q), False), ("duckduckgo", lambda: duckduckgo(q), True)]
    if fresh:
        layers.append(("wikipedia", lambda: wikipedia(q, lang), False))     # last resort for fresh topics
    items, src, used, err = [], "", "", ""
    for name, fn, paid in layers:
        if paid and not _allow_paid(iid):
            continue
        try:
            items, src = fn()
        except Exception as e:
            err = f"{name}: {type(e).__name__}"
            print("search layer error:", err, e)
            continue
        if items:
            used = name
            break
    imgs = _images(entity)
    ms = int((time.time() - t0) * 1000)
    if trace is not None:
        trace.update(planner=pl, query=q, freshness=freshness, entity=entity, layer=used or "none", ms=ms,
                     results=items[:MAX_SOURCES], images=imgs, err=err)
    _log(iid, q, freshness, used or "none", len(items), ms, pl is not None, bool(imgs), err)
    if not items:
        _cput(key, {"ctx": "", "failed": fresh or force, "sources": []})
        out.update(failed=fresh or force, images=imgs)
        return out
    ctx = format_block(items, src, freshness, q)
    if fresh and src == "ويكيبيديا":
        ctx += "\nNOTE: this is an encyclopedia page and may be outdated for current events; say so."
    sources = [{"n": n, "title": it["title"][:120], "url": it.get("url", ""), "date": it.get("date", "")}
               for n, it in enumerate(items[:MAX_SOURCES], 1)]
    _cput(key, {"ctx": ctx, "failed": False, "sources": sources})
    out.update(ctx=ctx, sources=sources, images=imgs)
    return out


def lookup(msgs, iid=""):
    """Backward-compatible wrapper: (context_text, fresh_failed)."""
    r = lookup2(msgs, iid)
    return r["ctx"], r["failed"]

