"""Admin pages for the AI models: /admin/ai (limits + usage) and /admin/ai/test (draw from the browser to measure real cost)."""
import base64
import hashlib
import html
import json
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from starlette.concurrency import run_in_threadpool

import aiquota
import db
import imggen
import transcribe
import search

router = APIRouter()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")


def _ok(req: Request) -> bool:
    h = req.headers.get("authorization", "")
    if ADMIN_PASSWORD and h.lower().startswith("basic "):
        try:
            return secrets.compare_digest(base64.b64decode(h[6:]).decode().split(":", 1)[1], ADMIN_PASSWORD)
        except Exception:
            return False
    return False


def _deny():
    return HTMLResponse("Login required", status_code=401, headers={"WWW-Authenticate": 'Basic realm="ZenDown admin"'})


def esc(v):
    return html.escape("" if v is None else str(v))


STYLE = ("<meta name=viewport content='width=device-width,initial-scale=1'><meta charset=utf-8><style>"
         "body{background:#05080F;color:#fff;font-family:system-ui,'Noto Sans Arabic',sans-serif;max-width:820px;margin:auto;padding:14px}"
         "h1{font-size:20px}h2{font-size:15px;color:#2F8CFF;margin:22px 0 8px}a{color:#2F8CFF}"
         "table{width:100%;border-collapse:collapse;background:#0A1120;font-size:13px}th,td{padding:7px 9px;text-align:right;border-bottom:1px solid #1D2B45}"
         "th{color:#b4bdcc;font-weight:500}.card{background:#111B2E;border-radius:12px;padding:12px;margin:8px 0}"
         "input,select,textarea{background:#0A1120;color:#fff;border:1px solid #1D2B45;border-radius:8px;padding:8px;font-size:14px}"
         "button{background:#2F8CFF;color:#fff;border:0;border-radius:10px;padding:10px 20px;font-size:15px}"
         ".m{color:#b4bdcc;font-size:12px}.g{color:#4c8}.r{color:#f66}label{display:block;margin:10px 0 3px;font-size:13px}</style>")


def fnum(x, d=1):
    try:
        return f"{float(x):.{d}f}"
    except Exception:
        return "—"


