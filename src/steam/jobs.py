"""Card farming and achievement unlocking, advanced step by step from the session's hold loop."""

import logging
import random
import time
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional

import gevent

from . import achievements, library

logger = logging.getLogger(__name__)

CARD_CHECK_SECONDS = 600.0
RETRY_SECONDS = 300.0
SCAN_PAUSE = 3.0             # between games that have nothing to unlock
FIRST_UNLOCK = (300.0, 1200.0)   # play a game this long before its first achievement
NEXT_UNLOCK = ((3600.0, 10800.0), (1200.0, 3600.0), (300.0, 1200.0))  # then one every so often: slow, usual, fast
BONUS_SECONDS = 6 * 3600.0
ACHIEVEMENT_FAILURES = 5     # in a row: something is wrong, take a long break
ACHIEVEMENT_BREAK = 3600.0
ACHIEVEMENT_TRIES = 3        # per game
CARD_WARMUP_MINUTES = 180    # accounts with restricted drops get none before this
LAST_CARD_CHECK = 300.0      # the game is about to finish: look sooner to move on
TOGETHER_SECONDS = 1800.0    # fast way: all card games together, then each one alone for some seconds
SWEEP_SECONDS = 15.0
SWEEP_CHECK_DELAY = 60.0     # until new cards show up on the badges page
FAST_MIN_GAMES = 3           # with fewer games running one alone is quicker
TRIAL_CYCLES = 3             # the fast way must bring at least a card per round on average...
STEADY_FOR = 12 * 3600.0     # ...or the steady way is used for this long before another try
STEADY_CARDS_SECONDS = 2700.0
STEADY_HOURS_SECONDS = 900.0

web = ThreadPoolExecutor(max_workers=2, thread_name_prefix="steam-web")


def _quietly(function, *args):
    """Run in a greenlet; the outcome is the result or the exception, never a printed traceback."""
    try:
        return function(*args), None
    except Exception as error:
        return None, error


class _Call:
    """One request over the Steam connection, running as a greenlet of the client's thread."""

    def __init__(self, client, function, *args) -> None:
        self.client = client
        self.task = gevent.spawn(_quietly, function, client, *args)


def _card_access(client, steam_id: int, refresh_token: str):
    return library.access_token(client, steam_id, refresh_token), library.owned_games(client, steam_id)


