"""ZenDown server v1: device registration, anonymous stats, Zen (AI) proxy, admin dashboard.
All secrets come from environment variables on Render. Nothing secret is ever stored in the code or sent to the app."""
import hashlib
import os
import re
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import requests
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

import aiadmin
import aiquota
import db
import imggen
import search
import transcribe
from prompt import system_prompt

API_VERSION = 1
GROQ_KEY = os.environ.get("GROQ_API_KEY", "")
MODELS = [m.strip() for m in os.environ.get("AI_MODELS", "openai/gpt-oss-120b,openai/gpt-oss-20b,qwen/qwen3-32b").split(",") if m.strip()]
DAILY_AI_LIMIT = int(os.environ.get("DAILY_AI_LIMIT", "200"))        # messages per device per day
GLOBAL_AI_LIMIT = int(os.environ.get("GLOBAL_AI_LIMIT", "4000"))    # messages per day, all devices (protects the free AI quota)
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

EVENTS = {"app_open", "link", "link_invalid", "dl_start", "dl_ok", "dl_fail", "caption", "ai", "tr", "ping", "session", "feedback"}


@asynccontextmanager
async def lifespan(app):
    try:
        if db.configured():
            db.init()
            aiquota.init()
            search.init()
            db.q("DELETE FROM events WHERE ts < ?", [int((time.time() - 90 * 86400) * 1000)])
    except Exception as e:
        print("startup db error:", e)
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def now_ms() -> int:
    return int(time.time() * 1000)


def sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def client_ip(req: Request) -> str:
    xf = req.headers.get("x-forwarded-for", "")
    return (xf.split(",")[0].strip() if xf else (req.client.host if req.client else "?"))


# ------------------------------------------------------------------ small in-memory helpers
_rl_lock = threading.Lock()
_rl: dict = {}


def rate_ok(key: str, limit: int, window: int) -> bool:
    now = time.time()
    with _rl_lock:
        arr = [t for t in _rl.get(key, []) if now - t < window]
        if len(arr) >= limit:
            _rl[key] = arr
            return False
        arr.append(now)
        _rl[key] = arr
        if len(_rl) > 5000:
            for k in list(_rl.keys())[:2000]:
                _rl.pop(k, None)
        return True


_tok_cache: dict = {}   # token hash -> (iid, expires)


def auth(headers):
    h = headers.get("authorization", "")
    if not h.lower().startswith("bearer "):
        return None
    th = sha(h[7:].strip())
    c = _tok_cache.get(th)
    if c and c[1] > time.time():
        return c[0]
    rows = db.q("SELECT iid FROM devices WHERE tok = ?", [th])
    if not rows:
        return None
    _tok_cache[th] = (rows[0][0], time.time() + 600)
    if len(_tok_cache) > 5000:
        _tok_cache.clear()
    return rows[0][0]


def cut(v, n=120):
    return None if v is None else str(v)[:n]


def country_of(headers, j=None):
    """Two-letter country code: from the proxy header when present (Cloudflare etc.), else sent by the app (phone region).
    Only the code is kept, never the IP address."""
    for h in ("cf-ipcountry", "x-vercel-ip-country", "x-country-code"):
        v = (headers.get(h) or "").strip().upper()
        if re.fullmatch(r"[A-Z]{2}", v) and v not in ("XX", "T1"):
            return v
    v = str((j or {}).get("cc") or "").strip().upper()
    return v if re.fullmatch(r"[A-Z]{2}", v) else None


def to_int(v):
    try:
        return int(v)
    except Exception:
        return None


# ------------------------------------------------------------------ public endpoints
@app.api_route("/", methods=["GET", "HEAD"])
def root():
    return {"name": "ZenDown server", "api": API_VERSION}


@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    return {"ok": True}


@app.post("/v1/register")
async def register(req: Request):
    try:
        j = await req.json()
    except Exception:
        return JSONResponse({"error": "bad"}, status_code=400)
    return await run_in_threadpool(_register, j, client_ip(req), country_of(req.headers, j))


