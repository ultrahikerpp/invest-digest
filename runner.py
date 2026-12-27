#!/usr/bin/env python3
"""
Investment Digest Local Runner
Usage:
  python3 runner.py run                    # fetch all channels → transcribe → summarize → email review notice
  python3 runner.py run --channel <id>     # single channel
  python3 runner.py approve                # process all pending_review episodes: hashtags + cards + video + email
  python3 runner.py retry <video_id>       # retry failed summary for a single episode
  python3 runner.py reprocess              # regenerate ALL summaries with current prompt, then approve+deploy
  python3 runner.py reprocess --channel <id>          # single channel only
  python3 runner.py reprocess --channel <id> --limit <n>  # cap episodes regenerated this run (resumable)
  python3 runner.py reprocess --min-episode <n> --max-episode <n>  # restrict historical range
  python3 runner.py reprocess ... --no-deploy  # generate locally; deploy separately after a group
  python3 runner.py build                  # regenerate static site
  python3 runner.py cards <video_id>       # generate PNG cards
  python3 runner.py video <video_id>       # generate MP4 from cards
  python3 runner.py notify                 # generate video for latest episode per channel + email
  python3 runner.py deploy                 # build + push to GitHub Pages
  python3 runner.py shorts-cards <video_id> # generate Shorts 9:16 cards (hook + sections + CTA)
  python3 runner.py shorts-video <video_id> # assemble Shorts MP4 from Shorts cards
  python3 runner.py setup-browser           # one-time Claude login setup for browser automation
  python3 runner.py renormalize            # apply entity_aliases.json to all existing mentions in the DB
  python3 runner.py fix-dates              # fix relative published_at dates (e.g. '1 天前') in the DB
  python3 runner.py score <video_id>       # M1 (Claude) + M4 (rule) DQS scoring for one episode
  python3 runner.py score <video_id> --m4-only  # M4 only, skip Claude
  python3 runner.py score --all            # M4 only for all episodes
  python3 runner.py score --all --force    # M1 + M4 for all episodes
  python3 runner.py weekly                 # synthesize cross-channel weekly digest from past 7 days, then auto-send to subscribers (once per ISO week)
  python3 runner.py earnings <ticker>      # fetch quarterly earnings data + Claude analysis → docs/data/earnings/<ticker>.json
  python3 runner.py refresh-earnings       # smart refresh all tickers in earnings_watchlist.json
  python3 runner.py refresh-earnings --deploy  # refresh + build + deploy
  python3 runner.py refresh-earnings --force   # force full refresh (ignore staleness)
  python3 runner.py send-confirmations     # send confirmation emails to new subscribers
  python3 runner.py weekly-digest          # send weekly investment digest to subscribers directly (skips if already sent this ISO week)

  --provider claude|chatgpt|claude-cli|codex-cli applies to any command above that calls an AI
  provider (run, approve, retry, reprocess, cards, shorts-cards, notify,
  backfill-analysis, score, weekly, earnings, refresh-earnings, setup-browser).
  Default is claude. Example: python3 runner.py run --provider chatgpt

Crontab (daily at 8am):
  0 8 * * * cd /path/to/investment-digest && ./venv/bin/python runner.py run >> data/runner.log 2>&1
  0 9 * * 6 cd /path/to/investment-digest && ./venv/bin/python runner.py refresh-earnings --deploy >> data/runner.log 2>&1
  30 17 * * 0 cd /path/to/investment-digest && ./venv/bin/python runner.py weekly-digest >> data/runner.log 2>&1
"""

from __future__ import annotations

import sys
import json
import os
import re
import sqlite3
import subprocess
from pathlib import Path
from datetime import datetime

from backend.ai_tasks import AIGenerationError

BASE_DIR = Path(__file__).parent
CHANNELS_FILE = BASE_DIR / "channels.json"
DB_PATH = BASE_DIR / "data" / "subscriptions.db"
SUMMARIES_DIR = BASE_DIR / "data" / "summaries"
TRANSCRIPTS_DIR = BASE_DIR / "data" / "transcripts"
CARDS_DIR = BASE_DIR / "data" / "cards"
VIDEOS_DIR = BASE_DIR / "data" / "videos"
CARDS_SHORTS_DIR = BASE_DIR / "data" / "cards_shorts"
VIDEOS_SHORTS_DIR = BASE_DIR / "data" / "videos_shorts"
WIKI_BASE_DIR = Path("/Users/miroppp/Side Projects/LLM Wiki/raw/invest/podcast_summaries")
RESEARCH_DATA_BASE_DIR = Path("/Users/miroppp/Side Projects/ultra-invest-agent/research_data/podcast_summaries")

# ── Setup ─────────────────────────────────────────────────

def _ensure_dirs():
    for d in [SUMMARIES_DIR, TRANSCRIPTS_DIR, CARDS_DIR, VIDEOS_DIR,
              CARDS_SHORTS_DIR, VIDEOS_SHORTS_DIR]:
        d.mkdir(parents=True, exist_ok=True)


def _load_channels() -> list[dict]:
    if not CHANNELS_FILE.exists():
        print(f"ERROR: {CHANNELS_FILE} not found. Create it with channel config.", file=sys.stderr)
        sys.exit(1)
    with open(CHANNELS_FILE, encoding="utf-8") as f:
        data = json.load(f)
    channels = data.get("channels", [])
    for ch in channels:
        for key in ("channel_id", "name"):
            if not ch.get(key):
                print(f"ERROR: channels.json entry missing required key: {key}", file=sys.stderr)
                sys.exit(1)
    return [ch for ch in channels if ch.get("active", True)]


def _load_newsletters() -> list[dict]:
    if not CHANNELS_FILE.exists():
        return []
    with open(CHANNELS_FILE, encoding="utf-8") as f:
        data = json.load(f)
    newsletters = data.get("newsletters", [])
    return [nl for nl in newsletters if nl.get("active", True)]


def _get_channel_name(channel_id: str, channels: list[dict]) -> str:
    for ch in channels:
        if ch["channel_id"] == channel_id:
            return ch["name"]
    return channel_id


def _get_channel_style(channel_id: str | None, channels: list[dict]) -> str | None:
    """Return the channel's summary_style from channels.json (None = generic prompt)."""
    for ch in channels:
        if ch["channel_id"] == channel_id:
            return ch.get("summary_style")
    return None


def _get_channel_host(channel_id: str | None, channels: list[dict]) -> str | None:
    """Return the channel's host_name from channels.json (topic_notes 語氣詞)."""
    for ch in channels:
        if ch["channel_id"] == channel_id:
            return ch.get("host_name")
    return None


def _summary_matches_style(summary_text: str, style: str | None) -> bool:
    """True if an existing summary is already in the channel's summary_style
    format (used by reprocess to resume an interrupted batch)."""
    if style == "gooaye_notes":
        return bool(re.search(r"^#{2,4} 投資心法", summary_text, re.MULTILINE))
    if style == "topic_notes":
        # 舊六段式也有「關鍵數據」但沒有「本集主題總覽」；gooaye 相反。
        return bool(
            re.search(r"^#{2,4} 本集主題總覽", summary_text, re.MULTILINE)
            and re.search(r"^#{2,4} 關鍵數據", summary_text, re.MULTILINE)
        )
    return False


def _select_episodes(
    conn,
    status: str | None = None,
    channel_id: str | None = None,
    min_episode: int | None = None,
    max_episode: int | None = None,
):
    """Fetch episodes, optionally filtered by status, channel, and EP range."""
    query = "SELECT * FROM episodes"
    clauses, params = [], []
    if status:
        clauses.append("status=?")
        params.append(status)
    if channel_id:
        clauses.append("channel_id=?")
        params.append(channel_id)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    rows = conn.execute(query, params).fetchall()
    if min_episode is None and max_episode is None:
        return rows

    def episode_number(row) -> int | None:
        match = re.search(r"\bEP(\d+)\b", row["title"] or "", re.IGNORECASE)
        return int(match.group(1)) if match else None

    filtered = [
        row for row in rows
        if (number := episode_number(row)) is not None
        and (min_episode is None or number >= min_episode)
        and (max_episode is None or number <= max_episode)
    ]
    return sorted(filtered, key=episode_number, reverse=True)


def _copy_summary_by_wiki_dir(summary_path: Path, channel_id: str, base_dir: Path, label: str):
    """Copy a summary markdown file into base_dir/<wiki_dir>/ based on wiki_dir in channels.json."""
    if not base_dir.exists():
        return

    # Load all sources (channels + newsletters)
    all_sources = _load_channels() + _load_newsletters()
    wiki_dir = None
    for src in all_sources:
        if src["channel_id"] == channel_id:
            wiki_dir = src.get("wiki_dir")
            break

    if not wiki_dir:
        return

    dest_dir = base_dir / wiki_dir
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / summary_path.name

    import shutil
    shutil.copy2(summary_path, dest_path)
    print(f"  ✓ 已同步至 {label}：{dest_path}")


def _sync_to_wiki(summary_path: Path, channel_id: str):
    """Copy a summary markdown file to the external LLM Wiki based on wiki_dir in channels.json."""
    _copy_summary_by_wiki_dir(summary_path, channel_id, WIKI_BASE_DIR, "Wiki")


def _sync_to_research_data(summary_path: Path, channel_id: str):
    """Copy a summary markdown file to the ultra-invest-agent research_data based on wiki_dir in channels.json."""
    _copy_summary_by_wiki_dir(summary_path, channel_id, RESEARCH_DATA_BASE_DIR, "ultra-invest-agent research_data")


# ── Database ──────────────────────────────────────────────

def _get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS episodes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id TEXT NOT NULL,
            video_id TEXT NOT NULL UNIQUE,
            title TEXT,
            published_at TEXT,
            transcript_path TEXT,
            summary_path TEXT,
            processed INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # Migrate: add status column if it does not yet exist
    try:
        conn.execute("ALTER TABLE episodes ADD COLUMN status TEXT DEFAULT 'pending_review'")
    except sqlite3.OperationalError:
        pass  # Column already exists
    # Data fix: existing processed rows should be 'done', not 'pending_review'
    conn.execute("UPDATE episodes SET status='done' WHERE processed=1 AND status='pending_review'")
    conn.commit()

    # Init analysis tables (mentions + episode_industries)
    from backend.analyzer import init_tables as _init_analysis_tables
    _init_analysis_tables(conn)

    return conn


def _browser_failure_reason(summary_body: str) -> str | None:
    """Browser providers return a placeholder body instead of raising on failure.
    Return the failure reason if summary_body is that placeholder, else None."""
    marker = "瀏覽器摘要失敗："
    if marker not in summary_body:
        return None
    return summary_body.split(marker, 1)[-1].split("\n", 1)[0]


