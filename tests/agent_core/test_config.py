"""agent_core Settings.from_env: plane URLs treat an explicitly empty value as
"disable the plane" (docs/14 T3), not as "unset"."""

from agent_core.config import Settings


def test_explicit_empty_plane_urls_disable_the_planes(monkeypatch):
    monkeypatch.setattr("common.env.load_env", lambda: None)
    monkeypatch.setenv("MCP_URL", "")
    monkeypatch.setenv("JOB_URL", "")
    s = Settings.from_env()
    assert s.mcp_url == ""
    assert s.job_url == ""


def test_unset_plane_urls_keep_the_defaults(monkeypatch):
    monkeypatch.setattr("common.env.load_env", lambda: None)
    monkeypatch.delenv("MCP_URL", raising=False)
    monkeypatch.delenv("JOB_URL", raising=False)
    s = Settings.from_env()
    assert s.mcp_url == "http://localhost:8003/mcp"
    assert s.job_url == "http://localhost:8003/jobs"