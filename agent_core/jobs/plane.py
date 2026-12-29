"""In-memory job server registry (docs/12 §7.1), mirroring ToolPlane.

Loaded once at startup and re-read periodically (default 60s,
Settings.jobs_refresh_interval / JOBS_REFRESH_INTERVAL). A missing or
malformed config never clears memory: at startup the plane stays empty, on a
periodic refresh it keeps the last good state — both just warn. Runs read
`plane.servers`; they never touch the file.
"""

import asyncio
import logging
from pathlib import Path

from agent_core.jobs.config import JobServerConfig, load_servers

log = logging.getLogger("agent_core")


class JobPlane:
    """Startup-loaded, periodically refreshed view of the job server registry."""

    def __init__(self, config_path: str | Path, refresh_interval: float):
        self._config_path = config_path
        self._interval = refresh_interval
        self._servers: list[JobServerConfig] = []
        self._task: asyncio.Task | None = None
        self.refresh()  # startup load: empty plane + warning when unusable

    def refresh(self) -> bool:
        """One re-read of the config file. Returns True when memory was
        replaced; on any failure the previous state is kept (docs/07 §5.1)."""
        if not self._config_path:
            return False  # explicitly disabled ("" in Settings)
        try:
            servers = load_servers(self._config_path)
        except (OSError, ValueError) as e:
            log.warning("jobs config %s unusable (%s); keeping %d server(s) in memory",
                        self._config_path, e, len(self._servers))
            return False
        if [s.name for s in servers] != [s.name for s in self._servers]:
            log.info("jobs registry updated: %s", [s.name for s in servers])
        self._servers = servers
        return True

    @property
    def servers(self) -> list[JobServerConfig]:
        return list(self._servers)

    def start(self) -> None:
        """Spawn the periodic refresh loop (Agent.start, background=True)."""
        if self._interval > 0 and self._task is None:
            self._task = asyncio.create_task(self._run_forever())

    async def _run_forever(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            self.refresh()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None