def _is_processed(conn, video_id: str) -> bool:
    row = conn.execute("SELECT id FROM episodes WHERE video_id=?", (video_id,)).fetchone()
    return row is not None


def _mark_processed(conn, channel_id: str, video: dict, transcript_path: str, summary_path: str):
    conn.execute("""
        INSERT OR IGNORE INTO episodes
        (channel_id, video_id, title, published_at, transcript_path, summary_path, processed)
        VALUES (?,?,?,?,?,?,1)
    """, (
        channel_id, video["video_id"], video["title"],
        video.get("published_at", ""), transcript_path, summary_path
    ))
    conn.commit()


def _mark_pending_review(conn, channel_id: str, video: dict, transcript_path: str, summary_path: str):
    conn.execute("""
        INSERT OR IGNORE INTO episodes
        (channel_id, video_id, title, published_at, transcript_path, summary_path, processed, status)
        VALUES (?,?,?,?,?,?,0,'pending_review')
    """, (
        channel_id, video["video_id"], video["title"],
        video.get("published_at", ""), transcript_path, summary_path
    ))
    conn.commit()


def _mark_done(conn, video_id: str):
    conn.execute(
        "UPDATE episodes SET status='done', processed=1 WHERE video_id=?",
        (video_id,)
    )
    conn.commit()


# ── Core worker functions (imported from backend/worker.py) ──

def _import_worker():
    """Lazy import to avoid loading Whisper on startup."""
    sys.path.insert(0, str(BASE_DIR))
    import backend.worker as w
    return w


def _extract_provider(args: list[str]) -> str:
    """Pull --provider <name> out of an argv-style list; default 'claude'; validate."""
    if "--provider" in args:
        i = args.index("--provider")
        if i + 1 >= len(args):
            print("ERROR: --provider requires a value (choices: claude, chatgpt, claude-cli, codex-cli)", file=sys.stderr)
            sys.exit(1)
        provider = args[i + 1]
        if provider not in ("claude", "chatgpt", "claude-cli", "codex-cli"):
            print(f"ERROR: unknown --provider {provider!r} (choices: claude, chatgpt, claude-cli, codex-cli)", file=sys.stderr)
            sys.exit(1)
        return provider
    return "claude"


def _strip_provider(args: list[str]) -> list[str]:
    """Remove --provider <name> from an args list, leaving other tokens untouched."""
    if "--provider" not in args:
        return args
    i = args.index("--provider")
    return args[:i] + args[i + 2:]


def _extract_limit(args: list[str]) -> int | None:
    """Pull --limit <n> out of an argv-style list; None means no limit."""
    if "--limit" not in args:
        return None
    i = args.index("--limit")
    if i + 1 >= len(args) or not args[i + 1].isdigit() or int(args[i + 1]) < 1:
        print("ERROR: --limit requires a positive integer", file=sys.stderr)
        sys.exit(1)
    return int(args[i + 1])


def _strip_limit(args: list[str]) -> list[str]:
    """Remove --limit <n> from an args list, leaving other tokens untouched."""
    if "--limit" not in args:
        return args
    i = args.index("--limit")
    return args[:i] + args[i + 2:]


def _extract_no_deploy(args: list[str]) -> bool:
    """Return whether the command should skip its automatic deployment."""
    return "--no-deploy" in args


def _strip_no_deploy(args: list[str]) -> list[str]:
    """Remove the --no-deploy flag from an argv-style list."""
    return [arg for arg in args if arg != "--no-deploy"]


def _extract_episode_bounds(args: list[str]) -> tuple[int | None, int | None]:
    """Pull an inclusive --min-episode/--max-episode range from argv."""
    values = []
    for flag in ("--min-episode", "--max-episode"):
        if flag not in args:
            values.append(None)
            continue
        i = args.index(flag)
        if i + 1 >= len(args) or not args[i + 1].isdigit() or int(args[i + 1]) < 1:
            print(f"ERROR: {flag} requires a positive integer", file=sys.stderr)
            sys.exit(1)
        values.append(int(args[i + 1]))

    min_episode, max_episode = values
    if min_episode is not None and max_episode is not None and min_episode > max_episode:
        print("ERROR: --min-episode cannot exceed --max-episode", file=sys.stderr)
        sys.exit(1)
    return min_episode, max_episode


def _strip_episode_bounds(args: list[str]) -> list[str]:
    """Remove episode range flags and values from an args list."""
    result = args
    for flag in ("--min-episode", "--max-episode"):
        if flag in result:
            i = result.index(flag)
            result = result[:i] + result[i + 2:]
    return result


# ── Newsletter fetch ──────────────────────────────────────

def _run_newsletter_channel(conn, nl: dict, worker, provider: str = "claude") -> int:
    """Fetch and process a single newsletter source. Returns count of new items."""
    from backend.newsletter_fetcher import fetch_newsletters
    from backend.ai_provider import generate_newsletter_summary, extract_analysis
    from backend.analyzer import save_mentions, save_industries

    cid = nl["channel_id"]
    cname = nl["name"]
    sender = nl["sender"]
    subject_filter = nl["subject_filter"]

    print(f"\n=== {cname} [newsletter] ===")
    newsletters = fetch_newsletters(sender, subject_filter, max_results=5)
    print(f"  Found {len(newsletters)} matching newsletters")

    new_count = 0
    for item in newsletters:
        vid = item["video_id"]
        if _is_processed(conn, vid):
            print(f"  [skip] {item['title'][:70]}")
            continue

        print(f"  [new]  {item['title'][:70]}")

        # Generate summary (body is already plain text — no transcription needed)
        print(f"  Generating summary...")
        try:
            summary_body = generate_newsletter_summary(item["body"], item["title"], provider=provider)
        except AIGenerationError as e:
            print(f"  ❌ 摘要生成失敗，略過此篇（下次 run 會重試）：{e}")
            continue
        reason = _browser_failure_reason(summary_body)
        if reason is not None:
            print(f"  ❌ 摘要生成失敗，略過此篇（下次 run 會重試）：{reason}")
            continue

        # Build source link (Substack URL if available)
        source_link = item.get("substack_url", "")
        source_line = f"🔗 [閱讀原文於 Substack]({source_link})\n\n" if source_link else ""

        now = datetime.now().strftime("%Y-%m-%d")
        frontmatter = (
            f"---\n"
            f"title: {item['title']}\n"
            f"video_id: {vid}\n"
            f"channel_id: {cid}\n"
            f"channel_name: {cname}\n"
            f"source_type: newsletter\n"
            f"source_url: {item.get('substack_url', '')}\n"
            f"published: {item['published_at']}\n"
            f"processed: {now}\n"
            f"---\n\n"
            f"# {item['title']}\n\n"
            f"{source_line}"
        )
        full_md = frontmatter + summary_body

        s_path = _summary_path(vid, cname)
        s_path.write_text(full_md, encoding="utf-8")

        # Extract structured analysis (mentions + industries)
        print(f"  萃取標的與產業分析...")
        try:
            analysis = extract_analysis(summary_body, provider=provider)
            save_mentions(conn, vid, cid, analysis["mentions"])
            save_industries(conn, vid, cid, analysis["industries"])
            if analysis["industries"]:
                _update_frontmatter_field(s_path, "industries", ", ".join(analysis["industries"]))
                print(f"  ✓ 產業：{', '.join(analysis['industries'])}")
            if analysis["mentions"]:
                print(f"  ✓ 標的：{', '.join(m['name'] for m in analysis['mentions'][:5])}")
        except Exception as e:
            print(f"  ⚠️ 分析萃取失敗（不影響主流程）：{e}")

        _mark_pending_review(conn, cid, item, "", str(s_path))
        new_count += 1
        print(f"  ✓ 摘要已儲存：{item['title'][:60]}")

        # Send review notification email
        subject = f"[待審閱] {cname}｜{item['title']}"
        body_email = (
            f"新電子報摘要已產出，請審閱後執行以下指令：\n\n"
            f"python3 runner.py approve\n\n"
            f"─────────────────────────\n"
            f"來源：{cname}\n"
            f"標題：{item['title']}\n"
            f"Substack：{item.get('substack_url', 'N/A')}\n"
            f"摘要檔案：{s_path}\n"
            f"─────────────────────────\n\n"
            f"{summary_body}"
        )
        print(f"  寄送審閱通知郵件...")
        try:
            worker.send_notification_email(subject, body_email)
            print(f"  ✓ 郵件已寄至 {worker.GMAIL_USER}")
        except Exception as e:
            print(f"  ❌ 郵件發送失敗：{e}")

    return new_count


# ── Run command ───────────────────────────────────────────

