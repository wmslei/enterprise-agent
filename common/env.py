"""One-shot .env loading shared by all services' Settings.from_env()."""
import os

from dotenv import load_dotenv

_loaded = False


def load_env() -> None:
    """Load the repo-root .env into os.environ. Existing environment variables
    win over .env values (standard dotenv behavior). Runs once per process."""
    global _loaded
    if not _loaded:
        load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))
        _loaded = True