"""Image generation / editing with Cloudflare Workers AI (FLUX.2 klein 4B), controlled by aiquota.

The Cloudflare key stays on this server (env CF_ACCOUNT_ID, CF_API_TOKEN). The app only ever talks to /v1/image of this server.
Flow of /v1/image:  Zen reads the request (is it an image request? write a good English prompt, refuse unsafe ones)
                    -> quota is reserved -> Cloudflare draws -> real cost is settled and logged -> the picture goes back as base64.
"""
import base64
import json
import math
import os
import re
import struct
import threading
import time

import requests

import aiquota

KEY = "flux2klein"
CF_ACCOUNT = os.environ.get("CF_ACCOUNT_ID", "").strip()
CF_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()
MODEL_ID = os.environ.get("CF_IMAGE_MODEL", "@cf/black-forest-labs/flux-2-klein-4b").strip()

# Cloudflare price list (Neurons): per 512x512 tile
OUT_TILE = 26.05
IN_TILE = 5.37

ASPECTS = {"1:1": (1, 1), "16:9": (16, 9), "9:16": (9, 16), "4:3": (4, 3), "3:4": (3, 4)}
MAX_INPUT_BYTES = 3_500_000
_gate = threading.Semaphore(2)     # at most 2 drawings at the same time


def configured() -> bool:
    return bool(CF_ACCOUNT and CF_TOKEN)


# ------------------------------------------------------------------ sizes and cost
def _r16(x: float) -> int:
    return max(256, int(round(x / 16.0)) * 16)


def dims(aspect: str, long_side: int):
    a, b = ASPECTS.get(aspect, (1, 1))
    L = max(256, min(1024, int(long_side)))
    if a >= b:
        return L, _r16(L * b / a)
    return _r16(L * a / b), L


def tiles(w: int, h: int) -> int:
    return max(1, math.ceil(w / 512)) * max(1, math.ceil(h / 512))


def est_cost(w=768, h=768, inputs=()):
    """Cost with whole 512x512 tiles (rounded up): the cautious number used for the booking."""
    return tiles(w, h) * OUT_TILE + sum(tiles(a, b) * IN_TILE for a, b in inputs)


def alt_cost(w, h, inputs=()):
    """Same price list but counted by area (no rounding): kept in the log to learn which way Cloudflare really counts."""
    return (w * h) / 262144.0 * OUT_TILE + sum((a * b) / 262144.0 * IN_TILE for a, b in inputs)


aiquota.register(KEY, "FLUX.2 klein 4B (Cloudflare)", {
    "enabled": 1,            # drawing on/off (master switch)
    "edit_enabled": 1,       # editing a picture on/off
    "public": 0,             # 0 = only the admin test page works; 1 = the app may use it (switch on AFTER the app update ships)
    "per_user_daily": 3,     # operations (draw or edit) per device per day
    "per_ip_daily": 10,      # per network address per day (stops reinstall tricks)
    "daily_budget": 9000,    # Neurons per day for everybody (Cloudflare free = 10,000)
    "default_size": 768,     # long side in pixels (512 / 768 / 1024)
}, est_cost)


def public_on() -> bool:
    try:
        L = aiquota.limits(KEY)
        return bool(configured() and L["enabled"] and L["public"])
    except Exception:
        return False


# ------------------------------------------------------------------ read picture size from the bytes (no imaging library needed)
def image_size(b: bytes):
    try:
        if b[:8] == b"\x89PNG\r\n\x1a\n":
            return struct.unpack(">II", b[16:24])
        if b[:2] == b"\xff\xd8":
            i = 2
            while i < len(b) - 9:
                if b[i] != 0xFF:
                    i += 1
                    continue
                m = b[i + 1]
                if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
                    i += 2
                    continue
                ln = struct.unpack(">H", b[i + 2:i + 4])[0]
                if 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
                    h, w = struct.unpack(">HH", b[i + 5:i + 9])
                    return w, h
                i += 2 + ln
        if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
            t = b[12:16]
            if t == b"VP8 ":
                w, h = struct.unpack("<HH", b[26:30])
                return w & 0x3FFF, h & 0x3FFF
            if t == b"VP8L":
                v = struct.unpack("<I", b[21:25])[0]
                return (v & 0x3FFF) + 1, ((v >> 14) & 0x3FFF) + 1
            if t == b"VP8X":
                return int.from_bytes(b[24:27], "little") + 1, int.from_bytes(b[27:30], "little") + 1
    except Exception:
        pass
    return None


