import httpx
import pytest

from common import signing
from connection import db
from connection.app import create_app
from connection.config import Settings
from connection.hub import ConnectionHub

K_HUB = "dev-only-hub-to-conn-key"
K_CONN = "dev-only-conn-to-hub-key"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def settings(tmp_path):
    return Settings(db_path=str(tmp_path / "conn.db"), background=False,
                    connection_webhook="http://hub.test/webhooks/connection", hub_public_url="http://hub.test")


@pytest.fixture
async def conn(settings):
    c = await db.connect(settings.db_path)
    yield c
    await c.close()


@pytest.fixture
async def hub(settings, conn):
    return ConnectionHub(settings, conn)


@pytest.fixture
async def app(settings, hub):
    return create_app(settings, hub=hub)


@pytest.fixture
async def client(app):
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://conn.test") as c:
            yield c


class FakeAdapter:
    """Test double for a channel adapter: records sends/updates, can be made to fail."""

    def __init__(self, name: str, fail: bool = False, supports_update: bool = False):
        self.name = name
        self.fail = fail
        self.supports_update = supports_update
        self.sent = []     # (target, message, message_ref)
        self.updates = []  # (target, channel_message_id, message)
        self._n = 0

    async def send(self, target, message, *, message_ref=None):
        self.sent.append((target, message, message_ref))
        if self.fail:
            from connection.adapters.base import SendResult
            return SendResult(ok=False, error="boom")
        self._n += 1
        from connection.adapters.base import SendResult
        return SendResult(ok=True, channel_message_id=f"{self.name}_msg_{self._n}")

    async def update(self, target, channel_message_id, message):
        self.updates.append((target, channel_message_id, message))
        from connection.adapters.base import SendResult
        return SendResult(ok=True, channel_message_id=channel_message_id)

    def texts(self) -> list[str]:
        return [m.text for (_t, m, _r) in self.sent]


def signed_headers(key: str, body: bytes) -> dict:
    return signing.make_headers(key, body)


async def chat_register(client, username="alice", password="secret123"):
    r = await client.post("/chat/register", json={"username": username, "password": password})
    assert r.status_code == 201, r.text
    return username


async def chat_login(client, username="alice", password="secret123"):
    r = await client.post("/chat/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["token"]