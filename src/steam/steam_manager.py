"""Steam session lifecycle: automatic reconnects, Steam Guard automation and durable boost-time accounting."""

import logging
import threading
import queue
import random
import time
from typing import Dict, Optional, Tuple

from steam.client import EResult
from steam.enums import EPersonaState
from steam.enums.emsg import EMsg
from .auth import MAX_GAMES, AuthError, SteamAuth, THROTTLE_DELAY, TokenSteamClient, refresh_token_expiry
from .jobs import AchievementJob, Bonuses, CardFarm, Check
from .guard import generate_code, seconds_to_next_window, steam_clock
from .session import (
    AWAITING, LIVE_STATUSES, AuthExpired, Retry, Session, SessionSnapshot, SessionStatus, Stop, StoredToken,
    fingerprint, message_of,
)

from ..i18n import Text, t
from ..storage import Account, Database

logger = logging.getLogger(__name__)

# Timings are module-level so tests can shrink them.
RECONNECT_FIRST_DELAY = 2.0      # pause before the first retry after a dropped connection
RECONNECT_MAX_DELAY = 60.0
STABLE_AFTER = 30.0              # a connection shorter than this counts as flapping, not as recovery
LOGON_SPACING = 1.5              # minimum gap between logons of all accounts (VPN comes back -> no storm)
OUTAGE_ALERT_AFTER = 6 * 3600.0  # tell the owner only about outages longer than this
OUTAGE_ALERT_COOLDOWN = 24 * 3600.0
AUTH_TIMEOUT = 300.0             # user-started login: how long one login request waits for a Guard code
LOGIN_RENEW_SECONDS = 24 * 3600.0  # nobody answered: ask Steam (and the owner) again this often
SLOW_RETRY = 1800.0              # after a refusal that may pass by itself
AUTO_GUARD_ATTEMPTS = 3
CREDENTIAL_AUTHS_PER_HOUR = 4
TOKEN_MIN_LIFETIME = 600
POLL_FAILURES_BEFORE_RETRY = 20
SHUTDOWN_JOIN_TIMEOUT = 15.0
RESUME_GAMES_INTERVAL = 30.0
HOURS_FLUSH_SECONDS = 10.0       # how often per-game time is saved and goals are checked
ROTATION_SECONDS = 1800.0        # with a priority game, the others run for their share of every such period

TRANSIENT_RESULTS = frozenset({
    EResult.Fail, EResult.NoConnection, EResult.Busy, EResult.Timeout, EResult.ServiceUnavailable,
    EResult.ServiceReadOnly, EResult.TryAnotherCM, EResult.RateLimitExceeded,
    EResult.AccountLoginDeniedThrottle,
})
BONUSES = ("sticker", "free_games", "craft_badges")
AUTOPILOT_BONUSES = BONUSES
UNEXPECTED_RETRIES = 5  # unexplained errors in a row before the retries become rare
BAD_CREDENTIALS = 5
GAME_TAG = "[app:{0}]"  # in messages; the bot puts the game's name there when it sends them
SWITCH_SECONDS = 5.0
JOBS_BREAK = 300.0  # after an unexpected error in cards, bonuses or achievements
REQUEST_GONE = (9, 27)  # Steam no longer knows the login request, or it expired
THROTTLED_RESULTS = frozenset({EResult.RateLimitExceeded, EResult.AccountLoginDeniedThrottle})
FATAL_RESULTS = frozenset({
    EResult.Banned, EResult.AccountNotFound, EResult.AccountDisabled, EResult.AccountLockedDown,
    EResult.AccountLogonDeniedVerifiedEmailRequired, EResult.RestrictedDevice, EResult.RegionLocked,
})
# Another client took the session: stay away for a while, then come back. Games are never forced on
# the owner: after logon Steam says whether another device is playing, and the session waits.
KICKED_DELAY = 120.0
KICKED_RESULTS = frozenset({EResult.LoggedInElsewhere, EResult.LogonSessionReplaced})


