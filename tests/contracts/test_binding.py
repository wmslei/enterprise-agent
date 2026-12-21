"""docs/00 §9 「绑定」 wire-level cases. The remaining binding rules (state
one-time 410, conflict 409, nonce mismatch inside the flow, no vault residue
on failure) need browser-session coordination and are automated at the app
level in tests/connection/test_binding_flow.py and
tests/control_plane/test_identity.py."""
import httpx


def test_callback_without_cookie_is_rejected(services):
    """A callback that lacks the bind-session cookie cannot complete a bind."""
    r = httpx.get(f"{services.hub_url}/oauth/callback",
                  params={"code": "stolen-code", "state": "stolen-state"},
                  timeout=10, follow_redirects=False)
    assert r.status_code == 400
    assert "授权失败" in r.text


def test_callback_with_mismatched_state_is_rejected(services):
    """Cookie present but state unknown to the control plane: rejected, no token exchange."""
    c = httpx.Client(timeout=10, cookies={"bind_nonce": "whatever"})
    try:
        r = c.get(f"{services.hub_url}/oauth/callback",
                  params={"code": "x", "state": "unknown-state"})
        assert r.status_code == 400
        assert "授权失败" in r.text
    finally:
        c.close()