class CardFarm:
    """Which games to run to collect the remaining card drops."""

    def __init__(self) -> None:
        self.drops: Optional[dict] = None  # App ID -> (left, minutes played)
        self.next_check = 0.0
        self.failing = False
        self._call: Optional[_Call] = None
        self._future = None
        self._played: dict = {}
        self.warmup = CARD_WARMUP_MINUTES
        self.steady_until: Optional[float] = None
        self.dropped = 0  # cards seen dropping in this session
        self.alone = 0
        self._phase = ""
        self._until = 0.0
        self._sweep: list = []
        self._cycles = self._gained = 0
        self._counts = False

    def _needs_warmup(self, app: int) -> bool:
        return self.drops[app][1] < self.warmup

    def solo(self) -> int:
        """The next game for the steady way: past the warm-up, the most played first."""
        ripe = [app for app in self.drops or () if not self._needs_warmup(app)]
        return max(ripe, key=lambda app: (self.drops[app][1], -app)) if ripe else 0

    def together(self) -> tuple:
        """Card games to run beside the owner's games: to warm up and, the fast way, to gather playtime."""
        apps = [app for app in self.drops or () if self.fast or self._needs_warmup(app)]
        return tuple(sorted(apps, key=lambda app: (self._needs_warmup(app), -self.drops[app][1], app)))

    @property
    def fast(self) -> bool:
        return self.steady_until is None and len(self.drops or ()) >= FAST_MIN_GAMES

    def restart(self) -> None:
        """The games were interrupted: begin the current turn anew."""
        self.alone, self._phase, self._sweep = 0, "", []

    def tick(self, now: float, running: tuple, others: bool) -> None:
        """Decide which game must run alone now (``alone``, 0 for none).

        Fast: everything runs together for a while, then each card game alone for some seconds, which often
        makes Steam hand out the card. Nobody guarantees that it works, so it is measured (see ``_judge``).
        Steady: one game alone for most of an hour, then the owner's games for the rest (if there are ``others``).
        """
        if self.steady_until is not None and now >= self.steady_until:
            self.steady_until, self._cycles, self._gained = None, 0, 0
            self.restart()
        if not self.drops:
            self.restart()
        elif self.fast:
            if self._phase not in ("together", "sweep"):
                self.alone, self._phase, self._until = 0, "together", now + TOGETHER_SECONDS
            elif now >= self._until:
                if self._phase == "together":
                    self._phase = "sweep"
                    self._sweep = [app for app in running if app in self.drops]
                    # A round of games that only warm up says nothing about the fast way.
                    self._counts = any(not self._needs_warmup(app) for app in self._sweep)
                self._sweep = [app for app in self._sweep if app in self.drops]
                if self._sweep:
                    self.alone, self._until = self._sweep.pop(0), now + SWEEP_SECONDS
                else:
                    self.alone, self._phase, self._until = 0, "together", now + TOGETHER_SECONDS
                    self._cycles += self._counts
                    self.next_check = min(self.next_check, now + SWEEP_CHECK_DELAY)
        else:
            solo = self.solo()
            if self._phase not in ("cards", "hours") or (now >= self._until and self._phase == "hours"):
                self._phase, self._until = "cards", now + STEADY_CARDS_SECONDS
            elif now >= self._until and others:
                self._phase, self._until = "hours", now + STEADY_HOURS_SECONDS
            self.alone = solo if self._phase == "cards" else 0

    def _judge(self, before: Optional[dict], now: float) -> int:
        """Count the cards dropped since the last look; give the fast way up when it brings too few."""
        gained = 0
        for app, (left, minutes) in (before or {}).items():
            dropped = max(0, left - self.drops.get(app, (0, 0))[0])
            gained += dropped
            if dropped and max(minutes, self._played.get(app, 0)) < CARD_WARMUP_MINUTES:
                self.warmup = 0  # this account gets cards from the start: no need to warm games up
        self._gained += gained
        if self.fast and self._cycles >= TRIAL_CYCLES:
            if self._gained < self._cycles:
                self.steady_until = now + STEADY_FOR
                self.restart()
            logger.info("Fast card farming: %s cards in %s rounds, %s", self._gained, self._cycles,
                        "going on" if self.steady_until is None else "switching to the steady way")
            self._cycles = self._gained = 0
        return gained

    def left(self) -> tuple:
        """(cards, games) still to drop."""
        return (sum(left for left, _ in self.drops.values()), len(self.drops)) if self.drops else (0, 0)

    def step(self, client, steam_id: int, refresh_token: str) -> Optional[str]:
        """"done" when the last card has dropped, else None; failures are retried."""
        now = time.monotonic()
        if self._future is None:
            if self._call is None or self._call.client is not client:
                if now >= self.next_check:
                    self._call = _Call(client, _card_access, steam_id, refresh_token)
                return None
            if not self._call.task.ready():
                return None
            result, error = self._call.task.value
            self._call = None
            if error is not None:
                self._failed(steam_id, error)
                return None
            token, self._played = result
            self._future = web.submit(library.card_drops, steam_id, token)
            return None
        if not self._future.done():
            return None
        future, self._future = self._future, None
        try:
            drops = future.result()
        except Exception as error:
            self._failed(steam_id, error)
            return None
        before = self.drops
        self.drops = {app: (left, self._played.get(app, 0)) for app, left in drops.items()}
        self.failing = False
        # With nothing left keep looking: a new game may bring new cards.
        self.next_check = now + (CARD_CHECK_SECONDS if self.drops else BONUS_SECONDS)
        if self.alone and self.drops.get(self.alone, (0, 0))[0] == 1:
            self.next_check = now + LAST_CARD_CHECK
        self.dropped += self._judge(before, now)
        return "done" if before and not self.drops else None

    def _failed(self, steam_id: int, error: Exception) -> None:
        library.forget_access(steam_id)
        logger.warning("Could not read card drops: %s",
                       error if isinstance(error, library.LibraryError) else type(error).__name__)
        self.next_check = time.monotonic() + RETRY_SECONDS
        self.failing = True


