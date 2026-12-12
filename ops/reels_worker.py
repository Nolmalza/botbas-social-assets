#!/usr/bin/env python3
"""reels-queue worker: render queued jobs via reels-engine and forward to a Make webhook.

Pulls /opt/reels-queue (read-only, never pushes), validates queued jobs under
jobs/*.json, atomically claims each job in /opt/reels-queue-state/<id>.started
before rendering, renders via the local reels-engine HTTP API, and forwards the
completed video metadata to MAKE_REELS_WEBHOOK (or records dry_run if blank).
"""

import argparse
from datetime import datetime, timezone
import glob
import json
import logging
import os
import re
import subprocess
import sys
import time
from typing import Any

import requests

QUEUE_DIR = os.environ.get("QUEUE_DIR", "/opt/reels-queue")
STATE_DIR = os.environ.get("STATE_DIR", "/opt/reels-queue-state")
ENV_PATH = os.environ.get("ENV_FILE", "/opt/reels-engine/.env")
LOG_PATH = os.environ.get("LOG_PATH", "/var/log/reels-worker.log")

JOB_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MAX_FUTURE_SECONDS = 300.0
MAX_AGE_SECONDS = 7200.0
PULL_TIMEOUT_SECONDS = 120
RENDER_POLL_INTERVAL = 15.0
RENDER_TIMEOUT_SECONDS = 900.0
WEBHOOK_TIMEOUT_SECONDS = 30
SANITIZE_MAX_LEN = 300

_URL_QUERY_RE = re.compile(r"(https?://[^\s?\"'<>]+)\?[^\s\"'<>]*")
_HEADER_SECRET_RE = re.compile(
    r"(?i)[\"']?(?:x-api-key|authorization)[\"']?\s*[:=]\s*"
    r"(?:(?:bearer|oauth|basic)\s+)?[^\s,;}\'\"\]]+"
)
_BARE_HEADER_RE = re.compile(r"(?i)\b(?:x-api-key|authorization)\b")
_KV_SECRET_RE = re.compile(
    r"(?i)\b(?:[a-z0-9_.-]*(?:token|key))\s*=\s*[^\s&,\"'<>;\]]+"
)

log = logging.getLogger("reels-worker")


def sanitize(msg: Any, limit: int = SANITIZE_MAX_LEN) -> str:
    """Strip secrets, auth headers, and URL query strings; cap length at 300."""
    text = "" if msg is None else str(msg)
    text = text.replace("\r", " ").replace("\n", " ")
    text = _URL_QUERY_RE.sub(r"\1", text)
    text = _HEADER_SECRET_RE.sub("[REDACTED]", text)
    text = _KV_SECRET_RE.sub("[REDACTED]", text)
    text = _BARE_HEADER_RE.sub("[REDACTED]", text)
    return text[:limit]


def log_info(msg: str) -> None:
    log.info(sanitize(msg))


def log_warning(msg: str) -> None:
    log.warning(sanitize(msg))


def log_error(msg: str) -> None:
    log.error(sanitize(msg))


def setup_logging(log_path: str = LOG_PATH) -> None:
    logging.basicConfig(
        filename=log_path,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)


def load_env(path: str = ENV_PATH) -> None:
    """Load KEY=VALUE pairs from env file into os.environ via setdefault.

    Optional surrounding double quotes are stripped. Values are never printed.
    """
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if not key:
                continue
            if len(val) >= 2 and val.startswith('"') and val.endswith('"'):
                val = val[1:-1]
            os.environ.setdefault(key, val)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return now_utc().isoformat()