def mime_of(b: bytes) -> str:
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:2] == b"\xff\xd8":
        return "image/jpeg"
    if b[:4] == b"RIFF":
        return "image/webp"
    return "image/png"


# ------------------------------------------------------------------ Cloudflare call
def draw(prompt: str, w: int, h: int, inputs):
    """Returns (bytes, error). inputs = list of picture bytes (editing / reference)."""
    if not configured():
        return None, "not_configured"
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/ai/run/{MODEL_ID}"
    files = {"prompt": (None, prompt), "width": (None, str(w)), "height": (None, str(h))}
    for k, b in enumerate(inputs[:4]):
        files[f"input_image_{k}"] = (f"in{k}.jpg", b, mime_of(b))
    if not _gate.acquire(timeout=25):
        return None, "busy"
    try:
        r = requests.post(url, headers={"Authorization": "Bearer " + CF_TOKEN}, files=files, timeout=110)
    except Exception as e:
        return None, "network: " + type(e).__name__
    finally:
        _gate.release()
    ct = (r.headers.get("content-type") or "").lower()
    if r.status_code == 200 and ct.startswith("image/"):
        return r.content, None
    try:
        j = r.json()
    except Exception:
        return None, f"http {r.status_code}: {r.text[:160]}"
    res = j.get("result") if isinstance(j, dict) else None
    b64 = (res or {}).get("image") if isinstance(res, dict) else None
    if r.status_code == 200 and b64:
        try:
            return base64.b64decode(b64), None
        except Exception:
            return None, "bad_base64"
    errs = j.get("errors") if isinstance(j, dict) else None
    msg = "; ".join(str(e.get("message", e)) for e in errs[:2]) if errs else str(j)[:160]
    return None, f"http {r.status_code}: {msg}"[:200]


# ------------------------------------------------------------------ Zen reads the request (intent + English prompt + safety)
INTENT_SYSTEM = (
    "You are the request reader of an image feature. Read the user's message and answer with ONE JSON object and nothing else:\n"
    '{"intent":"image"|"edit"|"chat","prompt":"...","aspect":"1:1"|"16:9"|"9:16"|"4:3"|"3:4","refuse":true|false,"reply":"..."}\n'
    "- intent=image: the person wants a NEW picture created (draw, design, generate, make a picture/poster/logo/wallpaper...).\n"
    "- intent=edit: the person wants to CHANGE a picture they provide (remove/replace/add something, change style, colours, background...). "
    "Only when HAS_IMAGE is true; if they ask to edit but HAS_IMAGE is false, use intent=chat and in reply ask them to send the picture.\n"
    "- intent=chat: anything else (questions, conversation, downloading videos, how to use the app...).\n"
    "- prompt: for image/edit write one clear, detailed ENGLISH prompt (subject, style, light, composition). For edits describe only the change "
    "and say to keep everything else the same. Keep the person's intent; do not add people or text they did not ask for.\n"
    "- aspect: 9:16 for phone wallpapers/stories/reels, 16:9 for banners/covers, otherwise 1:1.\n"
    "- refuse=true (and write a short polite reply in the person's language) when the request is sexual or nude, sexualises anyone, involves children in any "
    "unsafe way, shows graphic gore or violence, promotes self-harm, hate or terrorism, helps make weapons or drugs, or puts a real named person in a "
    "sexual, violent, defaming or deceptive picture. Otherwise refuse=false.\n"
    "- reply: empty unless refusing or asking for the picture. Write it in the language of the person's message."
)


def interpret(text: str, lang: str, has_image: bool, ask):
    """Returns a dict {intent, prompt, aspect, refuse, reply} or None when the reader is unavailable."""
    msgs = [{"role": "system", "content": INTENT_SYSTEM},
            {"role": "user", "content": f"HAS_IMAGE: {str(has_image).lower()}\nUI language: {lang}\nMESSAGE:\n{text}"}]
    out = ask(msgs)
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
    intent = j.get("intent") if j.get("intent") in ("image", "edit", "chat") else "chat"
    aspect = j.get("aspect") if j.get("aspect") in ASPECTS else "1:1"
    return {"intent": intent, "prompt": str(j.get("prompt") or "").strip()[:1500], "aspect": aspect,
            "refuse": bool(j.get("refuse")), "reply": str(j.get("reply") or "").strip()[:400]}


