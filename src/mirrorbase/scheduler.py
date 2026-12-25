"""Polls every registered repository: once at start, then every interval."""

from __future__ import annotations

import logging
import random
import threading

from mirrorbase.config import Settings
from mirrorbase.indexer import Indexer, sync_all

log = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, settings: Settings, indexer: Indexer) -> None:
        self.settings = settings
        self.indexer = indexer
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self) -> None:
        try:
            repos = self.settings.repos()
        except Exception:
            log.exception("could not read %s", self.settings.repos_file)
            return
        sync_all(self.indexer, repos)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.run_once()
            interval = self.settings.sync_interval_seconds
            # Up to 5% jitter, so several replicas or repos do not fetch in step.
            self._stop.wait(interval + random.uniform(0, interval * 0.05))

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="mirrorbase-sync", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
