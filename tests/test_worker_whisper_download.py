from pathlib import Path

from backend import worker


def test_download_audio_uses_ytdlp_best_audio(monkeypatch, tmp_path):
    calls = {}

    class FakeYDL:
        def __init__(self, options):
            calls["options"] = options

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download):
            calls["url"] = url
            calls["download"] = download
            output = Path(calls["options"]["outtmpl"].replace("%(id)s", "video-1").replace("%(ext)s", "webm"))
            output.write_bytes(b"audio")
            return {"id": "video-1", "ext": "webm"}

        def prepare_filename(self, info):
            return calls["options"]["outtmpl"].replace("%(id)s", info["id"]).replace("%(ext)s", info["ext"])

    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYDL)

    result = worker._download_audio("video-1", tmp_path)

    assert result == tmp_path / "video-1.webm"
    assert calls["url"] == "https://www.youtube.com/watch?v=video-1"
    assert calls["download"] is True
    assert calls["options"]["format"] == "bestaudio/best"
    assert calls["options"]["noplaylist"] is True


def test_download_audio_falls_back_to_next_client_when_format_unavailable(monkeypatch, tmp_path):
    """YouTube's SABR experiment intermittently strips every audio URL from one
    player client ("Requested format is not available"). The download must
    retry with the next client instead of giving up on the episode."""
    from yt_dlp.utils import DownloadError

    attempts = []

    class FakeYDL:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download):
            clients = self.options.get("extractor_args", {}).get("youtube", {}).get("player_client")
            attempts.append(clients)
            if len(attempts) == 1:
                raise DownloadError("ERROR: [youtube] video-1: Requested format is not available.")
            output = Path(self.options["outtmpl"].replace("%(id)s", "video-1").replace("%(ext)s", "webm"))
            output.write_bytes(b"audio")
            return {"id": "video-1", "ext": "webm"}

        def prepare_filename(self, info):
            return self.options["outtmpl"].replace("%(id)s", info["id"]).replace("%(ext)s", info["ext"])

    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYDL)

    result = worker._download_audio("video-1", tmp_path)

    assert result == tmp_path / "video-1.webm"
    assert len(attempts) == 2
    assert attempts[0] != attempts[1]


def test_download_audio_raises_when_every_client_fails(monkeypatch, tmp_path):
    from yt_dlp.utils import DownloadError

    class FakeYDL:
        def __init__(self, options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download):
            raise DownloadError("ERROR: Requested format is not available.")

    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYDL)

    import pytest
    with pytest.raises(DownloadError):
        worker._download_audio("video-1", tmp_path)


def test_ytdlp_js_challenge_solver_is_a_declared_dependency():
    """Without the yt-dlp-ejs solver scripts, yt-dlp can't solve YouTube's
    "n" JS challenge: format URLs stay undecoded and the download gets HTTP 403
    on every client (2026-12, EP723). requirements.txt must pull the solver in."""
    import importlib.util

    requirements = (Path(__file__).resolve().parents[1] / "requirements.txt").read_text()
    assert "yt-dlp[default]" in requirements or "yt-dlp-ejs" in requirements
    assert importlib.util.find_spec("yt_dlp_ejs") is not None
