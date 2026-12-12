# AGENTS — reels-engine

Rules for every agent working in this repository:

1. **Read `STATE.md` first** before making any plan or edits, and **update `STATE.md` after work** to reflect the new status, HEAD, pending tasks, and next action.
2. **Never commit `.env` or secrets** (API keys, tokens, webhooks, credentials) in code, comments, docs, or examples, and never log tokens, auth headers, or URLs with query strings.
3. **Never push to the queue repo** (`/opt/reels-queue`). Treat it as strictly read-only (`git pull --rebase` only).
4. **Never enable or start `reels-publisher`** (`ops/publisher.py`, `reels-publisher.service`, `reels-publisher.timer`). Use `reels-worker.timer` / `ops/reels_worker.py` instead.
5. **Validate before committing**: run `python -m py_compile` on modified Python files and `bash -n` on modified shell scripts, and ensure LF line endings.
6. **Keep Thai production strings unchanged** (brand names, CTAs, UI/caption text) unless explicitly instructed by the owner.
