# ZenDown server API v1 (the app already speaks this; server not built yet)
App finds the server from `server.json` in the PUBLIC releases repo (root, default branch): `{"url":"https://your-service.onrender.com"}`. No file / 404 = app runs without a server.
Auth: `POST /v1/register` returns a per-device token; every other call sends `Authorization: Bearer <token>`. 401 => app re-registers.

- `GET /health` – light ping (for the external pinger).
- `POST /v1/register` body `{iid, ver, os, sdk, api}` -> `{token}`
- `POST /v1/events` body `{iid, api, events:[{e, t(ms), ...}]}` -> 2xx. Batches of <=50 every ~30 s. Events: app_open, link{pf}, link_invalid, dl_start{pf,kind,q,edit}, dl_ok{pf,kind,q,prep_ms,total_ms,mb,reused}, dl_fail{pf,kind,err}, caption{pf,ok}, ai{ok}. Platform names only, never links.
- `POST /v1/chat` body `{messages:[{role:"user|assistant",content}], lang, ver}` -> `{reply}`; 429 = daily limit reached. Persona "Zen" (made by ZenoX), Groq models gpt-oss-120b -> gpt-oss-20b -> qwen fallback per request, key only in server env. A user message may carry a "[app context]" block (failed-download details) – use it to explain the failure.
- `/admin` – password page: active users day/week/month, installs, versions, downloads per platform, success rate/top errors, average prep_ms/total_ms, AI message count.
Rules: API is additive only (never break v1); app ignores unknown fields.

## Added (stats update)
- Events `ping` (heartbeat, not stored: only refreshes last_seen) and `session` (`total_ms` = time spent in the app, sent when the app goes to background).
- `cc` (2-letter country) may be sent in /v1/register and /v1/events bodies; the server also reads `cf-ipcountry` style proxy headers. Only the code is stored (devices.cc), never the IP.
- /admin shows: active now (5/15/60 min), average session time, countries.

## Images (added 2026-12-14) — FLUX.2 klein 4B on Cloudflare Workers AI
Env (Render): `CF_ACCOUNT_ID`, `CF_API_TOKEN` (never in the app). Optional `CF_IMAGE_MODEL` (default `@cf/black-forest-labs/flux-2-klein-4b`).
Limits/switches are edited at `/admin/ai` (stored in kv `ai_limits`): enabled, edit_enabled, **public** (keep 0 until the app update ships), per_user_daily (3), per_ip_daily (10), daily_budget (9000 Neurons), default_size (768). Counting day = UTC.
Test page: `/admin/ai/test` (draws from the browser, shows estimated vs real cost; does not use user limits, still counts in the global budget).

`POST /v1/image` (Bearer token) body `{"text": "...", "mode": "auto"|"image", "lang": "ar", "image_b64": "<jpeg/png base64, optional, <=3.5MB, edit>"}`
Replies (HTTP 200 unless noted):
- `{"kind":"chat"}`  not an image request (or feature not public): the app continues with a normal /v1/chat call.
- `{"kind":"text","text":"..."}`  Zen answers directly (refusal, or "send me the picture to edit").
- `{"kind":"image","image_b64","mime","w","h","prompt","left","limit","op"}`  the picture. `left` = operations left today for this device.
- errors: 403 `disabled`/`edit_disabled` (mode=image while not public), 429 `quota_user` | `quota_ip` | `quota_global` | `slow_down`, 413 `image_too_big`, 400 `bad_image`, 502 `draw_failed`, 503 `ai_unavailable`.
App rule: call it only when the image icon is on (mode `image`) or a keyword prefilter matches (mode `auto`); `/v1/config` has `flags.img` = true only when the feature is public.
Zen's chat prompt says "I can create/edit images" only while `public` is on, otherwise "coming soon".

## Search upgrade (2026-12-15) — LangSearch
Env (Render): `LANGSEARCH_API_KEY` (main web layer). Optional: `LANGSEARCH_DAY_CAP` (400/day), `SEARCH_USER_DAILY` (15 web searches per device/day), `SEARCH_PLANNER=0` (turn the query planner off), `PLANNER_MODELS`, `TAVILY_API_KEY`, `SEARCH_ENABLED=0`. Gemini search is OFF unless `GEMINI_SEARCH=1`.
Flow: gate -> planner (small model: search? clean query, freshness oneDay/oneWeek/oneMonth/oneYear/date/range, entity) -> layers (fresh: LangSearch -> Tavily -> DuckDuckGo -> Wikipedia; stable: Wikipedia -> LangSearch -> ...) -> numbered sources (max 4, 1000 chars each, 4800 total) to the AI.
/v1/chat reply may now also contain `sources: [{n,title,url,date}]` and `images: [{url,title,page,credit}]` (one Wikipedia picture for the main entity). Old app versions ignore both.
Admin: /admin/search?q=... (planner output, layer, results, what the AI receives) and a "البحث" block on /admin (usage, layers, last queries).