def _register(j, ip, cc=None):
    if not db.configured():
        return JSONResponse({"error": "db_not_configured"}, status_code=503)
    if not rate_ok("reg:" + ip, 30, 3600):
        return JSONResponse({"error": "rate"}, status_code=429)
    try:
        iid = str(j.get("iid", ""))
        if not re.fullmatch(r"[0-9a-fA-F-]{20,64}", iid):
            return JSONResponse({"error": "bad_iid"}, status_code=400)
        token = secrets.token_urlsafe(32)
        t = now_ms()
        db.q("INSERT INTO devices (iid, tok, first_seen, last_seen, ver, os, sdk, cc) VALUES (?,?,?,?,?,?,?,?) "
             "ON CONFLICT(iid) DO UPDATE SET tok=excluded.tok, last_seen=excluded.last_seen, ver=excluded.ver, os=excluded.os, sdk=excluded.sdk, cc=COALESCE(excluded.cc, devices.cc)",
             [iid, sha(token), t, t, cut(j.get("ver"), 20), cut(j.get("os"), 20), to_int(j.get("sdk")), cc])
        return {"token": token}
    except Exception as e:
        print("register error:", e)
        return JSONResponse({"error": "server"}, status_code=500)


@app.post("/v1/events")
async def events(req: Request):
    try:
        j = await req.json()
    except Exception:
        return JSONResponse({"error": "bad"}, status_code=400)
    return await run_in_threadpool(_events, req.headers, j)


def _events(headers, j):
    try:
        iid = auth(headers)
        if not iid:
            return JSONResponse({"error": "auth"}, status_code=401)
        evs = j.get("events") or []
        if not isinstance(evs, list):
            return JSONResponse({"error": "bad"}, status_code=400)
        t_now = now_ms()
        stmts = []
        ver_row = None
        for o in evs[:60]:
            if not isinstance(o, dict) or o.get("e") not in EVENTS:
                continue
            if o["e"] == "ping":            # heartbeat: only keeps "active now" fresh, nothing is stored
                continue
            ts = to_int(o.get("t")) or t_now
            if abs(ts - t_now) > 2 * 86400_000:
                ts = t_now
            stmts.append(("INSERT INTO events (iid, ts, e, pf, kind, q, ok, prep_ms, total_ms, mb, reused, err) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                          [iid, ts, o["e"], cut(o.get("pf"), 30), cut(o.get("kind"), 10), to_int(o.get("q")),
                           None if o.get("ok") is None else int(bool(o.get("ok"))),
                           to_int(o.get("prep_ms")), to_int(o.get("total_ms")), to_int(o.get("mb")),
                           None if o.get("reused") is None else int(bool(o.get("reused"))), cut(o.get("err"), 120)]))
        stmts.append(("UPDATE devices SET last_seen = ?, cc = COALESCE(?, cc) WHERE iid = ?", [t_now, country_of(headers, j), iid]))
        db.run(stmts)
        return {"ok": True, "n": len(stmts) - 1}
    except Exception as e:
        print("events error:", e)
        return JSONResponse({"error": "server"}, status_code=500)


_glob = {"day": "", "n": 0, "at": 0.0}


def global_count(day: str) -> int:
    if _glob["day"] == day and time.time() - _glob["at"] < 30:
        return _glob["n"]
    rows = db.q("SELECT COALESCE(SUM(n),0) FROM ai_daily WHERE day = ?", [day])
    _glob.update(day=day, n=rows[0][0] if rows else 0, at=time.time())
    return _glob["n"]


def ask_model(messages, models=None, max_tokens=2600, effort="low", timeout=40):
    """Tries each model in order; moves on when one is rate-limited, too big, empty or down. Logs the real reason.
    `models` / `max_tokens` let small helper calls (search planner, image reader) use a lighter setup."""
    if not GROQ_KEY:
        return None
    for m in (models or MODELS):
        for with_effort in ((True, False) if m.startswith("openai/gpt-oss") else (False,)):
            body = {"model": m, "messages": messages, "temperature": 0.5, "max_tokens": max_tokens}
            if with_effort:
                body["reasoning_effort"] = effort   # "low" = faster answers; "high" = the app's deep-thinking mode
            try:
                r = requests.post("https://api.groq.com/openai/v1/chat/completions", json=body,
                                  headers={"Authorization": "Bearer " + GROQ_KEY}, timeout=timeout)
                if r.status_code == 200:
                    ch = r.json()["choices"][0]
                    txt = (ch["message"].get("content") or "").strip()
                    txt = re.sub(r"<think>.*?</think>", "", txt, flags=re.S).strip()
                    if txt:
                        return txt
                    print("ai model", m, "empty reply, finish:", ch.get("finish_reason"))
                    break
                if r.status_code == 400 and with_effort:
                    continue          # that model does not accept the option: retry without it
                print("ai model", m, "status", r.status_code, (r.text or "")[:160].replace("\n", " "))
                break                 # 413 / 429 / 5xx -> next model
            except Exception as e:
                print("ai model", m, "error", e)
                break
    return None


