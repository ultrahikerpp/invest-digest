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