def cmd_run(channel_id: str | None = None, provider: str = "claude"):
    _ensure_dirs()
    channels = _load_channels()
    worker = _import_worker()

    targets = [ch for ch in channels if channel_id is None or ch["channel_id"] == channel_id]
    if not targets:
        print(f"ERROR: Channel {channel_id!r} not found in channels.json", file=sys.stderr)
        sys.exit(1)

    conn = _get_db()
    total_new = 0
    consecutive_fails = 0
    aborted = False

    for ch in targets:
        if aborted:
            break
        cid = ch["channel_id"]
        cname = ch["name"]
        print(f"\n=== {cname} ({cid}) ===")

        videos = worker.get_latest_videos(cid)
        print(f"  Found {len(videos)} recent videos")

        skip_patterns = ch.get("skip_patterns", [])
        new_count = 0
        for v in videos:
            if _is_processed(conn, v["video_id"]):
                print(f"  [skip] {v['title'][:60]}")
                continue

            if skip_patterns and any(p in v["title"] for p in skip_patterns):
                print(f"  [skip-pattern] {v['title'][:60]}")
                continue

            print(f"  [new]  {v['title'][:60]}")

            # Download and transcribe
            transcript = worker.get_youtube_transcript(v["video_id"])
            if not transcript:
                print(f"  Skipping (no transcript)")
                continue

            # Save transcript
            t_path = _transcript_path(v["video_id"], cname)
            t_path.write_text(transcript, encoding="utf-8")

            # Generate summary
            print(f"  Generating summary...")
            try:
                summary_body = worker.generate_summary(
                    transcript, v["title"], provider=provider,
                    summary_style=ch.get("summary_style"),
                    host_name=ch.get("host_name"),
                )
                reason = _browser_failure_reason(summary_body)
                if reason is not None:
                    raise AIGenerationError(reason)
            except AIGenerationError as e:
                print(f"  ❌ 摘要生成失敗，略過此集（下次 run 會重試）：{e}")
                consecutive_fails += 1
                if consecutive_fails >= 3:
                    print("連續 3 集生成失敗（可能是用量上限或登入過期），中止本次 run，避免白做轉錄。")
                    aborted = True
                    break
                continue
            consecutive_fails = 0

            # Build frontmatter without hashtags (added later in approve step)
            now = datetime.now().strftime("%Y-%m-%d")
            frontmatter = (
                f"---\n"
                f"title: {v['title']}\n"
                f"video_id: {v['video_id']}\n"
                f"channel_id: {cid}\n"
                f"channel_name: {cname}\n"
                f"published: {v.get('published_at', '')[:10]}\n"
                f"processed: {now}\n"
                f"---\n\n"
                f"# {v['title']}\n\n"
                f"🔗 [YouTube 觀看原片](https://youtube.com/watch?v={v['video_id']})\n\n"
            )
            full_md = frontmatter + summary_body

            s_path = _summary_path(v["video_id"], cname)
            s_path.write_text(full_md, encoding="utf-8")

            # Extract structured analysis (mentions + industries)
            print(f"  萃取標的與產業分析...")
            try:
                from backend.ai_provider import extract_analysis
                from backend.analyzer import save_mentions, save_industries
                analysis = extract_analysis(summary_body, provider=provider)
                save_mentions(conn, v["video_id"], cid, analysis["mentions"])
                save_industries(conn, v["video_id"], cid, analysis["industries"])
                if analysis["industries"]:
                    _update_frontmatter_field(s_path, "industries", ", ".join(analysis["industries"]))
                    print(f"  ✓ 產業：{', '.join(analysis['industries'])}")
                if analysis["mentions"]:
                    print(f"  ✓ 標的：{', '.join(m['name'] for m in analysis['mentions'][:5])}")
            except Exception as e:
                print(f"  ⚠️ 分析萃取失敗（不影響主流程）：{e}")

            _mark_pending_review(conn, cid, v, str(t_path), str(s_path))
            new_count += 1
            print(f"  ✓ 摘要已儲存：{v['title'][:50]}")

            # Send review notification email
            subject = f"[待審閱] {cname}｜{v['title']}"
            body = (
                f"新集數摘要已產出，請審閱後執行以下指令：\n\n"
                f"python3 runner.py approve\n\n"
                f"─────────────────────────\n"
                f"頻道：{cname}\n"
                f"標題：{v['title']}\n"
                f"YouTube：https://youtube.com/watch?v={v['video_id']}\n"
                f"摘要檔案：{s_path}\n"
                f"─────────────────────────\n\n"
                f"{summary_body}"
            )
            print(f"  寄送審閱通知郵件...")
            try:
                worker.send_notification_email(subject, body)
                print(f"  ✓ 郵件已寄至 {worker.GMAIL_USER}")
            except Exception as e:
                print(f"  ❌ 郵件發送失敗：{e}")

        if new_count == 0:
            print(f"  No new videos")
        else:
            total_new += new_count

    # ── Newsletters ──────────────────────────────────────
    if channel_id is None:  # newsletters only on full run, not single-channel
        newsletters = _load_newsletters()
        for nl in newsletters:
            total_new += _run_newsletter_channel(conn, nl, worker, provider)

    conn.close()
    print(f"\nTotal new episodes processed: {total_new}")

    # Send confirmation emails to new subscribers (non-fatal)
    try:
        cmd_send_confirmations()
    except Exception as e:
        print(f"⚠️ 訂閱確認信發送失敗（不影響主流程）：{e}")


# ── Build command ─────────────────────────────────────────

def cmd_build():
    print("Building static site...")
    result = subprocess.run(
        [sys.executable, str(BASE_DIR / "build_site.py")],
        cwd=BASE_DIR
    )
    if result.returncode != 0:
        sys.exit(result.returncode)


# ── Cards command ─────────────────────────────────────────

def cmd_cards(video_id: str, provider: str = "claude"):
    _ensure_dirs()
    channels = _load_channels()
    summary_path = _find_summary_path(video_id)
    if summary_path is None:
        print(f"ERROR: Summary not found for {video_id}", file=sys.stderr)
        sys.exit(1)

    # Read channel_name and hashtags from frontmatter
    content = summary_path.read_text(encoding="utf-8")
    channel_name = ""
    hashtags = ""
    if content.startswith("---"):
        fm_end = content.find("---", 3)
        if fm_end != -1:
            fm = content[3:fm_end]
            for line in fm.splitlines():
                if line.startswith("channel_name:"):
                    channel_name = line.split(":", 1)[1].strip()
                elif line.startswith("channel_id:"):
                    cid = line.split(":", 1)[1].strip()
                    if not channel_name:
                        channel_name = _get_channel_name(cid, channels)
                elif line.startswith("hashtags:"):
                    hashtags = line.split(":", 1)[1].strip()

    output_dir = _cards_output_dir(video_id, channel_name or "unknown")

    from backend.card_generator import generate_cards
    card_paths = generate_cards(summary_path, channel_name, output_dir, hashtags=hashtags, provider=provider)
    print(f"Generated {len(card_paths)} cards in {output_dir}")
    for p in card_paths:
        print(f"  {p}")


# ── Video command ─────────────────────────────────────────

def _transcript_path(video_id: str, channel_name: str) -> Path:
    """Return the path for a transcript, organized by channel name."""
    d = TRANSCRIPTS_DIR / channel_name
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{video_id}.txt"


def _summary_path(video_id: str, channel_name: str) -> Path:
    """Return the path for a summary, organized by channel name."""
    d = SUMMARIES_DIR / channel_name
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{video_id}.md"


def _find_summary_path(video_id: str) -> Path | None:
    """Find a summary file by video_id, searching channel subdirectories."""
    for p in SUMMARIES_DIR.glob(f"*/{video_id}.md"):
        return p
    flat = SUMMARIES_DIR / f"{video_id}.md"
    return flat if flat.exists() else None


def _cards_output_dir(video_id: str, channel_name: str) -> Path:
    """Return the cards directory for a video, organized by channel name."""
    d = CARDS_DIR / channel_name / video_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def _video_output_path(video_id: str, channel_name: str) -> Path:
    """Return the output path for a video, organized by channel name."""
    channel_dir = VIDEOS_DIR / channel_name
    channel_dir.mkdir(parents=True, exist_ok=True)
    return channel_dir / f"{video_id}.mp4"


def cmd_video(video_id: str):
    _ensure_dirs()

    # Read channel_name from summary frontmatter first (needed for both paths)
    summary_path = _find_summary_path(video_id)
    channel_name = _parse_summary_meta(summary_path).get("channel_name", "unknown") if summary_path else "unknown"

    cards_dir = CARDS_DIR / channel_name / video_id
    if not cards_dir.exists():
        print(f"ERROR: Cards not found. Run: python3 runner.py cards {video_id}", file=sys.stderr)
        sys.exit(1)

    card_paths = sorted(cards_dir.glob("*.png"))
    if not card_paths:
        print(f"ERROR: No PNG cards in {cards_dir}", file=sys.stderr)
        sys.exit(1)

    output_path = _video_output_path(video_id, channel_name)

    from backend.video_maker import make_video
    make_video(card_paths, output_path, seconds_per_card=10)
    print(f"Video saved: {output_path}")


# ── Shorts commands ───────────────────────────────────────

def _shorts_cards_output_dir(video_id: str, channel_name: str) -> Path:
    d = CARDS_SHORTS_DIR / channel_name / video_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def _shorts_video_output_path(video_id: str, channel_name: str) -> Path:
    channel_dir = VIDEOS_SHORTS_DIR / channel_name
    channel_dir.mkdir(parents=True, exist_ok=True)
    return channel_dir / f"{video_id}_shorts.mp4"


def cmd_shorts_cards(video_id: str, provider: str = "claude"):
    """Generate Shorts-optimised 1080x1920 cards (hook + sections + CTA)."""
    _ensure_dirs()
    channels = _load_channels()
    summary_path = _find_summary_path(video_id)
    if summary_path is None:
        print(f"ERROR: Summary not found for {video_id}", file=sys.stderr)
        sys.exit(1)

    meta = _parse_summary_meta(summary_path)
    channel_name = meta.get("channel_name", "")
    if not channel_name:
        cid = meta.get("channel_id", "")
        channel_name = _get_channel_name(cid, channels)

    hashtags = meta.get("hashtags", "")
    output_dir = _shorts_cards_output_dir(video_id, channel_name)

    from backend.card_generator_shorts import generate_cards_shorts
    card_paths = generate_cards_shorts(summary_path, channel_name, output_dir, hashtags, provider=provider)
    print(f"Generated {len(card_paths)} Shorts cards in {output_dir}")
    for p in card_paths:
        print(f"  {p}")


def cmd_shorts_video(video_id: str):
    """Assemble Shorts MP4 (~56 seconds) from Shorts cards."""
    _ensure_dirs()

    summary_path = _find_summary_path(video_id)
    channel_name = _parse_summary_meta(summary_path).get("channel_name", "unknown") if summary_path else "unknown"

    cards_dir = CARDS_SHORTS_DIR / channel_name / video_id
    if not cards_dir.exists():
        print(f"ERROR: Shorts cards not found. Run: python3 runner.py shorts-cards {video_id}", file=sys.stderr)
        sys.exit(1)

    card_paths = sorted(cards_dir.glob("*.png"))
    if not card_paths:
        print(f"ERROR: No PNG cards in {cards_dir}", file=sys.stderr)
        sys.exit(1)

    output_path = _shorts_video_output_path(video_id, channel_name)

    from backend.video_maker import make_video
    # Hook and CTA cards: 5 seconds each; section cards: 7 seconds each.
    # Build per-card duration list and assemble via individual concat entries.
    durations = []
    for p in card_paths:
        name = p.stem
        if name.endswith("_hook") or name.endswith("_cta"):
            durations.append(5)
        else:
            durations.append(7)

    _make_video_variable_duration(card_paths, durations, output_path)
    print(f"Shorts video saved: {output_path}")


def _make_video_variable_duration(card_paths: list, durations: list[int], output_path: Path) -> Path:
    """
    Like video_maker.make_video but with per-card duration control.
    Falls back to uniform 7s if durations list doesn't match card count.
    """
    import subprocess, tempfile
    if len(durations) != len(card_paths):
        durations = [7] * len(card_paths)

    output_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False, encoding="utf-8") as f:
        for card, dur in zip(card_paths, durations):
            f.write(f"file '{Path(card).resolve()}'\n")
            f.write(f"duration {dur}\n")
        f.write(f"file '{Path(card_paths[-1]).resolve()}'\n")
        concat_file = Path(f.name)

    total_seconds = sum(durations)

    cmd = [
        "ffmpeg", "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(concat_file),
        "-t", str(total_seconds),
        "-vf", "scale=1080:1920:force_original_aspect_ratio=decrease,"
               "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=0a0e1a",
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "23",
        "-pix_fmt", "yuv420p",
        "-r", "30",
        "-movflags", "+faststart",
        str(output_path),
    ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"FFmpeg failed:\n{result.stderr[-800:]}")
    finally:
        concat_file.unlink(missing_ok=True)

    return output_path


