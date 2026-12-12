# Backup & recovery — reels-engine (บ้านนี้มีดี by ซี Reels)

## What is backed up, where
| Piece | Where it lives | Backup |
|---|---|---|
| Engine code | GitHub `Nolmalza/botbas-social-assets`, branch `reels-engine` | git (every change is a commit) |
| `.env` (ElevenLabs key, voice, token, settings) | VPS `/opt/reels-engine/.env` | daily `ops/backup.sh` → `/opt/backups/reels-engine/` (chmod 600) |
| Voice cache (paid audio) | VPS `data/tts_cache/` | daily `ops/backup.sh` |
| Music anti-repeat history, job records | VPS `data/` | daily `ops/backup.sh` |
| Make scenario 6940105 | Make | `ops/make-reels-scenario.blueprint.json` (token/URL/connection masked) |
| Scheduled task prompts | Claude scheduled tasks | `ops/scheduled-task-reels.md` + the `shopee-affiliate-fb-reels` skill |
| Products, post log, settings | Google Sheet `1IKNyEA6vhfeQH8Z6SYcLMTHHv5_fsdO66cOYDSf1XtE` | Google version history (File → Version history) |

Daily backup runs at 03:17 server time (`/etc/cron.d/reels-engine-backup`), keeps 14 days (`BACKUP_KEEP_DAYS`), log at `/opt/backups/reels-engine/backup.log`.
Optional offsite copy: install rclone, configure a remote (e.g. Google Drive), then set `BACKUP_RCLONE_REMOTE=gdrive:reels-engine-backup` in `.env`.
Backups contain the ElevenLabs key: never put them in a public place.

## Restore on the same VPS
`sudo bash /opt/reels-engine/ops/restore.sh` (latest) or pass a file path. It saves the current .env as `.env.before-restore-*`, restores, rebuilds and checks /health.

## Rebuild on a new VPS
1. Install Docker; `git clone -b reels-engine --single-branch --depth 1 https://github.com/Nolmalza/botbas-social-assets /opt/reels-engine`
2. Copy the newest backup archive to `/opt/backups/reels-engine/` and run `sudo bash /opt/reels-engine/ops/restore.sh`
3. New IP? Update `PUBLIC_URL` in .env (`docker compose up -d`), the 3 URLs in the Make scenario, and the ElevenLabs key IP restriction.
4. `sudo bash /opt/reels-engine/ops/install-backup.sh` to re-create the daily backup.

## Rebuild the Make scenario
Make → Create scenario → ⋯ → Import Blueprint → `ops/make-reels-scenario.blueprint.json`; replace `{{ENGINE_URL}}` (3×) and `{{ENGINE_TOKEN}}` (3×), choose the Facebook Pages connection in the 4 Facebook modules, scheduling = on-demand, activate. Update the scenario id in the scheduled task prompt if it changed.

## Self-publisher — reels-queue (2026-12-12)

The VPS posts Facebook Reels/photos itself; it no longer depends on Make. (Voice/TTS is unchanged —
a separate voice change is ordered separately.)

- **Queue**: GitHub branch `reels-queue` (orphan) of `Nolmalza/botbas-social-assets`, cloned at
  `/opt/reels-queue`. `jobs/*.json` = work items, `results/*.json` = outcomes (pushed back to GitHub).
- **Locks**: `/opt/reels-queue-state/` (outside git). `<id>.started` is written the moment a job starts;
  a locked job is never re-posted automatically, even after an error (delete the lock to retry by hand).
- **Publisher**: `/opt/reels-engine/ops/publisher.py`, run every minute by `reels-publisher.timer`
  (flock-guarded, one job per run). Log `/var/log/reels-publisher.log` (logrotate keeps 14 days; no tokens).
- **Job format**:
  - Video: `{"id","page_id","job_json","caption","comment"}` — `job_json` is the render payload (scenes, voice, …).
  - Photo: `{"id","page_id","type":"photo","image_url","caption","comment"}` — posts `/{page_id}/photos`.
- **PUBLISH_ENABLED** (`.env`): `0` (default) = render only → result `dry_run`; `1` = actually post to Facebook.
- **Result** `results/<id>.json`: `{"id","status":"posted"|"dry_run"|"error","video_id","comment_id","video_url","duration","error"}`.
- Page token per page_id: `.env` `FB_PAGE_TOKEN_<page_id>`. GitHub token: `.env` `GITHUB_TOKEN` (used via git
  credential helper — never embed the token in a URL).

### Restore / recover
- Queue state (locks) is inside the daily `ops/backup.sh` archive as `reels-queue-state/`; after
  `restore.sh` it is moved back to `/opt/reels-queue-state` automatically.
