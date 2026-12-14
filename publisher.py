"""
Auto Publisher v4
Google Drive 01_INBOX -> YouTube + Facebook Reels (+ TikTok hook), tracked in Supabase.
One file in Drive goes to every platform automatically; each platform has its own job,
so a platform is never uploaded twice and a failed platform is retried on its own.
Control panel: dashboard.html (phone). No Telegram.

v3 features
- AI title/description/tags (Gemini), metadata .txt, channel codes, per-channel times
- Smart schedule (Asia/Dhaka), best-time ranking from own stats, daily quota guard
- Approval flow, duplicate detection (Drive md5), ffprobe validation, Shorts detection
- Auto thumbnail (non-Shorts), stats at 24h/48h/7d, flop detection + alt title
- Facebook Reels (optional), token health + alerts, stale-job recovery, dashboard commands

v4.1
- Own thumbnail: MB_name.jpg/.png next to MB_name.mp4 in INBOX -> YouTube (+ Facebook Reels, best effort)
- YouTube 'altered/synthetic content' label (channel setting ai_content, or 'ai_content: yes' in the .txt)
"""
import os, re, sys, json, time, tempfile, subprocess
from datetime import datetime, timezone, timedelta
import requests

# ---------- Secrets / env ----------
SB_URL = os.environ["SUPABASE_URL"].rstrip("/")
SB_KEY = os.environ["SUPABASE_SERVICE_KEY"]
CID = os.environ["GOOGLE_CLIENT_ID"]
CSEC = os.environ["GOOGLE_CLIENT_SECRET"]
DR_RT = os.environ["DRIVE_REFRESH_TOKEN"]
YT_DEFAULT_RT = os.environ.get("YT_REFRESH_TOKEN_1", "")


def _json_env(name):
    try:
        v = json.loads(os.environ.get(name) or "{}")
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


YT_TOKENS = _json_env("YT_TOKENS")        # {"MB": "1//0...", "BB": "..."}
# per-channel secrets: YT_REFRESH_MB, YT_REFRESH_KK ... (override the JSON above)
for _k, _v in os.environ.items():
    _m = re.match(r"^YT_REFRESH_([A-Z]{2,3})$", _k)
    if _m and _v.strip():
        YT_TOKENS[_m.group(1)] = _v.strip()
FB_TOKENS = _json_env("FB_TOKENS")        # {"MB": "<page access token>"}
# per-channel secrets: FB_PAGE_TOKEN_MB, FB_PAGE_TOKEN_KK ... (override the JSON above)
for _k, _v in os.environ.items():
    _m = re.match(r"^FB_PAGE_TOKEN_([A-Z]{2,3})$", _k)
    if _m and _v.strip():
        FB_TOKENS[_m.group(1)] = _v.strip()
TT_TOKENS = _json_env("TT_TOKENS")        # {"MB": "<access token>"}  (filled when the TikTok API is set up)
FB_PAGE_ID = os.environ.get("FB_PAGE_ID", "")
FB_PAGE_TOKEN = os.environ.get("FB_PAGE_TOKEN", "")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
FB_VERSION = os.environ.get("FB_GRAPH_VERSION", "")   # empty = unversioned

AI_CONTENT_ALL = os.environ.get("AI_CONTENT_ALL", "true").lower() != "false"   # YouTube "altered/synthetic content" label on every video
SCAN = os.environ.get("SCAN", "").lower() == "true"       # dashboard "scan": only check INBOX, upload nothing
BURST = os.environ.get("BURST", "").lower() == "true"   # dashboard "run all now": ignore per-run cap
MAX_ATTEMPTS = 3
MIN_AGE_MIN = 5              # file must be unchanged this long before we touch it
STALE_RUNNING_HOURS = 2
SHORTS_MAX_SEC = 180
REELS_MAX_SEC = 90
MAINTENANCE_EVERY_MIN = 55   # stats / token checks run at most this often

DRIVE = "https://www.googleapis.com/drive/v3"
YT_API = "https://www.googleapis.com/youtube/v3"
DHAKA = timezone(timedelta(hours=6))
VIDEO_EXT = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v")
IMG_EXT = (".jpg", ".jpeg", ".png")
YT_THUMB_MAX = 2 * 1024 * 1024   # YouTube thumbnail limit
CHECKPOINTS = [("24h", 24, 6), ("48h", 48, 6), ("7d", 168, 24)]  # name, hours, grace hours


def _list(v):
    if isinstance(v, str):
        v = v.split(",")
    return [str(x).strip() for x in (v or []) if str(x).strip()]


# Channel name written after '||' in the title (English). Wins over the name saved in the dashboard.
# Edit here, or set env CHANNEL_NAMES='{"MB":"motobuzz"}'.
CHANNEL_NAMES = {"MB": "motobuzz", "KK": "KRISHI KOLPO", "BB": "Biggan Bee",
                 "OC": "ODRISHYO CHOKH", "TS": "TECHSM360"}
CHANNEL_NAMES.update({k: str(v) for k, v in _json_env("CHANNEL_NAMES").items()})

# FALLBACK hashtags per channel code, used only when the AI gave no keywords for a video (max 2 used).
# Normally the 1-2 extra title hashtags come from the AI keywords (first two tags).
CHANNEL_HASHTAGS = {"BB": ["science"], "KK": ["agriculture", "farming"], "MB": [], "OC": [], "TS": []}
CHANNEL_HASHTAGS.update(_json_env("CHANNEL_HASHTAGS"))

# Defaults (env), overridden by ap_settings rows (editable from dashboard)
DEFAULTS = {
    "paused": False,
    "privacy": os.environ.get("YT_PRIVACY", "private"),
    "publish_mode": os.environ.get("PUBLISH_MODE", "now"),
    "default_times": _list(os.environ.get("DEFAULT_TIMES", "19:00,21:00")),
    "daily_limit": int(os.environ.get("DAILY_LIMIT", "6")),
    "max_per_run": int(os.environ.get("MAX_PER_RUN", "1")),
    "require_approval": os.environ.get("REQUIRE_APPROVAL", "false").lower() == "true",
    "ai_enabled": True,
    "best_time": True,
    "auto_retitle": False,
    "flop_views": 50,
    "fb_enabled": True,
    "tiktok_enabled": False,
    "auto_upload": False,          # dashboard switch: scheduled (cron) runs only upload when this is ON
}
CFG = dict(DEFAULTS)
CTX = {"channels": {}, "hour_avg": {}, "samples": 0, "folders": {}, "health": {}}


class AuthError(Exception):
    """Token/permission problem: not the video's fault, stop the run."""


class QuotaError(Exception):
    """YouTube quota exhausted: try again later."""


class Transient(Exception):
    """Temporary problem (5xx, network): retry later."""


class StopRun(Exception):
    pass


# ---------- Supabase ----------
def sb(method, path, prefer="return=representation", **kw):
    h = {"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}",
         "Content-Type": "application/json", "Prefer": prefer}
    r = requests.request(method, f"{SB_URL}/rest/v1/{path}", headers=h, timeout=60, **kw)
    if r.status_code >= 300:
        raise RuntimeError(f"Supabase {r.status_code}: {r.text[:300]}")
    return r.json() if r.text else []


def sb_retry(method, path, tries=3, **kw):
    last = None
    for _ in range(tries):
        try:
            return sb(method, path, **kw)
        except Exception as e:  # noqa
            last = e
    raise last


def now_utc():
    return datetime.now(timezone.utc)


def parse_iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def set_setting(key, value):
    sb("POST", "ap_settings?on_conflict=key", prefer="resolution=merge-duplicates,return=minimal",
       json={"key": key, "value": value, "updated_at": now_utc().isoformat()})


def get_setting(key):
    rows = sb("GET", "ap_settings", params={"key": f"eq.{key}", "select": "value"})
    return rows[0]["value"] if rows else None


def coerce(key, val):
    d = DEFAULTS[key]
    try:
        if isinstance(d, bool):
            return val if isinstance(val, bool) else str(val).lower() in ("true", "1", "yes")
        if isinstance(d, int):
            return int(val)
        if isinstance(d, list):
            return _list(val)
        return str(val)
    except (ValueError, TypeError):
        return d


def load_settings():
    CFG.update(DEFAULTS)
    for r in sb("GET", "ap_settings", params={"select": "key,value"}):
        if r["key"] in DEFAULTS and r["value"] is not None:
            CFG[r["key"]] = coerce(r["key"], r["value"])


def log(job_id, level, msg):
    print(f"[{level}] {msg}")
    try:
        sb("POST", "ap_publish_logs", json={"job_id": job_id, "level": level, "message": msg[:1000]})
    except Exception as e:  # noqa
        print("log failed:", e)


def alert(level, msg, dedupe_hours=0):
    """Shown on the phone dashboard (replaces Telegram)."""
    print(f"[ALERT {level}] {msg}")
    try:
        if dedupe_hours:
            since = (now_utc() - timedelta(hours=dedupe_hours)).isoformat()
            dup = sb("GET", "ap_alerts", params={"message": f"eq.{msg[:1000]}",
                                                 "created_at": f"gte.{since}", "select": "id", "limit": 1})
            if dup:
                return
        sb("POST", "ap_alerts", json={"level": level, "message": msg[:1000]})
    except Exception as e:  # noqa
        print("alert failed:", e)


# ---------- Google ----------
_tok_cache = {}