def usage_html(model: str) -> str:
    """Cards + tables about one model (used here and inside the main /admin page)."""
    L = aiquota.limits(model)
    used, n = aiquota.today_used(model)
    now = int(time.time() * 1000)
    d7 = now - 7 * 86400_000
    res = db.run([
        ("SELECT COUNT(*), COALESCE(SUM(est),0), COALESCE(SUM(actual),0), COALESCE(SUM(alt),0) FROM ai_log WHERE model=? AND ok=1", [model]),   # 0 all time
        ("SELECT COUNT(*), COALESCE(SUM(actual),0) FROM ai_log WHERE model=? AND ok=1 AND ts>=?", [model, d7]),                                # 1
        ("SELECT strftime('%Y-%m-%d', ts/1000,'unixepoch') d, COUNT(*), COALESCE(SUM(actual),0), COALESCE(SUM(est),0) FROM ai_log "
         "WHERE model=? AND ok=1 AND ts>=? GROUP BY d ORDER BY d DESC", [model, d7]),                                                        # 2
        ("SELECT substr(iid,1,8), COUNT(*), COALESCE(SUM(actual),0) FROM ai_log WHERE model=? AND ok=1 AND ts>=? GROUP BY iid ORDER BY 3 DESC LIMIT 10", [model, d7]),  # 3
        ("SELECT w||'x'||h, op, COUNT(*), AVG(est), AVG(actual), AVG(alt), AVG(ms) FROM ai_log WHERE model=? AND ok=1 AND ts>=? GROUP BY 1,2 ORDER BY 3 DESC", [model, d7]),  # 4
        ("SELECT COUNT(*) FROM ai_log WHERE model=? AND ok=0 AND ts>=?", [model, d7]),                                                         # 5
        ("SELECT COUNT(*) FROM ai_log WHERE model=? AND ok=2 AND ts>=?", [model, d7]),                                                         # 6
        ("SELECT datetime(ts/1000,'unixepoch'), op, err FROM ai_log WHERE model=? AND ok=0 ORDER BY id DESC LIMIT 5", [model]),               # 7
    ])
    g = lambda i, j=0: (res[i][0][j] if res[i] else 0)
    left = max(0.0, float(L["daily_budget"]) - used)
    cards = [("استهلاك اليوم (Neuron)", fnum(used, 0) + " / " + str(L["daily_budget"])), ("متبقي اليوم", fnum(left, 0)),
             ("عمليات اليوم", n), ("عمليات (7 أيام)", g(1)), ("Neuron (7 أيام)", fnum(g(1, 1), 0)),
             ("فشل (7 أيام)", g(5)), ("مرفوضة بالفلتر (7 أيام)", g(6))]
    ch = "".join(f'<div class="card" style="display:inline-block;min-width:130px;margin:4px"><div style="font-size:22px;font-weight:700">{esc(v)}</div><div class="m">{esc(k)}</div></div>' for k, v in cards)

    def tbl(head, rows):
        if not rows:
            return '<div class="m">—</div>'
        return "<table><tr>" + "".join(f"<th>{esc(h)}</th>" for h in head) + "</tr>" + "".join(
            "<tr>" + "".join(f"<td>{esc(c)}</td>" for c in r) + "</tr>" for r in rows) + "</table>"

    days = [(r[0], r[1], fnum(r[2], 0), fnum(r[3], 0)) for r in res[2]]
    users = [(r[0], r[1], fnum(r[2], 0)) for r in res[3]]
    cmp_ = [(r[0], r[1], r[2], fnum(r[3]), fnum(r[4]), fnum(r[5]), f"{(r[6] or 0) / 1000:.1f}s") for r in res[4]]
    fails = [(r[0], r[1], r[2]) for r in res[7]]
    return (ch + "<h2>الاستهلاك اليومي (7 أيام)</h2>" + tbl(["اليوم", "عمليات", "فعلي", "متوقع"], days) +
            "<h2>أكثر المستخدمين استهلاكاً (7 أيام)</h2>" + tbl(["الجهاز", "عمليات", "Neuron"], users) +
            "<h2>المتوقع مقابل الفعلي حسب الحجم</h2>" + tbl(["الحجم", "النوع", "العدد", "متوقع", "فعلي (بلاطات مقرّبة)", "بديل (بالمساحة)", "الزمن"], cmp_) +
            "<div class='m'>إذا تساوت تكلفة 768 و1024 فكلاهما يُحسب بالبلاطات المقرّبة. إذا كانت 768 أقل فالحساب بالمساحة.</div>" +
            "<h2>آخر الأخطاء</h2>" + tbl(["الوقت (UTC)", "النوع", "الخطأ"], fails))


def section_for_admin() -> str:
    """A small block for the main stats page."""
    try:
        img = ("<h2>الصور (FLUX)</h2>" + usage_html(imggen.KEY) +
               '<div style="margin-top:8px"><a href="/admin/ai">إعدادات الحدود</a> · <a href="/admin/ai/test">تجربة توليد</a></div>')
    except Exception as e:
        img = f"<h2>الصور</h2><div class='muted'>غير متاح: {esc(str(e)[:120])}</div>"
    return img + whisper_section() + search_section()


