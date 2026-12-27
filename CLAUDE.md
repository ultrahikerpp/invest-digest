# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Install dependencies
./venv/bin/python -m pip install -r requirements.txt

# Fetch new episodes, transcribe, and summarize → sends review notification email; also emails pending subscribers their confirmation link
./venv/bin/python runner.py run

# Fetch a single channel only
./venv/bin/python runner.py run --channel <channel_id>

# Approve all pending episodes: hashtags + cards + video + auto-deploy
./venv/bin/python runner.py approve

# Re-generate ALL episode summaries with current prompt, then approve + deploy
./venv/bin/python runner.py reprocess
./venv/bin/python runner.py reprocess --channel <channel_id>   # single channel only (also scopes the auto-approve)
./venv/bin/python runner.py reprocess --channel <channel_id> --limit <n>  # cap episodes regenerated this run; re-run to continue

# Regenerate the static site (docs/)
./venv/bin/python runner.py build

# Build + commit + push to GitHub Pages; also emails subscribers if this ISO week's weekly digest article exists and hasn't been sent yet
./venv/bin/python runner.py deploy

# Generate PNG cards for a video
./venv/bin/python runner.py cards <video_id>

# Generate MP4 video from cards
./venv/bin/python runner.py video <video_id>

# One-time Claude browser login setup (run before first use)
./venv/bin/python runner.py setup-browser

# Use ChatGPT instead of Claude for any AI-calling command (default is claude)
./venv/bin/python runner.py run --provider chatgpt
./venv/bin/python runner.py setup-browser --provider chatgpt   # one-time chatgpt.com login check

# Use the local Claude Code CLI (`claude -p`) instead of browser automation — no Chrome cookies / DOM selectors.
# Uses Claude Code's login + quota; every failure raises (nothing is saved as a summary). Card points use JSON Schema + 1 retry.
./venv/bin/python runner.py run --provider claude-cli
./venv/bin/python runner.py setup-browser --provider claude-cli   # checks `claude auth status`

# Same idea with the Codex CLI (`codex exec`); needs `codex login` once. Runs in a throwaway HOME/CODEX_HOME (only a copy of auth.json; a refreshed token is synced back).
./venv/bin/python runner.py run --provider codex-cli
./venv/bin/python runner.py setup-browser --provider codex-cli    # checks `codex login status`

# Smart refresh all earnings in earnings_watchlist.json (skip if fresh, update numbers if same quarter, full refresh if new quarter)
./venv/bin/python runner.py refresh-earnings
./venv/bin/python runner.py refresh-earnings --deploy  # refresh + build + deploy
./venv/bin/python runner.py refresh-earnings --force   # force full refresh for all tickers

# Synthesize cross-channel weekly digest from past 7 days and save for review (does NOT email — run `deploy` once it's reviewed)
./venv/bin/python runner.py weekly
./venv/bin/python runner.py weekly-digest   # send the subscriber email directly, without regenerating the digest article

# Preview static site locally
./venv/bin/python -m http.server 8000 -d docs