def parse_created_at(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp (accepting trailing 'Z') into aware UTC datetime."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def prune_state_files(state_dir: str, keep_days: float) -> int:
    """Delete files directly in state_dir whose mtime is older than keep_days."""
    if not os.path.isdir(state_dir):
        log_info(f"pruned state files count=0 keep_days={keep_days}")
        return 0
    cutoff = time.time() - keep_days * 86400.0
    removed = 0
    for name in os.listdir(state_dir):
        path = os.path.join(state_dir, name)
        try:
            if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                os.remove(path)
                removed += 1
        except OSError:
            continue
    log_info(f"pruned state files count={removed} keep_days={keep_days}")
    return removed


def pull_queue(queue_dir: str) -> int:
    """Run git pull --rebase in queue_dir with 120s timeout. Never pushes."""
    try:
        proc = subprocess.run(
            ["git", "pull", "--rebase"],
            cwd=queue_dir,
            timeout=PULL_TIMEOUT_SECONDS,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        rc = 124
    except OSError:
        rc = -1
    log_info(f"pull rc={rc}")
    return rc


def state_exists(state_dir: str, job_id: str) -> bool:
    """Return True if any <id>.* state file exists in state_dir."""
    if not os.path.isdir(state_dir):
        return False
    prefix = f"{job_id}."
    for name in os.listdir(state_dir):
        if name.startswith(prefix):
            return True
    return False


def claim_job(state_dir: str, job_id: str) -> bool:
    """Atomically create <state_dir>/<job_id>.started before any render."""
    os.makedirs(state_dir, exist_ok=True)
    lock_path = os.path.join(state_dir, f"{job_id}.started")
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return False
    try:
        os.write(fd, f"{time.time():.6f}\n".encode("ascii"))
    finally:
        os.close(fd)
    return True


def write_state_json(state_dir: str, job_id: str, state: dict[str, Any]) -> None:
    """Atomically write <state_dir>/<job_id>.json."""
    os.makedirs(state_dir, exist_ok=True)
    dest = os.path.join(state_dir, f"{job_id}.json")
    tmp = os.path.join(state_dir, f".tmp-{job_id}-{os.getpid()}.json")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, dest)


def render_job(
    job_json: Any,
    engine_port: str,
    engine_token: str,
    on_render_id: Any = None,
) -> tuple[str, Any, str]:
    """POST /render then poll /jobs/<render_id> every 15s up to 15 min."""
    if isinstance(job_json, str):
        job_json = json.loads(job_json)
    if not isinstance(job_json, dict):
        raise ValueError("job_json must be a JSON object")

    base_url = f"http://127.0.0.1:{engine_port}"
    headers = {"X-API-Key": engine_token}
    resp = requests.post(f"{base_url}/render", json=job_json, headers=headers, timeout=30)
    resp.raise_for_status()
    body = resp.json()
    render_id = body.get("job_id")
    if not render_id or not isinstance(render_id, str):
        raise RuntimeError("engine /render response missing job_id")
    if on_render_id is not None:
        on_render_id(render_id)

    deadline = time.monotonic() + RENDER_TIMEOUT_SECONDS
    while True:
        st = requests.get(f"{base_url}/jobs/{render_id}", headers=headers, timeout=30)
        st.raise_for_status()
        data = st.json()
        status = data.get("status")
        if status == "done":
            return render_id, data.get("duration"), str(data.get("video_url") or "")
        if status == "error":
            raise RuntimeError(f"render error: {data.get('error')}")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("render timed out after 15 min")
        time.sleep(min(RENDER_POLL_INTERVAL, remaining))


def resolve_video_url(engine_video_url: str, public_url: str, render_id: str) -> str:
    """Use engine video_url if full http(s) URL, else build from PUBLIC_URL."""
    if engine_video_url.startswith("http://") or engine_video_url.startswith("https://"):
        return engine_video_url
    return public_url.rstrip("/") + "/files/" + render_id + ".mp4"


def process_claimed_job(
    job: dict[str, Any],
    job_id: str,
    created_at_raw: str,
    state_dir: str,
) -> bool:
    """Render a claimed job and deliver webhook. Returns True on success/dry_run."""
    t0 = time.monotonic()
    state: dict[str, Any] = {
        "id": job_id,
        "status": "error",
        "created_at": created_at_raw,
        "claimed_at": iso_now(),
        "finished_at": None,
        "render_id": None,
        "video_url": None,
        "duration": None,
        "webhook": "not_attempted",
        "error": None,
    }
    engine_port = os.environ.get("ENGINE_PORT", "8090") or "8090"
    engine_token = os.environ.get("ENGINE_TOKEN", "")
    public_url = os.environ.get("PUBLIC_URL", "")
    webhook_url = os.environ.get("MAKE_REELS_WEBHOOK", "").strip()

    def _record_render_id(rid: str) -> None:
        state["render_id"] = rid

    try:
        try:
            render_id, duration, engine_video_url = render_job(
                job.get("job_json"),
                engine_port=engine_port,
                engine_token=engine_token,
                on_render_id=_record_render_id,
            )
            video_url = resolve_video_url(engine_video_url, public_url, render_id)
            state["render_id"] = render_id
            state["duration"] = duration
            state["video_url"] = video_url
            log_info(f"job {job_id}: render done render_id={render_id} duration={duration}s")
        except Exception as exc:
            state["status"] = "error"
            state["webhook"] = "not_attempted"
            state["error"] = sanitize(f"{type(exc).__name__}: {str(exc)[:SANITIZE_MAX_LEN]}")
            elapsed = time.monotonic() - t0
            log_error(f"job {job_id}: render failed ({state['error']}) elapsed={elapsed:.1f}s")
            return False

        payload = {
            "job_id": job_id,
            "page_id": "" if job.get("page_id") is None else job.get("page_id"),
            "video_url": video_url,
            "caption": "" if job.get("caption") is None else job.get("caption"),
            "comment": "" if job.get("comment") is None else job.get("comment"),
        }

        if not webhook_url:
            state["status"] = "dry_run"
            state["webhook"] = "dry_run"
            elapsed = time.monotonic() - t0
            log_info(
                f"job {job_id}: dry_run (no webhook configured) "
                f"duration={duration}s elapsed={elapsed:.1f}s"
            )
            return True

        try:
            resp = requests.post(webhook_url, json=payload, timeout=WEBHOOK_TIMEOUT_SECONDS)
        except Exception as exc:
            state["status"] = "webhook_uncertain"
            state["webhook"] = "uncertain"
            state["error"] = sanitize(f"{type(exc).__name__}: {str(exc)[:SANITIZE_MAX_LEN]}")
            elapsed = time.monotonic() - t0
            log_error(
                f"job {job_id}: webhook=uncertain ({state['error']}) elapsed={elapsed:.1f}s"
            )
            return False

        elapsed = time.monotonic() - t0
        if 200 <= resp.status_code < 300:
            state["status"] = "sent"
            state["webhook"] = "sent"
            log_info(
                f"job {job_id}: webhook=sent status={resp.status_code} "
                f"duration={duration}s elapsed={elapsed:.1f}s"
            )
            return True

        state["status"] = "webhook_failed"
        state["webhook"] = "failed"
        state["error"] = f"HTTP {resp.status_code}"
        log_error(
            f"job {job_id}: webhook=failed status={resp.status_code} elapsed={elapsed:.1f}s"
        )
        return False
    finally:
        state["finished_at"] = iso_now()
        write_state_json(state_dir, job_id, state)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="reels_worker.py",
        description=(
            "Process queued reels jobs: pull /opt/reels-queue (read-only), render via "
            "local reels-engine, and POST completed metadata to MAKE_REELS_WEBHOOK."
        ),
    )
    parser.add_argument(
        "--dry-run-no-pull",
        action="store_true",
        help="Skip 'git pull --rebase' in QUEUE_DIR (for local tests).",
    )
    return parser.parse_args(argv)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    load_env(ENV_PATH)
    setup_logging(LOG_PATH)

    keep_days = _env_float("KEEP_DAYS", 3.0)
    max_jobs = _env_int("WORKER_MAX_JOBS", 1)

    prune_state_files(STATE_DIR, keep_days)

    if not os.path.isdir(QUEUE_DIR):
        log_info("queue dir missing, skip")
        return 0

    os.chdir(QUEUE_DIR)
    if not args.dry_run_no_pull:
        pull_queue(QUEUE_DIR)

    job_files = sorted(glob.glob(os.path.join("jobs", "*.json")))
    processed = 0
    had_failure = False

    for jf in job_files:
        if processed >= max_jobs:
            break
        basename = os.path.basename(jf)
        try:
            with open(jf, encoding="utf-8") as fh:
                job = json.load(fh)
            if not isinstance(job, dict):
                raise ValueError("job root must be a JSON object")
        except Exception as exc:
            log_error(f"bad job file {basename}: {type(exc).__name__}: {str(exc)[:120]}")
            continue

        fallback_id = basename[:-5] if basename.endswith(".json") else basename
        raw_id = job.get("id")
        job_id = str(raw_id if raw_id not in (None, "") else fallback_id)
        if not JOB_ID_RE.fullmatch(job_id):
            log_warning(f"invalid job id in {basename}")
            continue

        created_at_raw = job.get("created_at")
        created_dt = parse_created_at(created_at_raw)
        if created_dt is None:
            log_warning(f"job {job_id}: bad created_at")
            continue

        age_seconds = (now_utc() - created_dt).total_seconds()
        if age_seconds < -MAX_FUTURE_SECONDS:
            log_warning(f"job {job_id}: future created_at")
            continue

        if state_exists(STATE_DIR, job_id):
            log_info(f"skip {job_id}: state exists")
            continue

        if age_seconds > MAX_AGE_SECONDS:
            skipped_state = {
                "id": job_id,
                "status": "skipped_old",
                "created_at": str(created_at_raw),
                "claimed_at": None,
                "finished_at": iso_now(),
                "render_id": None,
                "video_url": None,
                "duration": None,
                "webhook": "not_attempted",
                "error": None,
            }
            write_state_json(STATE_DIR, job_id, skipped_state)
            log_info(f"skip {job_id}: skipped_old age={int(age_seconds)}s")
            continue

        if not claim_job(STATE_DIR, job_id):
            log_info(f"skip {job_id}: state exists")
            continue

        log_info(f"job {job_id}: claimed")
        processed += 1
        ok = process_claimed_job(job, job_id, str(created_at_raw), STATE_DIR)
        if not ok:
            had_failure = True

    log_info(f"run done processed={processed}")
    return 1 if had_failure else 0


if __name__ == "__main__":
    sys.exit(main())