# ------------------------------------------------------------------ search stats + test page
def search_section() -> str:
    try:
        now = int(time.time() * 1000)
        d1, d7 = now - 86400_000, now - 7 * 86400_000
        res = db.run([
            ("SELECT COUNT(*), COALESCE(AVG(ms),0) FROM search_log WHERE ts>=?", [d1]),
            ("SELECT layer, COUNT(*), COALESCE(AVG(ms),0), COALESCE(SUM(CASE WHEN n=0 THEN 1 ELSE 0 END),0) FROM search_log WHERE ts>=? GROUP BY layer ORDER BY 2 DESC", [d7]),
            ("SELECT datetime(ts/1000,'unixepoch'), q, fresh, layer, n, ms, err FROM search_log ORDER BY id DESC LIMIT 12", None),
            ("SELECT v FROM kv WHERE k=?", ["ls_" + search._today()]),
            ("SELECT v FROM kv WHERE k=?", ["lst_" + search._today()]),
        ])
        used = int(res[3][0][0]) if res[3] else 0
        toks = int(res[4][0][0]) if res[4] else 0
        today_n, avg = res[0][0][0], res[0][0][1]

        def tbl(head, rows):
            if not rows:
                return '<div class="m">—</div>'
            return "<table><tr>" + "".join(f"<th>{esc(h)}</th>" for h in head) + "</tr>" + "".join(
                "<tr>" + "".join(f"<td>{esc(c)}</td>" for c in r) + "</tr>" for r in rows) + "</table>"

        key = "جاهز ✓" if search.LANGSEARCH_KEY else "ناقص: LANGSEARCH_API_KEY"
        cards = [("عمليات بحث (24س)", today_n), ("متوسط الزمن", f"{avg / 1000:.1f}s"),
                 ("LangSearch اليوم", f"{used} / {search.LANGSEARCH_DAY_CAP}"),
                 ("توكنات LangSearch اليوم", f"{toks}" + (f" / {search.LANGSEARCH_DAY_TOKENS}" if search.LANGSEARCH_DAY_TOKENS else "")), ("مفتاح LangSearch", key)]
        ch = "".join(f'<div class="card" style="display:inline-block;min-width:130px;margin:4px"><div style="font-size:20px;font-weight:700">{esc(v)}</div><div class="m">{esc(k)}</div></div>' for k, v in cards)
        layers = [(r[0], r[1], f"{r[2] / 1000:.1f}s", r[3]) for r in res[1]]
        last = [(r[0], r[1], r[2], r[3], r[4], f"{r[5] / 1000:.1f}s", r[6]) for r in res[2]]
        return ("<h2>البحث (LangSearch)</h2>" + ch + "<h2>الطبقات (7 أيام)</h2>" + tbl(["الطبقة", "العدد", "الزمن", "بدون نتائج"], layers) +
                "<h2>آخر عمليات البحث</h2>" + tbl(["الوقت (UTC)", "الاستعلام", "الفلتر", "الطبقة", "نتائج", "الزمن", "خطأ"], last) +
                '<div style="margin-top:8px"><a href="/admin/search">تجربة بحث</a></div>')
    except Exception as e:
        return f"<h2>البحث</h2><div class='m'>غير متاح: {esc(str(e)[:120])}</div>"


@router.api_route("/admin/search", methods=["GET"], response_class=HTMLResponse)
async def admin_search(req: Request):
    if not _ok(req):
        return _deny()
    q = (req.query_params.get("q") or "").strip()[:300]
    prev = (req.query_params.get("prev") or "").strip()[:300]
    out = ""
    if q:
        msgs = ([{"role": "user", "content": prev}, {"role": "assistant", "content": "..."}] if prev else []) + [{"role": "user", "content": q}]
        trace = {}
        t0 = time.time()
        try:
            r = await run_in_threadpool(search.lookup2, msgs, "admin-test", trace)
        except Exception as e:
            r = None
            out += f"<p class=r>خطأ: {esc(type(e).__name__)} {esc(str(e)[:150])}</p>"
        pl = trace.get("planner")
        out += "<div class=card><b>المخطِّط</b><pre style='white-space:pre-wrap;direction:ltr'>" + esc(json.dumps(pl, ensure_ascii=False, indent=1) if pl else "غير متاح (استُخدمت القواعد البسيطة)") + "</pre>"
        out += f"<div class=m>القرار: {esc(trace.get('decision', 'بحث'))} · الاستعلام: {esc(trace.get('query', ''))} · الفلتر: {esc(trace.get('freshness', ''))} · الطبقة: {esc(trace.get('layer', ''))} · {trace.get('ms', int((time.time() - t0) * 1000)) / 1000:.1f}s {esc(trace.get('err', ''))}</div></div>"
        for it in trace.get("results", []) or []:
            out += (f"<div class=card><a href='{esc(it.get('url'))}' target=_blank>{esc(it.get('title'))}</a> <span class=m>{esc(it.get('date'))}</span>"
                    f"<div class=m style='color:#dde'>{esc((it.get('text') or '')[:350])}</div></div>")
        for im in trace.get("images", []) or []:
            out += f"<div class=card><img src='{esc(im.get('url'))}' style='max-width:240px;border-radius:10px'><div class=m>{esc(im.get('title'))} — {esc(im.get('credit'))}</div></div>"
        if r and r.get("ctx"):
            out += "<h2>ما يصل إلى الذكاء الاصطناعي</h2><pre style='white-space:pre-wrap;font-size:12px'>" + esc(r["ctx"]) + "</pre>"
    return HTMLResponse(f"<!doctype html><html dir=rtl lang=ar><head>{STYLE}<title>تجربة بحث</title></head><body>"
                        f"<h1>تجربة بحث</h1><div class=m><a href='/admin'>← الإحصائيات</a> · يمر السؤال بنفس مسار زين (المخطِّط ثم الطبقات).</div>"
                        f"<form class=card><label>السؤال</label><input name=q style='width:100%' value=\"{esc(q)}\">"
                        f"<label>الرسالة السابقة (اختياري، لتجربة المتابعة)</label><input name=prev style='width:100%' value=\"{esc(prev)}\"><br><br><button>ابحث</button></form>{out}</body></html>")


