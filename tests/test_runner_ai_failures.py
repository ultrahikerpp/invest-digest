"""runner.py must survive AIGenerationError from CLI providers (no traceback, no bad data saved)."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

import runner
from backend.ai_tasks import AIGenerationError


def test_cmd_earnings_exits_cleanly_and_saves_nothing_on_ai_failure(monkeypatch, tmp_path, capsys):
    from backend import earnings_fetcher, ai_provider
    data = {"company_name": "Nvidia", "currency": "USD",
            "charts": {"revenue": {"labels": ["Q1"]}}}
    monkeypatch.setattr(earnings_fetcher, "fetch_earnings_data", lambda t: dict(data), raising=False)
    monkeypatch.setattr(ai_provider, "generate_earnings_analysis",
                        lambda *a, **k: (_ for _ in ()).throw(AIGenerationError("limit")))
    monkeypatch.setattr(runner, "BASE_DIR", tmp_path)

    with pytest.raises(SystemExit) as ei:
        runner.cmd_earnings("NVDA", provider="claude-cli")

    assert ei.value.code == 1
    assert "財報分析生成失敗" in capsys.readouterr().err
    assert not (tmp_path / "docs" / "data" / "earnings" / "NVDA.json").exists()


def test_cmd_retry_keeps_old_summary_when_browser_returns_failure_placeholder(monkeypatch, tmp_path, capsys):
    """Browser providers don't raise on failure: they return a body containing
    "瀏覽器摘要失敗". retry used to save that body and print "✓ 摘要已儲存"."""
    transcript = tmp_path / "vid1.txt"
    transcript.write_text("逐字稿", encoding="utf-8")
    summary = tmp_path / "vid1.md"
    summary.write_text("old summary", encoding="utf-8")

    class FakeConn:
        def execute(self, *args):
            return self

        def fetchone(self):
            return {"channel_id": "ch1", "title": "EP1", "published_at": "2026-12-16",
                    "summary_path": str(summary)}

        def close(self):
            pass

    class FakeWorker:
        @staticmethod
        def generate_summary(*args, **kwargs):
            return "⚠️ Claude 瀏覽器摘要失敗：Operation not permitted\n## 內容前段\n..."

    monkeypatch.setattr(runner, "_ensure_dirs", lambda: None)
    monkeypatch.setattr(runner, "_load_channels", lambda: [])
    monkeypatch.setattr(runner, "_import_worker", lambda: FakeWorker)
    monkeypatch.setattr(runner, "_get_db", lambda: FakeConn())
    monkeypatch.setattr(runner, "_find_transcript_path", lambda vid: transcript)
    monkeypatch.setattr(runner, "_summary_path", lambda vid, name: summary)
    monkeypatch.setattr(runner, "_mark_pending_review", lambda *a: pytest.fail("must not mark pending"))

    runner.cmd_retry("vid1", provider="claude")

    out = capsys.readouterr().out
    assert summary.read_text(encoding="utf-8") == "old summary"
    assert "摘要生成失敗" in out
    assert "✓ 摘要已儲存" not in out


BROWSER_PLACEHOLDER = "⚠️ Claude 瀏覽器摘要失敗：Operation not permitted\n\n## 內容前段\n..."


def test_cmd_run_skips_episode_and_sends_no_email_when_browser_summary_fails(monkeypatch, tmp_path, capsys):
    """2026-12-16 EP723: the browser provider returned its failure placeholder,
    run saved it as the summary, marked it pending_review and emailed it for review."""
    emails = []
    summary = tmp_path / "vid1.md"

    class FakeWorker:
        GMAIL_USER = "reviewer"

        @staticmethod
        def get_latest_videos(cid):
            return [{"video_id": "vid1", "title": "EP1", "published_at": "2026-12-16"}]

        @staticmethod
        def get_youtube_transcript(vid):
            return "逐字稿"

        @staticmethod
        def generate_summary(*args, **kwargs):
            return BROWSER_PLACEHOLDER

        @staticmethod
        def send_notification_email(subject, body):
            emails.append(subject)

    class FakeConn:
        def close(self):
            pass

    monkeypatch.setattr(runner, "_ensure_dirs", lambda: None)
    monkeypatch.setattr(runner, "_load_channels", lambda: [{"channel_id": "ch1", "name": "Ch"}])
    monkeypatch.setattr(runner, "_import_worker", lambda: FakeWorker)
    monkeypatch.setattr(runner, "_get_db", lambda: FakeConn())
    monkeypatch.setattr(runner, "_is_processed", lambda conn, vid: False)
    monkeypatch.setattr(runner, "_transcript_path", lambda vid, name: tmp_path / "vid1.txt")
    monkeypatch.setattr(runner, "_summary_path", lambda vid, name: summary)
    monkeypatch.setattr(runner, "_mark_pending_review", lambda *a: pytest.fail("must not mark pending"))
    monkeypatch.setattr(runner, "cmd_send_confirmations", lambda: None)

    runner.cmd_run(channel_id="ch1", provider="claude")

    out = capsys.readouterr().out
    assert emails == []
    assert not summary.exists()
    assert "摘要生成失敗" in out


def test_newsletter_run_skips_item_and_sends_no_email_when_browser_summary_fails(monkeypatch, tmp_path, capsys):
    from backend import ai_provider, newsletter_fetcher

    emails = []
    summary = tmp_path / "nl1.md"

    class FakeWorker:
        GMAIL_USER = "reviewer"

        @staticmethod
        def send_notification_email(subject, body):
            emails.append(subject)

    monkeypatch.setattr(newsletter_fetcher, "fetch_newsletters", lambda *a, **k: [
        {"video_id": "nl1", "title": "第1期", "body": "內文", "published_at": "2026-12-16"}
    ])
    monkeypatch.setattr(ai_provider, "generate_newsletter_summary", lambda *a, **k: BROWSER_PLACEHOLDER)
    monkeypatch.setattr(runner, "_is_processed", lambda conn, vid: False)
    monkeypatch.setattr(runner, "_summary_path", lambda vid, name: summary)
    monkeypatch.setattr(runner, "_mark_pending_review", lambda *a: pytest.fail("must not mark pending"))

    count = runner._run_newsletter_channel(
        object(), {"channel_id": "nl", "name": "NL", "sender": "s", "subject_filter": "f"}, FakeWorker
    )

    assert count == 0
    assert emails == []
    assert not summary.exists()
    assert "摘要生成失敗" in capsys.readouterr().out
