import pytest

from tests.harness import ThreeServices


@pytest.fixture()
def services(tmp_path):
    """Fresh agent_core + mock_internal + connection on ephemeral ports, seeded."""
    with ThreeServices(str(tmp_path)) as s:
        yield s