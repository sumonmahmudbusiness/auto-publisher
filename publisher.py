"""
Auto Publisher v2
Google Drive 01_INBOX -> YouTube, tracked in Supabase.

নতুন কী: মেটাডেটা .txt, চ্যানেল-কোড (BB_, MB_ ...), স্মার্ট শিডিউল (Asia/Dhaka),
অটো রিট্রাই, দৈনিক কোটা গার্ড, আটকে থাকা কাজ উদ্ধার, Telegram নোটিফিকেশন।
"""
import os, re, sys, json, tempfile
from datetime import datetime, timezone, timedelta
import requests

# ---------- কনফিগ (Secrets / env) ----------
SB_URL = os.environ["SUPABASE_URL"].rstrip("/")
SB_KEY = os.environ["SUPABASE_SERVICE_KEY"]
CID = os.environ["GOOGLE_CLIENT_ID"]
CSEC = os.environ["GOOGLE_CLIENT_SECRET"]
DR_RT = os.environ["DRIVE_REFRESH_TOKEN"]
YT_DEFAULT_RT = os.environ.get("YT_REFRESH_TOKEN_1", "")
try:
    YT_TOKENS = json.loads(os.environ.get("YT_TOKENS") or "{}")  # {"MB": "1//0...", "BB": "..."}
except ValueError:
    YT_TOKENS = {}
# আলাদা Secret-ও চলবে: YT_REFRESH_MB, YT_REFRESH_KK ... (শেষের অংশ = ফাইলের কোড)
for _k, _v in os.environ.items():
    if _k.startswith("YT_REFRESH_") and _k != "YT_REFRESH_TOKEN_1" and _v.strip():
        YT_TOKENS[_k[len("YT_REFRESH_"):].upper()] = _v.strip()

DEFAULT_PRIVACY = os.environ.get("YT_PRIVACY", "private")      # private | unlisted | public
PUBLISH_MODE = os.environ.get("PUBLISH_MODE", "now")           # now | schedule
DEFAULT_TIMES = [t.strip() for t in os.environ.get("DEFAULT_TIMES", "19:00,21:00").split(",") if t.strip()]
DAILY_LIMIT = int(os.environ.get("DAILY_LIMIT", "6"))          # YouTube কোটা অনুযায়ী ২৪ ঘণ্টায় সর্বোচ্চ
MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "1"))
MAX_ATTEMPTS = 3
MIN_AGE_MIN = 5            # ফাইল শেষ বদলানোর পর এত মিনিট না গেলে ধরব না
STALE_RUNNING_HOURS = 2

DRIVE = "https://www.googleapis.com/drive/v3"
DHAKA = timezone(timedelta(hours=6))
VIDEO_EXT = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v")


class AuthError(Exception):
    """টোকেন/অনুমতির সমস্যা — ভিডিওর দোষ নয়, রান থামবে।"""


class QuotaError(Exception):
    """YouTube কোটা শেষ — কাল আবার চেষ্টা।"""


class Transient(Exception):
    """সাময়িক সমস্যা (৫xx, নেটওয়ার্ক) — আবার চেষ্টা করা যাবে।"""


class StopRun(Exception):
    pass


# ---------- Supabase ----------
def sb(method, path, **kw):
    h = {"apikey": SB_KEY, "Content-Type": "application/json", "Prefer": "return=representation"}
    r = requests.request(method, f"{SB_URL}/rest/v1/{path}", headers=h, timeout=60, **kw)
    if r.status_code >= 300:
        raise RuntimeError(f"Supabase {r.status_code}: {r.text[:300]}")
    return r.json() if r.text else []


def sb_retry(method, path, tries=3, **kw):
    last = None
    for i in range(tries):
        try:
            return sb(method, path, **kw)
        except Exception as e:  # noqa
            last = e
    raise last


def now_utc():
    return datetime.now(timezone.utc)


def log(job_id, level, msg):
    print(f"[{level}] {msg}")
    try:
        sb("POST", "ap_publish_logs", json={"job_id": job_id, "level": level, "message": msg[:1000]})
    except Exception as e:  # noqa
        print("log failed:", e)


def notify(msg):
    tok = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not (tok and chat):
        return
    try:
        requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                      data={"chat_id": chat, "text": msg[:3500]}, timeout=20)
    except Exception as e:  # noqa
        print("telegram failed:", e)


# ---------- Google ----------
def token(refresh_token):
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": CID, "client_secret": CSEC,
        "refresh_token": refresh_token, "grant_type": "refresh_token"}, timeout=60)
    if r.status_code != 200:
        body = r.text[:200]
        if "invalid_grant" in body or r.status_code in (400, 401):
            raise AuthError(f"Google টোকেন অচল/মেয়াদোত্তীর্ণ ({r.status_code})")
        raise Transient(f"Google token {r.status_code}")
    return r.json()["access_token"]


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