def token(refresh_token):
    c = _tok_cache.get(refresh_token)
    if c and c[1] > now_utc() + timedelta(seconds=120):
        return c[0]
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": CID, "client_secret": CSEC,
        "refresh_token": refresh_token, "grant_type": "refresh_token"}, timeout=60)
    if r.status_code != 200:
        body = r.text[:200]
        if "invalid_grant" in body or r.status_code in (400, 401):
            raise AuthError(f"Google token invalid/expired ({r.status_code})")
        raise Transient(f"Google token {r.status_code}")
    j = r.json()
    _tok_cache[refresh_token] = (j["access_token"], now_utc() + timedelta(seconds=int(j.get("expires_in", 3000))))
    return j["access_token"]


def dr():
    return token(DR_RT)


def auth(tok):
    return {"Authorization": f"Bearer {tok}"}


def find_folder(tok, name):
    q = f"name='{name}' and mimeType='application/vnd.google-apps.folder' and trashed=false"
    r = requests.get(f"{DRIVE}/files", headers=auth(tok), params={"q": q, "fields": "files(id,name)"}, timeout=60)
    r.raise_for_status()
    files = r.json().get("files", [])
    if not files:
        raise RuntimeError(f"Drive folder not found: {name}")
    return files[0]["id"]


def list_folder(tok, folder_id):
    out, page = [], None
    while True:
        params = {"q": f"'{folder_id}' in parents and trashed=false", "orderBy": "createdTime", "pageSize": 100,
                  "fields": "nextPageToken,files(id,name,size,mimeType,modifiedTime,md5Checksum)"}
        if page:
            params["pageToken"] = page
        r = requests.get(f"{DRIVE}/files", headers=auth(tok), params=params, timeout=60)
        r.raise_for_status()
        j = r.json()
        out += j.get("files", [])
        page = j.get("nextPageToken")
        if not page:
            return out


def is_video(f):
    return f.get("mimeType", "").startswith("video/") or f["name"].lower().endswith(VIDEO_EXT)


def is_image(f):
    return f.get("mimeType", "").startswith("image/") or f["name"].lower().endswith(IMG_EXT)


def move(fid, src, dst):
    r = requests.patch(f"{DRIVE}/files/{fid}", headers=auth(dr()),
                       params={"addParents": dst, "removeParents": src, "fields": "id"}, timeout=60)
    r.raise_for_status()


def move_to(fid, dst):
    """Move wherever the file currently is."""
    r = requests.get(f"{DRIVE}/files/{fid}", headers=auth(dr()), params={"fields": "parents"}, timeout=60)
    r.raise_for_status()
    parents = ",".join(r.json().get("parents", []))
    r = requests.patch(f"{DRIVE}/files/{fid}", headers=auth(dr()),
                       params={"addParents": dst, "removeParents": parents, "fields": "id"}, timeout=60)
    r.raise_for_status()


def download(tok, fid, path):
    with requests.get(f"{DRIVE}/files/{fid}", headers=auth(tok), params={"alt": "media"},
                      stream=True, timeout=120) as r:
        r.raise_for_status()
        with open(path, "wb") as f:
            for chunk in r.iter_content(1024 * 1024):
                f.write(chunk)


def get_text(tok, fid):
    r = requests.get(f"{DRIVE}/files/{fid}", headers=auth(tok), params={"alt": "media"}, timeout=60)
    r.raise_for_status()
    return r.content.decode("utf-8", errors="replace")


def prep_cover(tok, fid, out):
    """Download the cover image from Drive; save it as JPEG, at most 1280 px wide and under 2 MB."""
    src = out + ".src"
    try:
        download(tok, fid, src)
        for q in (3, 6, 10, 15, 22, 31):          # lower quality until it fits
            if os.path.exists(out):
                os.remove(out)
            try:
                subprocess.run(["ffmpeg", "-y", "-i", src, "-frames:v", "1",
                                "-vf", "scale='min(1280,iw)':-2", "-q:v", str(q), out],
                               capture_output=True, timeout=120)
            except (FileNotFoundError, subprocess.TimeoutExpired):
                return False
            if os.path.exists(out) and 0 < os.path.getsize(out) <= YT_THUMB_MAX:
                return True
        return False
    finally:
        if os.path.exists(src):
            os.remove(src)


def get_cover(st):
    """Prepared cover JPEG path for this video (made once, cached in st), or None."""
    if st.get("cover") is None and st.get("cover_file") and not st.get("cover_tried"):
        st["cover_tried"] = True
        out = os.path.join(tempfile.gettempdir(), "cover.jpg")
        try:
            if prep_cover(dr(), st["cover_file"]["id"], out):
                st["cover"] = out
        except Exception as e:  # noqa
            print("cover prepare failed:", e)
    return st.get("cover")


# ---------- YouTube ----------
def check_yt(r, ok=(200, 201)):
    if r.status_code in ok:
        return
    t = r.text
    if r.status_code == 403 and "quotaExceeded" in t:
        raise QuotaError("YouTube quota exhausted")
    if "uploadLimitExceeded" in t:
        raise QuotaError("YouTube upload limit reached")
    if r.status_code == 401:
        raise AuthError("YouTube authorization invalid (401)")
    if r.status_code == 403 and "insufficient" in t.lower():
        raise RuntimeError("token lacks required YouTube scope")
    if r.status_code >= 500 or r.status_code == 429:
        raise Transient(f"YouTube {r.status_code}")
    raise RuntimeError(f"YouTube {r.status_code}: {t[:300]}")


YT_FLAGS = {}


def yt_upload(tok, path, title, desc, tags, privacy, publish_at, synthetic=False):
    snippet = {"title": title, "description": desc, "categoryId": "22"}
    if tags:
        snippet["tags"] = tags
    status = {"privacyStatus": privacy, "selfDeclaredMadeForKids": False}
    if publish_at:
        status["privacyStatus"] = "private"  # required for publishAt
        status["publishAt"] = publish_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if synthetic:
        status["containsSyntheticMedia"] = True      # "altered or synthetic content" label
    size = os.path.getsize(path)
    init_url = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"
    hdr = {**auth(tok), "Content-Type": "application/json; charset=UTF-8",
           "X-Upload-Content-Length": str(size), "X-Upload-Content-Type": "video/*"}
    r = requests.post(init_url, headers=hdr, data=json.dumps({"snippet": snippet, "status": status}), timeout=60)
    if r.status_code == 400 and synthetic:
        print("YouTube refused the upload with the AI label; retrying without it:", r.text[:200])
        YT_FLAGS["label_dropped"] = True
        status.pop("containsSyntheticMedia", None)
        r = requests.post(init_url, headers=hdr, data=json.dumps({"snippet": snippet, "status": status}), timeout=60)
    check_yt(r, ok=(200,))
    url = r.headers["Location"]
    with open(path, "rb") as f:
        r2 = requests.put(url, data=f, headers={"Content-Length": str(size), "Content-Type": "video/*"},
                          timeout=3600)
    check_yt(r2)
    return r2.json()["id"]


def yt_set_thumb(tok, yt_id, img_path):
    with open(img_path, "rb") as f:
        data = f.read()
    mime = "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
    last = None
    for attempt in range(3):                 # a just-uploaded video can refuse the cover for a few seconds
        r = requests.post(
            f"https://www.googleapis.com/upload/youtube/v3/thumbnails/set?videoId={yt_id}&uploadType=media",
            headers={**auth(tok), "Content-Type": mime}, data=data, timeout=120)
        try:
            check_yt(r)
            return
        except (AuthError, QuotaError):
            raise
        except Exception as e:  # noqa
            last = e
            if attempt < 2:
                time.sleep(10 * (attempt + 1))
    raise last


def yt_set_title(tok, yt_id, new_title):
    r = requests.get(f"{YT_API}/videos", headers=auth(tok), params={"part": "snippet", "id": yt_id}, timeout=60)
    check_yt(r)
    items = r.json().get("items", [])
    if not items:
        raise RuntimeError("video not found on YouTube")
    sn = items[0]["snippet"]
    if "#shorts" in (sn.get("title") or "").lower():
        new_title = with_shorts_title(new_title)
    body = {"id": yt_id, "snippet": {"title": new_title[:100], "description": sn.get("description", ""),
                                     "categoryId": sn.get("categoryId", "22")}}
    if sn.get("tags"):
        body["snippet"]["tags"] = sn["tags"]
    r = requests.put(f"{YT_API}/videos?part=snippet", headers={**auth(tok), "Content-Type": "application/json"},
                     data=json.dumps(body), timeout=60)
    check_yt(r)


def yt_stats(tok, ids):
    out = {}
    for i in range(0, len(ids), 50):
        chunk = ids[i:i + 50]
        r = requests.get(f"{YT_API}/videos", headers=auth(tok),
                         params={"part": "statistics", "id": ",".join(chunk)}, timeout=60)
        check_yt(r)
        for it in r.json().get("items", []):
            s = it.get("statistics", {})
            out[it["id"]] = (int(s.get("viewCount", 0)), int(s.get("likeCount", 0)), int(s.get("commentCount", 0)))
    return out


def yt_rt_for(code):
    rt = YT_DEFAULT_RT if code in (None, "DEFAULT") else YT_TOKENS.get(code)
    if not rt:
        raise RuntimeError(f"no YouTube token set for channel '{code}' (YT_TOKENS)")
    return rt


