import pytest

from tests.harness import FourServices


@pytest.fixture()
def services(tmp_path):
    """Fresh agent_core + control_plane + gateway + mock_internal, seeded."""
    with FourServices(str(tmp_path)) as s:
        yield s