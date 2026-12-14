"""Admin dashboard (read-only, server-rendered HTML, no external libraries)."""
import html
import time
from datetime import datetime, timezone

import aiadmin
import db

DAY = 86400_000


def esc(v):
    return html.escape("" if v is None else str(v))


def table(head, rows, empty="—"):
    if not rows:
        return f'<div class="muted">{empty}</div>'
    h = "".join(f"<th>{esc(x)}</th>" for x in head)
    b = "".join("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table><tr>{h}</tr>{b}</table>"


COUNTRIES = {
    "BH": "البحرين", "SA": "السعودية", "AE": "الإمارات", "KW": "الكويت", "QA": "قطر", "OM": "عُمان", "YE": "اليمن",
    "IQ": "العراق", "SY": "سوريا", "JO": "الأردن", "LB": "لبنان", "PS": "فلسطين", "EG": "مصر", "SD": "السودان",
    "LY": "ليبيا", "TN": "تونس", "DZ": "الجزائر", "MA": "المغرب", "MR": "موريتانيا", "SO": "الصومال",
    "TR": "تركيا", "IR": "إيران", "US": "أمريكا", "GB": "بريطانيا", "DE": "ألمانيا", "FR": "فرنسا", "ES": "إسبانيا",
    "IT": "إيطاليا", "NL": "هولندا", "SE": "السويد", "CA": "كندا", "AU": "أستراليا", "IN": "الهند", "PK": "باكستان",
    "ID": "إندونيسيا", "MY": "ماليزيا", "RU": "روسيا", "UA": "أوكرانيا", "BR": "البرازيل", "NG": "نيجيريا",
}


def country_name(cc):
    return "غير معروف" if not cc else f"{COUNTRIES.get(cc, cc)} ({cc})"


def secs(ms):
    return "—" if ms is None else f"{ms / 1000:.1f}s"


def render() -> str:
    now = int(time.time() * 1000)
    d1, d7, d30 = now - DAY, now - 7 * DAY, now - 30 * DAY
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    day7 = datetime.fromtimestamp(time.time() - 7 * 86400, timezone.utc).strftime("%Y-%m-%d")
    res = db.run([
        ("SELECT COUNT(*) FROM devices", None),                                             # 0
        ("SELECT COUNT(*) FROM devices WHERE last_seen >= ?", [d1]),                        # 1
        ("SELECT COUNT(*) FROM devices WHERE last_seen >= ?", [d7]),                        # 2
        ("SELECT COUNT(*) FROM devices WHERE last_seen >= ?", [d30]),                       # 3
        ("SELECT COUNT(*) FROM devices WHERE first_seen >= ?", [d1]),                       # 4
        ("SELECT COUNT(*) FROM devices WHERE first_seen >= ?", [d7]),                       # 5
        ("SELECT COALESCE(ver,'?'), COUNT(*) FROM devices GROUP BY ver ORDER BY 2 DESC LIMIT 10", None),  # 6
        ("SELECT COALESCE(pf,'other'), SUM(CASE WHEN e='dl_ok' THEN 1 ELSE 0 END), SUM(CASE WHEN e='dl_fail' THEN 1 ELSE 0 END) "
         "FROM events WHERE e IN ('dl_ok','dl_fail') AND ts >= ? GROUP BY pf ORDER BY 2 DESC", [d7]),   # 7
        ("SELECT COALESCE(pf,'other'), COUNT(*), AVG(prep_ms), AVG(total_ms), "
         "AVG(CASE WHEN reused=1 THEN prep_ms END), AVG(CASE WHEN reused=0 THEN prep_ms END) "
         "FROM events WHERE e='dl_ok' AND prep_ms >= 0 AND ts >= ? GROUP BY pf ORDER BY 2 DESC", [d7]),   # 8
        ("SELECT COALESCE(pf,'other'), COALESCE(err,''), COUNT(*) FROM events WHERE e='dl_fail' AND ts >= ? "
         "GROUP BY pf, err ORDER BY 3 DESC LIMIT 15", [d7]),                                  # 9
        ("SELECT COALESCE(SUM(n),0) FROM ai_daily WHERE day = ?", [today]),                 # 10
        ("SELECT COALESCE(SUM(n),0) FROM ai_daily WHERE day >= ?", [day7]),                 # 11
        ("SELECT COUNT(*) FROM events WHERE e='ai' AND ok=0 AND ts >= ?", [d7]),            # 12
        ("SELECT COALESCE(pf,'other'), COUNT(*) FROM events WHERE e='link' AND ts >= ? GROUP BY pf ORDER BY 2 DESC", [d7]),  # 13
        ("SELECT COUNT(*) FROM events WHERE e='link_invalid' AND ts >= ?", [d7]),           # 14
        ("SELECT strftime('%Y-%m-%d', ts/1000, 'unixepoch') d, COUNT(DISTINCT iid) FROM events WHERE ts >= ? GROUP BY d ORDER BY d DESC LIMIT 14", [now - 14 * DAY]),  # 15
        ("SELECT COUNT(*) FROM events WHERE e='dl_ok' AND ts >= ?", [d7]),                  # 16
        ("SELECT COUNT(*) FROM events WHERE e='dl_fail' AND ts >= ?", [d7]),                # 17
        ("SELECT COUNT(*) FROM devices WHERE last_seen >= ?", [now - 5 * 60_000]),          # 18 active now (5 min)
        ("SELECT COUNT(*) FROM devices WHERE last_seen >= ?", [now - 15 * 60_000]),         # 19 (15 min)
        ("SELECT COUNT(*) FROM devices WHERE last_seen >= ?", [now - 60 * 60_000]),         # 20 (1 hour)
        ("SELECT COUNT(*), AVG(total_ms), MAX(total_ms) FROM events WHERE e='session' AND total_ms > 0 AND ts >= ?", [d7]),   # 21
        ("SELECT COUNT(DISTINCT iid) FROM events WHERE e='session' AND ts >= ?", [d7]),     # 22
        ("SELECT cc, COUNT(*), SUM(CASE WHEN last_seen >= ? THEN 1 ELSE 0 END) FROM devices GROUP BY cc ORDER BY 2 DESC LIMIT 25", [d7]),  # 23
        ("SELECT COALESCE(SUM(CASE WHEN ok=1 THEN 1 ELSE 0 END),0), COALESCE(SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END),0) FROM events WHERE e='feedback' AND ts >= ?", [d7]),  # 24 thumbs up / down
    ])
    g = lambda i: res[i][0][0] if res[i] else 0
    ok7, fail7 = g(16), g(17)
    rate = f"{100 * ok7 / (ok7 + fail7):.0f}%" if ok7 + fail7 else "—"
    sess = res[21][0] if res[21] else [0, None, None]
    n_sess, avg_ms, max_ms = sess[0] or 0, sess[1], sess[2]
    users_sess = g(22)

    def mins(ms):
        if not ms:
            return "—"
        s_ = int(ms / 1000)
        return f"{s_ // 60}د {s_ % 60}ث" if s_ >= 60 else f"{s_}ث"

    avg_per_user = ""
    if n_sess and users_sess:
        avg_per_user = f"{n_sess / users_sess:.1f}"
    total_dev = g(0) or 1
    countries = [(country_name(r[0]), r[1], f"{100 * r[1] / total_dev:.0f}%", r[2] or 0) for r in res[23]]
    cards = [("نشطون الآن (5 د)", g(18)), ("نشطون (15 د)", g(19)), ("نشطون (ساعة)", g(20)),
             ("متوسط مدة الجلسة (7 أيام)", mins(avg_ms)), ("المثبّتون", g(0)), ("نشطون اليوم", g(1)), ("نشطون 7 أيام", g(2)), ("نشطون 30 يوم", g(3)),
             ("تثبيتات جديدة (24س)", g(4)), ("تثبيتات جديدة (7 أيام)", g(5)),
             ("تحميلات ناجحة (7 أيام)", ok7), ("نسبة النجاح (7 أيام)", rate),
             ("رسائل زين اليوم", g(10)), ("رسائل زين (7 أيام)", g(11)), ("فشل زين (7 أيام)", g(12)), ("تقييم زين 👍 (7 أيام)", (res[24][0][0] if res[24] else 0)), ("تقييم زين 👎 (7 أيام)", (res[24][0][1] if res[24] else 0)), ("روابط غير مدعومة (7 أيام)", g(14))]
    cards_html = "".join(f'<div class="card"><div class="n">{esc(v)}</div><div class="l">{esc(k)}</div></div>' for k, v in cards)

    dl = [(r[0], r[1], r[2], f"{100 * r[1] / (r[1] + r[2]):.0f}%" if r[1] + r[2] else "—") for r in res[7]]
    tm = [(r[0], r[1], secs(r[2]), secs(r[3]), secs(r[4]), secs(r[5])) for r in res[8]]
    errs = [(r[0], r[1], r[2]) for r in res[9]]
    dau = res[15]
    mx = max([r[1] for r in dau] or [1])
    bars = "".join(f'<div class="bar"><span>{esc(r[0])}</span><i style="width:{int(220 * r[1] / mx)}px"></i><b>{r[1]}</b></div>' for r in dau)
    return f"""<!doctype html><html dir="rtl" lang="ar"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ZenDown — لوحة الإحصائيات</title><style>
body{{background:#05080F;color:#fff;font-family:system-ui,'Noto Sans Arabic',sans-serif;margin:0;padding:16px;max-width:900px;margin:auto}}
h1{{font-size:22px}}h2{{font-size:16px;margin:26px 0 8px;color:#2F8CFF}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}}
.card{{background:#111B2E;border-radius:14px;padding:14px}}.n{{font-size:26px;font-weight:700}}.l{{font-size:12px;color:#b4bdcc;margin-top:4px}}
table{{width:100%;border-collapse:collapse;background:#0A1120;border-radius:12px;overflow:hidden;font-size:13px}}
th,td{{padding:8px 10px;text-align:right;border-bottom:1px solid #1D2B45}}th{{color:#b4bdcc;font-weight:500}}
.muted{{color:#b4bdcc;font-size:13px}}.bar{{display:flex;align-items:center;gap:10px;font-size:12px;margin:4px 0;direction:ltr}}
.bar span{{width:84px;color:#b4bdcc}}.bar i{{display:block;height:10px;background:#2F8CFF;border-radius:5px}}
</style></head><body><h1>ZenDown — لوحة الإحصائيات</h1>
<div class="muted">البيانات مجهولة: أسماء المنصات فقط، بدون روابط أو أسماء مستخدمين. التحديث: أعد فتح الصفحة.</div>
<h2>نظرة عامة</h2><div class="grid">{cards_html}</div>
<div class="muted" style="margin-top:8px">"نشطون الآن" يعتمد على آخر اتصال من التطبيق بالسيرفر، وتزيد دقته بعد تحديث التطبيق (نبضات الحضور).</div>
<h2>الوقت داخل التطبيق (7 أيام)</h2>{table(["المقياس","القيمة"], [["متوسط مدة الجلسة", mins(avg_ms)], ["أطول جلسة", mins(max_ms)], ["عدد الجلسات", n_sess], ["متوسط الجلسات لكل مستخدم", avg_per_user or "—"]], empty="لا بيانات بعد")}
{'' if n_sess else '<div class="muted">لا توجد بيانات جلسات بعد: تظهر بعد تحديث التطبيق القادم.</div>'}
<h2>بلدان المستخدمين</h2>{table(["البلد","الأجهزة","من الكل","نشطون (7 أيام)"], countries)}
<div class="muted">يُحفظ رمز الدولة فقط (بدون عنوان IP). "غير معروف" = أجهزة لم يصلنا لها بلد بعد.</div>
<h2>المستخدمون النشطون يومياً (آخر 14 يوم)</h2>{bars or '<div class="muted">—</div>'}
<h2>التحميلات لكل منصة (7 أيام)</h2>{table(["المنصة","نجح","فشل","النجاح"], dl)}
<h2>متوسط أزمنة المعالجة (7 أيام)</h2>{table(["المنصة","العدد","المعالجة قبل البدء","الزمن الكلي","معالجة (نتيجة مُعاد استخدامها)","معالجة (بدون)"], tm)}
<h2>أكثر الأخطاء (7 أيام)</h2>{table(["المنصة","الخطأ","العدد"], errs)}
<h2>الروابط الملصوقة لكل منصة (7 أيام)</h2>{table(["المنصة","العدد"], res[13])}
{aiadmin.section_for_admin()}
<h2>إصدارات التطبيق</h2>{table(["الإصدار","الأجهزة"], res[6])}
</body></html>"""