# ---------- Facebook Reels (optional, needs Page access token) ----------
_FB_ME = {}


def fb_me(tok):
    """A Page access token knows its own Page: GET /me returns {id, name}. Cached per token."""
    if tok in _FB_ME:
        return _FB_ME[tok]
    try:
        r = requests.get(f"https://graph.facebook.com/{FB_VERSION + '/' if FB_VERSION else ''}me",
                         params={"fields": "id,name", "access_token": tok}, timeout=30)
        j = r.json()
        if r.status_code == 200 and j.get("id"):
            _FB_ME[tok] = {"id": str(j["id"]), "name": j.get("name", "")}
            return _FB_ME[tok]
    except Exception as e:  # noqa
        print("facebook /me failed:", e)
    return None


def fb_creds(ckey):
    ch = CTX["channels"].get(ckey) or {}
    page = ch.get("fb_page_id") or (FB_PAGE_ID if ckey == "DEFAULT" else "")
    tok = FB_TOKENS.get(ckey) or (FB_PAGE_TOKEN if ckey == "DEFAULT" else "")
    if tok and not page:                 # no Page id saved for the channel: take it from the token
        me = fb_me(tok)
        page = me["id"] if me else ""
    return (page, tok) if page and tok else None


def fb_reel(page_id, tok, path, caption, when, cover=None, warn=print):
    base = f"https://graph.facebook.com/{FB_VERSION + '/' if FB_VERSION else ''}{page_id}/video_reels"
    r = requests.post(base, data={"upload_phase": "start", "access_token": tok}, timeout=60)
    j = r.json()
    if r.status_code != 200 or "video_id" not in j:
        raise RuntimeError(f"Facebook start: {str(j)[:250]}")
    vid, up = j["video_id"], j["upload_url"]
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        r2 = requests.post(up, headers={"Authorization": f"OAuth {tok}", "offset": "0", "file_size": str(size)},
                           data=f, timeout=3600)
    if r2.status_code != 200 or not r2.json().get("success"):
        raise RuntimeError(f"Facebook upload: {r2.text[:250]}")
    data = {"upload_phase": "finish", "video_id": vid, "access_token": tok, "description": caption[:2000]}
    if when:
        data.update(video_state="SCHEDULED", scheduled_publish_time=int(when.timestamp()))
    else:
        data["video_state"] = "PUBLISHED"
    r3 = requests.post(base, data=data, timeout=120)
    if r3.status_code != 200 or not r3.json().get("success", False):
        raise RuntimeError(f"Facebook finish: {r3.text[:250]}")
    if cover:                       # best effort: a refused cover must never fail the Reel
        gv = f"https://graph.facebook.com/{FB_VERSION + '/' if FB_VERSION else ''}"
        err = ""
        for attempt in range(4):
            try:
                if attempt:
                    time.sleep(20)       # Facebook is still processing the Reel: wait, then try again
                with open(cover, "rb") as cf:
                    r4 = requests.post(
                        f"{gv}{vid}/thumbnails",
                        data={"is_preferred": "true", "access_token": tok},
                        files={"source": ("cover.jpg", cf, "image/jpeg")}, timeout=120)
                if r4.status_code == 200 and r4.json().get("success", False):
                    err = ""
                    break
                err = r4.text[:200]
            except Exception as e:  # noqa
                err = str(e)[:200]
        if err:
            warn(f"Facebook কভার বসেনি: {err}")
    return vid


# ---------- AI (Gemini) ----------
AI_FAIL = {}


def gemini_json(prompt):
    if not GEMINI_KEY:
        AI_FAIL["why"] = "GEMINI_API_KEY secret নেই"
        return None
    if not CFG["ai_enabled"]:
        AI_FAIL["why"] = "সেটিংসে AI বন্ধ"
        return None
    models = []
    for m in (GEMINI_MODEL, "gemini-2.5-flash", "gemini-2.0-flash", "gemini-flash-latest"):
        if m and m not in models:
            models.append(m)
    why = []
    for model in models:
        for attempt in range(2):
            try:
                gc = {"responseMimeType": "application/json", "temperature": 0.8, "maxOutputTokens": 4096}
                if "2.5" in model:
                    gc["thinkingConfig"] = {"thinkingBudget": 0}     # thinking tokens can cut the JSON short
                r = requests.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    params={"key": GEMINI_KEY},
                    json={"contents": [{"parts": [{"text": prompt}]}], "generationConfig": gc},
                    timeout=60)
                if r.status_code in (429, 500, 502, 503, 504) and attempt == 0:
                    time.sleep(8)
                    continue
                if r.status_code != 200:
                    why.append(f"{model} HTTP {r.status_code}: {r.text[:100]}")
                    break                                           # next model
                parts = r.json()["candidates"][0]["content"]["parts"]
                txt = "".join(x.get("text", "") for x in parts)
                txt = re.sub(r"^```(?:json)?|```$", "", txt.strip(), flags=re.M).strip()
                j = json.loads(txt)
                if isinstance(j, list) and j and isinstance(j[0], dict):
                    j = j[0]
                if isinstance(j, dict):
                    return j
                why.append(f"{model}: JSON object নয়")
                break
            except Exception as e:  # noqa
                why.append(f"{model} {type(e).__name__}: {str(e)[:80]}")
                if attempt == 0:
                    time.sleep(3)
    AI_FAIL["why"] = " | ".join(why)[:300] or "অজানা কারণ"
    print("AI failed:", AI_FAIL["why"])
    return None


def ai_metadata(filename, topic, tone=""):
    hint = topic or make_title(filename)
    note = f"Channel tone/notes: \"{str(tone)[:200]}\". " if tone else ""
    return gemini_json(
        "You write social-media metadata for a Bengali-language channel. Video topic/file name: "
        f"\"{hint}\". {note}Return ONLY JSON with these keys: "
        "\"title\": catchy title mixing Bengali and English words naturally, max 60 chars, no channel name, "
        "no hashtags, no clickbait lies; "
        "\"description\": detailed YouTube description in Bengali, 4-6 short lines (what the video shows, "
        "why it matters, a short call to like/subscribe), NO hashtags; "
        "\"tags\": array of EXACTLY 7 relevant search keywords for this video, no # sign, mix Bengali and English; the FIRST TWO must be "
        "single words (no spaces) that are the most relevant to the title and popular as hashtags "
        "(never 'shorts' or 'reels'); "
        "\"fb_caption\": caption for Facebook Reels and TikTok: ONE strong Bengali hook line, optionally one more "
        "short line, then 4-5 relevant hashtags (mix Bengali and English, never #shorts), max 300 chars in total, "
        "NOT a copy of the YouTube description.")


def ai_alt_title(title, desc):
    j = gemini_json(
        f"This YouTube video got few views. Current title: \"{title}\". Description: \"{(desc or '')[:300]}\". "
        "Write ONE better alternative title in the same language, max 70 chars, honest and curiosity-driven. "
        "Return ONLY JSON: {\"title\": string}.")
    t = (j or {}).get("title")
    return str(t).strip()[:100] if t else None


# ---------- Metadata, channel, schedule ----------
_CH_RE = re.compile(r"^([A-Z]{2,3})([_\-\s]+)")


def channel_of(filename):
    """'MB_name', 'MB-name' or 'MB name' -> 'MB'. Only the underscore form is trusted blindly;
    the other two need a channel we actually know (so 'ABC news' is not read as channel ABC)."""
    m = _CH_RE.match(filename)
    if not m:
        return None
    code, sep = m.groups()
    if "_" in sep or code in CTX["channels"] or code in YT_TOKENS:
        return code
    return None


def make_title(filename):
    name = os.path.splitext(filename)[0]
    if channel_of(filename):
        name = _CH_RE.sub("", name, count=1)
    name = name.replace("_", " ").replace("<", "").replace(">", "").strip()
    return (name or "Untitled")[:100]


def clean(s, n):
    return (s or "").replace("<", "").replace(">", "").strip()[:n]


def clean_tags(tags):
    out, total = [], 0
    for t in tags:
        t = clean(str(t).lstrip("#"), 40)
        if t and total + len(t) + 1 <= 450 and t not in out:
            out.append(t)
            total += len(t) + 1
    return out


_HT_RE = re.compile(r"#[^\s#]+")


def yt_tags(tags, base_title, ckey, is_short, hi=7):
    """YouTube's tag field: 6-7 relevant tags (AI keywords first; if too few, words from the title,
    then the channel's own tags). Shorts: up to 6 relevant + 'Shorts' = 7."""
    out = []

    def add(t):
        t = clean(str(t).lstrip("#"), 40)
        if t and t.lower() not in ("shorts", "reels") and t.lower() not in [x.lower() for x in out]:
            out.append(t)
    cap = hi - 1 if is_short else hi
    for t in tags:
        add(t)
    if len(out) < cap:
        for w in re.split(r"[\s_|,:;!?.()\-]+", _HT_RE.sub("", (base_title or "").split("||")[0])):
            if len(w) >= 2:
                add(w)
        for h in channel_hashtags(ckey):
            add(h)
        add(CHANNEL_NAMES.get(ckey) or "")
    out = out[:cap]
    if is_short:
        out.append("Shorts")
    return clean_tags(out)


def hashtags_from(tags, n=5):
    out = []
    for t in tags:
        h = "#" + re.sub(r"[\s#]+", "", str(t))
        if len(h) > 1 and h not in out:
            out.append(h)
        if len(out) >= n:
            break
    return out