- Re-clone the queue: `git clone --branch reels-queue --single-branch https://github.com/Nolmalza/botbas-social-assets /opt/reels-queue`.
- Dry-run test (no cost, no post): set `.env` `TTS_PROVIDER=dummy` + `PUBLISH_ENABLED=0`, drop a job into
  `jobs/`, run `python3 /opt/reels-engine/ops/publisher.py`, check `results/<id>.json` = `dry_run`, then restore TTS.

## Worker — queue → render → Make webhook (2026-12-12)

The Make-based flow now goes through `ops/reels_worker.py` instead of the Facebook publisher.
`ops/publisher.py` / `reels-publisher.service` / `reels-publisher.timer` must stay disabled and
inactive (Facebook posting is not part of this flow).

- **Queue**: `/opt/reels-queue` (GitHub branch `reels-queue`) is **read-only** here — the worker only
  runs `git pull --rebase` and never commits or pushes. `jobs/*.json` = work items, sorted by filename.
- **Job fields**: `{"id", "created_at" (ISO-8601), "page_id", "job_json", "caption", "comment"}`.
- **State (outside git)**: `/opt/reels-queue-state/`. `<id>.started` is created atomically before the
  render starts; `<id>.json` holds the outcome. If **any** `<id>.*` state file exists the job is
  skipped forever — a claimed job is **never** retried automatically, not even after an error.
- **Validation**: missing/unparsable `created_at`, `created_at` more than 5 min in the future, or a
  job id that is not `[A-Za-z0-9._-]{1,64}` → logged and skipped, nothing claimed, no retry later.
  A job older than 2 h → state `skipped_old`.
- **Render**: `POST http://127.0.0.1:8090/render` (X-API-Key = `ENGINE_TOKEN`), poll `/jobs/<id>`
  every 15 s for up to 15 min.
- **Webhook**: `MAKE_REELS_WEBHOOK` in `.env`.
  - blank → status `dry_run`, **no outbound call at all** (current production setting);
  - 2xx → `sent`; non-2xx → `webhook_failed`;
  - timeout/connection error after the request was sent → `webhook_uncertain` and **no retry**
    (a second POST could double-post). Clear the state file by hand only after checking Make.
- **Retention**: state files older than `KEEP_DAYS` (default 3) are pruned each run. Rendered MP4s
  stay under the engine's own `KEEP_DAYS` janitor.
- **Schedule**: `reels-worker.timer` (every 60 s, `reels-worker.service` is `oneshot` + `flock`),
  installed by `bash ops/install-worker.sh [--no-start]`; log `/var/log/reels-worker.log`
  (logrotate 14 days, `/etc/logrotate.d/reels-worker`).
- **Log hygiene**: the worker sanitises every line — tokens, `X-API-Key`/`Authorization` values and
  URL query strings never reach the log or the state file.

## Voices / TTS (2026-12-12)

- Default provider **Edge TTS** (`TTS_PROVIDER=edge`), rate `+15%`, karaoke timings from
  WordBoundary events (per Thai word); if the service sends no word boundaries the renderer falls
  back to proportional phrase timings.
- Voice map lives in `config/voices.json` (single source for all providers) and is deliberately
  **one voice for every alias** (owner order 2026-12-12): `BAS2`, `Mali`, `Oaw1`, the legacy id
  `7XW5JhaNn90bnFojQ5DA` and the default voice all speak with `th-TH-NiwatNeural`. Do not restore a
  per-character split without an explicit owner order. `EDGE_FALLBACK_VOICES` is empty; transient
  Edge `NoAudioReceived` errors are absorbed by the 3-attempt retry in `app/tts.py`, and any fallback
  that is configured later is still logged and counted (`tts_voice_fallbacks`) — never silent.
- TTS cache `data/tts_cache/<key>.{mp3,json}` is keyed on **provider + voice + model + rate + text**,
  so a voice change never reuses another voice's audio. `chars_billed` stays 0 for Edge.
- **Google Chirp 3 HD**: code and config are prepared (`providers.google`, `chirp-3-hd`, `th-TH`),
  but `GOOGLE_TTS_API_KEY` is blank and the voice is not chosen — any `TTS_PROVIDER=google` call
  fails fast with "not configured" instead of calling the paid API. Google's REST API returns no word
  timings, so karaoke there needs `app/align_ctc.py` (below).
- **Forced alignment (optional, host-side)**: `app/align_ctc.py` is a genuine CPU CTC Viterbi aligner
  over the Thai wav2vec2 model `airesearch/wav2vec2-large-xlsr-53-th`. It needs
  `pip install -r requirements-align.txt --index-url https://download.pytorch.org/whl/cpu` in a
  separate venv (`/opt/align-venv` on the VPS) and ~1.2 GB of model + ~1.5 GB RAM. It is **not**
  installed in the engine image (2 GB memory limit) and never fabricates timings: it either measures
  them or raises.
- Backups: `ops/backup.sh` now archives `config/` together with `.env`, the TTS cache, job records
  and `/opt/reels-queue-state`.