search.set_ask(ask_model)


def trim_history(clean, budget=7000):
    """Keeps the newest messages that fit in ~budget characters (the free AI quota counts tokens per minute).
    The last message is always kept (cut if it alone is too long)."""
    out, used = [], 0
    for m in reversed(clean):
        c = m["content"]
        room = budget - used
        if out and len(c) > room:
            break
        if len(c) > budget:
            c = c[:budget]
        out.append({"role": m["role"], "content": c})
        used += len(c)
    out.reverse()
    while out and out[0]["role"] != "user":      # a conversation must start with the user
        out.pop(0)
    return out


@app.post("/v1/chat")
async def chat(req: Request):
    try:
        j = await req.json()
    except Exception:
        return JSONResponse({"error": "bad"}, status_code=400)
    return await run_in_threadpool(_chat, req.headers, j)


def _chat(headers, j):
    try:
        iid = auth(headers)
        if not iid:
            return JSONResponse({"error": "auth"}, status_code=401)
        msgs = j.get("messages") or []
        lang = re.sub(r"[^a-zA-Z-]", "", str(j.get("lang", "en")))[:5] or "en"
        if not isinstance(msgs, list) or not msgs:
            return JSONResponse({"error": "bad"}, status_code=400)
        clean = []
        for m in msgs[-14:]:
            if isinstance(m, dict) and m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str):
                clean.append({"role": m["role"], "content": m["content"][:4000]})
        if not clean or clean[-1]["role"] != "user":
            return JSONResponse({"error": "bad"}, status_code=400)
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        used_rows = db.q("SELECT n FROM ai_daily WHERE iid = ? AND day = ?", [iid, day])
        used = used_rows[0][0] if used_rows else 0
        if used >= DAILY_AI_LIMIT or global_count(day) >= GLOBAL_AI_LIMIT:
            return JSONResponse({"error": "limit", "left": 0, "limit": DAILY_AI_LIMIT}, status_code=429)
        clean = trim_history(clean)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        sysmsgs = [{"role": "system", "content": system_prompt(lang, today, imggen.public_on())}]
        mode = j.get("mode") if j.get("mode") in ("web", "think") else ""     # chosen in the app's "+" menu (old apps send nothing)
        try:
            sr = search.lookup2(clean, iid, force=(mode == "web"))
        except Exception as e:
            print("search error:", type(e).__name__, e)
            sr = {"ctx": "", "failed": False, "images": [], "sources": []}
        ctx, failed = sr["ctx"], sr["failed"]
        if ctx:
            sysmsgs.append({"role": "system", "content": "[search results] retrieved just now (" + today + "). Numbered sources follow. Base the answer on them when relevant, cite with [1], [2] inside the text, and finish with a short 'المصادر' list of markdown links using ONLY the urls given here (never invent a link). If the sources disagree or look old, say so.\n" + ctx})
        elif failed:
            sysmsgs.append({"role": "system", "content": "[search results] The question needs current information but the search returned nothing. Do not guess current facts; say you could not verify the latest information."})
        if mode == "think":
            sysmsgs.append({"role": "system", "content": "[deep thinking] The person asked you to think deeply. Work through the problem carefully and check your reasoning before answering. Give a complete, well-organised answer (steps, comparisons or a short conclusion when useful) and do not pad it."})
            reply = ask_model(sysmsgs + clean, models=MODELS[:2], max_tokens=4500, effort="high", timeout=85)
        else:
            reply = ask_model(sysmsgs + clean)
        if not reply and mode == "think":
            reply = ask_model(sysmsgs + clean)                    # the deep attempt failed or was too big: normal answer instead of an error
        if not reply and len(clean) > 1:
            reply = ask_model(sysmsgs + clean[-1:])      # last resort: only the newest message
        if not reply:
            return JSONResponse({"error": "ai_unavailable"}, status_code=503)
        db.q("INSERT INTO ai_daily (iid, day, n) VALUES (?,?,1) ON CONFLICT(iid, day) DO UPDATE SET n = n + 1", [iid, day])
        _glob["n"] += 1
        resp = {"reply": reply, "left": max(0, DAILY_AI_LIMIT - used - 1), "limit": DAILY_AI_LIMIT}
        if ctx and sr.get("sources"):
            resp["sources"] = sr["sources"]            # new app versions can show them as chips; old ones ignore the field
        if ctx and sr.get("images"):
            resp["images"] = sr["images"]
        return resp
    except Exception as e:
        print("chat error:", e)
        return JSONResponse({"error": "server"}, status_code=500)


