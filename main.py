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

import db
from prompt import system_prompt

API_VERSION = 1
GROQ_KEY = os.environ.get("GROQ_API_KEY", "")
MODELS = [m.strip() for m in os.environ.get("AI_MODELS", "openai/gpt-oss-120b,openai/gpt-oss-20b,qwen/qwen3-32b").split(",") if m.strip()]
DAILY_AI_LIMIT = int(os.environ.get("DAILY_AI_LIMIT", "200"))        # messages per device per day
GLOBAL_AI_LIMIT = int(os.environ.get("GLOBAL_AI_LIMIT", "4000"))    # messages per day, all devices (protects the free AI quota)
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

EVENTS = {"app_open", "link", "link_invalid", "dl_start", "dl_ok", "dl_fail", "caption", "ai"}


@asynccontextmanager
async def lifespan(app):
    try:
        if db.configured():
            db.init()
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
    return await run_in_threadpool(_register, j, client_ip(req))


def _register(j, ip):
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
        db.q("INSERT INTO devices (iid, tok, first_seen, last_seen, ver, os, sdk) VALUES (?,?,?,?,?,?,?) "
             "ON CONFLICT(iid) DO UPDATE SET tok=excluded.tok, last_seen=excluded.last_seen, ver=excluded.ver, os=excluded.os, sdk=excluded.sdk",
             [iid, sha(token), t, t, cut(j.get("ver"), 20), cut(j.get("os"), 20), to_int(j.get("sdk"))])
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
            ts = to_int(o.get("t")) or t_now
            if abs(ts - t_now) > 2 * 86400_000:
                ts = t_now
            stmts.append(("INSERT INTO events (iid, ts, e, pf, kind, q, ok, prep_ms, total_ms, mb, reused, err) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                          [iid, ts, o["e"], cut(o.get("pf"), 30), cut(o.get("kind"), 10), to_int(o.get("q")),
                           None if o.get("ok") is None else int(bool(o.get("ok"))),
                           to_int(o.get("prep_ms")), to_int(o.get("total_ms")), to_int(o.get("mb")),
                           None if o.get("reused") is None else int(bool(o.get("reused"))), cut(o.get("err"), 120)]))
        stmts.append(("UPDATE devices SET last_seen = ? WHERE iid = ?", [t_now, iid]))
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


def ask_model(messages):
    """Tries each model in order; moves on when one is rate-limited or down."""
    if not GROQ_KEY:
        return None
    for m in MODELS:
        for with_effort in ((True, False) if m.startswith("openai/gpt-oss") else (False,)):
            body = {"model": m, "messages": messages, "temperature": 0.6, "max_tokens": 1800}
            if with_effort:
                body["reasoning_effort"] = "low"   # faster answers
            try:
                r = requests.post("https://api.groq.com/openai/v1/chat/completions", json=body,
                                  headers={"Authorization": "Bearer " + GROQ_KEY}, timeout=40)
                if r.status_code == 200:
                    txt = (r.json()["choices"][0]["message"].get("content") or "").strip()
                    txt = re.sub(r"<think>.*?</think>", "", txt, flags=re.S).strip()
                    if txt:
                        return txt
                    break
                if r.status_code == 400 and with_effort:
                    continue          # that model does not accept the option: retry without it
                print("ai model", m, "status", r.status_code)
                break                 # 429 / 5xx → next model
            except Exception as e:
                print("ai model", m, "error", e)
                break
    return None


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
        reply = ask_model([{"role": "system", "content": system_prompt(lang)}] + clean)
        if not reply:
            return JSONResponse({"error": "ai_unavailable"}, status_code=503)
        db.q("INSERT INTO ai_daily (iid, day, n) VALUES (?,?,1) ON CONFLICT(iid, day) DO UPDATE SET n = n + 1", [iid, day])
        _glob["n"] += 1
        return {"reply": reply, "left": max(0, DAILY_AI_LIMIT - used - 1), "limit": DAILY_AI_LIMIT}
    except Exception as e:
        print("chat error:", e)
        return JSONResponse({"error": "server"}, status_code=500)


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

    rows = db.q("SELECT iid FROM devices WHERE tok = ?", [th])
    if not rows:
        return None
    _tok_cache[th] = (rows[0][0], time.time() + 600)
    if len(_tok_cache) > 5000:
        _tok_cache.clear()
    return rows[0][0]