def trim_hashtags(text, limit=15):
    """YouTube ignores ALL hashtags when a description has more than 15, so drop the extra ones."""
    if len(_HT_RE.findall(text)) <= limit:
        return text
    seen = [0]

    def sub(m):
        seen[0] += 1
        return m.group(0) if seen[0] <= limit else ""
    return re.sub(r"[ \t]{2,}", " ", _HT_RE.sub(sub, text)).strip()


def ensure_hashtags(text, tags, lo=3):
    """Top up to at least `lo` hashtags (taken from tags) on a new last line."""
    have = _HT_RE.findall(text)
    if len(have) >= lo:
        return text
    extra = [h for h in hashtags_from(tags, 8) if h not in have][: lo - len(have)]
    return (text + ("\n" if text else "") + " ".join(extra)).strip() if extra else text


def with_shorts_title(title):
    """Shorts: '#shorts' (lowercase) must be in the title (kept inside YouTube's 100-char limit)."""
    if "#shorts" in title.lower():
        return re.sub(r"#shorts", "#shorts", title, flags=re.I)
    return title[:100 - len(" #shorts")].rstrip() + " #shorts"


def channel_hashtags(ckey):
    ch = CTX["channels"].get(ckey) or {}
    out = []
    for t in _list(ch.get("hashtags") or CHANNEL_HASHTAGS.get(ckey) or []):
        h = "#" + re.sub(r"[\s#]+", "", t)
        if len(h) > 1 and h.lower() not in [x.lower() for x in out]:
            out.append(h)
    return out[:3]


def dedupe_hashtags(text):
    """Keep only the first copy of every hashtag (case-insensitive)."""
    seen = set()

    def sub(m):
        k = m.group(0).lower()
        if k in seen:
            return ""
        seen.add(k)
        return m.group(0)
    out = _HT_RE.sub(sub, text)
    out = re.sub(r"[ \t]{2,}", " ", out)
    return re.sub(r" +\n", "\n", out).strip()


DEFAULT_PLATFORM_TAGS = ["#shorts"]          # YouTube title: only #shorts (Shorts only); #reels belongs to Facebook


def pick_title_tags(tags, n=2):
    """The first n AI keywords that work as hashtags (no #shorts/#reels, no spaces)."""
    skip, out = {"#shorts", "#reels", "#short", "#reel"}, []
    for t in tags:
        h = "#" + re.sub(r"[\s#]+", "", str(t))
        if 1 < len(h) <= 24 and h.lower() not in skip and h.lower() not in [x.lower() for x in out]:
            out.append(h)
        if len(out) >= n:
            break
    return out


def compose_title(base, ckey, is_short, extra_tags=()):
    """'Title || Channel name #shorts #tag1 #tag2' (Shorts) or '... #tag1 #tag2' (long video); max 100 chars, no duplicate hashtags."""
    own = _HT_RE.findall(base)
    text = re.sub(r"\s{2,}", " ", _HT_RE.sub("", base)).strip()
    name = clean(CHANNEL_NAMES.get(ckey) or (CTX["channels"].get(ckey) or {}).get("name") or "", 30)
    if "||" in text:
        name = ""                                  # the title already carries its own '|| name'
    tags = []
    for h in (DEFAULT_PLATFORM_TAGS if is_short else []) + own + list(extra_tags):
        if h.lower() in ("#shorts", "#reels"):
            h = h.lower()
        if h.lower() not in [x.lower() for x in tags]:
            tags.append(h)

    def tail():
        return (" || " + name if name else "") + (" " + " ".join(tags) if tags else "")
    while len(tags) > 2 and len(tail()) > 55:
        tags.pop()
    if name and len(tail()) > 60:
        name = name[:20].rstrip()
    t = tail()
    text = text[:max(100 - len(t), 0)].rstrip() or "Untitled"
    return (text + t)[:100]


def reels_first(text, tags=(), n=5):
    """Facebook Reels caption: the hook text, then one hashtag line: '#reels' + 4-5 relevant hashtags.
    Relevant = hashtags already in the caption first, then the video's keywords. Never #shorts."""
    text = (text or "").strip()
    skip = {"#shorts", "#short", "#reels", "#reel"}
    cand = _HT_RE.findall(text) + ["#" + re.sub(r"[\s#]+", "", str(t)) for t in tags]
    rel = []
    for h in cand:
        if 1 < len(h) <= 30 and h.lower() not in skip and h.lower() not in [x.lower() for x in rel]:
            rel.append(h)
        if len(rel) >= n:
            break
    body = re.sub(r"[ \t]{2,}", " ", _HT_RE.sub("", text))
    body = re.sub(r" *\n", "\n", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return (body + "\n\n" + " ".join(["#reels"] + rel)).strip()


def short_caption(title, tags):
    """Short caption for Facebook Reels / TikTok: title + 3-5 hashtags (not the long YouTube description)."""
    ht = hashtags_from(tags, 5)
    return (title + ("\n\n" + " ".join(ht) if ht else "")).strip()


def parse_meta(text):
    meta, key = {}, None
    for line in text.lstrip("\ufeff").splitlines():
        m = re.match(r"^\s*(title|description|tags|caption|privacy|time|topic|ai_content)\s*[:：]\s*(.*)$", line, re.I)
        if m:
            key = m.group(1).lower()
            meta[key] = m.group(2).strip()
        elif key == "description":
            meta[key] += "\n" + line.rstrip()
    return {k: v.strip() for k, v in meta.items() if v.strip()}


def parse_local(s):
    """'2026-12-10 19:00' (Bangladesh time) -> UTC datetime"""
    for fmt in ("%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M"):
        try:
            return datetime.strptime(s.strip(), fmt).replace(tzinfo=DHAKA).astimezone(timezone.utc)
        except ValueError:
            continue
    raise ValueError(f"bad time format: '{s}' (use: 2026-12-10 19:00)")


def iso_min(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M")


def valid_times(times):
    out = []
    for t in times:
        m = re.match(r"^(\d{1,2}):(\d{2})$", t.strip())
        if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
            out.append(f"{int(m.group(1)):02d}:{m.group(2)}")
    return out


def rank_times(times):
    """Order slot times by average 48h views per publish hour (needs >= 6 samples)."""
    avg, n = CTX["hour_avg"], CTX["samples"]
    if not CFG["best_time"] or n < 6 or not avg:
        return times
    overall = sum(avg.values()) / len(avg)
    return sorted(times, key=lambda t: -avg.get(int(t.split(":")[0]), overall))


def slot_times(ckey):
    ch = CTX["channels"].get(ckey) or {}
    times = valid_times(ch.get("publish_times") or []) or valid_times(CFG["default_times"]) or ["19:00"]
    return rank_times(times)


def next_free_slot(ckey, jid):
    now = now_utc()
    rows = sb("GET", "ap_publish_jobs", params={
        "select": "id,scheduled_at,ap_videos!inner(channel_code)",
        "platform": "eq.youtube",
        "ap_videos.channel_code": f"eq.{ckey}",
        "scheduled_at": f"gte.{now.isoformat()}",
        "status": "in.(pending,running,done)"})
    taken = {iso_min(parse_iso(r["scheduled_at"])) for r in rows if r["id"] != jid and r.get("scheduled_at")}
    base = now.astimezone(DHAKA).date()
    times = slot_times(ckey)
    own = valid_times((CTX["channels"].get(ckey) or {}).get("publish_times") or [])
    log(jid, "info", f"schedule slots for {ckey}: {', '.join(times)} ({'from app' if own else 'DEFAULT - app times not synced'})")
    if not own:
        alert("warn", f"{ckey}: অ্যাপ থেকে শিডিউল সময় আসেনি, ডিফল্ট {', '.join(times)} ধরা হয়েছে (অ্যাপ → পাবলিশ → অ্যাপ মিল → সিঙ্ক)", dedupe_hours=12)
    for d in range(0, 90):
        day = base + timedelta(days=d)
        for t in times:
            hh, mm = map(int, t.split(":"))
            dt = datetime(day.year, day.month, day.day, hh, mm, tzinfo=DHAKA).astimezone(timezone.utc)
            if dt > now + timedelta(minutes=20) and iso_min(dt) not in taken:
                return dt
    raise RuntimeError("no free slot in the next 90 days")


def resolve_publish(meta, video, ckey, jid, existing_sched):
    privacy = (meta.get("privacy") or CFG["privacy"]).lower()
    if privacy not in ("private", "unlisted", "public"):
        privacy = CFG["privacy"] if CFG["privacy"] in ("private", "unlisted", "public") else "private"
    now = now_utc()
    cand = []
    if video.get("want_time"):
        cand.append(parse_iso(video["want_time"]))          # dashboard override first
    if meta.get("time"):
        cand.append(parse_local(meta["time"]))
    if existing_sched:
        cand.append(parse_iso(existing_sched))
    when = next((c for c in cand if c > now + timedelta(minutes=10)), None)
    if when is None and not cand and CFG["publish_mode"] == "schedule":
        when = next_free_slot(ckey, jid)
    if when and when > now + timedelta(minutes=10):
        return "private", when
    return privacy, None


# ---------- Media checks ----------
def probe(path):
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
                            path], capture_output=True, text=True, timeout=180)
    except FileNotFoundError:
        return None
    if p.returncode != 0:
        raise RuntimeError("video file is corrupt or unreadable")
    j = json.loads(p.stdout or "{}")
    streams = j.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not v:
        raise RuntimeError("file has no video stream")
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    rot = 0
    try:
        rot = int(float((v.get("tags") or {}).get("rotate", 0)))
    except (ValueError, TypeError):
        pass
    for sd in v.get("side_data_list") or []:
        if "rotation" in sd:
            rot = int(float(sd["rotation"]))
    if abs(rot) % 180 == 90:
        w, h = h, w
    dur = float((j.get("format") or {}).get("duration") or v.get("duration") or 0)
    if dur <= 0:
        raise RuntimeError("video duration is zero")
    return {"duration": dur, "width": w, "height": h,
            "audio": any(s.get("codec_type") == "audio" for s in streams)}


