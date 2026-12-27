"""Thread-safe SQLite storage for accounts, boost time, and the one-message UI."""

import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field as dataclass_field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from ..i18n import t
from ..steam.guard import normalize_shared_secret
from .crypto import MIN_PASSPHRASE, PREFIX, SecretBox

SECRET_SETTINGS = ("telegram_token",)
ACCOUNT_OPTIONS = {  # column -> SQL type; added to older databases on start
    "achievement_skip": "TEXT NOT NULL DEFAULT ''",
    "achievement_speed": "INTEGER NOT NULL DEFAULT 1",
    "sticker": "INTEGER NOT NULL DEFAULT 0",
    "free_games": "INTEGER NOT NULL DEFAULT 0",
    "craft_badges": "INTEGER NOT NULL DEFAULT 0",
}


class StorageError(ValueError):
    """Raised for a value that cannot be safely stored."""


@dataclass(frozen=True)
class Account:
    id: int
    title: str
    username: str
    password: str = dataclass_field(repr=False)
    games: Tuple[int, ...]
    total_boost_seconds: int
    active_since: Optional[int]
    created_at: int
    updated_at: int
    custom_game_name: str = ""
    shared_secret: str = dataclass_field(default="", repr=False)
    autostart: bool = False
    priority_game: int = 0  # App ID that runs all the time; 0 = no priority
    others_percent: int = 50  # share of the time the other games run when there is a priority
    online: bool = False  # show the account to friends as online
    farm_cards: bool = False
    achievement_job: str = ""  # "all" or App IDs while achievements are being unlocked
    achievement_skip: tuple = ()  # App IDs whose achievements are never touched
    achievement_speed: int = 1  # 0 slow, 1 usual, 2 fast
    sticker: bool = False  # take the free item of a seasonal sale
    free_games: bool = False  # add paid games that are free to keep
    craft_badges: bool = False


@dataclass(frozen=True)
class AccountStats:
    account_id: int
    total_seconds: int
    current_session_seconds: int
    completed_sessions: int
    is_active: bool


def parse_game_ids(raw_value: str) -> List[int]:
    """Convert a comma-separated list of Steam App IDs into validated integers."""
    values: List[int] = []
    seen = set()

    for part in raw_value.split(","):
        value = part.strip()
        if not value:
            continue
        if not value.isdigit() or int(value) <= 0:
            raise StorageError(t("core.storage.games.invalid"))
        game_id = int(value)
        if game_id not in seen:
            values.append(game_id)
            seen.add(game_id)

    if not values:
        raise StorageError(t("core.storage.games.empty"))
    if len(values) > 50:
        raise StorageError(t("core.storage.games.too_many"))
    return values


