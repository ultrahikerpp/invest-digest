#!/usr/bin/env python3
from __future__ import annotations
"""
Worker: fetch new videos, download transcripts, generate summaries via Claude API
Usage:
  python3 worker.py fetch-all
  python3 worker.py fetch <channel_id>
  python3 worker.py summarize <video_id>
"""

import sys
import sqlite3
import json
import os
import re
import smtplib
import urllib.request
import urllib.parse
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from pathlib import Path
from datetime import datetime, timezone

BASE_DIR = Path(__file__).parent.parent
DB_PATH = BASE_DIR / "data" / "subscriptions.db"
SUMMARIES_DIR = BASE_DIR / "data" / "summaries"
TRANSCRIPTS_DIR = BASE_DIR / "data" / "transcripts"

SUMMARIES_DIR.mkdir(parents=True, exist_ok=True)
TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)

def _load_dotenv():
    """Load KEY=VALUE pairs from .env into os.environ (does not override existing vars)."""
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    with open(env_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value

_load_dotenv()


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

# ── YouTube Transcript ──

def _fetch_yt_transcript(video_id: str) -> str | None:
    """直接從 YouTube 下載字幕（手動或自動生成），優先繁中 → 簡中 → 自動中文。"""
    from youtube_transcript_api import YouTubeTranscriptApi
    from youtube_transcript_api._errors import NoTranscriptFound, TranscriptsDisabled

    ZH_LANGS = ["zh-TW", "zh-Hant", "zh", "zh-Hans"]

    try:
        api = YouTubeTranscriptApi()
        transcript_list = api.list(video_id)
    except TranscriptsDisabled:
        print(f"  字幕已停用 {video_id}")
        return None
    except Exception as e:
        print(f"  取得字幕清單失敗 {video_id}: {e}")
        return None

    # 嘗試順序：手動繁中/簡中 → 自動生成中文
    transcript = None
    try:
        transcript = transcript_list.find_manually_created_transcript(ZH_LANGS)
        print(f"  找到手動字幕：{transcript.language_code}")
    except NoTranscriptFound:
        pass

    if not transcript:
        try:
            transcript = transcript_list.find_generated_transcript(ZH_LANGS)
            print(f"  找到自動字幕：{transcript.language_code}")
        except NoTranscriptFound:
            pass

    if not transcript:
        return None

    try:
        entries = transcript.fetch()
        lines = [e.text.strip() for e in entries if e.text.strip()]
        return "\n".join(lines) if lines else None
    except Exception as e:
        print(f"  字幕下載失敗 {video_id}: {e}")
        return None


_whisper_model = None

def _get_whisper_model():
    global _whisper_model
    if _whisper_model is None:
        from faster_whisper import WhisperModel
        print("  載入 Whisper 模型（首次執行需下載約 500MB）...")
        _whisper_model = WhisperModel("small", device="cpu", compute_type="int8")
        print("  Whisper 模型載入完成")
    return _whisper_model


# YouTube player clients to try in order. Which one works shifts as YouTube
# changes things: in 2026-12 the pinned android client intermittently had every
# audio URL stripped (SABR experiment, yt-dlp/yt-dlp#12482), while yt-dlp
# 2026.11's default cascade downloaded cleanly. Keep android as a fallback.
_YTDLP_CLIENT_ATTEMPTS = (
    {},
    {"extractor_args": {"youtube": {"player_client": ["android"]}}},
)


def _download_audio(video_id: str, output_dir: Path) -> Path:
    """Download one YouTube audio stream for local Whisper transcription."""
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError

    output_dir.mkdir(parents=True, exist_ok=True)
    base_options = {
        "format": "bestaudio/best",
        "outtmpl": str(output_dir / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 1,
    }
    for index, client_args in enumerate(_YTDLP_CLIENT_ATTEMPTS):
        try:
            with YoutubeDL({**base_options, **client_args}) as ydl:
                info = ydl.extract_info(
                    f"https://www.youtube.com/watch?v={video_id}",
                    download=True,
                )
                audio_path = Path(ydl.prepare_filename(info))
            break
        except DownloadError as exc:
            if index == len(_YTDLP_CLIENT_ATTEMPTS) - 1:
                raise
            print(f"  yt-dlp 失敗（{client_args or '預設 client'}），換下一個 client：{exc}")
    if audio_path.exists():
        return audio_path

    matches = sorted(output_dir.glob(f"{video_id}.*"))
    if matches:
        return matches[0]
    raise FileNotFoundError(f"yt-dlp did not create an audio file for {video_id}")


def _whisper_transcript(video_id: str) -> str | None:
    """Fallback：下載音訊並用 faster-whisper 轉成文字。"""
    import tempfile
    with tempfile.TemporaryDirectory() as tmpdir:
        try:
            audio_path = _download_audio(video_id, Path(tmpdir))
        except Exception as e:
            print(f"  音訊下載失敗 {video_id}: {e}")
            return None

        print(f"  轉文字中（需要數分鐘）...")
        try:
            model = _get_whisper_model()
            segments, _ = model.transcribe(
                audio_path,
                language="zh",
                beam_size=5,
                vad_filter=True,
            )
            lines = []
            for seg in segments:
                if not seg.text.strip():
                    continue
                mins, secs = divmod(int(seg.start), 60)
                hours, mins = divmod(mins, 60)
                ts = f"[{hours:02d}:{mins:02d}:{secs:02d}]" if hours else f"[{mins:02d}:{secs:02d}]"
                lines.append(f"{ts} {seg.text.strip()}")
            text = "\n".join(lines)
            return text if text else None
        except Exception as e:
            print(f"  轉文字失敗 {video_id}: {e}")
            return None


def get_youtube_transcript(video_id: str) -> str | None:
    """取得逐字稿：優先從 YouTube 字幕下載，無字幕時 fallback 至 Whisper。"""
    print(f"  嘗試下載 YouTube 字幕...")
    text = _fetch_yt_transcript(video_id)
    if text:
        return text
    print(f"  無可用字幕，改用 Whisper 轉錄...")
    return _whisper_transcript(video_id)

# ── Fetch new videos from channel ───────────────────────

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

def _videos_from_rss(channel_id: str, max_results: int) -> list[dict]:
    """Try fetching videos via YouTube RSS feed."""
    rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    req = urllib.request.Request(rss_url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=10) as resp:
        content = resp.read().decode("utf-8")

    videos = []
    for entry in re.findall(r'<entry>(.*?)</entry>', content, re.DOTALL)[:max_results]:
        vid   = re.search(r'<yt:videoId>(.*?)</yt:videoId>', entry)
        title = re.search(r'<title>(.*?)</title>', entry)
        pub   = re.search(r'<published>(.*?)</published>', entry)
        if vid and title:
            videos.append({
                "video_id":    vid.group(1),
                "title":       title.group(1),
                "published_at": pub.group(1) if pub else "",
            })
    return videos


def _extract_videos_from_tab(tab_renderer: dict, tab_names: tuple, max_results: int) -> list[dict]:
    """Extract videos from a specific tab by name(s). Returns list of video dicts."""
    title = tab_renderer.get("title", "")
    if title not in tab_names:
        return []
    tab_content = tab_renderer.get("content", {})
    items = (
        tab_content.get("richGridRenderer", {}).get("contents", [])
        or tab_content.get("sectionListRenderer", {})
                   .get("contents", [{}])[0]
                   .get("itemSectionRenderer", {})
                   .get("contents", [{}])[0]
                   .get("gridRenderer", {})
                   .get("items", [])
    )
    videos = []
    for item in items[:max_results]:
        renderer = item.get("richItemRenderer", {}).get("content", {}).get("videoRenderer") \
                or item.get("gridVideoRenderer")
        if not renderer:
            continue
        video_id = renderer.get("videoId", "")
        title_runs = renderer.get("title", {}).get("runs", [{}])
        title_text = title_runs[0].get("text", "") if title_runs else ""
        pub = renderer.get("publishedTimeText", {}).get("simpleText", "")

        # Guard: skip videos that are months or years old
        if pub and ("個月前" in pub or "年前" in pub or "months ago" in pub or "years ago" in pub):
            print(f"  [skip-old] {title_text[:50]} ({pub})")
            continue

        if video_id and title_text:
            videos.append({"video_id": video_id, "title": title_text, "published_at": pub})
    return videos


def _scrape_channel_page(channel_id: str, path: str, tab_names: tuple, max_results: int) -> list[dict]:
    """Scrape a YouTube channel page and extract videos from the specified tab."""
    url = f"https://www.youtube.com/channel/{channel_id}/{path}"
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=15) as resp:
        html = resp.read().decode("utf-8")

    match = re.search(r'var ytInitialData = ({.*?});</script>', html, re.DOTALL)
    if not match:
        return []

    data = json.loads(match.group(1))
    try:
        tabs = data["contents"]["twoColumnBrowseResultsRenderer"]["tabs"]
    except (KeyError, TypeError):
        return []

    for tab in tabs:
        tab_renderer = tab.get("tabRenderer", {})
        videos = _extract_videos_from_tab(tab_renderer, tab_names, max_results)
        if videos:
            return videos
    return []


def _videos_from_page(channel_id: str, max_results: int) -> list[dict]:
    """Scrape /videos tab (regular uploads) and /streams tab (live VODs), merge results."""
    seen: set[str] = set()
    merged: list[dict] = []

    # Regular uploads tab
    try:
        for v in _scrape_channel_page(channel_id, "videos?view=0&sort=dd",
                                      ("影片", "Videos", "Uploads"), max_results):
            if v["video_id"] not in seen:
                seen.add(v["video_id"])
                merged.append(v)
    except Exception as e:
        print(f"  [videos tab error] {e}")

    # Streams/live tab (many channels now broadcast daily shows as live streams)
    try:
        for v in _scrape_channel_page(channel_id, "streams",
                                      ("直播", "Live", "Streams"), max_results):
            if v["video_id"] not in seen:
                seen.add(v["video_id"])
                merged.append(v)
    except Exception as e:
        print(f"  [streams tab error] {e}")

    return merged


def get_latest_videos(channel_id: str, max_results: int = 10) -> list[dict]:
    """Get latest videos from a YouTube channel (RSS first, page scrape as fallback)."""
    try:
        videos = _videos_from_rss(channel_id, max_results)
        if videos:
            return videos
        print(f"  RSS empty, trying page scrape...")
    except Exception as e:
        print(f"  RSS failed ({e}), trying page scrape...")

    try:
        return _videos_from_page(channel_id, max_results)
    except Exception as e:
        print(f"  Error fetching videos for {channel_id}: {e}")
        return []

# ── Summary (AI browser provider) ─────────────────────────

def generate_summary(transcript: str, title: str, provider: str = "claude",
                     summary_style: str | None = None, host_name: str | None = None) -> str:
    """Generate investment summary via the selected AI browser provider."""
    from backend.ai_provider import generate_summary as _generate_summary
    return _generate_summary(transcript, title, provider=provider,
                             summary_style=summary_style, host_name=host_name)

# ── Hashtag Generation (AI browser provider) ──────────────

def generate_hashtags(summary_body: str, channel_name: str, provider: str = "claude") -> str:
    """Generate 5 keyword hashtags + 1 channel hashtag via the selected AI browser provider."""
    from backend.ai_provider import generate_hashtags as _generate_hashtags
    return _generate_hashtags(summary_body, channel_name, provider=provider)


# ── Email Notification ───────────────────────────────────

GMAIL_USER = "yocoppp@gmail.com"


def _read_env_value(key: str) -> str:
    """Read a single key from .env file directly (bypasses os.environ cache)."""
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return os.environ.get(key, "")
    with open(env_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return os.environ.get(key, "")


def send_notification_email(subject: str, body: str) -> None:
    """Send notification email via Gmail SMTP App Password."""
    app_password = _read_env_value("GMAIL_APP_PASSWORD")
    if not app_password:
        raise RuntimeError(
            "GMAIL_APP_PASSWORD not set in .env\n"
            "  See: myaccount.google.com/apppasswords"
        )

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = GMAIL_USER
    msg["To"] = GMAIL_USER

    with smtplib.SMTP("smtp.gmail.com", 587) as smtp:
        smtp.ehlo()
        smtp.starttls()
        smtp.login(GMAIL_USER, app_password)
        smtp.sendmail(GMAIL_USER, [GMAIL_USER], msg.as_string())


def send_html_email(subject: str, html_body: str, to: str) -> None:
    """Send an HTML email via Gmail SMTP App Password."""
    app_password = _read_env_value("GMAIL_APP_PASSWORD")
    if not app_password:
        raise RuntimeError("GMAIL_APP_PASSWORD not set in .env")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = GMAIL_USER
    msg["To"] = to
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP("smtp.gmail.com", 587) as smtp:
        smtp.ehlo()
        smtp.starttls()
        smtp.login(GMAIL_USER, app_password)
        smtp.sendmail(GMAIL_USER, [to], msg.as_string())


# ── Main Commands ────────────────────────────────────────

def fetch_channel(channel_id: str):
    conn = get_db()
    print(f"Fetching channel: {channel_id}")
    
    videos = get_latest_videos(channel_id)
    print(f"  Found {len(videos)} recent videos")
    
    new_count = 0
    for v in videos:
        # Check if already processed
        existing = conn.execute("SELECT id FROM episodes WHERE video_id=?", (v["video_id"],)).fetchone()
        if existing:
            continue
        
        print(f"  New video: {v['title'][:60]}")
        
        # Get transcript
        transcript = get_youtube_transcript(v["video_id"])
        
        if not transcript:
            print(f"  Skipping (no transcript)")
            continue
        
        # Save transcript
        transcript_path = TRANSCRIPTS_DIR / f"{v['video_id']}.txt"
        transcript_path.write_text(transcript, encoding="utf-8")
        
        # Generate summary
        print(f"  Generating summary...")
        summary_md = generate_summary(transcript, v["title"])
        
        # Add metadata header
        now = datetime.now().strftime("%Y-%m-%d")
        header = f"---\ntitle: {v['title']}\nvideo_id: {v['video_id']}\nchannel_id: {channel_id}\npublished: {v.get('published_at', '')}\nprocessed: {now}\n---\n\n# {v['title']}\n\n🔗 [YouTube 觀看原片](https://youtube.com/watch?v={v['video_id']})\n\n"
        full_md = header + summary_md
        
        summary_path = SUMMARIES_DIR / f"{v['video_id']}.md"
        summary_path.write_text(full_md, encoding="utf-8")
        
        # Save to DB
        conn.execute("""
            INSERT OR IGNORE INTO episodes 
            (channel_id, video_id, title, published_at, transcript_path, summary_path, processed)
            VALUES (?,?,?,?,?,?,1)
        """, (channel_id, v["video_id"], v["title"], v.get("published_at"), 
              str(transcript_path), str(summary_path)))
        conn.commit()
        new_count += 1
        print(f"  ✓ Done: {v['title'][:50]}")
    
    # Update last_checked
    conn.execute("UPDATE channels SET last_checked=CURRENT_TIMESTAMP WHERE channel_id=?", (channel_id,))
    conn.commit()
    conn.close()
    print(f"  Processed {new_count} new videos")

def fetch_all():
    conn = get_db()
    channels = conn.execute("SELECT channel_id FROM channels WHERE active=1").fetchall()
    conn.close()
    
    for ch in channels:
        fetch_channel(ch["channel_id"])

if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        print("Usage: worker.py [fetch-all | fetch <channel_id> | summarize <video_id>]")
        sys.exit(1)
    
    cmd = args[0]
    if cmd == "fetch-all":
        fetch_all()
    elif cmd == "fetch" and len(args) > 1:
        fetch_channel(args[1])
    else:
        print(f"Unknown command: {cmd}")
        sys.exit(1)