def make_thumb(path, dur, out):
    try:
        subprocess.run(["ffmpeg", "-y", "-ss", str(max(1.0, dur * 0.3)), "-i", path, "-frames:v", "1",
                        "-vf", "scale=1280:-2", "-q:v", "3", out],
                       capture_output=True, timeout=120)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return os.path.exists(out) and os.path.getsize(out) > 0


# ---------- Maintenance ----------
def load_ctx():
    CTX["channels"] = {c["code"]: c for c in sb("GET", "ap_channels", params={"select": "*"})}
    rows = sb("GET", "ap_stats", params={"select": "publish_hour,views", "checkpoint": "eq.48h", "limit": 500})
    by = {}
    for r in rows:
        if r.get("publish_hour") is not None and r.get("views") is not None:
            by.setdefault(r["publish_hour"], []).append(r["views"])
    CTX["hour_avg"] = {h: sum(v) / len(v) for h, v in by.items()}
    CTX["samples"] = len(rows)


def recover_stale():
    cutoff = (now_utc() - timedelta(hours=STALE_RUNNING_HOURS)).isoformat()
    rows = sb("GET", "ap_publish_jobs", params={
        "select": "id,video_id", "status": "eq.running", "updated_at": f"lt.{cutoff}"})
    for r in rows:
        sb("PATCH", "ap_publish_jobs", params={"id": f"eq.{r['id']}"}, json={
            "status": "failed", "updated_at": now_utc().isoformat(),
            "error": "run stopped midway; check YouTube Studio for a duplicate before retrying"})
        sb("PATCH", "ap_videos", params={"id": f"eq.{r['video_id']}"}, json={"status": "failed"})
        alert("warn", "একটি কাজ আটকে ছিল, ব্যর্থ চিহ্নিত করা হয়েছে। রিট্রাইয়ের আগে YouTube Studio-তে ডুপ্লিকেট আছে কিনা দেখুন।")


def recent_done_count():
    since = (now_utc() - timedelta(hours=24)).isoformat()
    rows = sb("GET", "ap_publish_jobs", params={
        "select": "id", "platform": "eq.youtube", "status": "eq.done", "updated_at": f"gte.{since}"})
    return len(rows)


def scope_caps(scopes):
    short = {s.rsplit("/", 1)[-1] for s in scopes}
    full = bool(short & {"youtube", "youtube.force-ssl"})
    return {"read": full or "youtube.readonly" in short, "write": full}


def check_tokens():
    health = {}
    items = [("DRIVE", DR_RT)]
    if YT_DEFAULT_RT:
        items.append(("DEFAULT", YT_DEFAULT_RT))
    items += [(k, v) for k, v in YT_TOKENS.items() if v]
    for key, rt in items:
        try:
            at = token(rt)
            info = requests.get("https://oauth2.googleapis.com/tokeninfo", params={"access_token": at},
                                timeout=30).json()
            scopes = (info.get("scope") or "").split()
            health[key] = {"ok": True, **scope_caps(scopes), "scopes": [s.rsplit("/", 1)[-1] for s in scopes]}
        except AuthError:
            health[key] = {"ok": False, "read": False, "write": False, "scopes": []}
            alert("error", f"টোকেন অচল: {key}। নতুন Refresh token নিতে হবে।", dedupe_hours=12)
        except Exception as e:  # noqa
            health[key] = {"ok": None, "read": False, "write": False, "scopes": [], "err": str(e)[:100]}
    for key, tok in FB_TOKENS.items():
        if not tok:
            continue
        me = fb_me(tok)
        if me:
            health[f"FB:{key}"] = {"ok": True, "read": True, "write": True, "scopes": [], "page": me["name"]}
        else:
            health[f"FB:{key}"] = {"ok": False, "read": False, "write": False, "scopes": []}
            alert("error", f"Facebook টোকেন অচল: {key}। নতুন Page টোকেন লাগবে।", dedupe_hours=12)
    CTX["health"] = health
    set_setting("token_health", {"at": now_utc().isoformat(), "items": health})


def collect_stats():
    rows = sb("GET", "ap_publish_jobs", params={
        "select": "video_id,external_id,scheduled_at,updated_at,ap_videos!inner(id,title,channel_code,alt_title)",
        "platform": "eq.youtube", "status": "eq.done", "external_id": "not.is.null",
        "order": "updated_at.desc", "limit": 100})
    have = {(r["video_id"], r["checkpoint"]) for r in
            sb("GET", "ap_stats", params={"select": "video_id,checkpoint", "limit": 1000})}
    now = now_utc()
    due = {}
    for r in rows:
        pub = parse_iso(r["scheduled_at"] or r["updated_at"])
        for name, hrs, grace in CHECKPOINTS:
            t = pub + timedelta(hours=hrs)
            if now >= t and now - t <= timedelta(hours=grace) and (r["video_id"], name) not in have:
                code = r["ap_videos"].get("channel_code") or "DEFAULT"
                due.setdefault(code, []).append((r, name, pub))
    for code, items in due.items():
        if CTX["health"].get(code, {}).get("read") is False:
            continue                                     # token has no read scope: skip quietly
        try:
            tok = token(yt_rt_for(code))
            stats = yt_stats(tok, list({i[0]["external_id"] for i in items}))
        except Exception as e:  # noqa
            print("stats skipped:", code, e)
            continue
        for r, name, pub in items:
            s = stats.get(r["external_id"])
            if not s:
                continue
            sb("POST", "ap_stats?on_conflict=video_id,checkpoint",
               prefer="resolution=ignore-duplicates,return=minimal",
               json={"video_id": r["video_id"], "youtube_id": r["external_id"], "checkpoint": name,
                     "views": s[0], "likes": s[1], "comments": s[2],
                     "publish_hour": pub.astimezone(DHAKA).hour})
            if name == "48h" and s[0] < CFG["flop_views"] and not r["ap_videos"].get("alt_title"):
                handle_flop(r, s[0], code)


def handle_flop(r, views, code):
    v = r["ap_videos"]
    full = sb("GET", "ap_videos", params={"id": f"eq.{v['id']}", "select": "title,description"})[0]
    alt = ai_alt_title(full["title"], full.get("description"))
    if not alt:
        alert("warn", f"কম ভিউ ({views}): {full['title']}")
        return
    sb("PATCH", "ap_videos", params={"id": f"eq.{v['id']}"}, json={"alt_title": alt})
    applied = ""
    if CFG["auto_retitle"] and CTX["health"].get(code, {}).get("write"):
        try:
            yt_set_title(token(yt_rt_for(code)), r["external_id"], alt)
            sb("PATCH", "ap_videos", params={"id": f"eq.{v['id']}"}, json={"title": alt, "alt_title": None})
            applied = " (টাইটেল বদলানো হয়েছে)"
        except Exception as e:  # noqa
            print("auto retitle failed:", e)
    alert("warn", f"কম ভিউ ({views}): {full['title']} → বিকল্প টাইটেল: {alt}{applied}")


def process_commands():
    cmds = sb("GET", "ap_commands", params={"status": "eq.pending", "order": "created_at.asc", "limit": 20})
    for c in cmds:
        res, st = "ok", "done"
        try:
            if c["cmd"] == "retry":
                cmd_retry(c["video_id"])
            elif c["cmd"] == "apply_title":
                cmd_apply_title(c["video_id"], (c.get("payload") or {}).get("title"))
            else:
                raise RuntimeError("unknown command")
        except Exception as e:  # noqa
            st, res = "error", str(e)[:300]
            alert("error", f"কমান্ড ব্যর্থ ({c['cmd']}): {res}")
        sb("PATCH", "ap_commands", params={"id": f"eq.{c['id']}"},
           json={"status": st, "result": res, "done_at": now_utc().isoformat()})