# ------------------------------------------------------------------ one drawing, with quota
def produce(iid: str, ip: str, prompt: str, aspect: str, inputs, size_override=None, admin=False):
    """Reserve -> draw -> settle (or refund). Returns (dict, http_status)."""
    L = aiquota.limits(KEY)
    op = "edit" if inputs else "draw"
    long_side = size_override or L["default_size"]
    w, h = dims(aspect, long_side)
    sizes = []
    for b in inputs:
        s = image_size(b)
        if not s or max(s) > 4096:
            return {"error": "bad_image"}, 400
        sizes.append(s)
    est = est_cost(w, h, sizes)
    ok, info = aiquota.reserve(KEY, iid, ip, est, per_user=not admin)
    if not ok:
        return {"error": info, "limit": int(L["per_user_daily"])}, 429
    t0 = time.time()
    data, err = draw(prompt, w, h, inputs)
    ms = int((time.time() - t0) * 1000)
    if not data:
        aiquota.refund(KEY, iid, ip, est, op, w, h, ms, err or "", per_user=not admin)
        print("image draw failed:", err)
        return {"error": "draw_failed", "detail": err}, 502
    real = image_size(data) or (w, h)
    actual = est_cost(real[0], real[1], sizes)
    alt = alt_cost(real[0], real[1], sizes)
    aiquota.settle(KEY, iid, ip, est, actual, alt, op, real[0], real[1], ms)
    return {"kind": "image", "image_b64": base64.b64encode(data).decode(), "mime": mime_of(data), "w": real[0], "h": real[1],
            "prompt": prompt, "left": int(info), "limit": int(L["per_user_daily"]), "op": op, "ms": ms,
            "est": round(est, 1), "actual": round(actual, 1), "alt": round(alt, 1)}, 200


# ------------------------------------------------------------------ /v1/image
def handle(iid: str, ip: str, j: dict, ask, rate_ok):
    """j: {text, mode: auto|image, lang, image_b64?}. Returns (dict, status)."""
    mode = j.get("mode") if j.get("mode") in ("auto", "image") else "auto"
    text = str(j.get("text") or "").strip()[:1500]
    lang = re.sub(r"[^a-zA-Z-]", "", str(j.get("lang") or "en"))[:5] or "en"
    if not text:
        return {"error": "bad"}, 400
    L = aiquota.limits(KEY)
    if not public_on():
        return ({"kind": "chat"}, 200) if mode == "auto" else ({"error": "disabled"}, 403)
    inputs = []
    raw = j.get("image_b64")
    if raw:
        if not L["edit_enabled"]:
            return ({"kind": "chat"}, 200) if mode == "auto" else ({"error": "edit_disabled"}, 403)
        try:
            b = base64.b64decode(str(raw), validate=False)
        except Exception:
            return {"error": "bad_image"}, 400
        if not b or len(b) > MAX_INPUT_BYTES:
            return {"error": "image_too_big"}, 413
        inputs = [b]
    if not rate_ok("img:" + iid, 3, 60):          # repeated taps
        return {"error": "slow_down"}, 429
    rd = interpret(text, lang, bool(inputs), ask)
    if rd is None:
        # the reader is down: never draw without the safety check
        return ({"kind": "chat"}, 200) if mode == "auto" else ({"error": "ai_unavailable"}, 503)
    if rd["refuse"]:
        aiquota.log_refused(KEY, iid, "refused", rd["reply"][:100])
        return {"kind": "text", "text": rd["reply"] or "Sorry, I can't create this picture."}, 200
    if rd["intent"] == "chat":
        if rd["reply"]:
            return {"kind": "text", "text": rd["reply"]}, 200
        if mode == "auto":
            return {"kind": "chat"}, 200
    prompt = rd["prompt"] or text
    return produce(iid, ip, prompt, rd["aspect"], inputs)
