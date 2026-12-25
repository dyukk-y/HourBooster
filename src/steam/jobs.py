"""Card farming and achievement unlocking, advanced step by step from the session's hold loop."""

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional

import gevent

from . import achievements, library

logger = logging.getLogger(__name__)

CARD_CHECK_SECONDS = 600.0
RETRY_SECONDS = 300.0
ACHIEVEMENT_PAUSE = 5.0      # between games
ACHIEVEMENT_FAILURES = 5     # in a row: something is wrong, stop
CARD_WARMUP_MINUTES = 120    # accounts with restricted drops get none before this
MAX_AT_ONCE = 32

web = ThreadPoolExecutor(max_workers=2, thread_name_prefix="steam-web")


class CardFarm:
    """Which games to run to collect the remaining card drops."""

    def __init__(self) -> None:
        self.drops: Optional[dict] = None  # App ID -> (left, minutes played)
        self.future = None
        self.next_check = 0.0
        self.failing = False

    def games(self) -> tuple:
        """Games past the warm-up one at a time; the rest all together until they get there."""
        if not self.drops:
            return ()
        ripe = [app for app, (_, minutes) in self.drops.items() if minutes >= CARD_WARMUP_MINUTES]
        if ripe:
            return (max(ripe, key=lambda app: (self.drops[app][1], -app)),)
        return tuple(sorted(self.drops, key=lambda app: -self.drops[app][1])[:MAX_AT_ONCE])

    def left(self) -> tuple:
        """(cards, games) still to drop."""
        return (sum(left for left, _ in self.drops.values()), len(self.drops)) if self.drops else (0, 0)

    def step(self, steam_id: int, token: str) -> Optional[str]:
        """"done", "failed" (first failure in a row) or None."""
        now = time.monotonic()
        if self.future is None:
            if now >= self.next_check:
                self.future = web.submit(library.card_drops, steam_id, token)
            return None
        if not self.future.done():
            return None
        future, self.future = self.future, None
        try:
            self.drops = future.result()
        except library.LibraryError as error:
            logger.warning("Could not read card drops: %s", error)
            self.next_check = now + RETRY_SECONDS
            first, self.failing = not self.failing, True
            return "failed" if first else None
        self.failing = False
        self.next_check = now + CARD_CHECK_SECONDS
        return None if self.drops else "done"


class AchievementJob:
    """Unlock achievements game by game; survives reconnects, not a stop of the account."""

    def __init__(self, app_ids: Optional[List[int]] = None) -> None:
        self.queue: Optional[List[int]] = list(app_ids) if app_ids else None  # None: every owned game
        self.total = len(self.queue or ())
        self.done = self.unlocked = self.protected = self.failed = 0
        self._failures = 0
        self._future = None
        self._task = None
        self._next = 0.0

    def progress(self) -> tuple:
        return self.done, self.total, self.unlocked, self.protected, self.failed

    def step(self, client, steam_id: int, token: str) -> Optional[str]:
        """"done", "failed" (gave up) or None."""
        if self.queue is None:
            if self._future is None:
                self._future = web.submit(library.owned_games, steam_id, token)
            if not self._future.done():
                return None
            try:
                self.queue = sorted(self._future.result())
            except library.LibraryError as error:
                logger.warning("Could not list owned games: %s", error)
                return "failed"
            self.total = len(self.queue)
        if self._task is not None:
            task_client, task = self._task
            if task_client is not client:  # reconnected: try the game again
                self._task = None
                return None
            if not task.ready():
                return None
            self._task = None
            outcome = task.value
            self.queue.pop(0)
            self.done += 1
            if outcome is None:
                self.failed += 1
                self._failures += 1
                if self._failures >= ACHIEVEMENT_FAILURES:
                    return "failed"
            else:
                self._failures = 0
                self.unlocked += outcome[0]
                self.protected += outcome[1]
            self._next = time.monotonic() + ACHIEVEMENT_PAUSE
            return None
        if not self.queue:
            return "done"
        if time.monotonic() >= self._next:
            self._task = (client, gevent.spawn(self._unlock, client, steam_id, self.queue[0]))
        return None

    @staticmethod
    def _unlock(client, steam_id: int, app_id: int):
        try:
            return achievements.unlock_all(client, steam_id, app_id)
        except Exception as error:
            logger.warning("Achievements of app %s failed: %s", app_id, type(error).__name__)
            return None