# ── Frontmatter helpers ───────────────────────────────────

def _update_frontmatter_field(md_path: Path, field: str, value: str):
    """Insert or update a single field in a summary's YAML frontmatter."""
    content = md_path.read_text(encoding="utf-8")
    if not content.startswith("---"):
        return
    end = content.find("---", 3)
    if end == -1:
        return

    fm_block = content[3:end]
    rest = content[end + 3:]

    lines = fm_block.splitlines(keepends=True)
    new_lines = []
    inserted = False
    for line in lines:
        if line.startswith(f"{field}:"):
            new_lines.append(f"{field}: {value}\n")
            inserted = True
        else:
            new_lines.append(line)
            if line.startswith("processed:") and not inserted:
                new_lines.append(f"{field}: {value}\n")
                inserted = True

    if not inserted:
        new_lines.append(f"{field}: {value}\n")

    md_path.write_text("---" + "".join(new_lines) + "---" + rest, encoding="utf-8")


def _update_frontmatter_hashtags(md_path: Path, hashtags: str):
    """Insert or update the hashtags field in a summary's YAML frontmatter."""
    content = md_path.read_text(encoding="utf-8")
    if not content.startswith("---"):
        return
    end = content.find("---", 3)
    if end == -1:
        return

    fm_block = content[3:end]          # frontmatter content (without --- delimiters)
    rest = content[end + 3:]            # everything after closing ---

    lines = fm_block.splitlines(keepends=True)
    new_lines = []
    inserted = False
    for line in lines:
        if line.startswith("hashtags:"):
            new_lines.append(f"hashtags: {hashtags}\n")
            inserted = True
        else:
            new_lines.append(line)
            if line.startswith("processed:") and not inserted:
                new_lines.append(f"hashtags: {hashtags}\n")
                inserted = True

    if not inserted:
        new_lines.append(f"hashtags: {hashtags}\n")

    new_content = "---" + "".join(new_lines) + "---" + rest
    md_path.write_text(new_content, encoding="utf-8")


# ── Retry command ─────────────────────────────────────────

def cmd_retry(video_id: str, provider: str = "claude"):
    """Retry summary generation for a single failed episode."""
    _ensure_dirs()
    channels = _load_channels()
    worker = _import_worker()
    conn = _get_db()

    # Look up existing DB record
    ep = conn.execute("SELECT * FROM episodes WHERE video_id=?", (video_id,)).fetchone()

    if ep:
        channel_id = ep["channel_id"]
        title = ep["title"] or video_id
        channel_name = _get_channel_name(channel_id, channels)
        published_at = ep["published_at"] or ""
        print(f"找到記錄：{title[:60]}")

        summary_path = (Path(ep["summary_path"]) if ep["summary_path"] else None) or _find_summary_path(video_id)
    else:
        print(f"資料庫中找不到 {video_id}，將嘗試直接下載並產製摘要")
        channel_id = None
        channel_name = "unknown"
        title = video_id
        published_at = ""

    # Re-use existing transcript if available, otherwise re-download
    t_path = _find_transcript_path(video_id)
    if t_path and t_path.exists():
        print(f"  使用已存在的逐字稿：{t_path}")
        transcript = t_path.read_text(encoding="utf-8")
    else:
        print(f"  下載並轉錄音訊...")
        transcript = worker.get_youtube_transcript(video_id)
        if not transcript:
            print(f"❌ 無法取得逐字稿，請確認 video_id 是否正確")
            conn.close()
            return
        # Save transcript (need channel_name for path)
        t_path = _transcript_path(video_id, channel_name)
        t_path.write_text(transcript, encoding="utf-8")
        print(f"  ✓ 逐字稿已儲存")

    # Generate summary
    print(f"  產生摘要（透過 {provider}）...")
    try:
        summary_body = worker.generate_summary(
            transcript, title, provider=provider,
            summary_style=_get_channel_style(channel_id, channels),
            host_name=_get_channel_host(channel_id, channels),
        )
    except AIGenerationError as e:
        print(f"❌ 摘要生成失敗：{e}")
        conn.close()
        return
    reason = _browser_failure_reason(summary_body)
    if reason is not None:
        print(f"❌ 摘要生成失敗，保留原摘要：{reason}")
        conn.close()
        return

    now = datetime.now().strftime("%Y-%m-%d")
    frontmatter = (
        f"---\n"
        f"title: {title}\n"
        f"video_id: {video_id}\n"
        f"channel_id: {channel_id or ''}\n"
        f"channel_name: {channel_name}\n"
        f"published: {published_at}\n"
        f"processed: {now}\n"
        f"---\n\n"
        f"# {title}\n\n"
        f"🔗 [YouTube 觀看原片](https://youtube.com/watch?v={video_id})\n\n"
    )
    full_md = frontmatter + summary_body

    s_path = _summary_path(video_id, channel_name)
    s_path.write_text(full_md, encoding="utf-8")

    # Re-insert as pending_review
    if ep:
        if summary_path and summary_path != s_path and summary_path.exists():
            summary_path.unlink()
        conn.execute("DELETE FROM episodes WHERE video_id=?", (video_id,))
    video_dict = {"video_id": video_id, "title": title, "published_at": published_at}
    _mark_pending_review(conn, channel_id or "", video_dict, str(t_path), str(s_path))

    conn.close()
    print(f"  ✓ 摘要已儲存：{s_path}")
    print(f"\n完成！執行以下指令審閱並發布：")
    print(f"  python3 runner.py approve")


# ── Reprocess command ─────────────────────────────────────

def _find_transcript_path(video_id: str) -> Path | None:
    """Find a transcript file by video_id, searching channel subdirectories."""
    for p in TRANSCRIPTS_DIR.glob(f"*/{video_id}.txt"):
        return p
    flat = TRANSCRIPTS_DIR / f"{video_id}.txt"
    return flat if flat.exists() else None


def cmd_reprocess(
    provider: str = "claude",
    channel_id: str | None = None,
    limit: int | None = None,
    min_episode: int | None = None,
    max_episode: int | None = None,
    no_deploy: bool = False,
):
    """Re-generate summaries (all episodes, or one channel with --channel) using the current prompt, then approve.

    --limit caps how many episodes are actually regenerated in this run (episodes
    already skipped because they're already up to date don't count against it).
    Re-running the same command later picks up where it left off.
    """
    _ensure_dirs()
    channels = _load_channels()
    worker = _import_worker()
    conn = _get_db()

    episodes = _select_episodes(
        conn,
        channel_id=channel_id,
        min_episode=min_episode,
        max_episode=max_episode,
    )
    if not episodes:
        print("資料庫中沒有集數")
        conn.close()
        return

    print(f"找到 {len(episodes)} 集，依序重新產製摘要（使用最新 Prompt）...\n")
    if limit is not None:
        print(f"（--limit {limit}：本次最多重新產製 {limit} 集，其餘下次執行同一指令會繼續處理）\n")
    if min_episode is not None or max_episode is not None:
        print(f"（EP 範圍：{min_episode or '最早'}–{max_episode or '最新'}）\n")

    regenerated = 0
    consecutive_fails = 0
    for ep in episodes:
        if limit is not None and regenerated >= limit:
            print(f"已達 --limit {limit} 集上限，停止本次批次（重新執行同一指令可繼續處理剩餘集數）")
            break

        video_id = ep["video_id"]
        title = ep["title"] or video_id
        ep_channel_id = ep["channel_id"]

        # Locate transcript
        t_path = (Path(ep["transcript_path"]) if ep["transcript_path"] else None)
        if t_path is None or not t_path.exists():
            t_path = _find_transcript_path(video_id)
        if t_path is None or not t_path.exists():
            print(f"  ❌ 找不到逐字稿，略過：{title[:50]}")
            continue

        print(f"=== {title[:60]} ===")

        transcript = t_path.read_text(encoding="utf-8")

        # Preserve existing frontmatter fields
        existing_path = (Path(ep["summary_path"]) if ep["summary_path"] else None) or _find_summary_path(video_id)
        meta = _parse_summary_meta(existing_path) if existing_path and existing_path.exists() else {}
        channel_name = meta.get("channel_name", "") or _get_channel_name(ep_channel_id, channels)
        published = meta.get("published", ep["published_at"] or "")
        processed = meta.get("processed", datetime.now().strftime("%Y-%m-%d"))

        # Resume support: skip episodes already regenerated in the channel's
        # style format (an interrupted batch can simply be re-run).
        style = _get_channel_style(ep_channel_id, channels)
        if existing_path and existing_path.exists() and _summary_matches_style(
            existing_path.read_text(encoding="utf-8"), style
        ):
            print(f"  [skip] 已是新格式：{title[:50]}")
            continue

        # Re-generate summary with new prompt
        print(f"  重新產製摘要...")
        # Generation failure (browser providers: placeholder body; CLI
        # providers: AIGenerationError) must keep the old summary instead of
        # overwriting it (bulk runs may hit usage limits mid-way).
        failure_reason = None
        summary_body = ""
        try:
            summary_body = worker.generate_summary(
                transcript, title, provider=provider, summary_style=style,
                host_name=_get_channel_host(ep_channel_id, channels),
            )
        except AIGenerationError as e:
            failure_reason = str(e)
        else:
            if "瀏覽器摘要失敗" in summary_body:
                failure_reason = summary_body.split("瀏覽器摘要失敗：", 1)[-1].split("\n", 1)[0]
        if failure_reason is not None:
            print(f"  ❌ 摘要生成失敗，保留舊摘要並略過此集：{failure_reason}")
            consecutive_fails += 1
            if consecutive_fails >= 3:
                print("連續 3 集生成失敗（可能是網路中斷或用量上限），中止批次。"
                      "問題排除後重新執行同一指令即可續跑。")
                break
            continue
        consecutive_fails = 0

        frontmatter = (
            f"---\n"
            f"title: {title}\n"
            f"video_id: {video_id}\n"
            f"channel_id: {ep_channel_id}\n"
            f"channel_name: {channel_name}\n"
            f"published: {published}\n"
            f"processed: {processed}\n"
            f"---\n\n"
            f"# {title}\n\n"
            f"🔗 [YouTube 觀看原片](https://youtube.com/watch?v={video_id})\n\n"
        )
        full_md = frontmatter + summary_body

        s_path = _summary_path(video_id, channel_name)
        s_path.write_text(full_md, encoding="utf-8")

        # Reset status so approve will pick it up
        conn.execute(
            "UPDATE episodes SET status='pending_review', processed=0, summary_path=? WHERE video_id=?",
            (str(s_path), video_id),
        )
        conn.commit()
        print(f"  ✓ 摘要已更新，重置為 pending_review\n")
        regenerated += 1

    conn.close()
    print(f"共重新產製 {regenerated} 集摘要\n")

    if regenerated == 0:
        return

    print("開始執行 approve（產出 hashtags、字卡、影片、部署）...\n")
    approve_args = dict(
        provider=provider,
        channel_id=channel_id,
        min_episode=min_episode,
        max_episode=max_episode,
        send_notifications=False,
    )
    if no_deploy:
        approve_args["no_deploy"] = True
    cmd_approve(**approve_args)