def list_inbox(tok, inbox_id):
    out, page = [], None
    while True:
        params = {"q": f"'{inbox_id}' in parents and trashed=false", "orderBy": "createdTime",
                  "pageSize": 100, "fields": "nextPageToken,files(id,name,size,mimeType,modifiedTime)"}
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
    return (f.get("mimeType", "").startswith("video/") or f["name"].lower().endswith(VIDEO_EXT))


def move(fid, src, dst):
    r = requests.patch(f"{DRIVE}/files/{fid}", headers=auth(dr()),
                       params={"addParents": dst, "removeParents": src, "fields": "id"}, timeout=60)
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


# ---------- YouTube ----------
def check_yt(r, ok=(200, 201)):
    if r.status_code in ok:
        return
    t = r.text
    if r.status_code == 403 and "quotaExceeded" in t:
        raise QuotaError("YouTube কোটা শেষ")
    if "uploadLimitExceeded" in t:
        raise QuotaError("YouTube আপলোড সীমা শেষ")
    if r.status_code == 401:
        raise AuthError("YouTube অনুমতি অচল (401)")
    if r.status_code >= 500 or r.status_code == 429:
        raise Transient(f"YouTube {r.status_code}")
    raise RuntimeError(f"YouTube {r.status_code}: {t[:300]}")


def yt_upload(tok, path, title, desc, tags, privacy, publish_at):
    snippet = {"title": title, "description": desc, "categoryId": "22"}
    if tags:
        snippet["tags"] = tags
    status = {"privacyStatus": privacy, "selfDeclaredMadeForKids": False}
    if publish_at:
        status["privacyStatus"] = "private"  # publishAt-এর জন্য বাধ্যতামূলক
        status["publishAt"] = publish_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    size = os.path.getsize(path)
    r = requests.post(
        "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
        headers={**auth(tok), "Content-Type": "application/json; charset=UTF-8",
                 "X-Upload-Content-Length": str(size), "X-Upload-Content-Type": "video/*"},
        data=json.dumps({"snippet": snippet, "status": status}), timeout=60)
    check_yt(r, ok=(200,))
    url = r.headers["Location"]
    with open(path, "rb") as f:
        r2 = requests.put(url, data=f, headers={"Content-Length": str(size), "Content-Type": "video/*"},
                          timeout=3600)
    check_yt(r2)
    return r2.json()["id"]


# ---------- মেটাডেটা, চ্যানেল, শিডিউল ----------
def channel_of(filename):
    m = re.match(r"^([A-Z]{2,3})_", filename)
    return m.group(1) if m else None


def make_title(filename):
    name = os.path.splitext(filename)[0]
    name = re.sub(r"^[A-Z]{2,3}_", "", name)
    name = name.replace("_", " ").replace("<", "").replace(">", "").strip()
    return (name or "Untitled")[:100]


def parse_meta(text):
    meta, key = {}, None
    for line in text.lstrip("\ufeff").splitlines():
        m = re.match(r"^\s*(title|description|tags|privacy|time)\s*[:：]\s*(.*)$", line, re.I)
        if m:
            key = m.group(1).lower()
            meta[key] = m.group(2).strip()
        elif key == "description":
            meta[key] += "\n" + line.rstrip()
    return {k: v.strip() for k, v in meta.items() if v.strip()}


def parse_local(s):
    """'2026-12-10 19:00' (বাংলাদেশ সময়) -> UTC datetime"""
    for fmt in ("%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M"):
        try:
            return datetime.strptime(s.strip(), fmt).replace(tzinfo=DHAKA).astimezone(timezone.utc)
        except ValueError:
            continue
    raise ValueError(f"time ফরম্যাট ভুল: '{s}' (লিখুন: 2026-12-10 19:00)")