def cmd_retry(video_id):
    rows = sb("GET", "ap_videos", params={"id": f"eq.{video_id}", "select": "*"})
    if not rows:
        raise RuntimeError("video not found")
    v = rows[0]
    inbox, failed = CTX["folders"]["inbox"], CTX["folders"]["failed"]
    if v["status"] == "published":
        # YouTube is done; only a failed Facebook/TikTok step can be retried
        bad = sb("GET", "ap_publish_jobs", params={"video_id": f"eq.{video_id}", "platform": "in.(facebook,tiktok)",
                                                   "status": "eq.failed", "select": "id"})
        if not bad:
            raise RuntimeError("already published")
        move_to(v["drive_file_id"], inbox)
        base = os.path.splitext(v["file_name"])[0].lower()
        for x in list_folder(dr(), CTX["folders"]["published"]):      # bring the cover back too
            if is_image(x) and os.path.splitext(x["name"])[0].lower() == base:
                move_to(x["id"], inbox)
        sb("PATCH", "ap_publish_jobs", params={"video_id": f"eq.{video_id}", "platform": "in.(facebook,tiktok)",
                                               "status": "eq.failed"},
           json={"status": "pending", "attempts": 0, "error": None, "updated_at": now_utc().isoformat()})
        return
    move_to(v["drive_file_id"], inbox)
    base = os.path.splitext(v["file_name"])[0].lower()
    for x in list_folder(dr(), failed):
        if (x["name"].lower().endswith(".txt") or is_image(x)) and os.path.splitext(x["name"])[0].lower() == base:
            move_to(x["id"], inbox)
    sb("PATCH", "ap_videos", params={"id": f"eq.{video_id}"},
       json={"status": "inbox", "approval_status": "approved", "note": None})
    sb("PATCH", "ap_publish_jobs", params={"video_id": f"eq.{video_id}", "platform": "in.(youtube,facebook,tiktok)",
                                           "status": "neq.done"},
       json={"status": "pending", "attempts": 0, "error": None, "updated_at": now_utc().isoformat()})


def cmd_apply_title(video_id, title):
    v = sb("GET", "ap_videos", params={"id": f"eq.{video_id}", "select": "*"})[0]
    new = (title or v.get("alt_title") or "").strip()
    if not new:
        raise RuntimeError("no title provided")
    job = sb("GET", "ap_publish_jobs", params={"video_id": f"eq.{video_id}", "platform": "eq.youtube",
                                               "status": "eq.done", "select": "external_id"})
    if not job or not job[0].get("external_id"):
        raise RuntimeError("video not on YouTube yet")
    yt_set_title(token(yt_rt_for(v.get("channel_code"))), job[0]["external_id"], new)
    sb("PATCH", "ap_videos", params={"id": f"eq.{video_id}"}, json={"title": new[:100], "alt_title": None})


def maintenance_due():
    last = get_setting("last_maintenance")
    try:
        return not last or now_utc() - parse_iso(last["at"]) >= timedelta(minutes=MAINTENANCE_EVERY_MIN)
    except Exception:  # noqa
        return True


# ---------- One video ----------
def fallback_desc(title, ckey):
    """Used only when the AI gave no description: never upload an empty description."""
    nm = CHANNEL_NAMES.get(ckey) or ""
    lines = [f"{title} — এই ভিডিওতে বিষয়টি সহজ ভাষায় তুলে ধরা হয়েছে।",
             "ভিডিওটি কাজে লাগলে লাইক দিন এবং বন্ধুদের সাথে শেয়ার করুন।"]
    if nm:
        lines.append(f"আরও নতুন ভিডিওর জন্য {nm} চ্যানেল সাবস্ক্রাইব করুন, সাথে থাকুন।")
    return "\n".join(lines)


def related_block(ckey, vid, n=3):
    """'আরও দেখুন' lines: links to this channel's latest published videos (needs their YouTube ids)."""
    try:
        rows = sb("GET", "ap_videos", params={
            "channel_code": f"eq.{ckey}", "status": "eq.published", "id": f"neq.{vid}",
            "select": "id,title", "order": "created_at.desc", "limit": str(n)})
        if not rows:
            return ""
        ids = ",".join(str(r["id"]) for r in rows)
        jobs = sb("GET", "ap_publish_jobs", params={
            "video_id": f"in.({ids})", "platform": "eq.youtube", "status": "eq.done",
            "select": "video_id,external_id"})
        yt = {j["video_id"]: j["external_id"] for j in jobs if j.get("external_id")}
        lines = [f"▶ {clean(r.get('title') or '', 70)}: https://youtu.be/{yt[r['id']]}" for r in rows if r["id"] in yt]
        return ("আরও দেখুন:\n" + "\n".join(lines)) if lines else ""
    except Exception as e:  # noqa
        print("related block failed:", e)
        return ""


def build_metadata(f, meta, tone=""):
    ai = None
    if not (meta.get("title") and meta.get("description") and meta.get("tags")):
        ai = ai_metadata(make_title(f["name"]), meta.get("topic"), tone)
    ai = ai or {}
    title = clean(meta.get("title") or ai.get("title") or make_title(f["name"]), 100) or "Untitled"
    raw_tags = _list(meta["tags"]) if meta.get("tags") else _list(ai.get("tags"))
    tags = clean_tags(raw_tags)
    desc = clean(meta.get("description") or ai.get("description") or "", 4900)
    desc = trim_hashtags(desc, 15)
    cap = clean(meta.get("caption") or ai.get("fb_caption") or "", 2000)
    if cap:
        if not meta.get("caption"):
            cap = ensure_hashtags(cap, tags)
    else:
        cap = short_caption(title, tags)     # own metadata, no AI caption: short title + hashtags
    return title, desc, tags, bool(ai), cap


# ---------- TikTok (hook: add the Content Posting API call here once credentials exist) ----------
def tt_creds(ckey):
    return TT_TOKENS.get(ckey) or None


def tt_post(tok, path, caption, when):
    raise RuntimeError("TikTok API is not set up yet")


# ---------- Extra platforms (Facebook / TikTok): one job per video per platform ----------
def job_for(vid, platform):
    rows = sb("GET", "ap_publish_jobs", params={
        "video_id": f"eq.{vid}", "platform": f"eq.{platform}",
        "select": "id,status,attempts,scheduled_at,external_id"})
    return rows[0] if rows else None


def extras_due(vid):
    """Facebook/TikTok jobs that still need an attempt (pending = not done, not given up)."""
    return sb("GET", "ap_publish_jobs", params={
        "video_id": f"eq.{vid}", "platform": "in.(facebook,tiktok)", "status": "eq.pending",
        "select": "id,platform,attempts"})


def mark_extras(vid):
    """Write 'Facebook ✓ · TikTok ✓' into ap_videos.note; never overwrites a different note."""
    done = {r["platform"] for r in sb("GET", "ap_publish_jobs", params={
        "video_id": f"eq.{vid}", "platform": "in.(facebook,tiktok)", "status": "eq.done", "select": "platform"})}
    note = " · ".join(n for p, n in (("facebook", "Facebook ✓"), ("tiktok", "TikTok ✓")) if p in done)
    cur = sb("GET", "ap_videos", params={"id": f"eq.{vid}", "select": "note"})
    old = (cur[0].get("note") if cur else "") or ""
    if note and (not old or "✓" in old):
        sb_retry("PATCH", "ap_videos", params={"id": f"eq.{vid}"}, json={"note": note})


def plan_extras(vid, ckey, info):
    """Create the pending jobs right after YouTube succeeded, so a crash cannot lose a platform."""
    want = []
    if (CFG["fb_enabled"] and fb_creds(ckey) and info
            and info["height"] >= info["width"] and info["duration"] <= REELS_MAX_SEC):
        want.append("facebook")
    if CFG["tiktok_enabled"] and tt_creds(ckey):
        want.append("tiktok")
    for p in want:
        if not job_for(vid, p):
            sb("POST", "ap_publish_jobs", json={"video_id": vid, "platform": p})


def run_extras(video, ckey, f, st, title, desc, tags):
    """Try every due Facebook/TikTok job once. st = {'path': downloaded file or None}.
    Returns True when something is still waiting for a later run."""
    vid = video["id"]
    due = extras_due(vid)
    if not due:
        return False
    yt = job_for(vid, "youtube") or {}
    when = None
    if yt.get("scheduled_at"):
        w = parse_iso(yt["scheduled_at"])
        when = w if w > now_utc() + timedelta(minutes=12) else None
    caption = video.get("fb_caption") or short_caption(title, tags)   # short, not the YouTube description
    if not st.get("path"):
        st["path"] = os.path.join(tempfile.gettempdir(), "video.bin")
        download(dr(), f["id"], st["path"])
    still = False
    for j in due:
        p, attempts = j["platform"], (j.get("attempts") or 0) + 1

        def setj(**kw):
            kw["updated_at"] = now_utc().isoformat()
            sb_retry("PATCH", "ap_publish_jobs", params={"id": f"eq.{j['id']}"}, json=kw)

        setj(status="running", attempts=attempts)
        try:
            if p == "facebook":
                creds = fb_creds(ckey)
                if not creds:
                    raise RuntimeError("Facebook credentials missing")
                ext = fb_reel(creds[0], creds[1], st["path"], dedupe_hashtags(reels_first(caption, tags)), when,
                              cover=get_cover(st),
                              warn=lambda m: (log(j["id"], "warn", m), alert("warn", m + " — " + str(title)[:60], dedupe_hours=6)))
            else:
                tok = tt_creds(ckey)
                if not tok:
                    raise RuntimeError("TikTok credentials missing")
                ext = tt_post(tok, st["path"], caption, when)
            setj(status="done", external_id=str(ext), error=None)
            log(j["id"], "info", f"{p} done: {ext}")
            try:
                mark_extras(vid)
            except Exception as e2:  # noqa
                print("note update failed:", e2)
        except Exception as e:  # noqa
            msg = str(e)[:300]
            if attempts < MAX_ATTEMPTS:
                setj(status="pending", error=msg)
                log(j["id"], "warn", f"{p} failed, will retry ({attempts}/{MAX_ATTEMPTS}): {msg}")
                still = True
            else:
                setj(status="failed", error=msg)
                log(j["id"], "warn", f"{p} gave up: {msg}")
                alert("warn", f"{p} ব্যর্থ: {title} — {msg[:150]}")
    return still