# ── Approve command ────────────────────────────────────────

def cmd_approve(
    provider: str = "claude",
    channel_id: str | None = None,
    min_episode: int | None = None,
    max_episode: int | None = None,
    send_notifications: bool = True,
    no_deploy: bool = False,
):
    """Process pending_review episodes: generate assets, optionally notify, then deploy."""
    _ensure_dirs()
    worker = _import_worker()
    conn = _get_db()

    pending = _select_episodes(
        conn,
        status="pending_review",
        channel_id=channel_id,
        min_episode=min_episode,
        max_episode=max_episode,
    )

    if not pending:
        print("沒有待審閱的集數")
        conn.close()
        return

    print(f"找到 {len(pending)} 集待審閱的集數")
    results = []

    for ep in pending:
        video_id = ep["video_id"]
        channel_id = ep["channel_id"]
        title = ep["title"] or video_id
        _db_path = Path(ep["summary_path"]) if ep["summary_path"] else None
        summary_path = (_db_path if _db_path and _db_path.exists() else None) or _find_summary_path(video_id)

        print(f"\n=== {title[:60]} ===")

        if summary_path is None or not summary_path.exists():
            print(f"  ❌ 找不到摘要檔案：{video_id}")
            continue

        # Read the (possibly user-edited) md and extract summary body
        content = summary_path.read_text(encoding="utf-8")
        if content.startswith("---"):
            fm_end = content.find("---", 3)
            summary_body = content[fm_end + 3:].strip() if fm_end != -1 else content
        else:
            summary_body = content

        # Resolve channel name from frontmatter
        meta = _parse_summary_meta(summary_path)
        channel_name = meta.get("channel_name", channel_id)

        # Generate hashtags from (possibly edited) summary
        print(f"  產生 hashtags...")
        hashtags = worker.generate_hashtags(summary_body, channel_name, provider=provider)

        # Write hashtags back into frontmatter
        _update_frontmatter_hashtags(summary_path, hashtags)
        print(f"  ✓ Hashtags: {hashtags}")

        # Generate Shorts cards (1080x1920)
        print(f"  產生 Shorts 字卡...")
        try:
            cmd_shorts_cards(video_id, provider=provider)
        except SystemExit:
            print(f"  ❌ Shorts 字卡產生失敗")
            continue

        _sync_to_wiki(summary_path, channel_id)
        _sync_to_research_data(summary_path, channel_id)
        print(f"  ✓ 完成")
        results.append({
            "channel_name": channel_name,
            "channel_id": channel_id,
            "title": title,
            "hashtags": hashtags,
            "video_id": video_id,
            "summary_path": str(summary_path) if summary_path else None,
            "source_type": meta.get("source_type", "youtube"),
        })

    if not results:
        conn.close()
        print("\n沒有成功處理的集數")
        return

    n = len(results)
    if send_notifications:
        # Send completion notification email
        subject = f"[完成] 共 {n} 集摘要已審閱"
        lines = [f"共 {n} 集摘要已完成審閱\n"]
        for r in results:
            lines.append(f"{r['channel_name']}｜{r['title']}｜{r['hashtags']}")
            lines.append("")
        body = "\n".join(lines)

        print(f"\n寄送完成通知郵件...")
        try:
            worker.send_notification_email(subject, body)
            print(f"✓ 郵件已寄至 {worker.GMAIL_USER}")
        except Exception as e:
            print(f"❌ 郵件發送失敗：{e}")
    else:
        print("\n略過完成通知郵件（歷史重製）")

    print(f"\n共完成 {n} 集")

    # Auto-deploy: build static site + git commit + push
    deployment_ok = False
    if no_deploy:
        print("略過自動部署（--no-deploy；累積指定集數後請執行 runner.py deploy）")
    else:
        deploy_script = BASE_DIR / "deploy.sh"
        if deploy_script.exists():
            print("\n自動部署網站...")
            try:
                result = subprocess.run(["bash", str(deploy_script)], cwd=BASE_DIR)
                deployment_ok = result.returncode == 0
            except OSError as e:
                print(f"❌ 無法啟動部署：{e}")
            if not deployment_ok:
                print("❌ 部署失敗，集數保留待審閱；請修復後重新執行 runner.py approve")
        else:
            print("❌ 找不到 deploy.sh，集數保留待審閱；請修復後重新執行 runner.py approve")

    if deployment_ok or no_deploy:
        for result in results:
            _mark_done(conn, result["video_id"])
    conn.close()

    if send_notifications and deployment_ok:
        # Send subscriber notifications (non-fatal)
        try:
            _send_subscriber_notifications(results)
        except Exception as e:
            print(f"⚠️ 訂閱通知發送失敗（不影響部署）：{e}")
    elif send_notifications:
        print("⚠️ 尚未部署，略過訂閱者通知")
    else:
        print("略過訂閱者通知（歷史重製）")


# ── Subscriber notifications ──────────────────────────────

def _send_subscriber_notifications(results: list[dict]) -> None:
    """Send ONE email per confirmed subscriber covering every approved episode
    from the channels they subscribed to (instead of one email per episode)."""
    from backend import subscriber as sub
    from backend.subscriber import _excerpt

    subscribers_by_channel: dict[str, list[dict]] = {}
    for channel_id in dict.fromkeys(ep.get("channel_id", "") for ep in results):
        try:
            subscribers_by_channel[channel_id] = sub.get_confirmed_subscribers(channel_id)
        except Exception as e:
            print(f"  ⚠️ 無法查詢訂閱者（{channel_id}）：{e}")

    # email -> {"token": ..., "episodes": [...], "seen": {video_id}}; preserves approve order
    inbox: dict[str, dict] = {}
    for ep in results:
        for s in subscribers_by_channel.get(ep.get("channel_id", ""), []):
            entry = inbox.setdefault(
                s["email"], {"token": s["unsubscribe_token"], "episodes": [], "seen": set()}
            )
            if ep["video_id"] in entry["seen"]:
                continue
            entry["seen"].add(ep["video_id"])
            entry["episodes"].append({
                "channel_name": ep.get("channel_name", ""),
                "title": ep.get("title", ""),
                "video_id": ep.get("video_id", ""),
                "source_type": ep.get("source_type", "youtube"),
                "summary_excerpt": _excerpt(ep.get("summary_path")),
            })

    sent = 0
    for email, entry in inbox.items():
        try:
            sub.send_episodes_notification(email, entry["token"], entry["episodes"])
            sent += 1
            print(f"  ✉ 通知已寄出 → {email}（{len(entry['episodes'])} 集）")
        except Exception as e:
            print(f"  ❌ 通知寄送失敗 {email}：{e}")

    if sent:
        print(f"\n✓ 共寄出 {sent} 封節目通知")
    else:
        print("\n（無訂閱者需通知）")


# ── Send confirmations command ────────────────────────────

def cmd_send_confirmations() -> None:
    """Send confirmation emails to new subscribers who haven't been confirmed yet."""
    from backend import subscriber as sub

    pending = sub.get_pending_confirmation()
    if not pending:
        print("無待確認的訂閱者")
        return

    print(f"找到 {len(pending)} 位待確認訂閱者")
    # This command also runs in a GitHub Actions workflow of a public repo, so
    # its output is readable by anyone. Name subscribers by id, never by email
    # address, and print only the error type: an SMTP error message can
    # contain the address.
    for s in pending:
        try:
            sub.send_confirmation_email(s["email"], str(s["confirm_token"]))
            sub.mark_confirmation_sent(str(s["id"]))
            print(f"  ✉ 確認信已寄出 → 訂閱者 {s['id']}")
        except Exception as e:
            print(f"  ❌ 確認信寄送失敗 訂閱者 {s['id']}：{type(e).__name__}")


# ── Weekly digest command ─────────────────────────────────

def _weekly_digest_marker(today: datetime) -> Path:
    """Path to the marker file recording that the digest was already sent for today's ISO week."""
    iso_year, iso_week, _ = today.isocalendar()
    return WEEKLY_DIR / f".digest_sent_{iso_year}-{iso_week:02d}"


def cmd_weekly_digest() -> None:
    """Send the weekly investment digest to all confirmed weekly_digest subscribers.

    Idempotent per ISO week: safe to call multiple times (manual `weekly-digest`,
    the Sunday cron, and cmd_deploy()'s trigger can all fire the same week
    without double-sending).
    """
    from backend import subscriber as sub
    from backend.subscriber import _excerpt
    from datetime import timedelta

    conn = _get_db()
    today = datetime.now()
    week_ago = today - timedelta(days=7)

    rows = conn.execute(
        "SELECT video_id, channel_id, title, summary_path FROM episodes "
        "WHERE status='done' AND published_at >= ? ORDER BY published_at DESC",
        (week_ago.strftime("%Y-%m-%d"),),
    ).fetchall()
    conn.close()

    if not rows:
        print("本週無已發布節目，不寄送週報")
        return

    marker = _weekly_digest_marker(today)
    if marker.exists():
        print(f"本週週報已寄送過（{marker.name}），略過")
        return

    episodes = []
    for r in rows:
        summary_path = Path(r["summary_path"]) if r["summary_path"] else None
        if summary_path and not summary_path.exists():
            print(f"  ⚠️ 略過摘要檔案已不存在的集數：{r['video_id']}（{summary_path}）")
            continue
        meta = _parse_summary_meta(summary_path) if summary_path else {}
        episodes.append({
            "video_id": r["video_id"],
            "channel_id": r["channel_id"],
            "channel_name": meta.get("channel_name") or r["channel_id"],
            "title": r["title"],
            "summary_excerpt": _excerpt(r["summary_path"]),
        })

    week_start = week_ago.strftime("%m/%d")
    week_end = today.strftime("%m/%d")
    week_label = f"{week_start}–{week_end}"

    subscribers = sub.get_weekly_digest_subscribers()
    if not subscribers:
        print("無週報訂閱者")
        return

    print(f"寄送投資週報給 {len(subscribers)} 位訂閱者（{len(episodes)} 集節目）...")
    sent = 0
    for s in subscribers:
        try:
            sub.send_weekly_digest(s["email"], s["unsubscribe_token"], episodes, week_label)
            sent += 1
            print(f"  ✉ 週報已寄出 → {s['email']}")
        except Exception as e:
            print(f"  ❌ 週報寄送失敗 {s['email']}：{e}")

    print(f"\n✓ 共寄出 {sent} 封投資週報")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()