def iso_min(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M")


def parse_iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def next_free_slot(ckey, jid):
    now = now_utc()
    rows = sb("GET", "ap_publish_jobs", params={
        "select": "id,scheduled_at,ap_videos!inner(channel_code)",
        "ap_videos.channel_code": f"eq.{ckey}",
        "scheduled_at": f"gte.{now.isoformat()}",
        "status": "in.(pending,running,done)"})
    taken = {iso_min(parse_iso(r["scheduled_at"])) for r in rows
             if r["id"] != jid and r.get("scheduled_at")}
    base = now.astimezone(DHAKA).date()
    for d in range(0, 90):
        day = base + timedelta(days=d)
        for t in sorted(DEFAULT_TIMES):
            hh, mm = map(int, t.split(":"))
            dt = datetime(day.year, day.month, day.day, hh, mm, tzinfo=DHAKA).astimezone(timezone.utc)
            if dt > now + timedelta(minutes=20) and iso_min(dt) not in taken:
                return dt
    raise RuntimeError("আগামী ৯০ দিনে খালি স্লট নেই")


def resolve_publish(meta, ckey, jid, existing_sched):
    privacy = (meta.get("privacy") or DEFAULT_PRIVACY).lower()
    if privacy not in ("private", "unlisted", "public"):
        privacy = DEFAULT_PRIVACY
    now = now_utc()
    when = None
    if meta.get("time"):
        when = parse_local(meta["time"])
    elif existing_sched and parse_iso(existing_sched) > now + timedelta(minutes=10):
        when = parse_iso(existing_sched)
    elif PUBLISH_MODE == "schedule":
        when = next_free_slot(ckey, jid)
    if when and when > now + timedelta(minutes=10):
        return "private", when
    return privacy, None


def yt_rt_for(code):
    rt = YT_DEFAULT_RT if code is None else YT_TOKENS.get(code)
    if not rt:
        raise RuntimeError(f"চ্যানেল '{code}' এর টোকেন সেট করা নেই (YT_TOKENS)")
    return rt


# ---------- রক্ষণাবেক্ষণ ----------
def recover_stale():
    cutoff = (now_utc() - timedelta(hours=STALE_RUNNING_HOURS)).isoformat()
    rows = sb("GET", "ap_publish_jobs", params={
        "select": "id,video_id", "status": "eq.running", "updated_at": f"lt.{cutoff}"})
    for r in rows:
        sb("PATCH", "ap_publish_jobs", params={"id": f"eq.{r['id']}"}, json={
            "status": "failed", "updated_at": now_utc().isoformat(),
            "error": "রান মাঝপথে থেমে গিয়েছিল। YouTube Studio-তে ভিডিও আছে কি না দেখে হাতে ঠিক করুন।"})
        sb("PATCH", "ap_videos", params={"id": f"eq.{r['video_id']}"}, json={"status": "failed"})
        notify("⚠️ একটি কাজ আটকে ছিল, ব্যর্থ চিহ্নিত করেছি। YouTube Studio-তে ডুপ্লিকেট আছে কি না দেখুন।")


def recent_done_count():
    since = (now_utc() - timedelta(hours=24)).isoformat()
    rows = sb("GET", "ap_publish_jobs", params={
        "select": "id", "platform": "eq.youtube", "status": "eq.done", "updated_at": f"gte.{since}"})
    return len(rows)


# ---------- একটি ভিডিও প্রক্রিয়া ----------
def handle_video(f, side, folders):
    """True ফেরত দিলে ধরা হবে একটি আপলোড-চেষ্টা হয়েছে।"""
    code = channel_of(f["name"])
    ckey = code or "DEFAULT"
    meta = {}
    if side:
        try:
            meta = parse_meta(get_text(dr(), side["id"]))
        except Exception as e:  # noqa
            print("মেটাডেটা পড়া যায়নি:", e)

    def move_pair(dst):
        move(f["id"], folders["inbox"], dst)
        if side:
            try:
                move(side["id"], folders["inbox"], dst)
            except Exception as e:  # noqa
                print("sidecar move failed:", e)

    rows = sb("GET", "ap_videos", params={"drive_file_id": f"eq.{f['id']}", "select": "id,status"})
    title = (meta.get("title") or make_title(f["name"]))[:100].replace("<", "").replace(">", "")
    tags = [t.strip().lstrip("#") for t in meta.get("tags", "").split(",") if t.strip()]
    desc = meta.get("description", "")
    if rows:
        video = rows[0]
        if video["status"] == "published":  # আগে সফল, কিন্তু ফাইল সরেনি — এবার সরাই
            try:
                move_pair(folders["published"])
            except Exception as e:  # noqa
                print("reconcile move failed:", e)
            return False
        if video["status"] in ("processing", "failed"):
            return False
    else:
        video = sb("POST", "ap_videos", json={
            "drive_file_id": f["id"], "file_name": f["name"], "title": title,
            "description": desc, "hashtags": ", ".join(tags), "channel_code": ckey,
            "size_bytes": int(f.get("size") or 0), "status": "inbox"})[0]
    vid = video["id"]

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

    def set_video(status):
        sb_retry("PATCH", "ap_videos", params={"id": f"eq.{vid}"}, json={"status": status})

    # ডুপ্লিকেট ঠেকাতে আপলোডের আগেই 'running'
    set_job(status="running", attempts=attempts)
    set_video("processing")

    tmp = os.path.join(tempfile.gettempdir(), "video.bin")
    sched_text = ""
    try:
        privacy, when = resolve_publish(meta, ckey, jid, job.get("scheduled_at"))
        if when:
            set_job(scheduled_at=when.isoformat())
            sched_text = when.astimezone(DHAKA).strftime("%Y-%m-%d %H:%M")
        rt = yt_rt_for(code)
        log(jid, "info", f"ডাউনলোড: {f['name']}")
        download(dr(), f["id"], tmp)
        log(jid, "info", f"YouTube-এ আপলোড ({'শিডিউল ' + sched_text if when else privacy}): {title}")
        yt_id = yt_upload(token(rt), tmp, title, desc, tags, privacy, when)
    except (QuotaError, AuthError) as e:
        set_job(status="pending", attempts=attempts - 1, error=str(e)[:300])
        set_video("inbox")
        log(jid, "warn", str(e))
        notify(f"⚠️ {e}\nভিডিও: {title}\nফাইল INBOX-এই আছে, সমস্যা মিটলে নিজে থেকে চলবে।")
        raise StopRun()
    except Exception as e:  # noqa
        transient = isinstance(e, (Transient, requests.RequestException))
        msg = str(e)[:500]
        if transient and attempts < MAX_ATTEMPTS:
            set_job(status="pending", error=msg)
            set_video("inbox")
            log(jid, "warn", f"সাময়িক সমস্যা, পরের রানে আবার চেষ্টা ({attempts}/{MAX_ATTEMPTS}): {msg}")
            return True
        set_job(status="failed", error=msg)
        set_video("failed")
        log(jid, "error", msg)
        notify(f"❌ ব্যর্থ: {title}\n{msg}")
        try:
            move_pair(folders["failed"])
        except Exception as e2:  # noqa
            print("move to FAILED failed:", e2)
        return True
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)

    # সফল
    set_job(status="done", external_id=yt_id, error=None)
    set_video("published")
    log(jid, "info", f"সম্পন্ন: https://youtu.be/{yt_id}")
    try:
        move_pair(folders["published"])
    except Exception as e:  # noqa
        print("move to PUBLISHED failed (পরের রানে আবার চেষ্টা):", e)
    notify(f"✅ {title}\n{'শিডিউল: ' + sched_text + ' (ঢাকা)' if sched_text else 'আপলোড: ' + privacy}\n"
           f"চ্যানেল: {ckey}\nhttps://youtu.be/{yt_id}")
    return True


