import os, re, sys, json, tempfile
from datetime import datetime, timezone, timedelta
import requests

SB_URL = os.environ["SUPABASE_URL"].rstrip("/")
SB_KEY = os.environ["SUPABASE_SERVICE_KEY"]
CID = os.environ["GOOGLE_CLIENT_ID"]
CSEC = os.environ["GOOGLE_CLIENT_SECRET"]
YT_RT = os.environ["YT_REFRESH_TOKEN_1"]
DR_RT = os.environ["DRIVE_REFRESH_TOKEN"]
PRIVACY = os.environ.get("YT_PRIVACY", "private")  # private | unlisted | public
MAX_PER_RUN = 1
MIN_AGE_MIN = 5  # ফাইল শেষ বদলানোর পর এত মিনিট না গেলে ধরব না (আপলোড চলছে হতে পারে)
DRIVE = "https://www.googleapis.com/drive/v3"


def sb(method, path, **kw):
    h = {"apikey": SB_KEY, "Content-Type": "application/json", "Prefer": "return=representation"}
    r = requests.request(method, f"{SB_URL}/rest/v1/{path}", headers=h, timeout=60, **kw)
    if r.status_code >= 300:
        raise RuntimeError(f"Supabase {r.status_code}: {r.text[:300]}")
    return r.json() if r.text else []


def log(job_id, level, msg):
    print(f"[{level}] {msg}")
    try:
        sb("POST", "ap_publish_logs", json={"job_id": job_id, "level": level, "message": msg[:1000]})
    except Exception as e:
        print("log failed:", e)


def token(refresh_token):
    r = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": CID, "client_secret": CSEC,
        "refresh_token": refresh_token, "grant_type": "refresh_token"}, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"Google token error {r.status_code}: {r.text[:200]}")
    return r.json()["access_token"]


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
    q = f"'{inbox_id}' in parents and trashed=false and mimeType contains 'video/'"
    r = requests.get(f"{DRIVE}/files", headers=auth(tok), params={
        "q": q, "orderBy": "createdTime", "pageSize": 50,
        "fields": "files(id,name,size,modifiedTime)"}, timeout=60)
    r.raise_for_status()
    return r.json().get("files", [])


def move(tok, fid, src, dst):
    r = requests.patch(f"{DRIVE}/files/{fid}", headers=auth(tok),
                       params={"addParents": dst, "removeParents": src, "fields": "id"}, timeout=60)
    r.raise_for_status()


def download(tok, fid, path):
    with requests.get(f"{DRIVE}/files/{fid}", headers=auth(tok), params={"alt": "media"},
                      stream=True, timeout=120) as r:
        r.raise_for_status()
        with open(path, "wb") as f:
            for chunk in r.iter_content(1024 * 1024):
                f.write(chunk)


def yt_upload(tok, path, title, desc):
    meta = {
        "snippet": {"title": title, "description": desc, "categoryId": "22"},
        "status": {"privacyStatus": PRIVACY, "selfDeclaredMadeForKids": False},
    }
    size = os.path.getsize(path)
    r = requests.post(
        "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
        headers={**auth(tok), "Content-Type": "application/json; charset=UTF-8",
                 "X-Upload-Content-Length": str(size), "X-Upload-Content-Type": "video/*"},
        data=json.dumps(meta), timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"YouTube init {r.status_code}: {r.text[:300]}")
    url = r.headers["Location"]
    with open(path, "rb") as f:
        r2 = requests.put(url, data=f, headers={"Content-Length": str(size), "Content-Type": "video/*"}, timeout=3600)
    if r2.status_code not in (200, 201):
        raise RuntimeError(f"YouTube upload {r2.status_code}: {r2.text[:300]}")
    return r2.json()["id"]


def make_title(filename):
    name = os.path.splitext(filename)[0]
    name = re.sub(r"^[A-Za-z]{2}_", "", name)  # BB_, KK_ ইত্যাদি চ্যানেল-কোড বাদ
    name = name.replace("_", " ").replace("<", "").replace(">", "").strip()
    return (name or "Untitled")[:100]


