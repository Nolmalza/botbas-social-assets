# STATE — reels-engine

Single source of truth for the `reels-engine` service and `reels-worker` ops.
**Read this first; update it before you finish any change.**

## HEAD

- Production branch: `reels-engine` (`github.com/Nolmalza/botbas-social-assets`)
- Deployed on VPS `31.97.188.182` -> `/opt/reels-engine`, Docker container `reels-engine`, port `8090`
- HEAD: see `git log -1 --oneline` on branch `reels-engine` (this file is committed with the change it describes)

## CURRENT STATUS (2026-12-12)

- **Render engine**: FastAPI + ffmpeg; `/render`, `/jobs/{id}`, `/files/{id}.mp4`, `/assets`, `/health`.
  Verified live: `/health` = `{"ok":true,"queue":0}`.
- **TTS**: provider `edge` (default, free) with rate `+15%` and WordBoundary karaoke timings;
  ElevenLabs kept as a legacy provider; Google Chirp 3 HD prepared but inactive.
  Verified: real render of `sample_job.json` -> 21.33 s, `tts_provider=edge`, `chars_billed=0`,
  Thai subtitles highlight word by word.
- **Voice map** `config/voices.json` (copied into the image at `/app/config/voices.json`):
  **one single voice for everything** — `BAS2`, `Mali`, `Oaw1`, legacy id `7XW5JhaNn90bnFojQ5DA` and
  the default all resolve to `th-TH-NiwatNeural` (owner order 2026-12-12; no per-character voice
  split). `EDGE_FALLBACK_VOICES` is empty; the 3-attempt retry in `app/tts.py` handles transient
  Edge `NoAudioReceived` failures.
- **Worker**: `ops/reels_worker.py` + `reels-worker.service` (oneshot, flock) + `reels-worker.timer`
  (every 60 s), logrotate 14 days. Installed and active on the VPS. Queue `/opt/reels-queue`
  (branch `reels-queue`) is read-only here (pull only, never push); state lives in
  `/opt/reels-queue-state` (`<id>.started` claimed atomically before render, `<id>.json` outcome;
  a claimed job is never retried automatically).
- **Webhook**: `MAKE_REELS_WEBHOOK` is **blank** on the VPS -> every job ends `dry_run`, no outbound
  Make call. Verified with a local uncommitted test job (render + `dry_run`, second run skipped,
  test job/state removed afterwards).
- **Facebook publisher** `ops/publisher.py` + `reels-publisher.service` / `reels-publisher.timer`:
  **disabled and inactive — do not enable.**
- **Alignment (optional)**: `app/align_ctc.py` is a genuine CPU CTC Viterbi aligner using
  `airesearch/wav2vec2-large-xlsr-53-th`; tested on the VPS host venv `/opt/align-venv`
  (mean word-start error 70 ms vs Edge's own timings on a 4.9 s Thai clip). Not installed in the
  engine image; `requirements-align.txt` is host-side only.
- **Backups**: `ops/backup.sh` (daily 03:17 cron `/etc/cron.d/reels-engine-backup`) archives `.env`,
  `config/`, `data/tts_cache`, `data/jobs`, `data/music_history.json` and `/opt/reels-queue-state`;
  a fresh archive was verified to contain `config/voices.json` and `reels-queue-state/`.

## DO NOT TOUCH

- `ops/publisher.py`, `reels-publisher.service`, `reels-publisher.timer` — keep inactive/disabled.
- `ops/restore.sh`, `/etc/cron.d/reels-engine-backup` — leave as is.
- `/opt/reels-queue` — read-only (pull only). Never commit or push queue changes from this repo.
- `.env` — never commit, never print; only the engine/worker read it.
- Thai production strings (brand, CTA, captions) — unchanged unless the owner asks.

## PENDING TASKS

- Set `MAKE_REELS_WEBHOOK` in `/opt/reels-engine/.env` when the owner is ready to let Make consume
  finished renders (until then every job is `dry_run`).
- Choose the Google Chirp 3 HD Thai voice and fill `GOOGLE_TTS_API_KEY` before enabling
  `TTS_PROVIDER=google`; karaoke there needs `app/align_ctc.py` (the REST API returns no timings).
- Optional throughput knob: `WORKER_MAX_JOBS` (default 1 job per minute).

## NEXT ACTION

Owner decision on the Make webhook URL; nothing else blocks the worker or the Edge TTS pipeline.

## LAST UPDATED

2026-12-12 (Asia/Bangkok) — Edge TTS karaoke + worker + voice map + backup/RECOVERY updates.
