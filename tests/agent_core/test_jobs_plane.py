"""JobPlane tests (docs/12 §7.1): startup load + periodic refresh semantics.

Mirrors test_mcp_plane.py: the registry file is the single source of truth (no
env fallback). A missing or malformed config never clears memory — empty at
startup, last-good state kept on a periodic refresh — both just warn. Server
names must be unique; any violation rejects the whole file. Job servers carry
no "auth" field (the session triple is fixed), so only name/url/token matter.
"""

import asyncio
import json

import pytest

from agent_core.jobs.config import JobsConfigError, kind_model_name, load_servers, parse_servers
from agent_core.jobs.plane import JobPlane

pytestmark = pytest.mark.anyio


def _write(tmp_path, servers, name="jobs.json"):
    p = tmp_path / name
    p.write_text(json.dumps({"servers": servers}), encoding="utf-8")
    return p


def _one(name="a", url="http://a/jobs", token="t"):
    return {"name": name, "url": url, "token": token}


# --- namespacing ---------------------------------------------------------------------------

def test_kind_model_name_is_namespaced():
    # model-facing kinds never collide across servers (docs/12 §7.3)
    assert kind_model_name("hub", "media") == "job__hub__media"
    assert kind_model_name("a", "b") == "job__a__b"


# --- parse validation (strict, all-or-nothing) ---------------------------------------------

def test_parse_requires_unique_names():
    servers = parse_servers({"servers": [_one("a"), _one("b")]})
    assert [s.name for s in servers] == ["a", "b"]
    with pytest.raises(JobsConfigError, match="unique"):
        parse_servers({"servers": [_one("a"), _one("a")]})


def test_parse_rejects_other_malformed_shapes():
    for raw in ({"servers": "nope"}, ["servers"], {"servers": ["x"]},
                {"servers": [{"name": "", "url": "http://a/jobs"}]},
                {"servers": [_one(), {"name": "b", "url": ""}]},          # empty url
                {"servers": [{"name": "b", "url": "http://b/jobs", "token": 123}]}):  # non-str token
        with pytest.raises(JobsConfigError):
            parse_servers(raw)


def test_parse_tolerates_missing_token():
    # token is optional (defaults to ""); url is not
    servers = parse_servers({"servers": [{"name": "a", "url": "http://a/jobs"}]})
    assert servers[0].token == ""


# --- webhook mode (docs/12 §7.4) -------------------------------------------------------------

def test_parse_defaults_to_poll_mode():
    servers = parse_servers({"servers": [_one()]})
    assert servers[0].mode == "poll"
    assert servers[0].webhook_secret == ""


def test_parse_webhook_mode_with_secret():
    raw = {"servers": [{"name": "a", "url": "http://a/jobs", "token": "t",
                        "mode": "webhook", "webhook_secret": "s3cret"}]}
    servers = parse_servers(raw)
    assert servers[0].mode == "webhook" and servers[0].webhook_secret == "s3cret"


def test_parse_webhook_mode_requires_secret():
    raw = {"servers": [{"name": "a", "url": "http://a/jobs", "mode": "webhook"}]}
    with pytest.raises(JobsConfigError, match="webhook_secret"):
        parse_servers(raw)


def test_parse_rejects_unknown_mode():
    raw = {"servers": [{"name": "a", "url": "http://a/jobs", "mode": "push"}]}
    with pytest.raises(JobsConfigError, match="mode"):
        parse_servers(raw)


def test_parse_poll_mode_may_carry_ignored_secret():
    # a secret on a poll server is harmless (e.g. mid-migration configs)
    raw = {"servers": [{"name": "a", "url": "http://a/jobs",
                        "webhook_secret": "s3cret"}]}
    assert parse_servers(raw)[0].mode == "poll"


def test_load_servers_raises_on_missing_file(tmp_path):
    with pytest.raises(OSError):
        load_servers(tmp_path / "absent.json")


# --- plane lifecycle ------------------------------------------------------------------------

def test_startup_load_and_refresh(tmp_path):
    p = _write(tmp_path, [_one()])
    plane = JobPlane(p, 60)
    assert [s.name for s in plane.servers] == ["a"]
    # a valid edit is picked up on the next refresh
    p.write_text(json.dumps({"servers": [_one("b", "http://b/jobs")]}), encoding="utf-8")
    assert plane.refresh() is True
    assert [s.name for s in plane.servers] == ["b"]


def test_startup_missing_file_is_empty(tmp_path):
    plane = JobPlane(tmp_path / "absent.json", 60)
    assert plane.servers == []


def test_missing_or_malformed_keeps_last_good_state(tmp_path):
    p = _write(tmp_path, [_one()])
    plane = JobPlane(p, 60)
    # file gone -> keep the last good state, don't clear
    p.unlink()
    assert plane.refresh() is False
    assert [s.name for s in plane.servers] == ["a"]
    # broken JSON -> same
    p.write_text("{not json", encoding="utf-8")
    assert plane.refresh() is False
    assert [s.name for s in plane.servers] == ["a"]
    # duplicate names -> whole file rejected, state kept
    p.write_text(json.dumps({"servers": [_one("a"), _one("a", "http://x/jobs")]}), encoding="utf-8")
    assert plane.refresh() is False
    assert [s.name for s in plane.servers] == ["a"]


def test_disabled_config_path(tmp_path):
    plane = JobPlane("", 60)
    assert plane.servers == []
    assert plane.refresh() is False


async def test_periodic_refresh_loop(tmp_path):
    p = _write(tmp_path, [_one()])
    plane = JobPlane(p, 0.02)
    plane.start()
    try:
        p.write_text(json.dumps({"servers": [_one("b", "http://b/jobs")]}), encoding="utf-8")
        for _ in range(100):
            await asyncio.sleep(0.01)
            if [s.name for s in plane.servers] == ["b"]:
                break
        assert [s.name for s in plane.servers] == ["b"]
    finally:
        await plane.stop()