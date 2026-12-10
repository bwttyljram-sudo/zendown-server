"""Turso over plain HTTPS (the /v2/pipeline API). No extra database library: this is the transport that works reliably on Render."""
import os
import time
import requests

URL = os.environ.get("TURSO_DATABASE_URL", "").replace("libsql://", "https://", 1).rstrip("/")
TOKEN = os.environ.get("TURSO_AUTH_TOKEN", "")
_s = requests.Session()


def configured() -> bool:
    return bool(URL and TOKEN)


def _arg(v):
    if v is None:
        return {"type": "null"}
    if isinstance(v, bool):
        return {"type": "integer", "value": str(int(v))}
    if isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    if isinstance(v, float):
        return {"type": "float", "value": v}
    return {"type": "text", "value": str(v)}


def _cell(c):
    t = c.get("type")
    if t == "null":
        return None
    v = c.get("value")
    if t == "integer":
        return int(v)
    if t == "float":
        return float(v)
    return v


def run(stmts):
    """stmts: list of (sql, args). Returns one list of rows per statement."""
    reqs = [{"type": "execute", "stmt": {"sql": sql, "args": [_arg(a) for a in (args or [])]}} for sql, args in stmts]
    reqs.append({"type": "close"})
    last = None
    for attempt in range(3):
        try:
            r = _s.post(URL + "/v2/pipeline", json={"requests": reqs},
                        headers={"Authorization": "Bearer " + TOKEN}, timeout=20)
            if r.status_code != 200:
                raise RuntimeError(f"turso http {r.status_code}: {r.text[:200]}")
            out = []
            for res in r.json()["results"][:len(stmts)]:
                if res.get("type") != "ok":
                    raise RuntimeError("turso error: " + str(res)[:300])
                rows = res["response"]["result"].get("rows", [])
                out.append([[_cell(c) for c in row] for row in rows])
            return out
        except Exception as e:  # network hiccup or Turso waking up: retry
            last = e
            time.sleep(0.6 * (attempt + 1))
    raise last


def q(sql, args=None):
    return run([(sql, args)])[0]


def init():
    run([
        ("CREATE TABLE IF NOT EXISTS devices (iid TEXT PRIMARY KEY, tok TEXT, first_seen INTEGER, last_seen INTEGER, ver TEXT, os TEXT, sdk INTEGER)", None),
        ("CREATE INDEX IF NOT EXISTS devices_tok ON devices(tok)", None),
        ("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, iid TEXT, ts INTEGER, e TEXT, pf TEXT, kind TEXT, q INTEGER, ok INTEGER, prep_ms INTEGER, total_ms INTEGER, mb INTEGER, reused INTEGER, err TEXT, ver TEXT)", None),
        ("CREATE INDEX IF NOT EXISTS events_e_ts ON events(e, ts)", None),
        ("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)", None),
        ("CREATE TABLE IF NOT EXISTS ai_daily (iid TEXT, day TEXT, n INTEGER, PRIMARY KEY (iid, day))", None),
    ])
    try:                                    # country code column (SQLite has no "ADD COLUMN IF NOT EXISTS")
        run([("ALTER TABLE devices ADD COLUMN cc TEXT", None)])
    except Exception:
        pass