# ------------------------------------------------------------------ /admin/ai : limits
FIELDS = [("enabled", "تفعيل توليد الصور", "bool"), ("edit_enabled", "تفعيل تعديل الصور", "bool"),
          ("public", "متاح للمستخدمين (شغّله بعد نزول تحديث التطبيق)", "bool"),
          ("per_user_daily", "عمليات يومية لكل جهاز", "int"), ("per_ip_daily", "عمليات يومية لكل شبكة (IP)", "int"),
          ("daily_budget", "سقف Neuron اليومي العام", "int"), ("default_size", "الحجم الافتراضي (الضلع الأطول: 512/768/1024)", "int")]


@router.api_route("/admin/ai", methods=["GET", "POST"], response_class=HTMLResponse)
async def admin_ai(req: Request):
    if not _ok(req):
        return _deny()
    msg = ""
    key = imggen.KEY
    if req.method == "POST":
        form = parse_qs((await req.body()).decode("utf-8", "replace"))
        new = {}
        for k, _, t in FIELDS:
            if t == "bool":
                new[k] = 1 if form.get(k, ["0"])[0] in ("1", "on") else 0
            else:
                try:
                    v = int(form.get(k, [""])[0])
                    new[k] = max(0, min(v, 1_000_000))
                except Exception:
                    pass
        if new.get("default_size") not in (None, 512, 768, 1024) and "default_size" in new:
            new["default_size"] = min((512, 768, 1024), key=lambda s: abs(s - new["default_size"]))
        try:
            await run_in_threadpool(aiquota.save_limits, key, new)
            msg = "تم الحفظ."
        except Exception as e:
            msg = "لم يُحفظ: " + str(e)[:150]
    L = await run_in_threadpool(aiquota.limits, key)
    rows = ""
    for k, label, t in FIELDS:
        if t == "bool":
            rows += f'<label><input type=checkbox name={k} value=1 {"checked" if L[k] else ""}> {esc(label)}</label>'
        else:
            rows += f'<label>{esc(label)}</label><input name={k} type=number value="{esc(L[k])}">'
    cfg = "جاهز ✓" if imggen.configured() else '<span class="r">ناقص: أضف CF_ACCOUNT_ID و CF_API_TOKEN في Render</span>'
    try:
        usage = await run_in_threadpool(usage_html, key)
    except Exception as e:
        usage = "خطأ: " + esc(str(e)[:150])
    return HTMLResponse(f"<!doctype html><html dir=rtl lang=ar><head>{STYLE}<title>ZenDown — الصور</title></head><body>"
                        f"<h1>إعدادات توليد الصور</h1><div class='m'><a href='/admin'>← الإحصائيات</a> · <a href='/admin/ai/test'>تجربة توليد</a></div>"
                        f"<p class=g>{esc(msg)}</p><div class=m>اتصال Cloudflare: {cfg}</div>"
                        f"<form method=post class=card>{rows}<br><br><button>حفظ</button></form>"
                        f"<div class='m'>تُطبَّق الحدود خلال 20 ثانية. العدّ اليومي يتصفّر 00:00 UTC.</div>{usage}</body></html>")


# ------------------------------------------------------------------ /admin/ai/test : draw from the browser
TEST_JS = """<script>
const f=document.getElementById('file'),h=document.getElementById('img'),pv=document.getElementById('pv');
f.onchange=()=>{const file=f.files[0];if(!file){h.value='';pv.src='';return}
const im=new Image();im.onload=()=>{const m=1024,s=Math.min(1,m/Math.max(im.width,im.height));
const c=document.createElement('canvas');c.width=Math.round(im.width*s);c.height=Math.round(im.height*s);
c.getContext('2d').drawImage(im,0,0,c.width,c.height);const u=c.toDataURL('image/jpeg',0.9);h.value=u.split(',')[1];pv.src=u;pv.style.display='block'};
im.src=URL.createObjectURL(file)}
</script>"""