def _duration_text(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds >= 7200:
        return t("steam.duration.hours", count=seconds // 3600)
    if seconds >= 120:
        return t("steam.duration.minutes", count=seconds // 60)
    return t("steam.duration.seconds", count=seconds)


class _LoginRound:
    """One password login with Steam: begin, feed Guard codes (carried, automatic or typed), poll for the token.

    The manager owns the locking and the status bookkeeping; this class owns the loop state, so the
    branches of the loop (rejected code, expiry, transient failures) read as separate short methods.
    """

    def __init__(self, manager: "SteamSessionManager", session: Session, interactive: bool,
                 carried_code: Optional[str]) -> None:
        self._manager = manager
        self._session = session
        self._account = session.account
        self._interactive = interactive
        self._carried_code = carried_code
        self._auth = SteamAuth()
        self._guard_type: Optional[str] = None
        self._auto_budget = 0
        self._next_auto_at: Optional[float] = None
        self._deadline: Optional[float] = None
        self._poll_failures = 0

    def run(self) -> Tuple[str, int]:
        session = self._session
        while not session.codes.empty():
            session.codes.get_nowait()  # a code typed for an earlier request is useless here
        try:
            self._begin()
            while True:
                self._manager._check_cancel(session)
                if self._deadline is not None and time.monotonic() >= self._deadline:
                    raise AuthExpired(None)
                if self._submit_queued_code() or self._queue_retry_code_when_due():
                    continue
                token = self._poll()
                if token:
                    break
                session.cancelled.wait(self._auth.interval)
            self._record_success()
            return token, self._auth.steam_id
        finally:
            self._auth.close()

    def _begin(self) -> None:
        manager, session, account = self._manager, self._session, self._account
        self._guard_type = self._auth.begin(account.username, account.password)
        manager._check_cancel(session)
        # Only logins Steam actually accepted count; an outage must not use up the budget.
        manager._spend_credential_auth(session)
        if self._guard_type == "mobile" and account.shared_secret:
            self._auto_budget = AUTO_GUARD_ATTEMPTS
        if self._interactive:
            self._deadline = time.monotonic() + AUTH_TIMEOUT
        if self._carried_code:
            session.codes.put((self._carried_code, False))
        elif self._auto_budget:
            self._auto_budget -= 1
            session.codes.put((self._auto_code(), True))
        elif self._guard_type:
            manager._await_code(session, self._guard_type, alert=not self._interactive)

    def _auto_code(self, resync: bool = False) -> str:
        return generate_code(self._account.shared_secret, steam_clock.now(force=resync))

    def _submit_queued_code(self) -> bool:
        """Send the next queued code to Steam; True when the loop must start over (the code was not accepted)."""
        session = self._session
        try:
            code, is_auto = session.codes.get_nowait()
        except queue.Empty:
            return False
        if not code:
            return False
        try:
            self._auth.submit_code(code)
        except AuthError as error:
            self._code_failed(code, is_auto, error)
            return True
        return False

    def _code_failed(self, code: str, is_auto: bool, error: AuthError) -> None:
        manager, session = self._manager, self._session
        if error.transient:
            session.codes.put((code, is_auto))
            session.cancelled.wait(self._auth.interval)
            return
        if error.code in REQUEST_GONE:
            raise AuthExpired(None if is_auto else code) from None
        if not error.code:
            # Steam wants an in-app confirmation, not a typed code.
            manager._await_code(session, self._guard_type, message_of(error))
            return
        if error.code not in (65, 88):
            raise error
        if not is_auto:
            manager._await_code(session, self._guard_type, message_of(error))
        elif self._auto_budget:
            self._auto_budget -= 1
            self._next_auto_at = time.time() + seconds_to_next_window(steam_clock.now())
        else:
            manager._await_code(session, self._guard_type, Text("steam.session.auto_code_rejected"),
                                alert=not self._interactive)

    def _queue_retry_code_when_due(self) -> bool:
        """After a rejected automatic code, wait for the next 30 s window and send a fresh one."""
        if self._next_auto_at is None or time.time() < self._next_auto_at:
            return False
        self._next_auto_at = None
        self._session.codes.put((self._auto_code(resync=True), True))
        return True

    def _poll(self) -> Optional[str]:
        try:
            token = self._auth.poll()
        except AuthError as error:
            if error.code in REQUEST_GONE:
                raise AuthExpired(None) from None
            if not error.transient:
                raise
            self._poll_failures += 1
            if self._poll_failures > POLL_FAILURES_BEFORE_RETRY:
                raise
            return None
        self._poll_failures = 0
        return token

    def _record_success(self) -> None:
        manager, session = self._manager, self._session
        with manager._lock:
            manager._check_cancel(session)
            session.guard_type = ""
            session.error = ""
            session.pending_alerted = False
            session.status = manager._busy_status(session)


class SteamSessionManager:
    """Owns in-memory Steam clients while SQLite persists only durable statistics.

    Each account runs in its own worker thread (gevent clients live in the thread that created them).
    The worker keeps the account online: it reconnects with the refresh token, falls back to a
    password login with an automatic Steam Guard code, and only asks the owner when it must.
    Invariant: nothing blocks on ``threading``/``requests`` while that thread has a connected client.
    """

    def __init__(self, database: Database) -> None:
        self._database = database
        self._sessions: Dict[int, Session] = {}
        self._bonuses: Dict[int, Bonuses] = {}
        self._tokens: Dict[int, StoredToken] = {}  # saved to disk only when encrypted
        self._lock = threading.RLock()
        self._logon_lock = threading.Lock()
        self._next_logon_at = 0.0
        self.alerts: queue.Queue = queue.Queue()

    def _report(self, session: Session, message: str) -> None:
        """Good news: kept for the daily summary."""
        self._database.add_event(session.account.id, message)
        logger.info(t("steam.log.account_alert", account=session.account.id, message=message))

    def _notify(self, session: Session, message: object, kind: str = "warning") -> None:
        """Tell the owner at once: only for what needs them or lasts for hours."""
        message = str(message)
        if not session.cancelled.is_set():
            self.alerts.put((session.account.id, session.account.title, message, kind))
            logger.warning(t("steam.log.account_alert", account=session.account.id, message=message))

    def _playing_state(self, session: Session, client: TokenSteamClient, message) -> None:
        with self._lock:
            if session.cancelled.is_set() or session.client is not client:
                return
            blocked = bool(message.body.playing_blocked)
            app_id = int(message.body.playing_app)
            session.playing_blocked = blocked
            if session.status == SessionStatus.PAUSED and not blocked and not app_id:
                # The other device left; play our games again (rate-limited, the hold loop retries).
                self._resume_games(session, client)
                return
            # Right after a change of card games "nothing is running" is only our own switching.
            switching = session.account.farm_cards and time.monotonic() - session.sent_at < SWITCH_SECONDS
            lost_game = session.game_confirmed and not app_id and not switching and not self._idle(session)
            if session.was_active and (blocked or lost_game):
                if session.status == SessionStatus.PAUSED:
                    return
                self._end_boost(session)
                session.status = SessionStatus.PAUSED
                if not blocked:  # give the owner a moment before taking the game slot again
                    session.last_resume_at = time.monotonic()
                session.error = Text("steam.alert.blocked" if blocked else "steam.alert.left_game")
                logger.info(t("steam.log.account_alert", account=session.account.id, message=session.error))
            elif not blocked and app_id:
                session.game_confirmed = True
                if session.status == SessionStatus.PAUSED:
                    self._begin_boost(session)
                    session.status = SessionStatus.ACTIVE
                    session.error = ""
                    session.sent_games = ()  # the hold loop reports them again

    def _resume_games(self, session: Session, client: TokenSteamClient) -> None:
        now = time.monotonic()
        if now - session.last_resume_at < RESUME_GAMES_INTERVAL:
            return
        session.last_resume_at = now
        self._send_games(session, client)
        self._begin_boost(session)
        session.status = SessionStatus.ACTIVE
        session.error = ""
        session.game_confirmed = False
        logger.info(t("steam.log.session_active", account=session.account.id))

    @staticmethod
    def _games_now(session: Session) -> tuple:
        """What Steam should be told right now.

        A game whose cards are due runs alone when the card farm says so. Otherwise: the game whose achievements
        are due, the owner's games (the priority one always, the rest for their share) and other card games.
        """
        account = session.account
        if account.farm_cards and session.farm.alone:
            return (session.farm.alone,), ""
        games = tuple(account.games)
        if account.priority_game in games:
            phase = (time.monotonic() - session.games_since) % ROTATION_SECONDS
            others = tuple(game for game in games if game != account.priority_game)
            if phase >= ROTATION_SECONDS * account.others_percent / 100:
                others = ()
            games = (account.priority_game,) + others
        if session.job is not None and session.job.playing:  # run the game whose achievements are due
            playing = session.job.playing
            games = (playing,) + tuple(game for game in games if game != playing)
        if account.farm_cards:
            room = MAX_GAMES // 2  # a long list of the owner must not push every card game out
            games = tuple(dict.fromkeys(games[:room] + session.farm.together() + games[room:]))
        limit = MAX_GAMES - (1 if account.custom_game_name else 0)
        return games[:limit], account.custom_game_name

    def _send_status(self, session: Session, client: TokenSteamClient) -> None:
        session.sent_online = session.account.online
        client.change_status(
            persona_state=EPersonaState.Online if session.sent_online else EPersonaState.Invisible)

    def _book_hours(self, session: Session) -> None:
        """Credit the time since the last booking to the games Steam was told about."""
        if session.counted_at is None or not session.sent_games:
            return
        now = time.monotonic()
        self._database.add_game_seconds(session.account.id, session.sent_games[0], now - session.counted_at)
        session.counted_at = now

    def _check_goals(self, session: Session) -> None:
        account = session.account
        reached = [app_id for app_id, (_, done, goal) in self._database.game_hours(account.id).items()
                   if goal and done >= goal and app_id in account.games]
        for app_id in reached:
            hours = self._database.game_hours(account.id)[app_id][2] / 3600
            self._database.set_goal(account.id, app_id, 0)
            left = [game for game in session.account.games if game != app_id]
            if left or self._has_extras(session):
                session.account = self._database.update_account(account.id, "games", left)
                self._report(session, t("steam.alert.goal" if left else "steam.alert.goal_farm",
                                        game=GAME_TAG.format(app_id), hours="{0:g}".format(hours)))
            else:  # nothing left to boost
                self._notify(session, t("steam.alert.goal_last", game=GAME_TAG.format(app_id), hours="{0:g}".format(hours)), "ok")
                self.stop(account.id)

    def _send_games(self, session: Session, client: TokenSteamClient) -> None:
        self._book_hours(session)
        session.sent_games = self._games_now(session)
        client.set_played_games(*session.sent_games)
        session.sent_at = time.monotonic()
        if self._idle(session):
            self._end_boost(session)
            session.game_confirmed = False
        elif session.status == SessionStatus.ACTIVE:
            self._begin_boost(session)

    @staticmethod
    def _idle(session: Session) -> bool:
        """Online with nothing to run: the list is empty and no card or achievement game is due."""
        return bool(session.sent_games) and not any(session.sent_games)

    def _begin_boost(self, session: Session) -> None:
        if session.boost_recorded or self._idle(session):
            return
        self._database.start_boost(session.account.id)
        session.boost_recorded = True
        session.counted_at = time.monotonic()

    @staticmethod
    def _has_extras(session: Session) -> bool:
        account = session.account
        return account.farm_cards or session.job is not None or any(getattr(account, name) for name in BONUSES)

    def _stop_when_useless(self, session: Session) -> None:
        account = session.account
        if not account.games and not account.custom_game_name and not self._has_extras(session):
            self._notify(session, t("steam.alert.nothing_left"), "ok")
            self.stop(account.id)

    def _logged_off(self, session: Session, client: TokenSteamClient, message) -> None:
        with self._lock:
            if session.client is client:
                session.logoff_result = int(message.body.eresult)

    def get_snapshot(self, account_id: int) -> SessionSnapshot:
        with self._lock:
            session = self._sessions.get(int(account_id))
            return session.snapshot() if session else SessionSnapshot(account_id=int(account_id))

    def has_live_session(self, account_id: int) -> bool:
        return self.get_snapshot(account_id).status in LIVE_STATUSES

    def update_live(self, account: Account) -> None:
        """Give a running session the edited account; its own thread sends new games to Steam."""
        with self._lock:
            session = self._sessions.get(account.id)
            if session is not None and session.status in LIVE_STATUSES:
                session.account = account

    def forget_account(self, account_id: int) -> None:
        """Drop the refresh token (credentials changed, Steam refused it or the account was deleted)."""
        with self._lock:
            self._tokens.pop(int(account_id), None)
            self._database.delete_token(int(account_id))

    def start(self, account: Account, background: bool = False) -> SessionSnapshot:
        with self._lock:
            current = self._sessions.get(account.id)
            if current and current.status in LIVE_STATUSES:
                return current.snapshot()

            # Starting by hand is the owner's wish to keep it running, also after a restart of the bot.
            self._database.set_autostart(account.id, True)
            session = Session(account=account, status=SessionStatus.CONNECTING, background=background,
                              bonuses=self._bonuses.setdefault(account.id, Bonuses()))
            if account.achievement_job:  # carry on after a stop or a restart of the bot
                session.job = AchievementJob(None if account.achievement_job == "all" else
                                             [int(app_id) for app_id in account.achievement_job.split(",")])
            self._sessions[account.id] = session
            self._launch(session)
            return session.snapshot()

    def autostart(self) -> int:
        """Resume the accounts that were running (and not stopped by hand) when the bot last exited."""
        if not self._database.get_setting("autopilot_applied"):  # once for accounts made before it was the default
            for account_id in self._database.account_ids():
                self.set_autopilot(account_id, True)
            self._database.set_settings({"autopilot_applied": "1"})
        started = 0
        for account in self._database.list_autostart_accounts():
            if not self.has_live_session(account.id):
                self.start(account, background=True)
                started += 1
        if started:
            logger.info(t("steam.log.autostart", count=started))
        return started

    def submit_guard_code(self, code: str, account_id: int) -> Optional[SessionSnapshot]:
        with self._lock:
            session = self._sessions.get(int(account_id))
            if session is None or session.status not in AWAITING:
                return None
            session.codes.put((code, False))
            session.status = SessionStatus.CONNECTING
            session.error = ""
            return session.snapshot()

    def cancel_pending(self, account_id: int) -> Optional[int]:
        """Stop a login that is still being set up (waiting for a code or connecting); None if there is none."""
        with self._lock:
            session = self._sessions.get(int(account_id))
            if session is None or session.status not in AWAITING + (
                    SessionStatus.CONNECTING, SessionStatus.RECONNECTING):
                return None
            self.stop(int(account_id))
            return int(account_id)

    def stop(self, account_id: int) -> bool:
        with self._lock:
            self._database.set_autostart(int(account_id), False)
            session = self._sessions.get(int(account_id))
            if session is None or session.status not in LIVE_STATUSES:
                return False
            session.cancelled.set()
            session.status = SessionStatus.STOPPING
            # The owning worker closes gevent sockets in its own thread.
            return True

    def _launch(self, session: Session) -> None:
        session.thread = threading.Thread(
            target=self._run_worker, args=(session,), daemon=True,
            name="steam-account-{0}".format(session.account.id),
        )
        session.thread.start()

    def shutdown(self) -> None:
        with self._lock:
            threads = []
            for session in self._sessions.values():
                session.cancelled.set()
                if session.thread:
                    threads.append(session.thread)
        deadline = time.monotonic() + SHUTDOWN_JOIN_TIMEOUT
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        with self._lock:
            self._tokens.clear()

    # ------------------------------------------------------------------ worker

    def _run_worker(self, session: Session) -> None:
        try:
            self._supervise(session)
        except Stop:
            pass
        except AuthError as error:
            self._fail(session, message_of(error))
        except Exception as error:
            # Do not include HTTP payloads, credentials or tokens in logs/UI.
            logger.error(t("steam.log.session_error", account=session.account.id, error=type(error).__name__))
            self._fail(session, Text("steam.session.failed"))
        finally:
            self._finish(session)

    def _supervise(self, session: Session) -> None:
        strikes = 0   # consecutive failed attempts, or short-lived connections
        delay = 0.0
        errors = 0
        while True:
            self._pause(session, delay)
            try:
                client = self._establish(session)
            except Retry as retry:
                strikes += 1
                self._attempt_failed(session, retry.reason)
                delay = max(self._backoff(strikes), retry.min_delay)
                continue
            except (Stop, AuthError):
                raise
            except Exception as error:
                errors, strikes = errors + 1, strikes + 1
                delay = self._unexpected(session, error, errors, strikes)
                continue

            connected_at = time.monotonic()
            self._recovered(session)
            reason = None
            failure = None
            try:
                self._hold(session, client)
                reason = session.logoff_result
            except (Stop, AuthError):
                raise
            except Exception as error:
                failure = error
            finally:
                self._dispose(client)
                with self._lock:
                    session.client = None
                    self._end_boost(session)
            if failure is not None:
                errors, strikes = errors + 1, strikes + 1
                delay = self._unexpected(session, failure, errors, strikes)
                continue
            if time.monotonic() - connected_at >= STABLE_AFTER:
                errors = 0
            self._check_cancel(session)
            if reason is not None and reason in KICKED_RESULTS:
                strikes = 0
                self._kicked(session)
                delay = KICKED_DELAY
                continue
            strikes = 0 if time.monotonic() - connected_at >= STABLE_AFTER else strikes + 1
            self._connection_lost(session, reason)
            delay = RECONNECT_FIRST_DELAY if strikes == 0 else self._backoff(strikes)

    def _unexpected(self, session: Session, error: Exception, errors: int, strikes: int) -> float:
        """The delay before the next try; long after too many errors in a row."""
        # Only the type: messages may carry HTTP payloads or credentials.
        logger.error(t("steam.log.session_error", account=session.account.id, error=type(error).__name__))
        self._attempt_failed(session, type(error).__name__)
        return SLOW_RETRY if errors > UNEXPECTED_RETRIES else self._backoff(strikes)

    @staticmethod
    def _backoff(strikes: int) -> float:
        delay = min(RECONNECT_MAX_DELAY, RECONNECT_FIRST_DELAY * 2 ** max(0, strikes - 1))
        return delay + random.uniform(0, delay * 0.25)

    def _check_cancel(self, session: Session) -> None:
        if session.cancelled.is_set():
            raise Stop()

    def _pause(self, session: Session, delay: float) -> None:
        if delay > 0:
            with self._lock:
                session.retry_at = time.time() + delay
            if session.cancelled.wait(delay):
                raise Stop()
        with self._logon_lock:
            now = time.monotonic()
            start = max(now, self._next_logon_at)
            self._next_logon_at = start + LOGON_SPACING
        if start > now and session.cancelled.wait(start - now):
            raise Stop()
        with self._lock:
            session.retry_at = None
        self._check_cancel(session)

    def _hold(self, session: Session, client: TokenSteamClient) -> None:
        while client.connected and client.logged_on and not session.cancelled.is_set():
            with self._lock:
                if session.status == SessionStatus.PAUSED and not session.playing_blocked:
                    self._resume_games(session, client)
                self._stop_when_useless(session)
                if session.status == SessionStatus.ACTIVE:
                    if (session.counted_at is not None
                            and time.monotonic() - session.counted_at >= HOURS_FLUSH_SECONDS):
                        self._book_hours(session)
                        self._check_goals(session)
                    if session.account.farm_cards:
                        session.farm.tick(time.monotonic(), session.sent_games[0] if session.sent_games else (),
                                          bool(session.account.games or session.account.custom_game_name
                                               or session.farm.together() or session.job))
                    if not session.cancelled.is_set() and self._games_now(session) != session.sent_games:
                        self._send_games(session, client)
                if session.account.online != session.sent_online:
                    self._send_status(session, client)
                if time.monotonic() >= session.jobs_after:
                    try:
                        self._run_jobs(session, client)
                    except Exception as error:  # extras must never interrupt the boosting itself
                        logger.exception("Extra jobs failed: %s", type(error).__name__)
                        session.jobs_after = time.monotonic() + JOBS_BREAK
            client.sleep(0.2)
        if not session.cancelled.is_set():
            # A trailing ClientLoggedOff is parsed in its own greenlet; let it land.
            client.sleep(0.5)

    def _run_jobs(self, session: Session, client: TokenSteamClient) -> None:
        token = self._tokens.get(session.account.id)
        if token is None or session.cancelled.is_set():
            return
        if session.check is not None:
            session.check.step(client, token.steam_id, token.token, session.account.games)
        if session.account.farm_cards and session.status == SessionStatus.ACTIVE:
            dropped = session.farm.dropped
            outcome = session.farm.step(client, token.steam_id, token.token)
            if session.farm.dropped > dropped and session.account.craft_badges:
                session.bonuses.check_soon()
            if outcome == "done":
                self._report(session, t("steam.alert.cards_done"))
        self._run_bonuses(session, client, token)
        if session.job is not None and session.status == SessionStatus.PAUSED:
            session.job.idle()
        elif session.job is not None and session.status == SessionStatus.ACTIVE:
            outcome = session.job.step(client, token.steam_id, session.sent_games[0] if session.sent_games else (),
                                       session.account.achievement_skip, session.account.achievement_speed)
            if outcome:
                done, total, unlocked, protected, failed = session.job.progress()
                session.job = None
                self._database.set_achievement_job(session.account.id, "")
                self._report(session, t("steam.alert.achievements_done", done=done, total=total,
                                        unlocked=unlocked, protected=protected, failed=failed))

    def _run_bonuses(self, session: Session, client: TokenSteamClient, token: StoredToken) -> None:
        # Only while boosting: adding a package can freeze a game the owner is playing.
        wanted = tuple(name for name in BONUSES if getattr(session.account, name))
        if not wanted or session.status != SessionStatus.ACTIVE:
            return
        results = session.bonuses.step(client, token.steam_id, token.token, wanted)
        if results is None:
            return
        if results.get("sticker"):
            self._report(session, t("steam.alert.sticker", count=results["sticker"]))
        if results.get("free_games"):
            self._report(session, t("steam.alert.free_games", names=", ".join(results["free_games"])))
        if results.get("craft_badges"):
            self._report(session, t("steam.alert.badges", count=results["craft_badges"]))

    def set_bonus(self, account_id: int, name: str, enabled: bool) -> None:
        with self._lock:
            account = self._database.set_option(int(account_id), name, enabled)
            session = self._sessions.get(int(account_id))
            if session is not None and account is not None and session.status in LIVE_STATUSES:
                session.account = account
                session.bonuses.check_now()

    def set_autopilot(self, account_id: int, enabled: bool) -> None:
        """Cards, gifts, giveaways and badges; achievements stay separate: they cannot be taken back."""
        for name in AUTOPILOT_BONUSES:
            self.set_bonus(account_id, name, enabled)
        self.set_farm_cards(account_id, enabled)

    def start_check(self, account_id: int) -> None:
        """Begin a self-check on a connected account; its results appear in the snapshot."""
        with self._lock:
            session = self._sessions.get(int(account_id))
            if (session is not None and session.status in (SessionStatus.ACTIVE, SessionStatus.PAUSED)
                    and (session.check is None or session.check.done)):
                session.check = Check()
                session.jobs_after = 0.0

    def login_is_saved(self, account_id: int) -> bool:
        return self._database.load_token(int(account_id)) is not None

    def active_count(self) -> int:
        with self._lock:
            return sum(session.status == SessionStatus.ACTIVE for session in self._sessions.values())

    def start_achievements(self, account_id: int, app_ids: Optional[list] = None) -> bool:
        """Unlock in ``app_ids`` or in every owned game; needs a connected account with no job running."""
        with self._lock:
            session = self._sessions.get(int(account_id))
            if (session is None or session.job is not None
                    or session.status not in (SessionStatus.ACTIVE, SessionStatus.PAUSED)):
                return False
            session.job = AchievementJob(app_ids)
            self._database.set_achievement_job(
                int(account_id), ",".join(str(app_id) for app_id in app_ids) if app_ids else "all")
            return True

    def stop_achievements(self, account_id: int) -> None:
        with self._lock:
            self._database.set_achievement_job(int(account_id), "")
            session = self._sessions.get(int(account_id))
            if session is not None:
                session.job = None

    def set_farm_cards(self, account_id: int, enabled: bool) -> None:
        with self._lock:
            self._database.set_farm_cards(int(account_id), enabled)
            session = self._sessions.get(int(account_id))
            if session is not None:
                session.farm = CardFarm()  # read the drops afresh
                if session.status in LIVE_STATUSES:
                    session.account = self._database.get_account(int(account_id))

    def _dispose(self, client: Optional[TokenSteamClient]) -> None:
        if client is None:
            return
        for close in (client.disconnect, client.connection.disconnect):
            try:
                close()
            except Exception:
                logger.warning(t("steam.log.close_failed"))
        try:
            client.sleep(0.05)
        except Exception:
            pass

    def _end_boost(self, session: Session) -> None:
        with self._lock:
            if session.boost_recorded:
                self._book_hours(session)
                session.counted_at = None
                self._database.stop_boost(session.account.id)
                session.boost_recorded = False
                if not self._idle(session):
                    session.farm.restart()

    # --------------------------------------------------------- outage bookkeeping

    def _connection_lost(self, session: Session, reason: Optional[int]) -> None:
        with self._lock:
            if session.cancelled.is_set():
                return
            session.status = SessionStatus.RECONNECTING
            session.down_since = time.time()
            session.reconnect_attempt = 0
            session.error = Text("steam.session.connection_lost")
            detail = "" if reason is None else t("steam.log.connection_lost_detail", code=int(reason))
            logger.warning(t("steam.log.connection_lost", account=session.account.id, detail=detail))

    def _kicked(self, session: Session) -> None:
        with self._lock:
            if session.cancelled.is_set():
                return
            session.status = SessionStatus.RECONNECTING
            session.down_since = time.time()
            session.reconnect_attempt = 0
            session.retry_at = time.time() + KICKED_DELAY
            session.error = Text("steam.session.kicked")
            logger.info(t("steam.log.account_alert", account=session.account.id, message=session.error))

    def _attempt_failed(self, session: Session, reason: object) -> None:
        with self._lock:
            if session.cancelled.is_set():
                return
            now = time.time()
            if session.down_since is None:
                session.down_since = now
            session.reconnect_attempt += 1
            session.status = SessionStatus.RECONNECTING
            session.guard_type = ""
            session.error = Text("steam.session.no_connection", reason=reason)
            logger.warning(t("steam.log.reconnect_failed", account=session.account.id,
                             attempt=session.reconnect_attempt, reason=reason))
            down = now - session.down_since
            cooled = (session.last_outage_alert is None
                      or time.monotonic() - session.last_outage_alert >= OUTAGE_ALERT_COOLDOWN)
            watched = not session.interactive
            if watched and not session.outage_alerted and down >= OUTAGE_ALERT_AFTER and cooled:
                session.outage_alerted = True
                session.last_outage_alert = time.monotonic()
                self._notify(session, t("steam.alert.outage", duration=_duration_text(down),
                                        attempt=session.reconnect_attempt))

    def _recovered(self, session: Session) -> None:
        with self._lock:
            if session.outage_alerted and session.down_since is not None:
                self._notify(session, t("steam.alert.restored",
                                        duration=_duration_text(time.time() - session.down_since)), "ok")
            session.down_since = None
            session.retry_at = None
            session.reconnect_attempt = 0
            session.outage_alerted = False

    # ------------------------------------------------------------------ connect

    def _establish(self, session: Session) -> TokenSteamClient:
        """Return a logged-in client that is already playing (or paused because another device plays)."""
        account = session.account
        stored = self._usable_token(account)
        fresh = False
        while True:
            if stored is None:
                try:
                    stored = self._authenticate(session)
                except AuthError as error:
                    if error.transient:
                        raise Retry(message_of(error), error.retry_after) from None
                    if error.code and error.code != BAD_CREDENTIALS and not session.interactive:
                        raise Retry(message_of(error), SLOW_RETRY) from None
                    raise
                fresh = True
            client, result = self._logon(session, stored)
            if result == EResult.OK:
                break
            if result in FATAL_RESULTS:
                raise AuthError(Text("steam.session.account_denied", name=result.name, code=int(result)))
            if result in KICKED_RESULTS or result == EResult.AlreadyLoggedInElsewhere:
                raise Retry(Text("steam.retry.unavailable", name=result.name), KICKED_DELAY)
            if result in TRANSIENT_RESULTS:
                raise Retry(Text("steam.retry.unavailable", name=result.name),
                             THROTTLE_DELAY if result in THROTTLED_RESULTS else 0.0)
            self.forget_account(account.id)
            stored = None
            if fresh:
                reason = Text("steam.session.token_rejected", name=result.name, code=int(result))
                raise AuthError(reason) if session.interactive else Retry(reason, SLOW_RETRY)
            logger.info(t("steam.log.token_expired", account=account.id))
        try:
            self._activate(session, client)
        except BaseException:
            self._dispose(client)
            with self._lock:
                session.client = None
            raise
        return client

    def _usable_token(self, account: Account) -> Optional[StoredToken]:
        with self._lock:
            stored = self._tokens.get(account.id)
            if stored is None:
                saved = self._database.load_token(account.id)
                if saved is None:
                    return None
                stored = self._tokens[account.id] = StoredToken(*saved)
            expiry = refresh_token_expiry(stored.token)
            if stored.fingerprint != fingerprint(account) or (
                    expiry is not None and expiry - time.time() < TOKEN_MIN_LIFETIME):
                self.forget_account(account.id)
                return None
            return stored

    def _logon(self, session: Session, stored: StoredToken) -> Tuple[Optional[TokenSteamClient], EResult]:
        account = session.account
        client = TokenSteamClient()
        client.on(EMsg.ClientPlayingSessionState, lambda message, c=client: self._playing_state(session, c, message))
        client.on(EMsg.ClientLoggedOff, lambda message, c=client: self._logged_off(session, c, message))
        with self._lock:
            self._check_cancel(session)
            session.client = client
            session.logoff_result = None
            session.playing_blocked = False
            session.game_confirmed = False
            session.was_active = False
            session.status = self._busy_status(session)
        try:
            result = client.login_token(account.username, stored.steam_id, stored.token, cancelled=session.cancelled)
        except Exception as error:
            logger.warning(t("steam.log.logon_failed", account=account.id, error=type(error).__name__))
            self._dispose(client)
            with self._lock:
                session.client = None
            raise Retry(Text("steam.retry.logon_failed")) from None
        if session.cancelled.is_set() or result != EResult.OK:
            self._dispose(client)
            with self._lock:
                session.client = None
        self._check_cancel(session)
        return client, result

    def _busy_status(self, session: Session) -> str:
        return SessionStatus.RECONNECTING if session.down_since is not None else SessionStatus.CONNECTING

    def _activate(self, session: Session, client: TokenSteamClient) -> None:
        with self._lock:
            self._check_cancel(session)
            if session.playing_blocked:
                session.sent_online = False
                # Started or reconnected while another device plays: stay online and resume when Steam frees it.
                session.was_active = True
                session.ever_active = True
                session.status = SessionStatus.PAUSED
                session.error = Text("steam.alert.playing_elsewhere")
                logger.info(t("steam.log.account_alert", account=session.account.id, message=session.error))
                return
            session.games_since = time.monotonic()
            session.counted_at = None
            session.sent_online = False
            if session.account.online:
                self._send_status(session, client)
            self._send_games(session, client)
            self._begin_boost(session)
            session.status = SessionStatus.ACTIVE
            session.error = ""
            session.was_active = True
            session.ever_active = True
        logger.info(t("steam.log.session_active", account=session.account.id))

    # ----------------------------------------------------------- authentication

    def _authenticate(self, session: Session) -> StoredToken:
        """Sign in with the password (and an automatic or manual Guard code); keeps the refresh token in memory."""
        account = session.account
        carried: Optional[str] = None
        attempts = 0
        while attempts < 4:
            attempts += 1
            try:
                token, steam_id = _LoginRound(self, session, session.interactive, carried).run()
            except AuthExpired as expired:
                carried = expired.carried_code
                if carried is None and session.status in AWAITING:
                    carried = self._wait_for_owner(session)
                    attempts = 0
                elif carried is None and not session.codes.empty():
                    carried = session.codes.get_nowait()[0]  # typed at the very moment the request ran out
                continue
            stored = StoredToken(fingerprint(account), token, steam_id)
            with self._lock:
                self._tokens[account.id] = stored
                self._database.save_token(account.id, stored.fingerprint, stored.token, stored.steam_id)
            return stored
        raise Retry(Text("steam.session.login_keeps_expiring"), SLOW_RETRY)

    def _wait_for_owner(self, session: Session) -> Optional[str]:
        """The login request ran out unanswered: a code typed at any later time starts a new one."""
        deadline = time.monotonic() + LOGIN_RENEW_SECONDS
        with self._lock:
            session.login_lapsed = True
            session.error = Text("steam.session.login_expired")
        try:
            while time.monotonic() < deadline:
                try:
                    return session.codes.get(timeout=0.2)[0] or None
                except queue.Empty:
                    self._check_cancel(session)
            session.pending_alerted = False  # a new request: remind the owner, who is surely not watching now
            session.background = True
            return None
        finally:
            session.login_lapsed = False

    def renew_login(self, account_id: int) -> None:
        """Ask Steam for a new login request in place of the one that ran out."""
        with self._lock:
            session = self._sessions.get(int(account_id))
            if session is not None and session.login_lapsed:
                session.codes.put(("", False))
                session.status = SessionStatus.CONNECTING
                session.error = ""

    def _spend_credential_auth(self, session: Session) -> None:
        now = time.monotonic()
        session.credential_auths = [moment for moment in session.credential_auths if now - moment < 3600]
        if len(session.credential_auths) >= CREDENTIAL_AUTHS_PER_HOUR:
            raise Retry(Text("steam.session.too_many_logins"), 3600 - (now - session.credential_auths[0]))
        session.credential_auths.append(now)

    def _await_code(self, session: Session, guard_type: str, message: object = "",
                     alert: bool = False) -> None:
        with self._lock:
            if session.cancelled.is_set():
                return
            session.status = SessionStatus.AWAITING_EMAIL if guard_type == "email" else SessionStatus.AWAITING_GUARD
            session.guard_type = guard_type
            session.error = message
            if alert and not session.pending_alerted:
                session.pending_alerted = True
                hint_keys = {"mobile": "steam.hint.mobile", "email": "steam.hint.email"}
                hint = t(hint_keys.get(guard_type, "steam.hint.other"))
                self._notify(session, t("steam.alert.guard_needed", hint=hint))

    # ------------------------------------------------------------------ endings

    def _fail(self, session: Session, message: object) -> None:
        with self._lock:
            if session.cancelled.is_set():
                return
            session.status = SessionStatus.ERROR
            session.error = message
            session.guard_type = ""
            # A hard failure (bad password, kicked, banned) must not repeat on every restart.
            self._database.set_autostart(session.account.id, False)
            if session.ever_active or session.background:
                self._notify(session, message)

    def _finish(self, session: Session) -> None:
        with self._lock:
            self._end_boost(session)
            session.client = None
            session.thread = None
            session.retry_at = None
            if session.cancelled.is_set() or session.status != SessionStatus.ERROR:
                session.status = SessionStatus.STOPPED
                session.guard_type = ""
            while not session.codes.empty():
                session.codes.get_nowait()