def cleanup_tmp(*paths):
    for p in paths:
        if p and os.path.exists(p):
            os.remove(p)


def finish_extras(video, f, folders, ckey, move_pair, cover=None):
    """Video is already on YouTube: retry Facebook/TikTok if due, then move the file."""
    vid = video["id"]
    st = {"path": None, "cover_file": cover}
    try:
        left = run_extras(video, ckey, f, st, clean(video.get("title") or make_title(f["name"]), 100),
                          video.get("description") or "", clean_tags(_list(video.get("hashtags"))))
    finally:
        cleanup_tmp(st.get("path"), st.get("cover"))
    if left:
        return False
    try:
        move_pair(folders["published"])
    except Exception as e:  # noqa
        print("reconcile move failed:", e)
    return False


# ---------- One video ----------
def handle_video(f, side, folders, cover=None):
    """Return True if a YouTube upload attempt was made."""
    code = channel_of(f["name"])
    ckey = code or "DEFAULT"
    ch = CTX["channels"].get(ckey)
    if ch and ch.get("active") is False:
        return False
    meta = {}
    if side:
        try:
            meta = parse_meta(get_text(dr(), side["id"]))
        except Exception as e:  # noqa
            print("metadata read failed:", e)

    def move_pair(dst):
        move(f["id"], folders["inbox"], dst)
        if side:
            try:
                move(side["id"], folders["inbox"], dst)
            except Exception as e:  # noqa
                print("sidecar move failed:", e)
        if cover:
            try:
                move(cover["id"], folders["inbox"], dst)
            except Exception as e:  # noqa
                print("cover move failed:", e)

    rows = sb("GET", "ap_videos", params={"drive_file_id": f"eq.{f['id']}", "select": "*"})
    if rows:
        video = rows[0]
        if video["status"] == "published":      # YouTube done: finish other platforms / move the file
            return finish_extras(video, f, folders, ckey, move_pair, cover)
        if video["status"] in ("processing", "failed"):
            return False
        if video.get("approval_status") == "rejected":
            sb("PATCH", "ap_videos", params={"id": f"eq.{video['id']}"},
               json={"status": "failed", "note": "rejected from dashboard"})
            try:
                move_pair(folders["failed"])
            except Exception as e:  # noqa
                print("move rejected failed:", e)
            return False
        if video.get("approval_status") == "waiting":
            return False
    else:
        md5 = f.get("md5Checksum")
        if md5:
            # same video + same channel is a duplicate; the same video for another channel is fine
            dup = sb("GET", "ap_videos", params={"content_hash": f"eq.{md5}", "channel_code": f"eq.{ckey}",
                                                 "status": "neq.failed", "select": "id,title", "limit": 1})
            if dup:
                sb("POST", "ap_videos", json={
                    "drive_file_id": f["id"], "file_name": f["name"], "title": make_title(f["name"]),
                    "channel_code": ckey, "size_bytes": int(f.get("size") or 0), "status": "failed",
                    "content_hash": md5, "note": f"duplicate of: {dup[0]['title']}"})
                alert("warn", f"ডুপ্লিকেট ভিডিও আটকানো হয়েছে: {f['name']} (আগের: {dup[0]['title']})")
                try:
                    move_pair(folders["failed"])
                except Exception as e:  # noqa
                    print("move duplicate failed:", e)
                return False
        title, desc, tags, used_ai, fb_cap = build_metadata(f, meta, (ch or {}).get("tone") or "")
        if not used_ai and not (meta.get("title") and meta.get("description") and meta.get("tags")):
            why = AI_FAIL.get("why") or "অজানা কারণ"
            alert("warn", f"AI বর্ণনা/ট্যাগ তৈরি হয়নি ({why}) — সাধারণ বর্ণনা ব্যবহার হবে", dedupe_hours=6)
        waiting = CFG["require_approval"]
        video = sb("POST", "ap_videos", json={
            "drive_file_id": f["id"], "file_name": f["name"], "title": title, "description": desc,
            "hashtags": ", ".join(tags), "channel_code": ckey, "size_bytes": int(f.get("size") or 0),
            "status": "inbox", "content_hash": md5, "ai_generated": used_ai,
            "approval_status": "waiting" if waiting else "approved"})[0]
        try:                                   # separate PATCH: a missing fb_caption column must not block the upload
            sb_retry("PATCH", "ap_videos", params={"id": f"eq.{video['id']}"}, json={"fb_caption": fb_cap})
            video["fb_caption"] = fb_cap
        except Exception as e:  # noqa
            print("fb_caption save failed:", e)
        if waiting:
            alert("info", f"অনুমোদনের অপেক্ষা: {title}")
            return False

    vid = video["id"]
    title = clean(video.get("title") or make_title(f["name"]), 100)
    desc = video.get("description") or ""
    tags = clean_tags(_list(video.get("hashtags")))

    jobs = sb("GET", "ap_publish_jobs", params={
        "video_id": f"eq.{vid}", "platform": "eq.youtube", "select": "id,status,attempts,scheduled_at"})
    if jobs:
        job = jobs[0]
        if job["status"] in ("running", "done"):
            return False
    else:
        job = sb("POST", "ap_publish_jobs", json={"video_id": vid, "platform": "youtube"})[0]
    jid = job["id"]
    attempts = (job.get("attempts") or 0) + 1

    def set_job(**kw):
        kw["updated_at"] = now_utc().isoformat()
        sb_retry("PATCH", "ap_publish_jobs", params={"id": f"eq.{jid}"}, json=kw)

    def set_video(**kw):
        sb_retry("PATCH", "ap_videos", params={"id": f"eq.{vid}"}, json=kw)

    set_job(status="running", attempts=attempts)     # before upload: prevents duplicates
    set_video(status="processing")

    tmp = os.path.join(tempfile.gettempdir(), "video.bin")
    thumb = tmp + ".jpg"
    sched_text, is_short, info, when, privacy = "", False, None, None, CFG["privacy"]
    left, yt_id = False, None
    st = {"path": tmp, "cover_file": cover}
    try:
        privacy, when = resolve_publish(meta, video, ckey, jid, job.get("scheduled_at"))
        if when:
            set_job(scheduled_at=when.isoformat())
            sched_text = when.astimezone(DHAKA).strftime("%Y-%m-%d %H:%M")
        rt = yt_rt_for(code)
        log(jid, "info", f"download: {f['name']}")
        download(dr(), f["id"], tmp)
        info = probe(tmp)
        if info:
            is_short = info["duration"] <= SHORTS_MAX_SEC and info["height"] >= info["width"]
            set_video(is_short=is_short, duration_sec=round(info["duration"], 1),
                      width=info["width"], height=info["height"])
            if not info["audio"]:
                log(jid, "warn", "video has no audio track")
            if min(info["width"], info["height"]) < 480:
                log(jid, "warn", f"low resolution {info['width']}x{info['height']}")
        base_title = title
        title = compose_title(title, ckey, is_short,
                              pick_title_tags(tags, 2) or channel_hashtags(ckey)[:2])
        # description = the title word for word (with hashtags), then the long description below it
        body = desc.strip() or fallback_desc(base_title, ckey)
        rel = related_block(ckey, video["id"])
        desc = (title + "\n\n" + body + ("\n\n" + rel if rel else "")).strip()
        tags = yt_tags(tags, base_title, ckey, is_short)       # 6-7 relevant YouTube tags (title words if AI gave none)
        desc = ensure_hashtags(desc, [t for t in tags if str(t).lower() not in ("shorts", "reels", "reel")], lo=7)
        desc = dedupe_hashtags(trim_hashtags(desc, 15))
        log(jid, "info", f"YouTube upload ({'scheduled ' + sched_text if when else privacy}): {title}")
        if "ai_content" in meta:                 # .txt wins; otherwise the channel setting
            ai_flag = str(meta["ai_content"]).strip().lower() in ("1", "yes", "y", "true", "on", "হ্যাঁ")
        else:
            ai_flag = AI_CONTENT_ALL or bool((ch or {}).get("ai_content"))
        if ai_flag:
            log(jid, "info", "AI-content label on")
        YT_FLAGS.clear()
        yt_id = yt_upload(token(rt), tmp, title, desc, tags, privacy, when, ai_flag)
        if ai_flag and YT_FLAGS.get("label_dropped"):
            log(jid, "warn", "YouTube did not accept the AI-content label; uploaded WITHOUT it")
            alert("warn", f"AI লেবেল বসেনি (YouTube নেয়নি): {title} — YouTube Studio-তে হাতে দিন")
    except (QuotaError, AuthError) as e:
        set_job(status="pending", attempts=attempts - 1, error=str(e)[:300])
        set_video(status="inbox")
        log(jid, "warn", str(e))
        alert("error", f"{e} — ভিডিও INBOX-এ আছে, সমস্যা মিটলে নিজে থেকে চলবে। ({title})", dedupe_hours=6)
        raise StopRun()
    except Exception as e:  # noqa
        transient = isinstance(e, (Transient, requests.RequestException))
        msg = str(e)[:500]
        if transient and attempts < MAX_ATTEMPTS:
            set_job(status="pending", error=msg)
            set_video(status="inbox")
            log(jid, "warn", f"temporary problem, retry next run ({attempts}/{MAX_ATTEMPTS}): {msg}")
            return True
        set_job(status="failed", error=msg)
        set_video(status="failed", note=msg[:200])
        log(jid, "error", msg)
        alert("error", f"ব্যর্থ: {title} — {msg}")
        try:
            move_pair(folders["failed"])
        except Exception as e2:  # noqa
            print("move to FAILED failed:", e2)
        return True
    else:
        # success: record first, then non-fatal extras while the file is still on disk
        set_job(status="done", external_id=yt_id, error=None)
        set_video(status="published")
        log(jid, "info", f"done: https://youtu.be/{yt_id}")
        pick = get_cover(st)                    # own image from Drive first
        if cover and not pick:
            log(jid, "warn", "cover image could not be prepared; using the auto thumbnail")
        if not pick and info and not is_short and make_thumb(tmp, info["duration"], thumb):
            pick = thumb
        if pick:
            try:
                yt_set_thumb(token(rt), yt_id, pick)
                set_video(thumb_set=True)
            except Exception as e:  # noqa
                log(jid, "warn", f"thumbnail not set: {str(e)[:200]}")
                alert("warn", f"থাম্বনেইল বসেনি: {title} — {str(e)[:120]} (চ্যানেল ভেরিফাইড না হলে YouTube কাস্টম থাম্বনেইল নেয় না)", dedupe_hours=6)
        try:
            plan_extras(vid, ckey, info)
            left = run_extras(video, ckey, f, st, base_title, desc, tags)
        except Exception as e:  # noqa
            left = True
            log(jid, "warn", f"other platforms step error: {str(e)[:200]}")
    finally:
        cleanup_tmp(tmp, thumb, st.get("cover"))

    if left:
        alert("info", f"✅ YouTube: {title} — বাকি প্ল্যাটফর্ম পরের রানে আবার চেষ্টা হবে।")
        return True
    try:
        move_pair(folders["published"])
    except Exception as e:  # noqa
        print("move to PUBLISHED failed (will retry next run):", e)
    done = [r["platform"] for r in sb("GET", "ap_publish_jobs", params={
        "video_id": f"eq.{vid}", "status": "eq.done", "select": "platform"})]
    names = {"youtube": "YouTube", "facebook": "Facebook", "tiktok": "TikTok"}
    alert("info", f"✅ {title} — " + (f"শিডিউল {sched_text}" if sched_text else privacy)
          + " — " + ", ".join(names.get(p, p) for p in done) + f" — https://youtu.be/{yt_id}")
    return True