@router.api_route("/admin/ai/test", methods=["GET", "POST"], response_class=HTMLResponse)
async def admin_ai_test(req: Request):
    if not _ok(req):
        return _deny()
    out = ""
    form = {}
    if req.method == "POST":
        form = {k: v[0] for k, v in parse_qs((await req.body()).decode("utf-8", "replace"), keep_blank_values=True).items()}
        prompt = (form.get("prompt") or "").strip()[:1500]
        aspect = form.get("aspect") if form.get("aspect") in imggen.ASPECTS else "1:1"
        size = int(form.get("size") or 0) if (form.get("size") or "").isdigit() else None
        inputs = []
        if form.get("img"):
            try:
                inputs = [base64.b64decode(form["img"])]
            except Exception:
                inputs = []
        if not prompt:
            out = "<p class=r>اكتب وصفاً.</p>"
        elif not imggen.configured():
            out = "<p class=r>CF_ACCOUNT_ID / CF_API_TOKEN غير مضافين.</p>"
        else:
            # the admin test uses its own identity and skips the user-facing switches, but still books/settles quota like any call
            res, st = await run_in_threadpool(imggen.produce, "admin-test", "admin", prompt, aspect, inputs, size, True)
            if st == 200:
                out = (f'<div class=card><img style="max-width:100%;border-radius:10px" src="data:{esc(res["mime"])};base64,{res["image_b64"]}">'
                       f'<table><tr><th>الحجم</th><th>النوع</th><th>متوقع</th><th>فعلي (مقرّب)</th><th>بديل (مساحة)</th><th>الزمن</th></tr>'
                       f'<tr><td>{res["w"]}x{res["h"]}</td><td>{esc(res["op"])}</td><td>{res["est"]}</td><td>{res["actual"]}</td><td>{res["alt"]}</td><td>{res["ms"] / 1000:.1f}s</td></tr></table>'
                       f'<div class=m>Neuron. الرقم الحقيقي من لوحة Cloudflare (Workers AI → Usage) قارنه بهذي الأرقام.</div></div>')
            else:
                out = f'<p class=r>فشل: {esc(res.get("error"))} {esc(res.get("detail", ""))}</p>'
    sizes = "".join(f'<option value={s} {"selected" if str(s) == form.get("size", "768") else ""}>{s}</option>' for s in (512, 768, 1024))
    asp = "".join(f'<option {"selected" if a == form.get("aspect") else ""}>{a}</option>' for a in imggen.ASPECTS)
    return HTMLResponse(f"<!doctype html><html dir=rtl lang=ar><head>{STYLE}<title>تجربة توليد</title></head><body>"
                        f"<h1>تجربة توليد صورة</h1><div class=m><a href='/admin/ai'>← الإعدادات</a> · الوصف يُرسل كما هو (بدون قارئ زين).</div>"
                        f"<form method=post class=card><label>الوصف (يفضّل بالإنجليزي)</label>"
                        f"<textarea name=prompt style='width:100%;height:90px'>{esc(form.get('prompt', ''))}</textarea>"
                        f"<label>الحجم (الضلع الأطول)</label><select name=size>{sizes}</select>"
                        f"<label>النسبة</label><select name=aspect>{asp}</select>"
                        f"<label>صورة للتعديل (اختياري)</label><input id=file type=file accept='image/*'><input id=img name=img type=hidden>"
                        f"<img id=pv style='display:none;max-width:160px;margin-top:8px;border-radius:8px'><br><br><button>ولّد</button></form>"
                        f"{out}{TEST_JS}</body></html>")


# ------------------------------------------------------------------ speech to text (Whisper): stats + limits page
TR_FIELDS = [("enabled", "تفعيل تفريغ الصوت", "bool"), ("public", "متاح للمستخدمين (يظهر الزر في التطبيق)", "bool"),
             ("per_user_daily", "عمليات يومية لكل جهاز", "int"), ("per_ip_daily", "عمليات يومية لكل شبكة (IP)", "int"),
             ("daily_budget", "سقف الثواني الصوتية اليومي العام", "int"), ("max_minutes", "أطول مقطع (دقائق)", "int")]


