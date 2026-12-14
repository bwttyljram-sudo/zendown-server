"""Generic usage control for paid/limited AI models (images today, anything later).

A model is registered once (key, label, default limits, cost estimator). Every call then goes through the same three steps:
  reserve()  -> checks the per-user, per-IP and global daily limits and books the ESTIMATED cost (atomic, so parallel taps cannot overshoot)
  settle()   -> replaces the estimate with the real cost and writes the log line
  refund()   -> gives everything back when the call failed and nothing was used
Limits live in the `kv` table (key `ai_limits`) and are edited from /admin/ai: no rebuild of the app, no redeploy.
Counting day = UTC (the free quota of Cloudflare also resets at 00:00 UTC).
"""
import json
import time
from datetime import datetime, timezone

import db

MODELS: dict = {}          # key -> {"label", "defaults", "est"}
_cache = {"t": 0.0, "v": {}}


def register(key: str, label: str, defaults: dict, est):
    MODELS[key] = {"label": label, "defaults": dict(defaults), "est": est}


def day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def init():
    db.run([
        ("CREATE TABLE IF NOT EXISTS ai_usage_day (model TEXT, day TEXT, used REAL, n INTEGER, PRIMARY KEY (model, day))", None),
        ("CREATE TABLE IF NOT EXISTS ai_usage_user (model TEXT, day TEXT, who TEXT, n INTEGER, PRIMARY KEY (model, day, who))", None),
        ("CREATE TABLE IF NOT EXISTS ai_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, model TEXT, iid TEXT, op TEXT, w INTEGER, h INTEGER, "
         "est REAL, actual REAL, alt REAL, ms INTEGER, ok INTEGER, err TEXT)", None),
        ("CREATE INDEX IF NOT EXISTS ai_log_ts ON ai_log(ts)", None),
    ])


# ------------------------------------------------------------------ limits (editable from the admin page)
def _raw() -> dict:
    if time.time() - _cache["t"] < 20:
        return _cache["v"]
    v = {}
    try:
        r = db.q("SELECT v FROM kv WHERE k = 'ai_limits'")
        if r and r[0][0]:
            v = json.loads(r[0][0])
    except Exception as e:
        print("ai_limits read error:", e)
        return _cache["v"]
    _cache.update(t=time.time(), v=v if isinstance(v, dict) else {})
    return _cache["v"]


def limits(model: str) -> dict:
    out = dict(MODELS[model]["defaults"])
    out.update({k: v for k, v in (_raw().get(model) or {}).items() if k in out})
    return out


def save_limits(model: str, new: dict):
    allv = dict(_raw())
    cur = dict(allv.get(model) or {})
    cur.update(new)
    allv[model] = cur
    db.q("INSERT INTO kv (k, v) VALUES ('ai_limits', ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v", [json.dumps(allv)])
    _cache["t"] = 0.0


# ------------------------------------------------------------------ reserve / settle / refund
def _who(iid, ip):
    return [("u:" + iid), ("ip:" + ip)]


def reserve(model: str, iid: str, ip: str, est: float, per_user: bool = True):
    """Returns (True, left_for_user) or (False, reason) with reason in quota_user / quota_ip / quota_global."""
    L = limits(model)
    d = day()
    u, i = _who(iid, ip)
    db.run([
        ("INSERT OR IGNORE INTO ai_usage_day (model, day, used, n) VALUES (?,?,0,0)", [model, d]),
        ("INSERT OR IGNORE INTO ai_usage_user (model, day, who, n) VALUES (?,?,?,0)", [model, d, u]),
        ("INSERT OR IGNORE INTO ai_usage_user (model, day, who, n) VALUES (?,?,?,0)", [model, d, i]),
    ])
    if not per_user:     # admin test: only the global budget counts
        r = db.q("UPDATE ai_usage_day SET used = used + ?, n = n + 1 WHERE model = ? AND day = ? AND used + ? <= ? RETURNING used",
                 [est, model, d, est, float(L["daily_budget"])])
        return (True, 0) if r else (False, "quota_global")
    up = "UPDATE ai_usage_user SET n = n + 1 WHERE model = ? AND day = ? AND who = ? AND n < ? RETURNING n"
    r = db.q(up, [model, d, u, int(L["per_user_daily"])])
    if not r:
        return False, "quota_user"
    left = int(L["per_user_daily"]) - r[0][0]
    r = db.q(up, [model, d, i, int(L["per_ip_daily"])])
    if not r:
        _unbook_user(model, d, u)
        return False, "quota_ip"
    r = db.q("UPDATE ai_usage_day SET used = used + ?, n = n + 1 WHERE model = ? AND day = ? AND used + ? <= ? RETURNING used",
             [est, model, d, est, float(L["daily_budget"])])
    if not r:
        _unbook_user(model, d, u)
        _unbook_user(model, d, i)
        return False, "quota_global"
    return True, max(0, left)


def _unbook_user(model, d, who):
    db.q("UPDATE ai_usage_user SET n = n - 1 WHERE model = ? AND day = ? AND who = ? AND n > 0", [model, d, who])


def _log(model, iid, op, w, h, est, actual, alt, ms, ok, err):
    try:
        db.q("INSERT INTO ai_log (ts, model, iid, op, w, h, est, actual, alt, ms, ok, err) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
             [int(time.time() * 1000), model, iid, op, w, h, est, actual, alt, ms, ok, (err or "")[:200]])
    except Exception as e:
        print("ai_log error:", e)


def settle(model, iid, ip, est, actual, alt, op, w, h, ms):
    """The call worked: replace the estimate by the real cost (alt = cost with the other counting method, for comparison)."""
    try:
        db.q("UPDATE ai_usage_day SET used = used + ? WHERE model = ? AND day = ?", [actual - est, model, day()])
    except Exception as e:
        print("settle error:", e)
    _log(model, iid, op, w, h, est, actual, alt, ms, 1, "")


def refund(model, iid, ip, est, op, w, h, ms, err, per_user=True):
    """The call failed: nothing was spent, give the quota back."""
    d = day()
    try:
        if per_user:
            u, i = _who(iid, ip)
            _unbook_user(model, d, u)
            _unbook_user(model, d, i)
        db.q("UPDATE ai_usage_day SET used = used - ?, n = n - 1 WHERE model = ? AND day = ? AND n > 0", [est, model, d])
    except Exception as e:
        print("refund error:", e)
    _log(model, iid, op, w, h, est, 0, 0, ms, 0, err)


def log_refused(model, iid, op, why):
    _log(model, iid, op, 0, 0, 0, 0, 0, 0, 2, why)


# ------------------------------------------------------------------ numbers for the admin page
def today_used(model: str):
    r = db.q("SELECT used, n FROM ai_usage_day WHERE model = ? AND day = ?", [model, day()])
    return (r[0][0], r[0][1]) if r else (0.0, 0)


def user_left(model: str, iid: str) -> int:
    r = db.q("SELECT n FROM ai_usage_user WHERE model = ? AND day = ? AND who = ?", [model, day(), "u:" + iid])
    return max(0, int(limits(model)["per_user_daily"]) - (r[0][0] if r else 0))
