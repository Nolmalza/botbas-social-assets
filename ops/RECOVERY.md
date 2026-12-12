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
