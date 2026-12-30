"""Settings / OAUTH_SYSTEMS_JSON parsing tests (docs/10 §3): fail fast on
malformed config, default_bind_system resolution. Pure unit tests, no server."""

import json

import pytest

from control_plane.config import Settings, SystemConfig, parse_systems

VALID = [{
    "key": "oa", "display_name": "OA 系统", "api_url": "http://internal",
    "client_id": "cid", "client_secret": "sec", "webhook_secret": "whsec", "scopes": "openid",
}]


def _cfg(key="oa"):
    return SystemConfig(key=key, display_name=key.upper(), api_url="http://internal",
                        client_id="cid", client_secret="sec", webhook_secret="whsec", scopes="openid")


def test_parse_systems_valid():
    systems = parse_systems(json.dumps(VALID))
    assert set(systems) == {"oa"}
    assert systems["oa"].public_url == "http://internal"  # defaults to api_url


@pytest.mark.parametrize("raw", [
    "not json",
    "[]",
    "{}",
    '[{"key": "oa"}]',                       # missing required fields
    '[{"key": "OA!", "display_name": "x", "api_url": "u", "client_id": "c", '
    '"client_secret": "s", "webhook_secret": "w", "scopes": "openid"}]',  # bad key
    json.dumps(VALID + VALID),               # duplicate system key
])
def test_parse_systems_rejects_malformed(raw):
    with pytest.raises(ValueError):
        parse_systems(raw)


def test_empty_systems_fails_fast():
    with pytest.raises(ValueError):
        Settings(systems={})


def test_default_bind_system_falls_back_to_first_configured():
    # legacy single-system mode: default "hr" is not configured -> fall back to oa
    s = Settings(systems={"oa": _cfg()}, default_bind_system="hr")
    assert s.default_bind_system == "oa"
    # explicit default that exists is kept
    s = Settings(systems={"oa": _cfg(), "hr": _cfg("hr")}, default_bind_system="hr")
    assert s.default_bind_system == "hr"


def test_from_env_requires_oauth_systems_json(monkeypatch):
    import common.env

    monkeypatch.setattr(common.env, "load_env", lambda: None)  # keep the repo .env out
    monkeypatch.delenv("OAUTH_SYSTEMS_JSON", raising=False)
    with pytest.raises(ValueError):
        Settings.from_env()


def test_from_env_parses_systems(monkeypatch):
    monkeypatch.setenv("OAUTH_SYSTEMS_JSON", json.dumps(VALID))
    monkeypatch.setenv("DEFAULT_BIND_SYSTEM", "oa")
    s = Settings.from_env()
    assert set(s.systems) == {"oa"}
    assert s.default_bind_system == "oa"


# --- startup validation: tool-declared systems must be registered (docs/10 §8) ---


def _both_systems():
    return {"oa": _cfg(), "hr": _cfg("hr")}


def test_tool_systems_check_passes_when_all_registered():
    from control_plane.app import _check_tool_systems
    _check_tool_systems(Settings(systems=_both_systems()))


def test_tool_systems_check_fails_when_system_missing():
    from control_plane.app import _check_tool_systems
    with pytest.raises(ValueError, match="hr"):
        _check_tool_systems(Settings(systems={"oa": _cfg()}))


def test_create_app_validates_injected_hub():
    from control_plane.app import create_app

    class _Hub:  # only .s is read by the check
        s = Settings(systems={"oa": _cfg()})

    with pytest.raises(ValueError, match="hr"):
        create_app(hub=_Hub())


def test_create_app_lifespan_fails_fast(monkeypatch):
    from fastapi.testclient import TestClient

    from control_plane.app import create_app

    app = create_app(settings=Settings(systems={"oa": _cfg()}))
    with pytest.raises(ValueError, match="hr"):
        with TestClient(app):  # entering runs the lifespan, before any DB/HTTP work
            pass

def test_parse_job_webhook_secrets_valid():
    from control_plane.config import parse_job_webhook_secrets

    assert parse_job_webhook_secrets('{"hub": "s3cret", "other": "k2"}') == {"hub": "s3cret", "other": "k2"}


@pytest.mark.parametrize("raw", [
    "not json",
    "[]",
    "{}",                    # empty object: nothing to relay
    '{"hub": ""}',           # empty secret
    '{"hub": 1}',            # non-string secret
    "{1: 'x'}",              # non-string key
])
def test_parse_job_webhook_secrets_rejects_malformed(raw):
    from control_plane.config import parse_job_webhook_secrets

    with pytest.raises(ValueError):
        parse_job_webhook_secrets(raw)