# ── Notify Latest command ─────────────────────────────────

def _parse_summary_meta(md_path: Path) -> dict:
    """Extract frontmatter fields from a summary markdown file."""
    content = md_path.read_text(encoding="utf-8")
    if not content.startswith("---"):
        return {}
    end = content.find("---", 3)
    if end == -1:
        return {}
    meta = {}
    for line in content[3:end].splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            meta[k.strip()] = v.strip()
    return meta


def cmd_notify_latest(provider: str = "claude"):
    """Generate video for latest episode per channel and send email notification."""
    _ensure_dirs()
    channels = _load_channels()
    worker = _import_worker()

    # Build episode list with metadata
    episodes = []
    for md_path in SUMMARIES_DIR.glob("**/*.md"):
        meta = _parse_summary_meta(md_path)
        if not meta.get("channel_id"):
            continue
        episodes.append({
            "video_id": meta.get("video_id", md_path.stem),
            "channel_id": meta.get("channel_id", ""),
            "channel_name": meta.get("channel_name", ""),
            "title": meta.get("title", md_path.stem),
            "published": meta.get("published", ""),
            "processed": meta.get("processed", ""),
            "hashtags": meta.get("hashtags", ""),
            "mtime": md_path.stat().st_mtime,
        })

    if not episodes:
        print("No summaries found.")
        return

    # Find latest episode per channel
    # Sort key: EP number (if title has EP###) > processed date > file mtime
    import re as _re

    def _ep_sort_key(ep: dict) -> tuple:
        m = _re.search(r'EP(\d+)', ep.get("title", ""), _re.IGNORECASE)
        ep_num = int(m.group(1)) if m else 0
        # Normalise published: keep only ISO-parseable dates (YYYY-MM-DD...)
        pub = ep.get("published", "")
        pub_norm = pub[:10] if len(pub) >= 10 and pub[0].isdigit() else ""
        return (ep_num, pub_norm, ep.get("processed", ""), ep.get("mtime", 0))

    latest: dict[str, dict] = {}
    for ep in episodes:
        cid = ep["channel_id"]
        if cid not in latest or _ep_sort_key(ep) > _ep_sort_key(latest[cid]):
            latest[cid] = ep

    for cid, ep in latest.items():
        vid = ep["video_id"]
        cname = ep["channel_name"] or _get_channel_name(cid, channels)
        print(f"\n=== {cname} — {ep['title'][:50]} ===")

        # Generate cards if missing
        cards_dir = CARDS_DIR / cname / vid
        card_paths = sorted(cards_dir.glob("*.png")) if cards_dir.exists() else []
        if not card_paths:
            print(f"  字卡不存在，先產生字卡...")
            summary_path = _find_summary_path(vid)
            if summary_path is None:
                print(f"  ❌ 找不到摘要：{vid}")
                continue
            cards_dir = _cards_output_dir(vid, cname)
            from backend.card_generator import generate_cards
            card_paths = generate_cards(summary_path, cname, cards_dir, provider=provider)
            print(f"  ✓ {len(card_paths)} 張字卡")

        # Generate video if missing
        video_path = _video_output_path(vid, cname)
        if not video_path.exists():
            print(f"  產生影片...")
            from backend.video_maker import make_video
            make_video(sorted(cards_dir.glob("*.png")), video_path, seconds_per_card=10)
            print(f"  ✓ 影片：{video_path}")
        else:
            print(f"  影片已存在：{video_path}")

        # Send email
        hashtags = ep["hashtags"]
        subject = f"{cname}｜{ep['title']}"
        body = f"影片已產出\n\n{hashtags}\n\n影片路徑：{video_path}"
        print(f"  寄送通知郵件...")
        try:
            worker.send_notification_email(subject, body)
            print(f"  ✓ 郵件已寄至 {worker.GMAIL_USER}")
        except Exception as e:
            print(f"  ❌ 郵件發送失敗：{e}")


# ── Backfill Analysis command ─────────────────────────────

def cmd_backfill_analysis(provider: str = "claude"):
    """Run extract_analysis on all historical summaries that haven't been analysed yet."""
    from backend.ai_provider import extract_analysis
    from backend.analyzer import has_analysis, save_mentions, save_industries

    conn = _get_db()
    episodes = conn.execute("SELECT * FROM episodes ORDER BY created_at ASC").fetchall()
    if not episodes:
        print("資料庫中沒有集數")
        conn.close()
        return

    pending = [ep for ep in episodes if not has_analysis(conn, ep["video_id"])]
    print(f"找到 {len(pending)} 集尚未分析（共 {len(episodes)} 集）")

    done = 0
    for ep in pending:
        video_id = ep["video_id"]
        title = ep["title"] or video_id
        channel_id = ep["channel_id"]

        summary_path = (Path(ep["summary_path"]) if ep["summary_path"] else None) or _find_summary_path(video_id)
        if summary_path is None or not summary_path.exists():
            print(f"  ❌ 找不到摘要，略過：{title[:50]}")
            continue

        content = summary_path.read_text(encoding="utf-8")
        if content.startswith("---"):
            fm_end = content.find("---", 3)
            summary_body = content[fm_end + 3:].strip() if fm_end != -1 else content
        else:
            summary_body = content

        print(f"\n=== {title[:60]} ===")
        print(f"  萃取分析...")
        try:
            analysis = extract_analysis(summary_body, provider=provider)
            save_mentions(conn, video_id, channel_id, analysis["mentions"])
            save_industries(conn, video_id, channel_id, analysis["industries"])
            if analysis["industries"]:
                _update_frontmatter_field(summary_path, "industries", ", ".join(analysis["industries"]))
                print(f"  ✓ 產業：{', '.join(analysis['industries'])}")
            if analysis["mentions"]:
                print(f"  ✓ 標的：{', '.join(m['name'] for m in analysis['mentions'][:5])}")
            done += 1
        except Exception as e:
            print(f"  ❌ 失敗：{e}")

    conn.close()
    print(f"\n完成！共分析 {done}/{len(pending)} 集")


# ── Trending command ───────────────────────────────────────

def cmd_trending(days: int = 30):
    """Print top 10 most-mentioned entities in the last N days."""
    from backend.analyzer import get_trending_mentions, get_industry_stats

    conn = _get_db()
    trending = get_trending_mentions(conn, days)
    industries = get_industry_stats(conn, days)
    conn.close()

    print(f"\n📊 近 {days} 天熱門標的 Top 10")
    print(f"{'名稱':<15} {'代碼':<8} {'提及':<6} {'看多':<5} {'看空':<5} {'中立'}")
    print("-" * 55)
    for r in trending:
        ticker = r["ticker"] or "-"
        print(f"{r['name']:<15} {ticker:<8} {r['count']:<6} {r['bullish']:<5} {r['bearish']:<5} {r['neutral']}")

    if not trending:
        print("（暫無資料）")

    print(f"\n🏭 產業熱度（近 {days} 天）")
    for r in industries:
        bar = "█" * r["count"]
        print(f"  {r['name']:<10} {r['count']:>4}  {bar}")

    if not industries:
        print("（暫無資料）")


# ── Track command ──────────────────────────────────────────

def cmd_track(name: str):
    """Show all episodes that mention a specific entity."""
    from backend.analyzer import get_entity_track

    conn = _get_db()
    records = get_entity_track(conn, name)
    conn.close()

    if not records:
        print(f"找不到提及「{name}」的集數")
        return

    print(f"\n🔍 提及「{name}」的集數（共 {len(records)} 筆）\n")
    for r in records:
        sentiment_icon = {"看多": "▲", "看空": "▼", "中立": "→"}.get(r["sentiment"] or "", "?")
        ticker_str = f" ({r['ticker']})" if r["ticker"] else ""
        print(f"  {sentiment_icon} {r['entity_name']}{ticker_str}")
        print(f"     {r['title'] or r['video_id']}")
        print(f"     處理日：{r['processed_at']}  https://youtube.com/watch?v={r['video_id']}\n")


# ── Divergence command ────────────────────────────────────

def cmd_divergence(days: int = 90, min_channels: int = 2):
    """Print cross-channel sentiment divergence analysis."""
    from backend.analyzer import get_cross_channel_divergence

    channels = _load_channels()
    channel_names = {ch["channel_id"]: ch["name"] for ch in channels}

    conn = _get_db()
    entities = get_cross_channel_divergence(
        conn, days=days, min_channels=min_channels, channel_names=channel_names
    )
    conn.close()

    if not entities:
        print(f"近 {days} 天內沒有被 {min_channels}+ 頻道同時提及的標的")
        return

    diverged = [e for e in entities if e["consensus"] == "多空分歧"]
    consensus = [e for e in entities if e["consensus"] != "多空分歧"]

    print(f"\n🔀 多空觀點比較（近 {days} 天，{min_channels}+ 頻道）")
    print(f"共 {len(entities)} 個標的  ·  分歧 {len(diverged)} 個  ·  共識 {len(consensus)} 個\n")

    icons = {"看多": "▲", "看空": "▼", "中立": "→"}
    badge = {
        "多空分歧": "🔥 多空分歧",
        "看多共識": "✅ 看多共識",
        "看空共識": "❌ 看空共識",
        "中立共識": "➖ 中立共識",
        "偏多": "↗ 偏多",
        "偏空": "↘ 偏空",
    }

    for e in entities:
        ticker_str = f" ({e['ticker']})" if e["ticker"] else ""
        label = badge.get(e["consensus"], e["consensus"])
        print(f"{label}  {e['name']}{ticker_str}  —  {e['total_mentions']} 次提及")
        for ch in e["channels"]:
            icon = icons.get(ch["stance"], "?")
            print(f"  {icon}  {ch['channel_name']:<20} {ch['stance']}  ({ch['mentions']} 次)")
        print()


# ── Renormalize command ───────────────────────────────────

def cmd_renormalize():
    """Apply entity_aliases.json normalization to all existing mentions in the DB."""
    from backend.analyzer import _load_aliases, normalize_entity_name

    conn = _get_db()
    aliases = _load_aliases()
    if not aliases:
        print("entity_aliases.json 中沒有別名設定")
        conn.close()
        return

    rows = conn.execute("SELECT id, entity_name FROM mentions").fetchall()
    updated = 0
    for row in rows:
        canonical = aliases.get(row["entity_name"])
        if canonical and canonical != row["entity_name"]:
            conn.execute("UPDATE mentions SET entity_name=? WHERE id=?", (canonical, row["id"]))
            updated += 1
    conn.commit()
    conn.close()
    print(f"✓ 已正規化 {updated} 筆標的名稱（共 {len(rows)} 筆）")


# ── Fix Dates command ─────────────────────────────────────