# ------------------------------------------------------------------ images
@app.post("/v1/image")
async def image(req: Request):
    try:
        j = await req.json()
    except Exception:
        return JSONResponse({"error": "bad"}, status_code=400)
    return await run_in_threadpool(_image, req.headers, j, client_ip(req))


def _image(headers, j, ip):
    try:
        iid = auth(headers)
        if not iid:
            return JSONResponse({"error": "auth"}, status_code=401)
        res, status = imggen.handle(iid, sha(ip)[:16], j if isinstance(j, dict) else {}, ask_model, rate_ok)
        return JSONResponse(res, status_code=status)
    except Exception as e:
        print("image error:", type(e).__name__, e)
        return JSONResponse({"error": "server"}, status_code=500)


# ------------------------------------------------------------------ speech to text
@app.post("/v1/transcribe")
async def transcribe_ep(req: Request):
    """Body = raw audio bytes (small mono mp3). Query: dur = length in seconds."""
    body = await req.body()
    try:
        dur = float(req.query_params.get("dur", "0"))
    except Exception:
        dur = 0.0
    return await run_in_threadpool(_transcribe, req.headers, body, dur, client_ip(req))


def _transcribe(headers, data, dur, ip):
    try:
        iid = auth(headers)
        if not iid:
            return JSONResponse({"error": "auth"}, status_code=401)
        res, status = transcribe.handle(iid, sha(ip)[:16], data, dur, rate_ok)
        return JSONResponse(res, status_code=status)
    except Exception as e:
        print("transcribe error:", type(e).__name__, e)
        return JSONResponse({"error": "server"}, status_code=500)


@app.post("/v1/tidy")
async def tidy_ep(req: Request):
    try:
        j = await req.json()
    except Exception:
        return JSONResponse({"error": "bad"}, status_code=400)
    return await run_in_threadpool(_tidy, req.headers, j)


def _tidy(headers, j):
    try:
        iid = auth(headers)
        if not iid:
            return JSONResponse({"error": "auth"}, status_code=401)
        if not transcribe.public_on():
            return JSONResponse({"error": "disabled"}, status_code=403)
        text = str((j or {}).get("text") or "").strip()
        if not text:
            return JSONResponse({"error": "bad"}, status_code=400)
        if not rate_ok("tidy:" + iid, 6, 120):
            return JSONResponse({"error": "slow_down"}, status_code=429)
        out, ok = transcribe.tidy(text, ask_model)
        return {"text": out or text, "tidied": bool(ok)}
    except Exception as e:
        print("tidy error:", type(e).__name__, e)
        return JSONResponse({"error": "server"}, status_code=500)


app.include_router(aiadmin.router)


# ------------------------------------------------------------------ admin dashboard
from admin import render  # noqa: E402


@app.get("/admin", response_class=HTMLResponse)
def admin(req: Request):
    if not ADMIN_PASSWORD:
        return HTMLResponse("ADMIN_PASSWORD is not set on the server.", status_code=503)
    import base64
    h = req.headers.get("authorization", "")
    ok = False
    if h.lower().startswith("basic "):
        try:
            pw = base64.b64decode(h[6:]).decode().split(":", 1)[1]
            ok = secrets.compare_digest(pw, ADMIN_PASSWORD)
        except Exception:
            ok = False
    if not ok:
        if not rate_ok("adm:" + client_ip(req), 20, 600):
            return HTMLResponse("Too many attempts.", status_code=429)
        return HTMLResponse("Login required", status_code=401, headers={"WWW-Authenticate": 'Basic realm="ZenDown admin"'})
    try:
        return HTMLResponse(render())
    except Exception as e:
        return HTMLResponse("Database error: " + str(e)[:200], status_code=500)