def main():
    paused = sb("GET", "ap_settings?key=eq.paused&select=value")
    if paused and paused[0]["value"] is True:
        print("Automation paused.")
        return

    dtok = token(DR_RT)
    inbox = find_folder(dtok, "01_INBOX")
    published = find_folder(dtok, "04_PUBLISHED")
    failed = find_folder(dtok, "05_FAILED")

    files = list_inbox(dtok, inbox)
    print(f"INBOX videos: {len(files)}")
    processed = 0
    had_error = False

    for f in files:
        if processed >= MAX_PER_RUN:
            break
        mod = datetime.fromisoformat(f["modifiedTime"].replace("Z", "+00:00"))
        if datetime.now(timezone.utc) - mod < timedelta(minutes=MIN_AGE_MIN):
            print(f"Skip (still fresh): {f['name']}")
            continue

        rows = sb("GET", f"ap_videos?drive_file_id=eq.{f['id']}&select=id,status")
        if rows:
            video = rows[0]
            if video["status"] in ("processing", "published", "failed"):
                print(f"Skip (status={video['status']}): {f['name']}")
                continue
        else:
            video = sb("POST", "ap_videos", json={
                "drive_file_id": f["id"], "file_name": f["name"],
                "title": make_title(f["name"]), "size_bytes": int(f.get("size") or 0),
                "status": "inbox"})[0]
        vid = video["id"]

        jobs = sb("GET", f"ap_publish_jobs?video_id=eq.{vid}&platform=eq.youtube&select=id,status,attempts")
        if jobs:
            job = jobs[0]
            if job["status"] in ("running", "done"):
                print(f"Skip job (status={job['status']}): {f['name']}")
                continue
        else:
            job = sb("POST", "ap_publish_jobs", json={"video_id": vid, "platform": "youtube"})[0]
        jid = job["id"]

        # ডুপ্লিকেট ঠেকাতে আপলোডের আগেই 'running' চিহ্নিত
        sb("PATCH", f"ap_publish_jobs?id=eq.{jid}", json={
            "status": "running", "attempts": (job.get("attempts") or 0) + 1,
            "updated_at": datetime.now(timezone.utc).isoformat()})
        sb("PATCH", f"ap_videos?id=eq.{vid}", json={"status": "processing"})
        processed += 1

        title = make_title(f["name"])
        tmp = os.path.join(tempfile.gettempdir(), "video.bin")
        try:
            log(jid, "info", f"Downloading: {f['name']}")
            download(dtok, f["id"], tmp)
            log(jid, "info", f"Uploading to YouTube ({PRIVACY}): {title}")
            ytok = token(YT_RT)
            yt_id = yt_upload(ytok, tmp, title, "")
            sb("PATCH", f"ap_publish_jobs?id=eq.{jid}", json={
                "status": "done", "external_id": yt_id, "error": None,
                "updated_at": datetime.now(timezone.utc).isoformat()})
            sb("PATCH", f"ap_videos?id=eq.{vid}", json={"status": "published"})
            move(token(DR_RT), f["id"], inbox, published)
            log(jid, "info", f"Done: https://youtu.be/{yt_id}")
        except Exception as e:
            had_error = True
            msg = str(e)[:500]
            sb("PATCH", f"ap_publish_jobs?id=eq.{jid}", json={
                "status": "failed", "error": msg,
                "updated_at": datetime.now(timezone.utc).isoformat()})
            sb("PATCH", f"ap_videos?id=eq.{vid}", json={"status": "failed"})
            log(jid, "error", msg)
            try:
                move(token(DR_RT), f["id"], inbox, failed)
            except Exception as e2:
                print("move to FAILED failed:", e2)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    if had_error:
        sys.exit(1)


if __name__ == "__main__":
    main()
