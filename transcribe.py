"""Speech to text for the app ("تفريغ الصوت"): Groq Whisper, then a text-tidy step. Controlled by aiquota like the pictures.

The Groq key stays on this server (env GROQ_API_KEY). The app sends a small mono audio file (raw bytes, ~32 kbps) to /v1/transcribe
and gets the raw text back; then it sends that text to /v1/tidy to get it arranged (punctuation, paragraphs).
Nothing is stored: the audio and the text live only in memory during the request.
The unit of the quota is "audio seconds" (Groq's free Whisper allowance is counted in audio seconds).
"""
import json
import os
import re
import time

import requests

import aiquota

KEY = "whisper"
GROQ_KEY = os.environ.get("GROQ_API_KEY", "").strip()
MODELS = [m.strip() for m in os.environ.get("WHISPER_MODELS", "whisper-large-v3-turbo,whisper-large-v3").split(",") if m.strip()]
MAX_BYTES = 16 * 1024 * 1024          # Groq direct upload limit is 25 MB; the app sends ~0.25 MB per minute
TIDY_CHUNK = 5000
TIDY_MAX = 45000


def est_seconds(sec=0):
    return float(sec)


aiquota.register(KEY, "Whisper (Groq) — تفريغ الصوت", {
    "enabled": 1,             # master switch
    "public": 0,              # 0 = hidden from the app; 1 = the app shows it (the app button works while this is on)
    "per_user_daily": 5,      # transcriptions per device per day
    "per_ip_daily": 20,       # per network address per day
    "daily_budget": 20000,    # audio seconds per day for everybody (Groq free Whisper: about 28,800 / day)
    "max_minutes": 30,        # longest clip accepted
}, est_seconds)


def configured() -> bool:
    return bool(GROQ_KEY)


def public_on() -> bool:
    try:
        L = aiquota.limits(KEY)
        return bool(configured() and L["enabled"] and L["public"])
    except Exception:
        return False


def _mime(b: bytes) -> tuple:
    if b[:3] == b"ID3" or b[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio.mp3", "audio/mpeg"
    if b[:4] == b"fLaC":
        return "audio.flac", "audio/flac"
    if b[:4] == b"OggS":
        return "audio.ogg", "audio/ogg"
    if b[:4] == b"RIFF":
        return "audio.wav", "audio/wav"
    if b[4:8] == b"ftyp":
        return "audio.m4a", "audio/mp4"
    return "audio.mp3", "audio/mpeg"


def whisper(data: bytes):
    """Returns (text, language, error). Tries each model in order."""
    name, mime = _mime(data)
    err = ""
    for model in MODELS:
        for attempt in range(2):
            try:
                r = requests.post("https://api.groq.com/openai/v1/audio/transcriptions",
                                  headers={"Authorization": "Bearer " + GROQ_KEY},
                                  files={"file": (name, data, mime)},
                                  data={"model": model, "response_format": "verbose_json", "temperature": "0"},
                                  timeout=120)
                if r.status_code == 200:
                    j = r.json()
                    return (j.get("text") or "").strip(), str(j.get("language") or ""), ""
                err = f"{model} http {r.status_code}: {(r.text or '')[:160]}"
                if r.status_code in (429, 500, 502, 503) and attempt == 0:
                    time.sleep(2)
                    continue
                break                   # 400/413/401 or second failure -> next model
            except Exception as e:
                err = f"{model} {type(e).__name__}: {str(e)[:120]}"
                if attempt == 0:
                    time.sleep(1)
                    continue
                break
    return "", "", err


def handle(iid: str, ip: str, data: bytes, dur: float, rate_ok):
    """Raw audio -> (dict, status)."""
    if not public_on():
        return {"error": "disabled"}, 403
    if not data or len(data) < 800:
        return {"error": "bad_audio"}, 400
    if len(data) > MAX_BYTES:
        return {"error": "too_big"}, 413
    L = aiquota.limits(KEY)
    max_s = int(L["max_minutes"]) * 60
    dur = max(1.0, min(float(dur or 0), 4 * 3600.0))
    if not dur or dur > max_s + 15:
        return {"error": "too_long", "max_minutes": int(L["max_minutes"])}, 413
    if not rate_ok("tr:" + iid, 3, 120):
        return {"error": "slow_down"}, 429
    ok, info = aiquota.reserve(KEY, iid, ip, dur)
    if not ok:
        return {"error": info, "limit": int(L["per_user_daily"])}, 429
    t0 = time.time()
    text, lang, err = whisper(data)
    ms = int((time.time() - t0) * 1000)
    if not text:
        if err:
            aiquota.refund(KEY, iid, ip, dur, "stt", 0, 0, ms, err)
            print("whisper failed:", err)
            return {"error": "stt_failed"}, 502
        aiquota.refund(KEY, iid, ip, dur, "stt", 0, 0, ms, "no speech")
        return {"error": "no_speech"}, 200
    aiquota.settle(KEY, iid, ip, dur, dur, dur, "stt", len(text), 0, ms)
    return {"text": text, "language": lang, "dur": int(dur), "left": int(info), "limit": int(L["per_user_daily"]), "ms": ms}, 200


# ------------------------------------------------------------------ tidy: punctuation + paragraphs, never changes the words
TIDY_SYS = (
    "You are a transcript editor. The user message is a raw speech-to-text transcript, often with no punctuation or paragraphs. "
    "Return the SAME text arranged for reading: add punctuation, split it into short paragraphs at natural topic changes, "
    "fix obvious spelling slips of the recogniser, and keep the speaker's own words, language and dialect. "
    "Do NOT translate, summarise, shorten, explain or add anything, and do not add a title or any comment. "
    "Arabic stays Arabic (use Arabic punctuation like ، ؟). Output only the arranged text."
)


def _split(text: str, size: int):
    parts, cur = [], ""
    for sent in re.split(r"(?<=[\.\!\?؟。…])\s+|\n+", text):
        if len(cur) + len(sent) + 1 > size and cur:
            parts.append(cur.strip())
            cur = ""
        while len(sent) > size:                  # a very long unpunctuated run: cut at a space
            cut = sent.rfind(" ", 0, size)
            cut = cut if cut > size // 2 else size
            if cur:
                parts.append(cur.strip())
                cur = ""
            parts.append(sent[:cut].strip())
            sent = sent[cut:].strip()
        cur += (" " if cur else "") + sent
    if cur.strip():
        parts.append(cur.strip())
    return parts


def tidy(text: str, ask):
    """Returns (arranged_text, ok). If any piece fails, that piece stays as it was (never loses words)."""
    text = (text or "").strip()[:TIDY_MAX]
    if not text:
        return "", False
    out, all_ok = [], True
    for piece in _split(text, TIDY_CHUNK):
        r = ask([{"role": "system", "content": TIDY_SYS}, {"role": "user", "content": piece}],
                max_tokens=3500, effort="low", timeout=60)
        # safety: a good edit keeps roughly the same length; otherwise keep the raw piece
        if r and 0.7 * len(piece) <= len(r) <= 1.6 * len(piece):
            out.append(r.strip())
        else:
            out.append(piece)
            all_ok = False
    return "\n\n".join(out), all_ok