class Database:
    """A small SQLite repository with explicit transactions and no global connection state."""

    def __init__(self, database_path: Path) -> None:
        database_path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(
            str(database_path), check_same_thread=False, timeout=10
        )
        self._connection.row_factory = sqlite3.Row
        self._lock = threading.RLock()

        with self._lock:
            self._connection.execute("PRAGMA foreign_keys = ON")
            self._connection.execute("PRAGMA journal_mode = WAL")
            self._connection.execute("PRAGMA busy_timeout = 5000")
            self._create_schema()
            try:
                self._box = self._open_box(os.environ.get("SECRET_KEY", "").strip())
            except StorageError:
                self._connection.close()
                raise

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def _create_schema(self) -> None:
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL COLLATE NOCASE UNIQUE,
                username TEXT NOT NULL,
                password TEXT NOT NULL,
                games_json TEXT NOT NULL,
                total_boost_seconds INTEGER NOT NULL DEFAULT 0,
                active_since INTEGER,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                custom_game_name TEXT NOT NULL DEFAULT '',
                shared_secret TEXT NOT NULL DEFAULT '',
                autostart INTEGER NOT NULL DEFAULT 0,
                priority_game INTEGER NOT NULL DEFAULT 0,
                others_percent INTEGER NOT NULL DEFAULT 50,
                online INTEGER NOT NULL DEFAULT 0,
                farm_cards INTEGER NOT NULL DEFAULT 0,
                achievement_job TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS boost_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                started_at INTEGER NOT NULL,
                ended_at INTEGER,
                duration_seconds INTEGER NOT NULL DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_boost_sessions_account
                ON boost_sessions(account_id, started_at DESC);

            -- goal and base are totals of "seconds": goal 0 means none, base is where the goal started
            CREATE TABLE IF NOT EXISTS game_hours (
                account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                app_id INTEGER NOT NULL,
                seconds REAL NOT NULL DEFAULT 0,
                base REAL NOT NULL DEFAULT 0,
                goal REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (account_id, app_id)
            );

            CREATE TABLE IF NOT EXISTS login_tokens (
                account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
                fingerprint TEXT NOT NULL,
                token TEXT NOT NULL,
                steam_id INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                message TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ui_sessions (
                chat_id INTEGER PRIMARY KEY,
                message_id INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            """
        )
        columns = {row["name"] for row in self._connection.execute("PRAGMA table_info(accounts)")}
        if "custom_game_name" not in columns:
            self._connection.execute("ALTER TABLE accounts ADD COLUMN custom_game_name TEXT NOT NULL DEFAULT ''")
        if "shared_secret" not in columns:
            self._connection.execute("ALTER TABLE accounts ADD COLUMN shared_secret TEXT NOT NULL DEFAULT ''")
        if "autostart" not in columns:
            self._connection.execute("ALTER TABLE accounts ADD COLUMN autostart INTEGER NOT NULL DEFAULT 0")
        if "priority_game" not in columns:
            self._connection.execute("ALTER TABLE accounts ADD COLUMN priority_game INTEGER NOT NULL DEFAULT 0")
        if "others_percent" not in columns:
            self._connection.execute("ALTER TABLE accounts ADD COLUMN others_percent INTEGER NOT NULL DEFAULT 50")
        if "online" not in columns:
            self._connection.execute("ALTER TABLE accounts ADD COLUMN online INTEGER NOT NULL DEFAULT 0")
        if "farm_cards" not in columns:
            self._connection.execute("ALTER TABLE accounts ADD COLUMN farm_cards INTEGER NOT NULL DEFAULT 0")
        if "achievement_job" not in columns:
            self._connection.execute("ALTER TABLE accounts ADD COLUMN achievement_job TEXT NOT NULL DEFAULT ''")
        for column, kind in ACCOUNT_OPTIONS.items():
            if column not in columns:
                self._connection.execute("ALTER TABLE accounts ADD COLUMN {0} {1}".format(column, kind))
        self._connection.commit()

    @property
    def encrypted(self) -> bool:
        return self._box is not None

    def _open_box(self, passphrase: str) -> Optional[SecretBox]:
        """Set up or check the key, and encrypt whatever is still stored as plain text."""
        settings = dict(self._connection.execute("SELECT key, value FROM app_settings").fetchall())
        if not passphrase:
            if "secret_check" in settings:
                raise StorageError(t("core.storage.key.missing"))
            return None
        if len(passphrase) < MIN_PASSPHRASE:
            raise StorageError(t("core.storage.key.short", length=MIN_PASSPHRASE))
        salt = bytes.fromhex(settings.get("secret_salt") or os.urandom(16).hex())
        box = SecretBox(passphrase, salt)
        if "secret_check" in settings:
            try:
                box.open(settings["secret_check"], "check")
            except ValueError:
                raise StorageError(t("core.storage.key.wrong")) from None

        self._connection.execute("PRAGMA secure_delete = ON")
        changed = 0
        with self._connection:
            self._connection.executemany(
                "INSERT OR IGNORE INTO app_settings(key, value) VALUES (?, ?)",
                (("secret_salt", salt.hex()), ("secret_check", box.seal("ok", "check"))),
            )
            for row in self._connection.execute("SELECT id, password, shared_secret FROM accounts").fetchall():
                for column in ("password", "shared_secret"):
                    value = row[column]
                    if value and not value.startswith(PREFIX):
                        self._connection.execute(
                            "UPDATE accounts SET {0} = ? WHERE id = ?".format(column),
                            (box.seal(value, column), row["id"]))
                        changed += 1
            for key in SECRET_SETTINGS:
                if key in settings and not settings[key].startswith(PREFIX):
                    self._connection.execute(
                        "UPDATE app_settings SET value = ? WHERE key = ?", (box.seal(settings[key], key), key))
                    changed += 1
        if changed:  # drop the old plain text from free pages and the write-ahead log
            self._connection.execute("VACUUM")
            self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return box

    def _seal(self, value: str, label: str) -> str:
        return self._box.seal(value, label) if self._box and value else value

    def _unseal(self, value: str, label: str) -> str:
        if not value.startswith(PREFIX) or self._box is None:
            return value
        try:
            return self._box.open(value, label)
        except ValueError:
            raise StorageError(t("core.storage.key.wrong")) from None

    def save_token(self, account_id: int, fingerprint: str, token: str, steam_id: int) -> None:
        """Keep a Steam login token across restarts; never written without encryption."""
        if self._box is None:
            return
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT OR REPLACE INTO login_tokens(account_id, fingerprint, token, steam_id) "
                "SELECT id, ?, ?, ? FROM accounts WHERE id = ?",
                (self._seal(fingerprint, "fingerprint"), self._seal(token, "token"), int(steam_id), int(account_id)),
            )

    def load_token(self, account_id: int) -> Optional[Tuple[str, str, int]]:
        if self._box is None:
            return None
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM login_tokens WHERE account_id = ?", (int(account_id),)).fetchone()
        if row is None:
            return None
        return (self._unseal(row["fingerprint"], "fingerprint"), self._unseal(row["token"], "token"),
                int(row["steam_id"]))

    def delete_token(self, account_id: int) -> None:
        with self._lock, self._connection:
            self._connection.execute("DELETE FROM login_tokens WHERE account_id = ?", (int(account_id),))

    @staticmethod
    def _now(value: Optional[int] = None) -> int:
        return int(time.time()) if value is None else int(value)

    def _row_to_account(self, row: sqlite3.Row) -> Account:
        try:
            games = tuple(int(value) for value in json.loads(row["games_json"]))
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise StorageError(t("core.storage.games.unreadable")) from error

        return Account(
            id=int(row["id"]),
            title=str(row["title"]),
            username=str(row["username"]),
            password=self._unseal(str(row["password"]), "password"),
            games=games,
            total_boost_seconds=int(row["total_boost_seconds"]),
            active_since=(int(row["active_since"]) if row["active_since"] is not None else None),
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
            custom_game_name=str(row["custom_game_name"]),
            shared_secret=self._unseal(str(row["shared_secret"]), "shared_secret"),
            autostart=bool(row["autostart"]),
            priority_game=int(row["priority_game"]),
            others_percent=int(row["others_percent"]),
            online=bool(row["online"]),
            farm_cards=bool(row["farm_cards"]),
            achievement_job=str(row["achievement_job"]),
            achievement_skip=tuple(int(app_id) for app_id in row["achievement_skip"].split(",") if app_id),
            achievement_speed=int(row["achievement_speed"]),
            sticker=bool(row["sticker"]),
            free_games=bool(row["free_games"]),
            craft_badges=bool(row["craft_badges"]),
        )

    @staticmethod
    def _validate_account(title: str, username: str, password: str, games: Sequence[int],
                          allow_no_games: bool = False) -> Tuple[str, str, str, List[int]]:
        title = title.strip()
        username = username.strip()
        if not title or len(title) > 48:
            raise StorageError(t("core.storage.title.invalid"))
        if not username or len(username) > 128:
            raise StorageError(t("core.storage.username.invalid"))
        if not password or len(password) > 512:
            raise StorageError(t("core.storage.password.invalid"))

        normalised_games = []
        seen = set()
        for game in games:
            try:
                game_id = int(game)
            except (TypeError, ValueError) as error:
                raise StorageError(t("core.storage.game_id.not_number")) from error
            if game_id <= 0:
                raise StorageError(t("core.storage.game_id.not_positive"))
            if game_id not in seen:
                normalised_games.append(game_id)
                seen.add(game_id)

        if not normalised_games and not allow_no_games:
            raise StorageError(t("core.storage.games.empty"))
        if len(normalised_games) > 50:
            raise StorageError(t("core.storage.games.too_many"))
        return title, username, password, normalised_games

    def count_accounts(self) -> int:
        with self._lock:
            row = self._connection.execute("SELECT COUNT(*) AS total FROM accounts").fetchone()
            return int(row["total"])

    def list_accounts(self, page: int = 0, page_size: int = 6) -> Tuple[List[Account], int]:
        page = max(0, int(page))
        page_size = max(1, min(int(page_size), 20))
        with self._lock:
            total = self.count_accounts()
            rows = self._connection.execute(
                "SELECT * FROM accounts ORDER BY title COLLATE NOCASE, id LIMIT ? OFFSET ?",
                (page_size, page * page_size),
            ).fetchall()
        return [self._row_to_account(row) for row in rows], total

    def get_account(self, account_id: int) -> Optional[Account]:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM accounts WHERE id = ?", (int(account_id),)
            ).fetchone()
        return self._row_to_account(row) if row else None

    def set_priority(self, account_id: int, app_id: int, others_percent: int) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE accounts SET priority_game = ?, others_percent = ? WHERE id = ?",
                (max(0, int(app_id)), min(100, max(0, int(others_percent))), int(account_id)),
            )

    def set_online(self, account_id: int, online: bool) -> None:
        with self._lock, self._connection:
            self._connection.execute("UPDATE accounts SET online = ? WHERE id = ?", (int(online), int(account_id)))

    def set_farm_cards(self, account_id: int, enabled: bool) -> None:
        with self._lock, self._connection:
            self._connection.execute("UPDATE accounts SET farm_cards = ? WHERE id = ?", (int(enabled), int(account_id)))

    def set_achievement_job(self, account_id: int, value: str) -> None:
        with self._lock, self._connection:
            self._connection.execute("UPDATE accounts SET achievement_job = ? WHERE id = ?", (value, int(account_id)))

    def set_option(self, account_id: int, name: str, value: object) -> Optional[Account]:
        """Change one of ACCOUNT_OPTIONS; a sequence is stored as a comma-separated list."""
        if name not in ACCOUNT_OPTIONS:
            raise StorageError(t("core.storage.field.unknown"))
        if isinstance(value, (list, tuple)):
            value = ",".join(str(int(item)) for item in value)
        with self._lock, self._connection:
            self._connection.execute("UPDATE accounts SET {0} = ? WHERE id = ?".format(name), (
                value if isinstance(value, str) else int(value), int(account_id)))
        return self.get_account(account_id)

    def add_game_seconds(self, account_id: int, app_ids: Sequence[int], seconds: float) -> None:
        with self._lock, self._connection:
            self._connection.executemany(
                "INSERT INTO game_hours(account_id, app_id, seconds) VALUES (?, ?, ?) "
                "ON CONFLICT(account_id, app_id) DO UPDATE SET seconds = seconds + excluded.seconds",
                [(int(account_id), int(app_id), float(seconds)) for app_id in app_ids],
            )
            # Proof of life: after a crash the boost is closed here, not at the restart.
            self._connection.execute("UPDATE accounts SET updated_at = ? WHERE id = ?", (self._now(), int(account_id)))

    def game_hours(self, account_id: int) -> Dict[int, Tuple[float, float, float]]:
        """App ID -> (seconds boosted, seconds done towards the goal, goal length); no goal is length 0."""
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM game_hours WHERE account_id = ?", (int(account_id),)).fetchall()
        return {row["app_id"]: (row["seconds"], row["seconds"] - row["base"] if row["goal"] else 0.0,
                                row["goal"] - row["base"] if row["goal"] else 0.0) for row in rows}

    def set_goal(self, account_id: int, app_id: int, seconds: float) -> None:
        """Boost ``seconds`` more from now on; 0 removes the goal."""
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT OR IGNORE INTO game_hours(account_id, app_id) VALUES (?, ?)", (int(account_id), int(app_id)))
            self._connection.execute(
                "UPDATE game_hours SET base = seconds, goal = CASE WHEN ? > 0 THEN seconds + ? ELSE 0 END "
                "WHERE account_id = ? AND app_id = ?", (seconds, seconds, int(account_id), int(app_id)))

    def set_autostart(self, account_id: int, enabled: bool) -> None:
        """Remember whether the owner wants this account running, so a restart can resume it."""
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE accounts SET autostart = ? WHERE id = ?", (1 if enabled else 0, int(account_id))
            )

    def list_autostart_accounts(self) -> List[Account]:
        with self._lock:
            rows = self._connection.execute("SELECT * FROM accounts WHERE autostart = 1 ORDER BY id").fetchall()
        return [self._row_to_account(row) for row in rows]

    def find_accounts_by_username(self, username: str) -> List[Account]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM accounts WHERE username = ? COLLATE NOCASE ORDER BY id",
                (username.strip(),),
            ).fetchall()
        return [self._row_to_account(row) for row in rows]

    def create_account(self, title: str, username: str, password: str, games: Sequence[int]) -> Account:
        title, username, password, games = self._validate_account(title, username, password, games)
        now = self._now()
        try:
            with self._lock, self._connection:
                cursor = self._connection.execute(
                    """
                    INSERT INTO accounts(title, username, password, games_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (title, username, self._seal(password, "password"), json.dumps(games), now, now),
                )
        except sqlite3.IntegrityError as error:
            raise StorageError(t("core.storage.title.duplicate")) from error
        account = self.get_account(int(cursor.lastrowid))
        if account is None:
            raise StorageError(t("core.storage.account.create_failed"))
        return account

    def update_account(self, account_id: int, field: str, value: object) -> Account:
        # One lock for the whole read-modify-write, so two edits cannot overwrite each other's field.
        with self._lock:
            account = self.get_account(account_id)
            if account is None:
                raise StorageError(t("core.storage.account.not_found"))

            title = account.title
            username = account.username
            password = account.password
            games: Sequence[int] = account.games
            custom_game_name = account.custom_game_name
            shared_secret = account.shared_secret

            if field == "title":
                title = str(value)
            elif field == "username":
                username = str(value)
            elif field == "password":
                password = str(value)
            elif field == "games":
                games = value  # type: ignore[assignment]
            elif field == "custom_game_name":
                custom_game_name = str(value).strip()
                if len(custom_game_name) > 64 or any(ord(char) < 32 or ord(char) == 127 for char in custom_game_name):
                    raise StorageError(t("core.storage.custom_game.invalid"))
            elif field == "shared_secret":
                raw_secret = str(value).strip()
                shared_secret = normalize_shared_secret(raw_secret) if raw_secret else ""
            else:
                raise StorageError(t("core.storage.field.unknown"))

            title, username, password, normalised_games = self._validate_account(
                title, username, password, games, allow_no_games=True)  # a reached goal may empty the list
            try:
                with self._connection:
                    self._connection.execute(
                        """
                        UPDATE accounts
                        SET title = ?, username = ?, password = ?, games_json = ?, custom_game_name = ?,
                            shared_secret = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (title, username, self._seal(password, "password"), json.dumps(normalised_games), custom_game_name,
                         self._seal(shared_secret, "shared_secret"), self._now(), int(account_id)),
                    )
            except sqlite3.IntegrityError as error:
                raise StorageError(t("core.storage.title.duplicate")) from error
            updated = self.get_account(account_id)
            if updated is None:
                raise StorageError(t("core.storage.account.update_failed"))
            return updated

    def delete_account(self, account_id: int) -> bool:
        with self._lock, self._connection:
            cursor = self._connection.execute("DELETE FROM accounts WHERE id = ?", (int(account_id),))
        return cursor.rowcount > 0

    def start_boost(self, account_id: int, started_at: Optional[int] = None) -> bool:
        now = self._now(started_at)
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """
                UPDATE accounts
                SET active_since = ?, updated_at = ?
                WHERE id = ? AND active_since IS NULL
                """,
                (now, now, int(account_id)),
            )
            if cursor.rowcount == 0:
                return False
            self._connection.execute(
                "INSERT INTO boost_sessions(account_id, started_at) VALUES (?, ?)",
                (int(account_id), now),
            )
        return True

    def stop_boost(self, account_id: int, ended_at: Optional[int] = None) -> int:
        now = self._now(ended_at)
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT active_since FROM accounts WHERE id = ?", (int(account_id),)
            ).fetchone()
            if row is None or row["active_since"] is None:
                return 0

            started_at = int(row["active_since"])
            duration = max(0, now - started_at)
            self._connection.execute(
                """
                UPDATE accounts
                SET total_boost_seconds = total_boost_seconds + ?, active_since = NULL, updated_at = ?
                WHERE id = ?
                """,
                (duration, now, int(account_id)),
            )
            self._connection.execute(
                """
                UPDATE boost_sessions
                SET ended_at = ?, duration_seconds = ?
                WHERE id = (
                    SELECT id FROM boost_sessions
                    WHERE account_id = ? AND ended_at IS NULL
                    ORDER BY id DESC LIMIT 1
                )
                """,
                (now, duration, int(account_id)),
            )
        return duration

    def get_account_stats(self, account_id: int, now: Optional[int] = None) -> AccountStats:
        account = self.get_account(account_id)
        if account is None:
            raise StorageError(t("core.storage.account.not_found"))
        timestamp = self._now(now)
        current = max(0, timestamp - account.active_since) if account.active_since else 0
        with self._lock:
            row = self._connection.execute(
                "SELECT COUNT(*) AS total FROM boost_sessions WHERE account_id = ? AND ended_at IS NOT NULL",
                (int(account_id),),
            ).fetchone()
        return AccountStats(
            account_id=account.id,
            total_seconds=account.total_boost_seconds + current,
            current_session_seconds=current,
            completed_sessions=int(row["total"]),
            is_active=account.active_since is not None,
        )

    def recover_interrupted_sessions(self, now: Optional[int] = None) -> int:
        with self._lock:
            rows = self._connection.execute(
                "SELECT id, updated_at FROM accounts WHERE active_since IS NOT NULL"
            ).fetchall()
        for row in rows:
            self.stop_boost(int(row["id"]), row["updated_at"] if now is None else now)
        return len(rows)

    def get_setting(self, key: str) -> Optional[str]:
        with self._lock:
            row = self._connection.execute(
                "SELECT value FROM app_settings WHERE key = ?", (key,)
            ).fetchone()
        return self._unseal(str(row["value"]), key) if row else None

    def set_settings(self, values: Dict[str, str]) -> None:
        with self._lock, self._connection:
            self._connection.executemany(
                "INSERT INTO app_settings(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                [(key, self._seal(value, key) if key in SECRET_SETTINGS else value) for key, value in values.items()],
            )

    def account_ids(self) -> List[int]:
        with self._lock:
            return [int(row[0]) for row in self._connection.execute("SELECT id FROM accounts ORDER BY id")]

    def add_event(self, account_id: int, message: str) -> None:
        """Remember news for the daily summary."""
        with self._lock, self._connection:
            self._connection.execute("INSERT INTO events(account_id, message) VALUES (?, ?)",
                                     (int(account_id), str(message)))

    def list_events(self) -> List[Tuple[int, str, str]]:
        """(event ID, account title, message), oldest first."""
        with self._lock:
            rows = self._connection.execute(
                "SELECT events.id, title, message FROM events JOIN accounts ON accounts.id = account_id "
                "ORDER BY events.id LIMIT 50").fetchall()
        return [(int(row[0]), str(row[1]), str(row[2])) for row in rows]

    def delete_events(self, last_id: int) -> None:
        with self._lock, self._connection:
            self._connection.execute("DELETE FROM events WHERE id <= ?", (int(last_id),))

    def total_boost_seconds(self) -> int:
        """Of all accounts together, running sessions included."""
        with self._lock:
            row = self._connection.execute(
                "SELECT COALESCE(SUM(total_boost_seconds + CASE WHEN active_since IS NULL THEN 0 "
                "ELSE MAX(0, ? - active_since) END), 0) FROM accounts", (self._now(),)).fetchone()
        return int(row[0])

    def get_control_message(self, chat_id: int) -> Optional[int]:
        with self._lock:
            row = self._connection.execute(
                "SELECT message_id FROM ui_sessions WHERE chat_id = ?", (int(chat_id),)
            ).fetchone()
        return int(row["message_id"]) if row else None

    def set_control_message(self, chat_id: int, message_id: int) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                """
                INSERT INTO ui_sessions(chat_id, message_id, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    message_id = excluded.message_id,
                    updated_at = excluded.updated_at
                """,
                (int(chat_id), int(message_id), self._now()),
            )