def cmd_fix_dates():
    """Fix episodes where published_at is a relative string (e.g. '1 天前') by using created_at as fallback.

    Also propagates the corrected date into each summary's frontmatter `published`
    field, since cmd_weekly() reads dates from the .md files directly (not the DB).
    """
    import re as _re
    conn = _get_db()
    rows = conn.execute("SELECT video_id, published_at, created_at, summary_path FROM episodes").fetchall()

    fixed = 0
    for row in rows:
        pub = row["published_at"] or ""
        # A valid ISO date starts with 4 digits followed by a dash
        if pub and _re.match(r'^\d{4}-\d{2}-\d{2}', pub):
            continue  # already OK

        # Use created_at (which is always a proper timestamp) as a fallback date
        fallback = (row["created_at"] or "")[:10]
        if not fallback:
            continue

        conn.execute(
            "UPDATE episodes SET published_at=? WHERE video_id=?",
            (fallback, row["video_id"])
        )
        fixed += 1
        print(f"  Fixed {row['video_id']}: '{pub}' → '{fallback}'")

        summary_path = Path(row["summary_path"]) if row["summary_path"] else None
        if summary_path and summary_path.exists():
            _update_frontmatter_field(summary_path, "published", fallback)
            print(f"    ↳ frontmatter published 同步更新：{summary_path.name}")

    conn.commit()
    conn.close()
    print(f"\n✓ 修正了 {fixed} 筆 published_at 日期")


# ── Score command ─────────────────────────────────────────

def _read_summary_body(md_path: Path) -> str:
    """Return the body of a summary (strip YAML frontmatter if present)."""
    content = md_path.read_text(encoding="utf-8")
    if content.startswith("---"):
        fm_end = content.find("---", 3)
        return content[fm_end + 3:].strip() if fm_end != -1 else content
    return content


def _score_episode(video_id: str, run_m1: bool = True, provider: str = "claude") -> None:
    """Score a single episode with M1 (optional) and M4, display results."""
    from backend.dqs import score_m4

    summary_path = _find_summary_path(video_id)
    if summary_path is None:
        print(f"ERROR: 找不到 {video_id} 的摘要檔案", file=sys.stderr)
        return

    meta = _parse_summary_meta(summary_path)
    title = meta.get("title", video_id)
    summary_body = _read_summary_body(summary_path)

    # ── M4 (rule-based) ───────────────────────────────────
    from datetime import date as _date
    pub_str = meta.get("published", "")
    ref_date = None
    if pub_str and len(pub_str) >= 10:
        try:
            ref_date = _date.fromisoformat(pub_str[:10])
        except ValueError:
            pass

    m4_score, coverage = score_m4(summary_body, reference_date=ref_date)

    # ── M1 (Claude browser) ───────────────────────────────
    m1_score: float | None = None
    if run_m1:
        print(f"  [M1] 使用 {provider} 評分訊號品質...")
        from backend.ai_provider import score_m1
        m1_score = score_m1(summary_body, provider=provider)

    # ── Display ───────────────────────────────────────────
    print(f"\n{'═'*55}")
    print(f"  {title[:50]}")
    print(f"  video_id: {video_id}")
    print(f"{'─'*55}")
    if m1_score is not None:
        status = f"{m1_score:.2f}" if m1_score >= 0 else "失敗 (-1)"
        print(f"  M1 訊號品質 (Claude):  {status}")
    print(f"  M4 覆蓋廣度 (規則):    {m4_score:.2f}")
    print(f"{'─'*55}")
    for cat, hit in coverage.items():
        icon = "✓" if hit else "✗"
        print(f"    {icon} {cat}")
    print(f"{'═'*55}\n")

    # ── Persist to frontmatter ────────────────────────────
    _update_frontmatter_field(summary_path, "dqs_m4", str(m4_score))
    if m1_score is not None and m1_score >= 0:
        _update_frontmatter_field(summary_path, "dqs_m1", str(m1_score))


def cmd_score(video_id: str | None = None, all_episodes: bool = False, run_m1: bool = True, provider: str = "claude") -> None:
    """Score episodes with M1 (Claude) + M4 (rule-based) DQS metrics."""
    _ensure_dirs()

    if all_episodes:
        from backend.dqs import score_m4
        from datetime import date as _date

        md_paths = sorted(SUMMARIES_DIR.glob("**/*.md"))
        if not md_paths:
            print("找不到任何摘要檔案")
            return

        label = "M1 + M4" if run_m1 else "M4"
        print(f"找到 {len(md_paths)} 個摘要，執行 {label} 評分...\n")
        results = []
        for md_path in md_paths:
            meta = _parse_summary_meta(md_path)
            vid = meta.get("video_id", md_path.stem)
            title = meta.get("title", vid)
            summary_body = _read_summary_body(md_path)

            pub_str = meta.get("published", "")
            ref_date = None
            if pub_str and len(pub_str) >= 10:
                try:
                    ref_date = _date.fromisoformat(pub_str[:10])
                except ValueError:
                    pass

            m4_score, coverage = score_m4(summary_body, reference_date=ref_date)
            _update_frontmatter_field(md_path, "dqs_m4", str(m4_score))

            m1_score: float | None = None
            if run_m1:
                from backend.ai_provider import score_m1
                print(f"  [M1] {title[:40]}...")
                m1_score = score_m1(summary_body, provider=provider)
                if m1_score >= 0:
                    _update_frontmatter_field(md_path, "dqs_m1", str(m1_score))

            m1_str = f"  M1={m1_score:.2f}" if m1_score is not None and m1_score >= 0 else ""
            results.append((m4_score, title[:45]))
            print(f"  M4={m4_score:.2f}{m1_str}  {title[:50]}")

        avg = sum(r[0] for r in results) / len(results) if results else 0
        print(f"\n平均 M4 分數：{avg:.2f}（共 {len(results)} 集）")
        print(f"dqs_m4{' + dqs_m1' if run_m1 else ''} 欄位已寫入各摘要 frontmatter")

    elif video_id:
        _score_episode(video_id, run_m1=run_m1, provider=provider)

    else:
        print("Usage: runner.py score <video_id>  |  runner.py score --all", file=sys.stderr)
        sys.exit(1)


# ── Weekly command ────────────────────────────────────────

WEEKLY_DIR = BASE_DIR / "data" / "weekly"

def cmd_weekly(provider: str = "claude"):
    """Synthesize a cross-channel weekly digest from the past 7 days of summaries."""
    from datetime import timedelta
    import re

    WEEKLY_DIR.mkdir(parents=True, exist_ok=True)

    cutoff = datetime.now() - timedelta(days=7)

    # Collect summaries published in the past 7 days
    md_files = sorted(SUMMARIES_DIR.glob("*/*.md"))
    episodes_for_weekly = []
    for md_path in md_files:
        content = md_path.read_text(encoding="utf-8")
        # Parse frontmatter
        meta: dict = {}
        if content.startswith("---"):
            end = content.find("---", 3)
            if end != -1:
                fm_block = content[3:end]
                for line in fm_block.splitlines():
                    m = re.match(r'^(\w+):\s*(.*)', line)
                    if m:
                        meta[m.group(1)] = m.group(2).strip()
                body = content[end + 3:].lstrip("\n")
            else:
                body = content
        else:
            body = content

        published = meta.get("published", "")
        try:
            pub_date = datetime.strptime(published[:10], "%Y-%m-%d")
        except ValueError:
            continue  # skip episodes with unparseable published dates (e.g. relative time strings)
        if pub_date < cutoff:
            continue

        title = meta.get("title", md_path.stem)
        channel_name = meta.get("channel_name", "")
        episodes_for_weekly.append((title, channel_name, body))

    if not episodes_for_weekly:
        print("No episodes published in the past 7 days. Nothing to synthesize.")
        return

    print(f"Found {len(episodes_for_weekly)} episode(s) from the past 7 days.")

    # Build summaries block: channel + title + body (up to 3000 chars to avoid prompt bloat)
    summaries_parts = []
    for title, channel_name, body in episodes_for_weekly:
        snippet = body[:3000].strip()
        header = f"【{channel_name}】{title}" if channel_name else title
        summaries_parts.append(f"### {header}\n\n{snippet}")
    summaries_block = "\n\n---\n\n".join(summaries_parts)

    prompt = f"""你是一位財經分析整合員。以下是本週各投資頻道的摘要集錦，請整合成一份跨頻道週報。

要求：
- 用繁體中文
- 找出各頻道本週的共同主題與分歧觀點
- 標出本週最多頻道關注的標的
- 指出各頻道觀點差異最大的地方
- 最後一段「本週共識」：寫出各頻道最大公約數觀點
- **重要**：提及任何觀點時，必須明確標注來源，格式為「頻道名稱《集數名稱》」，例如「股癌《EP637》認為…」或「游庭皓的財經皓角《2026/03/18 早晨速解讀》提到…」

## 格式

## 本週共同主題
## 各頻道重點摘要（每個頻道 2-3 句）
## 標的共識
## 觀點分歧
## 本週共識

---

{summaries_block}"""

    print(f"Synthesizing weekly digest via {provider}...")
    from backend.ai_provider import chat as ai_chat
    from backend.browser_common import clean_ui_artifacts
    # Weekly synthesis bundles up to a week's worth of episode summaries into
    # one prompt (routinely 30-40K+ chars); extended thinking alone can run
    # 4+ minutes at that size, so this needs the same headroom as gooaye_notes.
    try:
        result = clean_ui_artifacts(ai_chat(prompt, provider=provider, timeout_secs=600))
    except AIGenerationError as e:
        print(f"❌ 週報生成失敗：{e}", file=sys.stderr)
        sys.exit(1)

    # Determine week label (ISO year-week)
    now = datetime.now()
    iso_year, iso_week, _ = now.isocalendar()
    week_label = f"{iso_year}-{iso_week:02d}"
    today_str = now.strftime("%Y-%m-%d")

    frontmatter = (
        f"---\n"
        f"week: {week_label}\n"
        f"generated: {today_str}\n"
        f"episodes: {len(episodes_for_weekly)}\n"
        f"---\n\n"
    )
    full_md = frontmatter + result

    out_path = WEEKLY_DIR / f"{week_label}.md"
    out_path.write_text(full_md, encoding="utf-8")
    print(f"✓ Weekly digest saved: {out_path}")
    print("Review the digest, then run `runner.py deploy` to publish it and email subscribers.")


# ── Earnings command ──────────────────────────────────────