# Crontab (only the Saturday 10am earnings refresh; `run` and `weekly-digest` are run by hand)
# 0 10 * * 6 cd /path/to/investment-digest && ./venv/bin/python runner.py refresh-earnings --deploy >> data/runner.log 2>&1
# Cron pushes over SSH with a repo-only deploy key (repo-level core.sshCommand → ~/.ssh/invest_digest_deploy); HTTPS + osxkeychain can't authenticate under cron.
```

**Workflow:** `run` fetches + summarises → sends review email → user reviews → `approve` generates hashtags/cards/video + auto-deploys to GitHub Pages.

**API Key setup:** Copy `.env.example` to `.env` and set `GMAIL_APP_PASSWORD`. The `.env` file is gitignored and never committed.

## Production

- Production = https://ultrahikerpp.github.io/invest-digest/ (GitHub Pages, `main` /docs). Any push to `main` that changes docs/ publishes it.
- The repo is PUBLIC. Everything under docs/ is also served on the site.
- No staging environment. Local preview only.
- Supabase holds real subscribers. These commands can email them: `deploy`, `approve`, `reprocess` (it ends with `approve`), `weekly-digest`, `send-confirmations`, `run` (it ends with `send-confirmations`, with or without `--channel`), and `refresh-earnings --deploy` (it ends with `deploy`).
- Local commands use production directly. `runner.py` reads the Supabase and Gmail settings from `.env`, or from the environment when `.env` does not define them. There is no development Supabase project.
- `GMAIL_APP_PASSWORD` in `.env` is the production sender credential.

## Architecture

Local-only Python scripts + GitHub Pages static site. No web server required.

### Local Scripts (project root)

- **`runner.py`** — Main CLI. Commands: `run`, `approve`, `build`, `cards`, `video`, `deploy`, `notify`, `setup-browser`. Reads channels from `channels.json`, uses SQLite DB for status tracking, imports functions from `backend/`.

- **`build_site.py`** — Static site generator. Reads `data/summaries/**/*.md` → writes `docs/data/episodes.json` + copies `docs/summaries/*.md`.

- **`channels.json`** — Channel configuration. Add new channels here. Optional `summary_style` field selects a channel-specific summary prompt (`"gooaye_notes"` = topic-based notes with 聽眾 QA / 投資心法 sections for Gooaye 股癌; `"topic_notes"` = topic-based notes with 關鍵數據 / 投資觀念 sections for daily news-style channels, pair with `host_name` for the 「◯◯認為」 voice; omit for the generic six-section format).

### Backend (`backend/`)

- **`worker.py`** — Core functions imported by `runner.py`:
  1. `get_latest_videos(channel_id)` — YouTube RSS feed
  2. `get_youtube_transcript(video_id)` — Downloads audio + Whisper transcription
  3. `generate_summary(transcript, title)` — delegates to `ai_provider`, which picks the module for `--provider`
  4. `send_notification_email(subject, body)` — Gmail SMTP

- **`claude_browser.py`** — Claude AI via browser automation (Playwright + Chrome cookies):
  - `generate_summary()` — investment summary from transcript
  - `generate_hashtags()` — 5 keyword hashtags
  - `generate_card_points()` — bullet points for each card section

- **`ai_provider.py`** — dispatches `--provider` (`claude` / `chatgpt` browser modules, `claude-cli`, `codex-cli`). **`ai_tasks.py`** holds provider-agnostic prompt assembly + parsing on top of a bare `chat()`; **`claude_cli.py`** supplies `chat()` / `chat_json()` via `claude -p` (empty temp cwd, tools + MCP + user settings disabled so transcript text can't reach other tools). **`codex_cli.py`** does the same via `codex exec` (isolated temp HOME/CODEX_HOME, shell/apps/plugins/web disabled, schema made OpenAI-strict, bypasses terminal-wrapper shims that inject MCP). Summaries/earnings raise `AIGenerationError` on failure; `runner.py` skips the episode instead of saving a placeholder. The browser modules still carry their own copies of the task functions.

- **`card_generator.py`** — Generates PNG summary cards (Pillow)
- **`video_maker.py`** — Assembles PNG cards into MP4

### Static Site (`docs/`)

- **`docs/index.html`** — Vanilla JS SPA for GitHub Pages. Fetches `data/episodes.json` and `summaries/*.md` statically. Hash routing (`#/channel/<id>`). Content is static; the browser also calls Supabase REST (subscribe / confirm / unsubscribe, config in `data/subscribe_config.json`) and GoatCounter (view counts).
- **`docs/data/episodes.json`** — Generated episode index (by `build_site.py`)
- **`docs/summaries/*.md`** — Copied summary files

### Data Layer (`data/`)

- **`data/subscriptions.db`** — SQLite; stores processed video_ids for deduplication
- **`data/summaries/*.md`** — Markdown summaries with YAML frontmatter (source of truth)
- **`data/transcripts/`** — Raw Whisper output (local only, gitignored)
- **`data/cards/`** — PNG card images (local only)
- **`data/videos/`** — MP4 videos (local only)

### Frontmatter Format

```
---
title: EP639 | 🐗
video_id: Y3UKwjPIVeE
channel_id: UC23rnlQU_qE3cec9x709peA
channel_name: Gooaye 股癌
published: 2026-02-27
processed: 2026-02-27
---
```

### Key Design Decisions

- **No web server**: Static GitHub Pages site; all data pre-generated at build time.
- **No YouTube Data API key**: RSS feeds for video listing.
- **No paid AI API keys**: AI calls use an existing login, either a web UI (claude.ai / chatgpt.com via Playwright and Chrome's session cookies) or a local CLI (`claude -p` / `codex exec`), chosen with `--provider`.
- **Summaries as files**: Markdown files are the source of truth; `episodes.json` is derived.
- **Two-phase workflow**: `run` → `pending_review`; `approve` → `done` + auto-deploy.
- **Status tracking via SQLite**: `data/subscriptions.db` tracks `pending_review` / `done` per episode.