class AchievementJob:
    """Unlock achievements one at a time while the game is running; survives reconnects."""

    def __init__(self, app_ids: Optional[List[int]] = None) -> None:
        self.queue: Optional[List[int]] = list(app_ids) if app_ids else None  # None: every owned game
        self.total = len(self.queue or ())
        self.done = self.unlocked = self.protected = self.failed = 0
        self.playing = 0  # the App ID that should be running now
        self._speed = 1
        self._failures = 0
        self._tries: dict = {}
        self._call: Optional[_Call] = None
        self._app = 0
        self._next = 0.0

    def progress(self) -> tuple:
        return self.done, self.total, self.unlocked, self.protected, self.failed

    def idle(self) -> None:
        """The game is not running now: once it is back it must run a while before the next achievement."""
        if self.playing:
            self._next = max(self._next, time.monotonic() + FIRST_UNLOCK[0])

    def step(self, client, steam_id: int, running: tuple = (), skip: tuple = (), speed: int = 1) -> Optional[str]:
        """"done" or None; failures are retried. ``running`` is what Steam was told is being played."""
        if self._call is not None and self._call.client is not client:
            self._call = None  # reconnected: ask again
        if self._call is not None:
            if not self._call.task.ready():
                return None
            (result, error), self._call = self._call.task.value, None
            self._finished(result, error)
            return None
        if self.queue is None:
            if time.monotonic() >= self._next:
                self._call = _Call(client, library.owned_games, steam_id)
            return None
        if speed != self._speed:
            self._speed = speed
            if self.playing:
                self._next = min(self._next, time.monotonic() + random.uniform(*NEXT_UNLOCK[speed]))
        if any(app in skip for app in self.queue):
            self.queue = [app for app in self.queue if app not in skip]
            self.total = self.done + len(self.queue)
            if self.playing in skip:
                self.playing = 0
                self._next = 0.0
        if not self.queue:
            return "done"
        if self.playing and self.playing not in running:
            self.idle()
        if time.monotonic() >= self._next:
            self._app = self.playing or self.queue[0]
            self._call = _Call(client, achievements.unlock, steam_id, self._app, 1 if self.playing else 0)
        return None

    def _finished(self, result, error) -> None:
        if self.queue is None:
            if error is not None:
                logger.warning("Could not list owned games: %s", type(error).__name__)
                self._next = time.monotonic() + RETRY_SECONDS
                return
            self.queue = sorted(result)
            self.total = len(self.queue)
            return
        now = time.monotonic()
        if error is not None:
            logger.warning("Achievements of app %s failed: %s", self._app, type(error).__name__)
            self._failures += 1
            pause = RETRY_SECONDS
            if self._failures >= ACHIEVEMENT_FAILURES:
                self._failures, pause = 0, ACHIEVEMENT_BREAK
            self._tries[self._app] = self._tries.get(self._app, 0) + 1
            if self._tries[self._app] >= ACHIEVEMENT_TRIES:
                self.failed += 1
                self._finish_game(0, now + pause)
            else:  # later again, after the other games
                self.queue = [app for app in self.queue if app != self._app] + [self._app]
                self.playing = 0
                self._next = now + pause
            return
        self._failures = 0
        unlocked, protected, left = result
        self.unlocked += unlocked
        if not self.playing:
            if left:  # start the game and give it some time first
                self.playing = self._app
                self._next = now + random.uniform(*FIRST_UNLOCK)
            else:
                self._finish_game(protected, now + SCAN_PAUSE)
        elif unlocked and left:
            self._next = now + random.uniform(*NEXT_UNLOCK[self._speed])
        else:  # finished, or Steam refused: either way move on
            self._finish_game(protected, now + random.uniform(*FIRST_UNLOCK))

    def _finish_game(self, protected: int, next_at: float) -> None:
        if self._app in self.queue:
            self.queue.remove(self._app)
        self.done += 1
        self.protected += protected
        self.playing = 0
        self._next = next_at


def _bonus_access(client, steam_id: int, refresh_token: str):
    return library.access_token(client, steam_id, refresh_token), library.owned_games(client, steam_id, True)