def whisper_section() -> str:
    try:
        key = transcribe.KEY
        L = aiquota.limits(key)
        used, n = aiquota.today_used(key)
        d7 = int(time.time() * 1000) - 7 * 86400_000
        res = db.run([
            ("SELECT COUNT(*), COALESCE(SUM(actual),0), COALESCE(AVG(ms),0) FROM ai_log WHERE model=? AND ok=1 AND ts>=?", [key, d7]),
            ("SELECT COUNT(*) FROM ai_log WHERE model=? AND ok=0 AND ts>=?", [key, d7]),
            ("SELECT datetime(ts/1000,'unixepoch'), err FROM ai_log WHERE model=? AND ok=0 ORDER BY id DESC LIMIT 5", [key]),
        ])
        c7, secs7, avg = res[0][0]
        cards = [("استهلاك اليوم (ثانية)", f"{int(used)} / {L['daily_budget']}"), ("عمليات اليوم", n), ("عمليات (7 أيام)", c7),
                 ("دقائق صوت (7 أيام)", int(secs7 / 60)), ("متوسط الزمن", f"{(avg or 0) / 1000:.1f}s"), ("فشل (7 أيام)", res[1][0][0]),
                 ("متاح للمستخدمين", "نعم" if transcribe.public_on() else "لا"), ("مفتاح Groq", "جاهز ✓" if transcribe.configured() else "ناقص: GROQ_API_KEY")]
        ch = "".join(f'<div class="card" style="display:inline-block;min-width:130px;margin:4px"><div style="font-size:20px;font-weight:700">{esc(v)}</div><div class="m">{esc(k)}</div></div>' for k, v in cards)
        fails = "".join(f"<div class='m'>{esc(r[0])} — {esc(r[1])}</div>" for r in res[2])
        return "<h2>تفريغ الصوت (Whisper)</h2>" + ch + fails + '<div style="margin-top:8px"><a href="/admin/transcribe">إعدادات الحدود</a></div>'
    except Exception as e:
        return f"<h2>تفريغ الصوت</h2><div class='m'>غير متاح: {esc(str(e)[:120])}</div>"


@router.api_route("/admin/transcribe", methods=["GET", "POST"], response_class=HTMLResponse)
async def admin_transcribe(req: Request):
    if not _ok(req):
        return _deny()
    msg = ""
    key = transcribe.KEY
    if req.method == "POST":
        form = parse_qs((await req.body()).decode("utf-8", "replace"))
        new = {}
        for k, _, t in TR_FIELDS:
            if t == "bool":
                new[k] = 1 if form.get(k, ["0"])[0] in ("1", "on") else 0
            else:
                try:
                    new[k] = max(0, min(int(form.get(k, [""])[0]), 1_000_000))
                except Exception:
                    pass
        try:
            await run_in_threadpool(aiquota.save_limits, key, new)
            msg = "تم الحفظ."
        except Exception as e:
            msg = "لم يُحفظ: " + str(e)[:150]
    L = await run_in_threadpool(aiquota.limits, key)
    rows = ""
    for k, label, t in TR_FIELDS:
        if t == "bool":
            rows += f'<label><input type=checkbox name={k} value=1 {"checked" if L[k] else ""}> {esc(label)}</label>'
        else:
            rows += f'<label>{esc(label)}</label><input name={k} type=number value="{esc(L[k])}">'
    cfg = "جاهز ✓" if transcribe.configured() else '<span class="r">ناقص: أضف GROQ_API_KEY في Render</span>'
    return HTMLResponse(f"<!doctype html><html dir=rtl lang=ar><head>{STYLE}<title>ZenDown — تفريغ الصوت</title></head><body>"
                        f"<h1>إعدادات تفريغ الصوت</h1><div class='m'><a href='/admin'>← الإحصائيات</a></div>"
                        f"<p class=g>{esc(msg)}</p><div class='m'>اتصال Groq: {cfg}</div>"
                        f"<form method=post class=card>{rows}<br><br><button>حفظ</button></form>"
                        f"<div class='m'>تُطبَّق الحدود خلال 20 ثانية. العدّ اليومي يتصفّر 00:00 UTC. "
                        f"الزر يظهر في التطبيق خلال دقيقة من تفعيل «متاح للمستخدمين».</div></body></html>")