SCAN_BAD = re.compile(r'[?!:/\\"<>|.]')


def scan_inbox(items):
    """Pre-run check of 01_INBOX (uploads nothing): file-name rules and missing covers."""
    vids = [x for x in items if is_video(x)]
    covers = {os.path.splitext(x["name"])[0].lower(): x for x in items if is_image(x)}
    vbases, out = {}, []
    for f in vids:
        base = os.path.splitext(f["name"])[0]
        errs, warns = [], []
        m = re.match(r"^([A-Z]{2,3})_(.+)$", base)
        if not m:
            errs.append("নাম কোড_শব্দ ফরম্যাটে নয় (যেমন KK_আদা_হলুদ_চাষ)")
        else:
            code, rest = m.groups()
            if code not in YT_TOKENS and code not in CTX["channels"]:
                errs.append(f"চ্যানেল কোড {code} অচেনা (টোকেন/চ্যানেল নেই)")
            elif code not in YT_TOKENS:
                warns.append(f"{code}-এর YouTube টোকেন নেই")
            if not valid_times((CTX["channels"].get(code) or {}).get("publish_times") or []):
                warns.append(f"{code}-এর শিডিউল সময় অ্যাপ থেকে সিঙ্ক হয়নি (ডিফল্ট সময় ব্যবহার হবে)")
            words = rest.split("_")
            if "" in words:
                warns.append("খালি শব্দ (__ বা শেষে _)")
            n = len([w for w in words if w])
            if not 3 <= n <= 6:
                warns.append(f"শব্দ {n}টি (৩–৬টি হওয়া উচিত)")
        bad = sorted(set(SCAN_BAD.findall(base)))
        if bad:
            errs.append("নিষিদ্ধ চিহ্ন: " + " ".join(bad))
        if " " in base:
            warns.append("ফাঁকা স্থান আছে, _ ব্যবহার করুন")
        if len(base) > 60:
            warns.append(f"নাম {len(base)} অক্ষর (৬০-এর মধ্যে রাখুন)")
        if base.lower() in vbases:
            errs.append("একই নামে আরও একটি ভিডিও আছে")
        vbases[base.lower()] = 1
        cover = covers.get(base.lower())
        if not cover:
            warns.append("কভার (.jpg) নেই")
        elif int(cover.get("size") or 0) > YT_THUMB_MAX * 4:
            warns.append("কভার ছবি অনেক বড়, ছোট করে নেওয়া হবে")
        out.append({"name": f["name"], "base": base, "cover": bool(cover),
                    "level": "err" if errs else ("warn" if warns else "ok"), "msgs": errs + warns})
    for key, x in covers.items():
        if key not in vbases:
            out.append({"name": x["name"], "base": os.path.splitext(x["name"])[0], "cover": True, "level": "warn",
                        "msgs": ["এই নামের কোনো ভিডিও নেই (নাম মেলেনি?)"]})
    return out


def scan_main():
    dtok = dr()
    inbox = find_folder(dtok, "01_INBOX")
    load_ctx()
    res = scan_inbox(list_folder(dtok, inbox))
    cnt = {k: sum(1 for r in res if r["level"] == k) for k in ("ok", "warn", "err")}
    for r in res:
        print(f"[{r['level']}] {r['name']}: {'; '.join(r['msgs']) or 'ঠিক আছে'}")
    set_setting("scan_result", {"at": now_utc().isoformat(), "counts": cnt, "items": res[:60]})
    bad = [r["base"] for r in res if r["level"] != "ok"][:3]
    msg = f"INBOX স্ক্যান: ✅ {cnt['ok']}টি ঠিক, ⚠️ {cnt['warn']}টি সতর্কতা, ❌ {cnt['err']}টি ত্রুটি"
    if bad:
        msg += " — " + ", ".join(bad)
    alert("error" if cnt["err"] else ("warn" if cnt["warn"] else "info"), msg)


def main():
    load_settings()
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and not CFG["auto_upload"]:
        print("Auto upload switch is OFF - scheduled run skipped.")
        return
    if SCAN:
        scan_main()
        return
    if CFG["paused"]:
        print("Automation paused.")
        return

    dtok = dr()
    folders = {"inbox": find_folder(dtok, "01_INBOX"),
               "published": find_folder(dtok, "04_PUBLISHED"),
               "failed": find_folder(dtok, "05_FAILED")}
    CTX["folders"] = folders
    load_ctx()

    for step in (process_commands, recover_stale):
        try:
            step()
        except Exception as e:  # noqa
            print(f"{step.__name__} error:", e)
    if maintenance_due():
        for step in (check_tokens, collect_stats):
            try:
                step()
            except Exception as e:  # noqa
                print(f"{step.__name__} error:", e)
        try:
            load_ctx()
            set_setting("last_maintenance", {"at": now_utc().isoformat()})
        except Exception as e:  # noqa
            print("maintenance mark error:", e)
    else:
        CTX["health"] = (get_setting("token_health") or {}).get("items", {})

    items = list_folder(dtok, folders["inbox"])
    sidecars = {os.path.splitext(x["name"])[0].lower(): x for x in items if x["name"].lower().endswith(".txt")}
    videos = [x for x in items if is_video(x) and int(x.get("size") or 0) > 0]
    covers = {}
    for x in items:
        if is_image(x) and int(x.get("size") or 0) > 0:
            covers.setdefault(os.path.splitext(x["name"])[0].lower(), x)
    print(f"INBOX: {len(videos)} videos, {len(sidecars)} metadata files, {len(covers)} cover images")

    per_run = CFG["daily_limit"] if BURST else CFG["max_per_run"]
    budget = min(per_run, max(0, CFG["daily_limit"] - recent_done_count()))
    if budget == 0:
        print("daily limit reached; nothing new today.")
    processed, had_error = 0, False

    for f in videos:
        if now_utc() - parse_iso(f["modifiedTime"]) < timedelta(minutes=MIN_AGE_MIN):
            print(f"waiting (still new): {f['name']}")
            continue
        side = sidecars.get(os.path.splitext(f["name"])[0].lower())
        if budget == 0:
            # limit reached: still allow moving already-published files
            rows = sb("GET", "ap_videos", params={"drive_file_id": f"eq.{f['id']}", "select": "status"})
            if not (rows and rows[0]["status"] == "published"):
                continue
        elif processed >= budget:
            continue
        try:
            if handle_video(f, side, folders, covers.get(os.path.splitext(f["name"])[0].lower())):
                processed += 1
        except StopRun:
            break
        except Exception as e:  # noqa
            had_error = True
            print("unexpected error:", e)
            alert("error", f"অপ্রত্যাশিত ত্রুটি: {str(e)[:300]}")

    if had_error:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except AuthError as e:
        alert("error", f"{e} — নতুন Refresh token নিতে হবে।", dedupe_hours=6)
        print(e)
        sys.exit(1)
