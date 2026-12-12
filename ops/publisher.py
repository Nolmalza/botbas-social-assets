#!/usr/bin/env python3
"""reels-queue publisher: render via reels-engine, then (if PUBLISH_ENABLED=1) post to Facebook
(a Reel or a photo), post the comment, and push the result back to GitHub.

One job per invocation (oldest filename first). A job is locked the instant it starts
(/opt/reels-queue-state/<id>.started, outside git); a locked job is never re-posted
automatically, even after an error, so duplicates are impossible.

PUBLISH_ENABLED=0 (default) renders only and records status "dry_run" — nothing reaches
Facebook. Set PUBLISH_ENABLED=1 to actually post. Called every minute by
reels-publisher.timer, guarded by flock. Never prints or logs tokens/secrets.
"""
import os, sys, json, time, glob, subprocess, requests, logging

QUEUE_DIR = "/opt/reels-queue"
STATE_DIR = "/opt/reels-queue-state"
ENGINE_PORT = os.environ.get("ENGINE_PORT", "8090")
ENGINE = f"http://127.0.0.1:{ENGINE_PORT}"
GRAPH = "https://graph.facebook.com/v21.0"
LOG_PATH = "/var/log/reels-publisher.log"

logging.basicConfig(filename=LOG_PATH, level=logging.INFO,
                    format="%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
log = logging.getLogger("reels-publisher")


def load_env(path="/opt/reels-engine/.env"):
    """Load KEY=VALUE (double-quoted values supported) into os.environ. Values never printed."""
    if not os.path.exists(path):
        return
    for line in open(path):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip(); v = v.strip()
        if len(v) >= 2 and v.startswith('"') and v.endswith('"'):
            v = v[1:-1]
        os.environ.setdefault(k, v)


def token(name):
    return os.environ.get(name, "")


def publish_enabled():
    return os.environ.get("PUBLISH_ENABLED", "0") == "1"


def render(job_json):
    """POST /render then poll /jobs/<id> every 15s until done/error (<=15 min). Returns (job_id, duration, video_url)."""
    r = requests.post(f"{ENGINE}/render", json=job_json,
                      headers={"X-API-Key": token("ENGINE_TOKEN")}, timeout=30)
    r.raise_for_status()
    jid = r.json()["job_id"]
    deadline = time.time() + 900
    while time.time() < deadline:
        st = requests.get(f"{ENGINE}/jobs/{jid}",
                          headers={"X-API-Key": token("ENGINE_TOKEN")}, timeout=30)
        st.raise_for_status()
        j = st.json()
        if j.get("status") == "done":
            return jid, j.get("duration"), j.get("video_url", "")
        if j.get("status") == "error":
            raise RuntimeError(f"render error: {j.get('error')}")
        time.sleep(15)
    raise TimeoutError("render timed out after 15 min")


def download(jid):
    path = f"/tmp/reels-{jid}.mp4"
    r = requests.get(f"{ENGINE}/files/{jid}.mp4", timeout=600)
    r.raise_for_status()
    with open(path, "wb") as f:
        f.write(r.content)
    return path


def fb_upload_video(page_id, mp4_path, caption):
    tk = token(f"FB_PAGE_TOKEN_{page_id}")
    if not tk:
        raise RuntimeError(f"missing FB_PAGE_TOKEN_{page_id}")
    data = open(mp4_path, "rb").read()
    r = requests.post(f"{GRAPH}/{page_id}/video_reels",
                      params={"access_token": tk, "upload_phase": "start"}, timeout=60)
    r.raise_for_status()
    s = r.json()
    video_id, upload_url = s.get("video_id"), s.get("upload_url")
    if not video_id or not upload_url:
        raise RuntimeError("video_reels start missing video_id/upload_url")
    hdr = {"Authorization": f"OAuth {tk}", "offset": "0", "file_size": str(len(data))}
    u = requests.post(upload_url, data=data, headers=hdr, timeout=600)
    u.raise_for_status()
    f = requests.post(f"{GRAPH}/{page_id}/video_reels",
                      params={"access_token": tk, "upload_phase": "finish",
                              "video_id": video_id, "video_state": "PUBLISHED",
                              "description": caption}, timeout=120)
    f.raise_for_status()
    return video_id


def wait_ready(video_id, tk, timeout=600):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = requests.get(f"{GRAPH}/{video_id}",
                         params={"access_token": tk, "fields": "status"}, timeout=30)
        r.raise_for_status()
        status = r.json().get("status")
        if status == "ready":
            time.sleep(60)
            return
        if status in ("error", "processing_error"):
            raise RuntimeError(f"video status={status}")
        time.sleep(15)
    raise TimeoutError("video not ready within 10 min")


def post_comment(target_id, tk, comment):
    r = requests.post(f"{GRAPH}/{target_id}/comments",
                      params={"access_token": tk, "message": comment}, timeout=60)
    r.raise_for_status()
    return r.json().get("id")


def fb_upload_photo(page_id, image_url, caption):
    tk = token(f"FB_PAGE_TOKEN_{page_id}")
    if not tk:
        raise RuntimeError(f"missing FB_PAGE_TOKEN_{page_id}")
    r = requests.post(f"{GRAPH}/{page_id}/photos",
                      params={"access_token": tk, "url": image_url, "caption": caption}, timeout=120)
    r.raise_for_status()
    j = r.json()
    return j.get("post_id") or j.get("id")


def push_results():
    subprocess.run(["git", "add", "results"], check=False)
    r = subprocess.run(["git", "commit", "-m", "publisher: record job results"],
                       capture_output=True, text=True)
    if "nothing to commit" in (r.stdout + r.stderr):
        return
    subprocess.run(["git", "pull", "--rebase"], check=False)
    subprocess.run(["git", "push"], check=False)


def run_job(job, jid, res_path):
    t0 = time.time()
    result = {"id": jid, "status": "error", "video_id": None, "comment_id": None,
              "video_url": None, "duration": None, "error": None}
    kind = job.get("type", "video")
    page_id = job.get("page_id", "")
    caption = job.get("caption", "")
    comment = job.get("comment", "")
    try:
        if kind == "photo":
            image_url = job.get("image_url", "")
            if not image_url:
                raise RuntimeError("photo job missing image_url")
            result["video_url"] = image_url
            if publish_enabled():
                post_id = fb_upload_photo(page_id, image_url, caption)
                result["video_id"] = post_id
                if comment:
                    result["comment_id"] = post_comment(post_id, token(f"FB_PAGE_TOKEN_{page_id}"), comment)
                result["status"] = "posted"
                log.info(f"job {jid}: photo posted id={post_id} in {int(time.time()-t0)}s")
            else:
                result["status"] = "dry_run"
                log.info(f"job {jid}: photo dry_run (PUBLISH_ENABLED=0)")
        else:
            job_json = job.get("job_json")
            if isinstance(job_json, str):
                job_json = json.loads(job_json)
            jid2, duration, video_url = render(job_json)
            result["duration"] = duration
            result["video_url"] = video_url
            log.info(f"job {jid}: rendered duration={duration}s")
            if publish_enabled():
                mp4 = download(jid2)
                tk = token(f"FB_PAGE_TOKEN_{page_id}")
                vid = fb_upload_video(page_id, mp4, caption)
                result["video_id"] = vid
                wait_ready(vid, tk)
                if comment:
                    result["comment_id"] = post_comment(vid, tk, comment)
                result["status"] = "posted"
                log.info(f"job {jid}: posted video_id={vid} in {int(time.time()-t0)}s")
            else:
                result["status"] = "dry_run"
                log.info(f"job {jid}: dry_run (PUBLISH_ENABLED=0)")
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {str(e)[:300]}"
        log.error(f"job {jid}: {result['error']}")
    finally:
        os.makedirs("results", exist_ok=True)
        with open(res_path, "w") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        for p in glob.glob("/tmp/reels-*.mp4"):
            try:
                os.remove(p)
            except OSError:
                pass
    push_results()
    return 0 if result["status"] in ("posted", "dry_run") else 1


def main():
    load_env()
    if not os.path.isdir(QUEUE_DIR):
        log.info("queue dir missing, skip")
        return 0
    os.chdir(QUEUE_DIR)
    subprocess.run(["git", "pull", "--rebase"], check=False)
    jobs = sorted(glob.glob("jobs/*.json"))
    if not jobs:
        return 0
    for jf in jobs:
        try:
            job = json.load(open(jf))
        except Exception as e:
            log.error(f"bad job file {jf}: {e}")
            continue
        jid = str(job.get("id", os.path.basename(jf)[:-5]))
        res_path = f"results/{jid}.json"
        lock = f"{STATE_DIR}/{jid}.started"
        if os.path.exists(res_path) or os.path.exists(lock):
            continue  # already done, or already started -> never redo
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(lock, "w") as f:
            f.write(str(time.time()))
        return run_job(job, jid, res_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