def cmd_earnings(ticker: str, provider: str = "claude"):
    """Fetch quarterly earnings data and generate AI analysis."""
    import json
    from backend import earnings_fetcher
    from backend.ai_provider import generate_earnings_analysis

    ticker = ticker.upper()

    if earnings_fetcher.is_index(ticker):
        print(f"ERROR: {ticker} 是指數，不支援財報分析", file=sys.stderr)
        sys.exit(1)

    print(f"抓取 {ticker} 財報數據...")
    try:
        data = earnings_fetcher.fetch_earnings_data(ticker)
    except Exception as e:
        print(f"ERROR: 無法取得財報數據: {e}", file=sys.stderr)
        sys.exit(1)

    n_quarters = len(data['charts']['revenue']['labels'])
    print(f"  公司：{data['company_name']} ({data['currency']})")
    print(f"  取得 {n_quarters} 季數據")

    print(f"生成 {provider} 分析...")
    try:
        data['analysis'] = generate_earnings_analysis(
            ticker, data['company_name'], data, data['currency'], provider=provider
        )
    except AIGenerationError as e:
        print(f"ERROR: 財報分析生成失敗：{e}", file=sys.stderr)
        sys.exit(1)

    out_dir = BASE_DIR / "docs" / "data" / "earnings"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{ticker}.json"

    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    print(f"✓ 已儲存：{out_path}")
    print(f"\n完成！執行以下指令發布：")
    print(f"  python3 runner.py deploy")


# ── Refresh Earnings command ──────────────────────────────

def cmd_refresh_earnings(deploy: bool = False, force: bool = False, provider: str = "claude"):
    """Smart refresh all tickers in earnings_watchlist.json."""
    import json as _json
    from datetime import date
    from backend import earnings_fetcher
    from backend.ai_provider import generate_earnings_analysis

    watchlist_path = BASE_DIR / "earnings_watchlist.json"
    if not watchlist_path.exists():
        print("ERROR: earnings_watchlist.json not found", file=sys.stderr)
        sys.exit(1)

    tickers = _json.loads(watchlist_path.read_text(encoding="utf-8")).get("tickers", [])
    if not tickers:
        print("earnings_watchlist.json has no tickers.", file=sys.stderr)
        sys.exit(1)

    earnings_dir = BASE_DIR / "docs" / "data" / "earnings"
    earnings_dir.mkdir(parents=True, exist_ok=True)

    today = date.today().isoformat()
    results = {"full": [], "update": [], "skip": [], "error": []}

    for ticker in tickers:
        ticker = ticker.upper()
        out_path = earnings_dir / f"{ticker}.json"

        print(f"\n── {ticker} ──")
        try:
            new_data = earnings_fetcher.fetch_earnings_data(ticker)
        except Exception as e:
            print(f"  ERROR 抓取失敗：{e}")
            results["error"].append(ticker)
            continue

        new_quarter = (new_data["charts"]["revenue"]["labels"] or [None])[0]

        existing = None
        if out_path.exists():
            try:
                existing = _json.loads(out_path.read_text(encoding="utf-8"))
            except Exception:
                pass

        old_quarter = None
        if existing:
            old_quarter = (existing.get("charts", {}).get("revenue", {}).get("labels") or [None])[0]

        def _days_since(iso_date: str) -> int:
            try:
                return (date.today() - date.fromisoformat(iso_date)).days
            except Exception:
                return 999

        if force or not existing:
            action = "FULL"
        elif new_quarter != old_quarter:
            action = "FULL"
            print(f"  新季度：{old_quarter} → {new_quarter}")
        elif _days_since(existing.get("updated_at", "")) > 7:
            action = "UPDATE"
        else:
            action = "SKIP"

        if action == "SKIP":
            print(f"  SKIP（資料新鮮，季度 {new_quarter}）")
            results["skip"].append(ticker)
            continue

        if action == "FULL":
            print(f"  FULL 刷新（yfinance + {provider} 分析）")
            try:
                new_data["analysis"] = generate_earnings_analysis(
                    ticker, new_data["company_name"], new_data, new_data["currency"], provider=provider
                )
            except AIGenerationError as e:
                print(f"  ❌ 分析生成失敗，保留既有資料並略過：{e}")
                results["error"].append(ticker)
                continue
            results["full"].append(ticker)
        else:
            print(f"  UPDATE（更新數字，保留既有分析）")
            new_data["analysis"] = existing.get("analysis", "")
            results["update"].append(ticker)

        new_data["updated_at"] = today
        out_path.write_text(_json.dumps(new_data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  ✓ 已儲存 {out_path.name}")

    print(f"\n── 完成 ──")
    print(f"  FULL: {results['full']} | UPDATE: {results['update']} | SKIP: {results['skip']} | ERROR: {results['error']}")

    # Always rebuild earnings index
    from build_site import _build_earnings_index_json
    from datetime import timezone
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    _build_earnings_index_json(BASE_DIR / "docs" / "data", generated_at)

    if deploy:
        cmd_deploy()


# ── Deploy command ────────────────────────────────────────

def cmd_deploy():
    cmd_build()  # build first (exits on error)
    deploy_script = BASE_DIR / "deploy.sh"
    if not deploy_script.exists():
        print(f"ERROR: deploy.sh not found", file=sys.stderr)
        sys.exit(1)
    result = subprocess.run(
        ["bash", str(deploy_script)], cwd=BASE_DIR,
        env={**os.environ, "SKIP_BUILD": "1"},
    )
    if result.returncode != 0:
        sys.exit(result.returncode)

    # Only send once this week's digest article has actually been generated
    # (i.e. `weekly` has run and presumably been reviewed) — cmd_weekly_digest()
    # is itself idempotent per ISO week, so a deploy with no new article is a no-op.
    iso_year, iso_week, _ = datetime.now().isocalendar()
    week_label = f"{iso_year}-{iso_week:02d}"
    if (WEEKLY_DIR / f"{week_label}.md").exists():
        cmd_weekly_digest()

    sys.exit(0)


# ── Entry point ───────────────────────────────────────────

def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        sys.exit(0)

    cmd = args[0]

    if cmd == "run":
        channel_id = None
        if len(args) >= 3 and args[1] == "--channel":
            channel_id = args[2]
        cmd_run(channel_id, provider=_extract_provider(args))

    elif cmd == "approve":
        min_episode, max_episode = _extract_episode_bounds(args)
        cmd_approve(
            provider=_extract_provider(args),
            min_episode=min_episode,
            max_episode=max_episode,
            send_notifications=not _extract_no_deploy(args),
            no_deploy=_extract_no_deploy(args),
        )

    elif cmd == "retry":
        provider = _extract_provider(args)
        rest = _strip_provider(args)
        if len(rest) < 2:
            print("Usage: runner.py retry <video_id>", file=sys.stderr)
            sys.exit(1)
        cmd_retry(rest[1], provider=provider)

    elif cmd == "reprocess":
        provider = _extract_provider(args)
        limit = _extract_limit(args)
        no_deploy = _extract_no_deploy(args)
        min_episode, max_episode = _extract_episode_bounds(args)
        rest = _strip_no_deploy(_strip_episode_bounds(_strip_limit(_strip_provider(args))))
        channel_id = None
        if len(rest) >= 3 and rest[1] == "--channel":
            channel_id = rest[2]
        cmd_reprocess(
            provider=provider,
            channel_id=channel_id,
            limit=limit,
            min_episode=min_episode,
            max_episode=max_episode,
            no_deploy=no_deploy,
        )

    elif cmd == "build":
        cmd_build()

    elif cmd == "cards":
        provider = _extract_provider(args)
        rest = _strip_provider(args)
        if len(rest) < 2:
            print("Usage: runner.py cards <video_id>", file=sys.stderr)
            sys.exit(1)
        cmd_cards(rest[1], provider=provider)

    elif cmd == "video":
        if len(args) < 2:
            print("Usage: runner.py video <video_id>", file=sys.stderr)
            sys.exit(1)
        cmd_video(args[1])

    elif cmd == "shorts-cards":
        provider = _extract_provider(args)
        rest = _strip_provider(args)
        if len(rest) < 2:
            print("Usage: runner.py shorts-cards <video_id>", file=sys.stderr)
            sys.exit(1)
        cmd_shorts_cards(rest[1], provider=provider)

    elif cmd == "shorts-video":
        if len(args) < 2:
            print("Usage: runner.py shorts-video <video_id>", file=sys.stderr)
            sys.exit(1)
        cmd_shorts_video(args[1])

    elif cmd == "deploy":
        cmd_deploy()

    elif cmd == "notify":
        cmd_notify_latest(provider=_extract_provider(args))

    elif cmd == "setup-browser":
        from backend.ai_provider import setup_login
        setup_login(provider=_extract_provider(args))

    elif cmd == "backfill-analysis":
        cmd_backfill_analysis(provider=_extract_provider(args))

    elif cmd == "trending":
        days = 30
        if len(args) >= 3 and args[1] == "--days":
            try:
                days = int(args[2])
            except ValueError:
                pass
        cmd_trending(days)

    elif cmd == "track":
        if len(args) < 3 or args[1] != "--name":
            print("Usage: runner.py track --name <entity_name>", file=sys.stderr)
            sys.exit(1)
        cmd_track(args[2])

    elif cmd == "divergence":
        days = 90
        min_channels = 2
        i = 1
        while i < len(args):
            if args[i] == "--days" and i + 1 < len(args):
                days = int(args[i + 1]); i += 2
            elif args[i] == "--min-channels" and i + 1 < len(args):
                min_channels = int(args[i + 1]); i += 2
            else:
                i += 1
        cmd_divergence(days, min_channels)

    elif cmd == "renormalize":
        cmd_renormalize()

    elif cmd == "fix-dates":
        cmd_fix_dates()

    elif cmd == "score":
        provider = _extract_provider(args)
        rest = _strip_provider(args[1:])
        flags = set(a for a in rest if a.startswith("--"))
        positional = [a for a in rest if not a.startswith("--")]
        m4_only = "--m4-only" in flags
        force_m1 = "--force" in flags
        run_m1 = force_m1 or (not m4_only)
        if "--all" in flags or (not positional):
            cmd_score(all_episodes=True, run_m1=run_m1, provider=provider)
        else:
            cmd_score(video_id=positional[0], run_m1=run_m1, provider=provider)

    elif cmd == "weekly":
        cmd_weekly(provider=_extract_provider(args))

    elif cmd == "earnings":
        provider = _extract_provider(args)
        rest = _strip_provider(args)
        if len(rest) < 2:
            print("Usage: runner.py earnings <ticker>", file=sys.stderr)
            sys.exit(1)
        cmd_earnings(rest[1], provider=provider)

    elif cmd == "refresh-earnings":
        flags = set(args[1:])
        cmd_refresh_earnings(deploy="--deploy" in flags, force="--force" in flags, provider=_extract_provider(args))

    elif cmd == "send-confirmations":
        cmd_send_confirmations()

    elif cmd == "weekly-digest":
        cmd_weekly_digest()

    else:
        print(f"Unknown command: {cmd}", file=sys.stderr)
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
