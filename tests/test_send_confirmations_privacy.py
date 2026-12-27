"""`send-confirmations` runs in a GitHub Actions workflow of a public repo, so
whatever it prints is readable by anyone. It must identify subscribers by id,
never by email address. Links in emails must point at the live site even when
SITE_BASE_URL is not set."""
import runner
from backend import subscriber as sub

EMAIL = "person@example.com"
PENDING = [{"id": "sub-1", "email": EMAIL, "confirm_token": "tok"}]


def _stub_supabase(monkeypatch, send):
    monkeypatch.setattr(sub, "get_pending_confirmation", lambda: PENDING)
    monkeypatch.setattr(sub, "send_confirmation_email", send)
    monkeypatch.setattr(sub, "mark_confirmation_sent", lambda subscriber_id: None)


def test_success_output_names_the_subscriber_by_id_only(monkeypatch, capsys):
    _stub_supabase(monkeypatch, lambda email, token: None)

    runner.cmd_send_confirmations()

    out = capsys.readouterr().out
    assert EMAIL not in out
    assert "sub-1" in out


def test_failure_output_hides_the_address_even_inside_the_error(monkeypatch, capsys):
    def refuse(email, token):
        raise RuntimeError(f"recipient {email} rejected")

    _stub_supabase(monkeypatch, refuse)

    runner.cmd_send_confirmations()

    out = capsys.readouterr().out
    assert EMAIL not in out
    assert "sub-1" in out
    assert "RuntimeError" in out


def test_site_base_defaults_to_the_live_site(monkeypatch):
    monkeypatch.setattr(sub, "_read_env", lambda key: "")

    assert sub._site_base() == "https://ultrahikerpp.github.io/invest-digest"


def test_site_base_prefers_the_configured_value(monkeypatch):
    monkeypatch.setattr(sub, "_read_env", lambda key: "https://example.test/site/")

    assert sub._site_base() == "https://example.test/site"