def main():
    paused = sb("GET", "ap_settings", params={"key": "eq.paused", "select": "value"})
    if paused and paused[0]["value"] is True:
        print("Automation paused.")
        return

    recover_stale()
    dtok = dr()
    folders = {"inbox": find_folder(dtok, "01_INBOX"),
               "published": find_folder(dtok, "04_PUBLISHED"),
               "failed": find_folder(dtok, "05_FAILED")}
    items = list_inbox(dtok, folders["inbox"])
    sidecars = {os.path.splitext(x["name"])[0].lower(): x
                for x in items if x["name"].lower().endswith(".txt")}
    videos = [x for x in items if is_video(x) and int(x.get("size") or 0) > 0]
    print(f"INBOX: {len(videos)} ভিডিও, {len(sidecars)} মেটাডেটা ফাইল")

    budget = min(MAX_PER_RUN, max(0, DAILY_LIMIT - recent_done_count()))
    if budget == 0:
        print("দৈনিক সীমা পূর্ণ; আজ আর নয়।")
    processed, had_error = 0, False

    for f in videos:
        mod = parse_iso(f["modifiedTime"])
        if now_utc() - mod < timedelta(minutes=MIN_AGE_MIN):
            print(f"অপেক্ষা (এখনও নতুন): {f['name']}")
            continue
        side = sidecars.get(os.path.splitext(f["name"])[0].lower())
        if budget == 0:
            # সীমা পূর্ণ হলেও আগে-সফল ফাইল সরানোর কাজ করতে দিই
            rows = sb("GET", "ap_videos", params={"drive_file_id": f"eq.{f['id']}", "select": "status"})
            if not (rows and rows[0]["status"] == "published"):
                continue
        elif processed >= budget:
            continue
        try:
            if handle_video(f, side, folders):
                processed += 1
        except StopRun:
            break
        except Exception as e:  # noqa
            had_error = True
            print("অপ্রত্যাশিত ত্রুটি:", e)
            notify(f"❌ অপ্রত্যাশিত ত্রুটি: {str(e)[:300]}")

    if had_error:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except AuthError as e:
        notify(f"⚠️ {e}\nনতুন Refresh token নিতে হবে।")
        print(e)
        sys.exit(1)