def cut(v, n=120):
    return None if v is None else str(v)[:n]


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
    return await run_in_threadpool(_register, j, client_ip(req))


def _register(j, ip):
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
        db.q("INSERT INTO devices (iid, tok, first_seen, last_seen, ver, os, sdk) VALUES (?,?,?,?,?,?,?) "
             "ON CONFLICT(iid) DO UPDATE SET tok=excluded.tok, last_seen=excluded.last_seen, ver=excluded.ver, os=excluded.os, sdk=excluded.sdk",
             [iid, sha(token), t, t, cut(j.get("ver"), 20), cut(j.get("os"), 20), to_int(j.get("sdk"))])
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
            ts = to_int(o.get("t")) or t_now
            if abs(ts - t_now) > 2 * 86400_000:
                ts = t_now
            stmts.append(("INSERT INTO events (iid, ts, e, pf, kind, q, ok, prep_ms, total_ms, mb, reused, err) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                          [iid, ts, o["e"], cut(o.get("pf"), 30), cut(o.get("kind"), 10), to_int(o.get("q")),
                           None if o.get("ok") is None else int(bool(o.get("ok"))),
                           to_int(o.get("prep_ms")), to_int(o.get("total_ms")), to_int(o.get("mb")),
                           None if o.get("reused") is None else int(bool(o.get("reused"))), cut(o.get("err"), 120)]))
        stmts.append(("UPDATE devices SET last_seen = ? WHERE iid = ?", [t_now, iid]))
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


def ask_model(messages):
    """Tries each model in order; moves on when one is rate-limited or down."""
    if not GROQ_KEY:
        return None
    for m in MODELS:
        for with_effort in ((True, False) if m.startswith("openai/gpt-oss") else (False,)):
            body = {"model": m, "messages": messages, "temperature": 0.6, "max_tokens": 1800}
            if with_effort:
                body["reasoning_effort"] = "low"   # faster answers
            try:
                r = requests.post("https://api.groq.com/openai/v1/chat/completions", json=body,
                                  headers={"Authorization": "Bearer " + GROQ_KEY}, timeout=40)
                if r.status_code == 200:
                    txt = (r.json()["choices"][0]["message"].get("content") or "").strip()
                    txt = re.sub(r"<think>.*?</think>", "", txt, flags=re.S).strip()
                    if txt:
                        return txt
                    break
                if r.status_code == 400 and with_effort:
                    continue          # that model does not accept the option: retry without it
                print("ai model", m, "status", r.status_code)
                break                 # 429 / 5xx → next model
            except Exception as e:
                print("ai model", m, "error", e)
                break
    return None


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
        used = db.q("SELECT n FROM ai_daily WHERE iid = ? AND day = ?", [iid, day])
        if (used[0][0] if used else 0) >= DAILY_AI_LIMIT or global_count(day) >= GLOBAL_AI_LIMIT:
            return JSONResponse({"error": "limit"}, status_code=429)
        reply = ask_model([{"role": "system", "content": system_prompt(lang)}] + clean)
        if not reply:
            return JSONResponse({"error": "ai_unavailable"}, status_code=503)
        db.q("INSERT INTO ai_daily (iid, day, n) VALUES (?,?,1) ON CONFLICT(iid, day) DO UPDATE SET n = n + 1", [iid, day])
        _glob["n"] += 1
        return {"reply": reply}
    except Exception as e:
        print("chat error:", e)
        return JSONResponse({"error": "server"}, status_code=500)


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