class Bonuses:
    """Sale sticker, free-to-keep games and badges: a check every few hours.

    One per account for the life of the bot, so that two checks never run (and spend cards) at the same time.
    """

    def __init__(self) -> None:
        self.failed: tuple = ()  # chores that did not work last time
        self._again = False
        self._checked_at = float("-inf")
        self._next = 0.0
        self._call: Optional[_Call] = None
        self._future = None

    def check_soon(self) -> None:
        """New cards may have completed a set: look within an hour of the last check."""
        self._next = min(self._next, self._checked_at + 3600.0)

    def check_now(self) -> None:
        self._next = 0.0
        self._again = self._call is not None or self._future is not None

    def step(self, client, steam_id: int, refresh_token: str, wanted: tuple) -> Optional[dict]:
        """{chore: result} once a check is over; a failed chore is None."""
        now = time.monotonic()
        if self._future is not None:
            if not self._future.done():
                return None
            future, self._future = self._future, None
            try:
                results = future.result()
            except Exception as error:
                logger.warning("Bonuses failed: %s", type(error).__name__)
                results = {name: None for name in wanted}
        else:
            if self._call is None or self._call.client is not client:
                self._call = _Call(client, _bonus_access, steam_id, refresh_token) if now >= self._next else None
                return None
            if not self._call.task.ready():
                return None
            (access, error), self._call = self._call.task.value, None
            if error is None:
                self._future = web.submit(library.bonuses, steam_id, access[0], wanted, tuple(access[1]))
                return None
            logger.warning("Bonuses: no web access: %s", type(error).__name__)
            results = {name: None for name in wanted}
        self._checked_at = now
        self.failed = tuple(name for name, result in results.items() if result is None)
        if self.failed:
            library.forget_access(steam_id)
        self._next = 0.0 if self._again else now + (RETRY_SECONDS * 12 if self.failed else BONUS_SECONDS)
        self._again = False
        return results


def _reason(error: Exception) -> str:
    """Safe to show: only our own errors carry a text without tokens or addresses."""
    known = isinstance(error, (library.LibraryError, achievements.AchievementError))
    return (str(error) if known else "") or type(error).__name__


class Check:
    """A read-only test of everything the extras need. ``results``: step -> (worked, detail)."""

    STEPS = ("library", "access", "cards", "store", "achievements")

    def __init__(self) -> None:
        self.results: dict = {}
        self.done = False
        self._call: Optional[_Call] = None
        self._futures: Optional[dict] = None

    def step(self, client, steam_id: int, refresh_token: str, games: tuple) -> None:
        if self.done:
            return
        if self._futures is None:
            if self._call is None or self._call.client is not client:
                self.results = {}
                self._call = _Call(client, self._over_steam, steam_id, refresh_token, games)
                return
            if not self._call.task.ready():
                return
            token, error = self._call.task.value
            if error is not None or not token:
                reason = _reason(error) if error is not None else ""
                for name in self.STEPS:
                    self.results.setdefault(name, (False, reason))
                self.done = True
                return
            self._futures = {"cards": web.submit(library.card_drops, steam_id, token),
                             "store": web.submit(library.check_store, steam_id, token)}
        for name, future in list(self._futures.items()):
            if not future.done():
                continue
            del self._futures[name]
            try:
                result = future.result()
                detail = (sum(result.values()), len(result)) if name == "cards" else result
                self.results[name] = (True, detail)
            except Exception as error:
                library.forget_access(steam_id)
                self.results[name] = (False, _reason(error))
        self.done = not self._futures

    def _over_steam(self, client, steam_id: int, refresh_token: str, games: tuple) -> str:
        """The requests that need the Steam connection; returns the web token, "" without one."""
        def attempt(name, function):
            try:
                result = function()
                self.results[name] = (True, result)
                return result
            except Exception as error:
                self.results[name] = (False, _reason(error))
                return None

        owned = {}

        def count_games():
            owned.update(library.owned_games(client, steam_id))
            return len(owned)

        attempt("library", count_games)
        app_id = games[0] if games else max(owned, key=owned.get, default=0)
        if app_id:
            attempt("achievements", lambda: (app_id, achievements.unlock(client, steam_id, app_id, 0)[2]))
        else:
            self.results["achievements"] = (False, "")
        attempt("access", lambda: bool(library.access_token(client, steam_id, refresh_token)))
        return library.access_token(client, steam_id, refresh_token) if self.results["access"][0] else ""
