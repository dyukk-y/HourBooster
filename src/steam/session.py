"""One account's session state and the signals the worker uses to steer itself."""

import hashlib
import queue
import threading
from dataclasses import dataclass, field
from typing import List, Optional

from ..storage import Account
from .auth import TokenSteamClient
from .jobs import AchievementJob, Bonuses, CardFarm, Check


class SessionStatus:
    IDLE = "idle"
    CONNECTING = "connecting"
    RECONNECTING = "reconnecting"
    AWAITING_GUARD = "awaiting_guard"
    AWAITING_EMAIL = "awaiting_email"
    ACTIVE = "active"
    STOPPING = "stopping"
    STOPPED = "stopped"
    ERROR = "error"
    PAUSED = "paused"


LIVE_STATUSES = {
    SessionStatus.CONNECTING,
    SessionStatus.RECONNECTING,
    SessionStatus.AWAITING_GUARD,
    SessionStatus.AWAITING_EMAIL,
    SessionStatus.ACTIVE,
    SessionStatus.STOPPING,
    SessionStatus.PAUSED,
}

AWAITING = (SessionStatus.AWAITING_GUARD, SessionStatus.AWAITING_EMAIL)


@dataclass
class SessionSnapshot:
    account_id: int
    status: str = SessionStatus.IDLE
    error: str = ""
    guard_type: str = ""
    boost_recorded: bool = False
    reconnect_attempt: int = 0
    down_since: Optional[float] = None
    retry_at: Optional[float] = None
    cards_left: tuple = (0, 0)  # (cards, games) while farming
    cards_now: str = "hours"  # "fast" (everything together), "cards" (one game alone) or "hours"
    cards_dropped: int = 0  # since the account was started
    achievements: Optional[tuple] = None  # (done, total, unlocked, protected, failed) while unlocking
    cards_state: str = ""  # "failing", "done" or "" (not read yet)
    bonus_failed: tuple = ()
    game_seen: bool = False  # Steam confirmed that a game is running
    check: Optional[dict] = None  # results of the self-check so far
    check_done: bool = False
    login_lapsed: bool = False  # the login request ran out; a new one waits for the owner


@dataclass
class Session:
    account: Account
    status: str = SessionStatus.IDLE
    error: str = ""
    guard_type: str = ""
    client: Optional[TokenSteamClient] = None
    thread: Optional[threading.Thread] = None
    boost_recorded: bool = False

    cancelled: threading.Event = field(default_factory=threading.Event)
    # Per connection: reset whenever a new Steam client is created.
    was_active: bool = False
    game_confirmed: bool = False
    playing_blocked: bool = False
    logoff_result: Optional[int] = None
    last_resume_at: float = float("-inf")  # never yet; the monotonic clock may start near zero
    sent_games: tuple = ()  # (App IDs, custom name) last reported to Steam
    games_since: float = 0.0  # start of the priority rotation
    counted_at: Optional[float] = None  # per-game time is booked up to here; None while not boosting
    sent_online: bool = False
    # Per session: survives reconnects.
    background: bool = False  # started by the bot itself (autostart): nobody is watching the screen
    ever_active: bool = False
    reconnect_attempt: int = 0
    down_since: Optional[float] = None
    retry_at: Optional[float] = None
    outage_alerted: bool = False
    last_outage_alert: Optional[float] = None
    pending_alerted: bool = False
    login_lapsed: bool = False
    jobs_after: float = 0.0
    sent_at: float = float("-inf")
    check: Optional[Check] = None
    credential_auths: List[float] = field(default_factory=list)
    codes: queue.Queue = field(default_factory=queue.Queue)  # (code, is_auto)
    farm: CardFarm = field(default_factory=CardFarm)
    job: Optional[AchievementJob] = None
    bonuses: Bonuses = field(default_factory=Bonuses)

    @property
    def interactive(self) -> bool:
        """The owner pressed Start and is waiting for the first login (short deadline, hard errors)."""
        return not (self.ever_active or self.background)

    def snapshot(self) -> SessionSnapshot:
        return SessionSnapshot(
            account_id=self.account.id,
            status=self.status,
            error=str(self.error),
            guard_type=self.guard_type,
            boost_recorded=self.boost_recorded,
            cards_left=self.farm.left() if self.account.farm_cards else (0, 0),
            cards_now="fast" if self.farm.fast else "cards" if self.farm.alone else "hours",
            cards_dropped=self.farm.dropped if self.account.farm_cards else 0,
            achievements=self.job.progress() if self.job else None,
            cards_state="failing" if self.farm.failing else "done" if self.farm.drops == {} else "",
            bonus_failed=self.bonuses.failed,
            login_lapsed=self.login_lapsed,
            game_seen=self.game_confirmed,
            check=dict(self.check.results) if self.check else None,
            check_done=bool(self.check and self.check.done),
            reconnect_attempt=self.reconnect_attempt,
            down_since=self.down_since,
            retry_at=self.retry_at,
        )


@dataclass(frozen=True)
class StoredToken:
    fingerprint: str
    token: str = field(repr=False)
    steam_id: int


class Stop(Exception):
    """The session was cancelled by the user or by shutdown."""


class Retry(Exception):
    """A temporary failure; try again after a pause of at least ``min_delay`` seconds."""

    def __init__(self, reason: object, min_delay: float = 0.0) -> None:
        super().__init__(reason)
        self.reason = reason  # a str or a lazily resolved Text
        self.min_delay = min_delay


class AuthExpired(Exception):
    """Steam dropped the pending login request; ``carried_code`` is a user code worth resubmitting."""

    def __init__(self, carried_code: Optional[str] = None) -> None:
        super().__init__("auth session expired")
        self.carried_code = carried_code


def message_of(error: Exception) -> object:
    """The message of an exception, kept lazy (a Text) when it was raised with one."""
    return error.args[0] if error.args else ""


def fingerprint(account: Account) -> str:
    material = "{0}\0{1}".format(account.username.lower(), account.password)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()
