"""OpenRouter key from the OPENROUTER_API_KEY env var must count as configured.

/api/models falls back to the env var, so the settings payload has to report the
key as set too; otherwise the council UI skips loading OpenRouter models and
shows "no models available" even though the backend can list them.
"""

from backend import settings_payload


def _no_stored_secret(monkeypatch):
    monkeypatch.setattr("backend.credentials.store.get_secret", lambda _secret_id: None)


def test_openrouter_key_from_env_is_reported_as_set(monkeypatch):
    _no_stored_secret(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-from-env")

    payload = settings_payload.build_settings_response()

    assert payload["openrouter_api_key_set"] is True


def test_openrouter_key_missing_everywhere_is_not_set(monkeypatch):
    _no_stored_secret(monkeypatch)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    payload = settings_payload.build_settings_response()

    assert payload["openrouter_api_key_set"] is False