# ------------------------------------------------------------------ remote config (banner / feature flags / small texts)
import json  # noqa: E402
import html as _html  # noqa: E402

_cfg_cache = {"t": 0.0, "v": "{}"}
CFG_HELP = ('{"banner": {"id": "b1", "text": "Announcement text", "url": "https://t.me/ZenoX_ToX", "until": 0}, '
            '"flags": {"zen": true}, "texts": {"empty_hint": ""}}')


def _admin_ok(req: Request) -> bool:
    import base64
    h = req.headers.get("authorization", "")
    if ADMIN_PASSWORD and h.lower().startswith("basic "):
        try:
            return secrets.compare_digest(base64.b64decode(h[6:]).decode().split(":", 1)[1], ADMIN_PASSWORD)
        except Exception:
            return False
    return False


def _cfg_get() -> str:
    if time.time() - _cfg_cache["t"] < 60:
        return _cfg_cache["v"]
    v = "{}"
    try:
        if db.configured():
            r = db.q("SELECT v FROM kv WHERE k = 'config'")
            if r and r[0][0]:
                v = r[0][0]
    except Exception as e:
        print("config read error:", e)
    _cfg_cache.update(t=time.time(), v=v)
    return v


@app.get("/v1/config")
def get_config():
    try:
        cfg = json.loads(_cfg_get())
        if not isinstance(cfg, dict):
            cfg = {}
        fl = cfg.get("flags") if isinstance(cfg.get("flags"), dict) else {}
        try:                                    # the app shows the image icon only while this is true
            fl["img"] = bool(imggen.public_on())
        except Exception:
            fl["img"] = False
        try:                                    # the app shows the audio-transcription button as available while this is true
            fl["tr"] = bool(transcribe.public_on())
        except Exception:
            fl["tr"] = False
        cfg["flags"] = fl
        return JSONResponse(cfg, headers={"Cache-Control": "max-age=60"})
    except Exception:
        return JSONResponse({})


@app.api_route("/admin/config", methods=["GET", "POST"], response_class=HTMLResponse)
async def admin_config(req: Request):
    if not _admin_ok(req):
        if not rate_ok("adm:" + client_ip(req), 20, 600):
            return HTMLResponse("Too many attempts.", status_code=429)
        return HTMLResponse("Login required", status_code=401, headers={"WWW-Authenticate": 'Basic realm="ZenDown admin"'})
    msg = ""
    if req.method == "POST":
        from urllib.parse import parse_qs
        form = parse_qs((await req.body()).decode("utf-8", "replace"))
        raw = (form.get("cfg", [""])[0]).strip() or "{}"
        try:
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError("must be a JSON object")
            raw = json.dumps(parsed, ensure_ascii=False)
            await run_in_threadpool(db.q, "INSERT INTO kv (k, v) VALUES ('config', ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v", [raw])
            _cfg_cache["t"] = 0.0
            msg = "Saved."
        except Exception as e:
            msg = "Not saved: " + str(e)[:150]
    cur = await run_in_threadpool(_cfg_get)
    try:
        cur = json.dumps(json.loads(cur), ensure_ascii=False, indent=2)
    except Exception:
        pass
    page = ("<meta name=viewport content='width=device-width,initial-scale=1'><body style='font-family:sans-serif;max-width:640px;margin:20px auto;padding:0 12px'>"
            "<h3>ZenDown remote config</h3><p style='color:#2a7'>" + _html.escape(msg) + "</p>"
            "<form method=post><textarea name=cfg style='width:100%;height:280px;font-family:monospace'>" + _html.escape(cur) + "</textarea><br>"
            "<button style='padding:10px 22px;margin-top:8px'>Save</button></form>"
            "<p style='color:#888;font-size:13px'>Example:<br><code>" + _html.escape(CFG_HELP) + "</code><br>"
            "Changing the banner <b>id</b> shows it again to people who closed it. <b>until</b> = end time in ms (0 = no end).</p>")
    return HTMLResponse(page)

