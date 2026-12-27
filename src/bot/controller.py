"""Telegram controller for the dynamic, one-message Steam Hour Booster UI."""

import asyncio
import html
import logging
import re
import time
from typing import Awaitable, Callable, Dict, NamedTuple, Optional

from aiogram import Bot, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from ..i18n import LANGUAGE_SETTING, other_language, set_language, t
from ..storage import Database, StorageError
from ..steam.auth import MAX_GAMES
from ..steam.guard import (
    GuardSecretError, code_seconds_left, generate_code, parse_mafile, resolve_shared_secret, steam_clock,
)
from ..steam.steam_manager import AUTOPILOT_BONUSES, BONUSES, LIVE_STATUSES, SessionStatus, SteamSessionManager
from ..steam.game_names import GameNames
from .commands import set_bot_commands
from .single_message import SingleMessageUI
from .states import AccountForm, GuardCode
from .ui import (
    PAGE_SIZE,
    account_keyboard,
    achievements_keyboard,
    achievements_text,
    bonuses_keyboard,
    bonuses_text,
    check_keyboard,
    check_text,
    farm_keyboard,
    farm_text,
    account_text,
    code_keyboard,
    code_text,
    dashboard_keyboard,
    dashboard_text,
    delete_keyboard,
    edit_keyboard,
    form_keyboard,
    games_keyboard,
    games_text,
    import_keyboard,
    skips_keyboard,
    skips_text,
)

logger = logging.getLogger(__name__)

MAX_GUARD_FILE_BYTES = 64 * 1024
MAX_IMPORT_LINES = 15
CODE_VIEW_SECONDS = 300
CODE_REFRESH_SECONDS = 5
MAX_SKIPS = 50
LIVE_FIELDS = ("title", "custom_game_name")  # safe to change while the account runs
NAMED_ACTIONS = ("field", "gadd", "gdel", "gpri", "gshare", "goal", "achone", "achspeed", "skipadd", "skipdel",
                 "bonus")  # their callback data carries an argument before the page
STORE_LINK = re.compile(r"(?:store\.steampowered\.com|steamcommunity\.com)/app/(\d+)")
ID_LIST = re.compile(r"[\d\s,;]+")


class AccountCallback(NamedTuple):
    action: str
    account_id: int
    page: int = 0
    arg: str = ""  # the field name, or the App ID of a game button


AccountAction = Callable[[int, AccountCallback, FSMContext], Awaitable[None]]


def parse_account_callback(data: str) -> Optional[AccountCallback]:
    """``action:id[:page]`` (``field:id:name[:page]``); None when the data is not shaped like that."""
    parts = data.split(":")
    has_name = parts[0] in NAMED_ACTIONS
    if len(parts) not in ((3, 4) if has_name else (2, 3)):
        return None
    try:
        account_id = int(parts[1])
        page = max(0, int(parts[-1])) if len(parts) == (4 if has_name else 3) else 0
    except ValueError:
        return None
    return AccountCallback(parts[0], account_id, page, parts[2] if has_name else "")


class BoosterController:
    def __init__(self, bot: Bot, database: Database, sessions: SteamSessionManager) -> None:
        self.bot = bot
        self.database = database
        self.sessions = sessions
        self.ui = SingleMessageUI(bot, database)
        self.game_names = GameNames()
        self._import_lock = asyncio.Lock()
        self._account_actions = self._build_account_actions()
        self.router = Router(name="booster-controller")
        self.router.message.middleware(self.ui.navigation_middleware)
        self.router.callback_query.middleware(self.ui.navigation_middleware)
        self._register_handlers()

    def _register_handlers(self) -> None:
        self.router.message.register(self.show_home_command, Command("start", "menu"))
        self.router.message.register(self.cancel_command, Command("cancel"))
        self.router.callback_query.register(self.handle_callback)

        self.router.message.register(self.add_username, AccountForm.add_username)
        self.router.message.register(self.add_password, AccountForm.add_password)
        self.router.message.register(self.games_input, AccountForm.games)
        self.router.message.register(self.edit_value, AccountForm.edit_value)
        self.router.message.register(self.goal_input, AccountForm.goal)
        self.router.message.register(self.skips_input, AccountForm.skips)
        self.router.message.register(self.import_mafiles, AccountForm.import_mafiles)
        self.router.message.register(self.guard_code, GuardCode.waiting)
        self.router.message.register(self.unknown_message, StateFilter(None))

    @staticmethod
    def _chat_id(event: Message) -> int:
        return int(event.chat.id)

    @staticmethod
    async def _delete_input(message: Message) -> None:
        try:
            await message.delete()
        except Exception:
            pass

    async def _download_text(self, message: Message) -> str:
        """Text of a small uploaded document, downloaded in memory; never logged or echoed."""
        document = message.document
        if document.file_size is not None and document.file_size > MAX_GUARD_FILE_BYTES:
            raise GuardSecretError(t("bot.error.file_too_large"))
        try:
            buffer = await self.bot.download(document)
        except TelegramAPIError:
            raise GuardSecretError(t("bot.error.download_failed")) from None
        raw = buffer.read() if buffer is not None else b""
        if len(raw) > MAX_GUARD_FILE_BYTES:
            raise GuardSecretError(t("bot.error.file_too_large"))
        return raw.decode("utf-8", errors="replace")

    @staticmethod
    def _page(value: object) -> int:
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 0

    async def show_home_command(self, message: Message, state: FSMContext) -> None:
        await state.clear()
        await self.render_home(self._chat_id(message), 0, start_refresh=True)

    async def cancel_command(self, message: Message, state: FSMContext) -> None:
        await self._delete_input(message)
        await self._cancel(self._chat_id(message), state)

    async def unknown_message(self, message: Message) -> None:
        await self.render_home(self._chat_id(message), 0, True)

    async def handle_callback(self, callback: CallbackQuery, state: FSMContext) -> None:
        try:
            await callback.answer()
        except TelegramAPIError:
            pass  # too old after a restart, or rate-limited: the button itself still works
        if callback.message is None:
            return

        chat_id = callback.message.chat.id
        self.database.set_control_message(chat_id, callback.message.message_id)
        data = callback.data or ""

        if data == "noop":
            return
        if data == "new":
            await self.begin_add(chat_id, state)
        elif data == "import_guard":
            await self.begin_import(chat_id, state)
        elif data == "lang":
            await state.clear()
            await self.switch_language(chat_id)
        elif data == "cancel":
            await self._cancel(chat_id, state)
        elif data.startswith("home:"):
            await state.clear()
            await self.render_home(chat_id, self._page(data.partition(":")[2]), True)
        else:
            call = parse_account_callback(data)
            handler = self._account_actions.get(call.action) if call else None
            if handler is None:
                await self.render_home(chat_id, 0, True)
            else:
                await handler(chat_id, call, state)

    def _build_account_actions(self) -> Dict[str, AccountAction]:
        """Buttons that act on one account: ``action:id[:page]`` (``field`` also carries the field name)."""
        return {
            "account": self._open_account,
            "games": lambda chat, call, state: self.open_games(chat, call.account_id, call.page, state),
            "gadd": lambda chat, call, state: self.change_game(chat, call, state, add=True),
            "gdel": lambda chat, call, state: self.change_game(chat, call, state, add=False),
            "gdone": self.finish_games,
            "gpri": self.set_priority,
            "gshare": self.set_priority,
            "goal": self.ask_goal,
            "online": self.toggle_online,
            "farm": self.open_farm,
            "cards": self.toggle_cards,
            "check": self.run_check,
            "auto": self.toggle_autopilot,
            "renew": self.renew_login,
            "ach": self._achievements_screen,
            "achall": self._achievements_screen,
            "achgo": self._achievements_screen,
            "achone": self._achievements_screen,
            "achstop": self._achievements_screen,
            "achlist": self._achievements_screen,
            "achspeed": self._achievements_screen,
            "skips": self.change_skips,
            "skipadd": self.change_skips,
            "skipdel": self.change_skips,
            "bonuses": self.change_bonus,
            "bonus": self.change_bonus,
            "start": lambda chat, call, state: self.start_account(chat, call.account_id, call.page, state),
            "guard": lambda chat, call, state: self.prompt_guard(chat, call.account_id, call.page, state),
            "stop": lambda chat, call, state: self.stop_account(chat, call.account_id, call.page),
            "stats": lambda chat, call, state: self.render_account(chat, call.account_id, call.page, True, detailed=True),
            "code": self._open_code,
            "cancel_login": self._cancel_login,
            "edit": lambda chat, call, state: self.show_edit_menu(chat, call.account_id, call.page, state),
            "field": lambda chat, call, state: self.begin_edit_field(chat, call.account_id, call.arg, call.page, state),
            "clear_custom": lambda chat, call, state: self.clear_field(chat, call.account_id, call.page, "custom_game_name", state),
            "clear_secret": lambda chat, call, state: self.clear_field(chat, call.account_id, call.page, "shared_secret", state),
            "delete": lambda chat, call, state: self.confirm_delete(chat, call.account_id, call.page),
            "confirm_delete": lambda chat, call, state: self.delete_account(chat, call.account_id, call.page, state),
        }

    async def _open_account(self, chat_id: int, call: AccountCallback, state: FSMContext) -> None:
        await state.clear()
        await self.render_account(chat_id, call.account_id, call.page, True)

    async def _open_code(self, chat_id: int, call: AccountCallback, state: FSMContext) -> None:
        await state.clear()
        await self.render_code(chat_id, call.account_id, call.page, True)

    async def _cancel_login(self, chat_id: int, call: AccountCallback, state: FSMContext) -> None:
        await state.clear()
        self.sessions.cancel_pending(call.account_id)
        await self.render_account(chat_id, call.account_id, call.page, True)

    async def _cancel(self, chat_id: int, state: FSMContext) -> None:
        """Leave a form; when it belonged to a login that waits for a code, cancel that login too."""
        data = await state.get_data()
        # Leaving the game picker or the goal prompt stops nothing.
        picking = await state.get_state() in (
            AccountForm.games.state, AccountForm.goal.state, AccountForm.skips.state)
        await state.clear()
        page = self._page(data.get("page"))
        account_id = None
        if data.get("account_id") and not picking:
            account_id = self.sessions.cancel_pending(data["account_id"])
        if account_id:
            await self.render_account(chat_id, account_id, page, True)
        else:
            await self.render_home(chat_id, page, True)

    async def _account_is_busy(self, chat_id: int, account_id: int, page: int) -> bool:
        """Login, password, Guard and deletion need a stopped account: say so instead of doing nothing."""
        if not self.sessions.has_live_session(account_id):
            return False
        await self._render_edit_menu(chat_id, account_id, page, t("bot.edit.stop_first"))
        return True

    async def clear_field(self, chat_id: int, account_id: int, page: int, field: str, state: FSMContext) -> None:
        if field not in LIVE_FIELDS and await self._account_is_busy(chat_id, account_id, page):
            return
        if self.database.get_account(account_id):
            self.sessions.update_live(self.database.update_account(account_id, field, ""))
        await self.show_edit_menu(chat_id, account_id, page, state)

    async def switch_language(self, chat_id: int) -> None:
        new_language = other_language()
        self.database.set_settings({LANGUAGE_SETTING: new_language})
        set_language(new_language)
        try:
            await set_bot_commands(self.bot)
        except TelegramAPIError as error:
            logger.warning(t("bot.log.language_commands_failed", error=type(error).__name__))
        await self.render_home(chat_id, 0, True)

    async def render_home(self, chat_id: int, page: int, start_refresh: bool) -> None:
        _, total = self.database.list_accounts(0, PAGE_SIZE)
        max_page = max(0, (total - 1) // PAGE_SIZE)
        page = min(max(0, page), max_page)
        accounts, total = self.database.list_accounts(page, PAGE_SIZE)
        rows = []
        has_live = False
        for account in accounts:
            stats = self.database.get_account_stats(account.id)
            snapshot = self.sessions.get_snapshot(account.id)
            has_live = has_live or snapshot.status in LIVE_STATUSES
            rows.append((account, stats, snapshot))

        await self.ui.show_for_chat(
            chat_id,
            dashboard_text(rows, total, self.sessions.active_count(), self.database.total_boost_seconds()),
            dashboard_keyboard(accounts, page, total),
        )
        if start_refresh and has_live:
            self.ui.start_live_refresh(
                chat_id,
                lambda: self.render_home(chat_id, page, False),
            )
        elif not has_live:
            self.ui.stop_live_refresh(chat_id)

    async def render_account(
        self, chat_id: int, account_id: int, page: int, start_refresh: bool, detailed: bool = False
    ) -> None:
        account = self.database.get_account(account_id)
        if account is None:
            await self.render_home(chat_id, page, True)
            return

        names = await self.game_names.get_names(account.games)
        if not self.ui.is_current_screen(chat_id):
            return
        stats = self.database.get_account_stats(account.id)
        snapshot = self.sessions.get_snapshot(account.id)
        hours = self.database.game_hours(account.id) if detailed else {}
        if hours:
            names = {**await self.game_names.get_names(list(hours)), **names}
            if not self.ui.is_current_screen(chat_id):
                return
        goals = [(game, names.get(game, str(game))) for game in account.games] if detailed else []
        await self.ui.show_for_chat(
            chat_id,
            account_text(account, stats, snapshot, detailed=detailed, game_names=names, hours=hours),
            account_keyboard(account.id, snapshot, page, bool(account.shared_secret), goals,
                             self._autopilot(account)),
        )
        if start_refresh and snapshot.status in LIVE_STATUSES:
            self.ui.start_live_refresh(
                chat_id,
                lambda: self.render_account(chat_id, account.id, page, False, detailed),
            )
        elif snapshot.status not in LIVE_STATUSES:
            self.ui.stop_live_refresh(chat_id)

    async def render_code(
        self, chat_id: int, account_id: int, page: int, start_refresh: bool, opened_at: Optional[float] = None
    ) -> None:
        """The current Guard code for the owner; refreshes itself for a few minutes, then hides the code."""
        account = self.database.get_account(account_id)
        if account is None or not account.shared_secret:
            await self.render_account(chat_id, account_id, page, True)
            return

        opened_at = time.monotonic() if opened_at is None else opened_at
        expired = time.monotonic() - opened_at >= CODE_VIEW_SECONDS
        code, seconds_left = None, 0
        if not expired:
            # Steam's clock is fetched over the network at most once an hour; keep that off the event loop.
            moment = await asyncio.to_thread(steam_clock.now)
            if not self.ui.is_current_screen(chat_id):
                return
            code = generate_code(account.shared_secret, moment)
            seconds_left = code_seconds_left(moment)
        await self.ui.show_for_chat(
            chat_id,
            code_text(account.title, code, seconds_left),
            code_keyboard(account_id, page, expired),
        )
        if expired:
            self.ui.stop_live_refresh(chat_id)
        elif start_refresh:
            self.ui.start_live_refresh(
                chat_id,
                lambda: self.render_code(chat_id, account_id, page, False, opened_at),
                interval=CODE_REFRESH_SECONDS,
            )

    async def _form(self, chat_id: int, key: str, note: str = "") -> None:
        text = t(key) + ("\n<blockquote>{0}</blockquote>".format(note) if note else "")
        await self.ui.show_for_chat(chat_id, text, form_keyboard())

    async def begin_add(self, chat_id: int, state: FSMContext) -> None:
        self.ui.stop_live_refresh(chat_id)
        await state.clear()
        await state.set_state(AccountForm.add_username)
        await state.update_data(page=0)
        await self._form(chat_id, "bot.add.username")

    async def add_username(self, message: Message, state: FSMContext) -> None:
        username = (message.text or "").strip()
        await self._delete_input(message)
        if not username or len(username) > 128:
            await self._form(self._chat_id(message), "bot.add.username", t("bot.add.username_invalid"))
            return
        await state.update_data(username=username)
        await state.set_state(AccountForm.add_password)
        await self._form(self._chat_id(message), "bot.add.password")

    async def add_password(self, message: Message, state: FSMContext) -> None:
        password = message.text or ""
        await self._delete_input(message)
        if not password or len(password) > 512:
            await self._form(self._chat_id(message), "bot.add.password", t("bot.add.password_invalid"))
            return
        await state.update_data(password=password, games=[], account_id=0)
        await state.set_state(AccountForm.games)
        await self._render_games(self._chat_id(message), 0, 0, state)

    # ------------------------------------------------------------ game picker

    async def _games_of(self, account_id: int, state: FSMContext):
        """(title, games) of a saved account, or of the draft being added (id 0); None when gone."""
        if account_id:
            account = self.database.get_account(account_id)
            return (account.title, list(account.games)) if account else None
        data = await state.get_data()
        if "password" not in data:
            return None
        return str(data["username"]), list(data.get("games") or [])

    async def _render_games(self, chat_id: int, account_id: int, page: int, state: FSMContext,
                            found: Optional[list] = None, note: str = "") -> None:
        current = await self._games_of(account_id, state)
        if current is None:
            await state.clear()
            await self.render_home(chat_id, page, True)
            return
        title, games = current
        names = await self.game_names.get_names(games)
        if not self.ui.is_current_screen(chat_id):
            return
        priority, percent = await self._priority_of(account_id, state)
        if priority not in games:
            priority = 0
        await self.ui.show_for_chat(
            chat_id,
            games_text(title, games, names, MAX_GAMES, note, draft=not account_id,
                       priority=priority, percent=percent),
            games_keyboard(account_id, page, games, names, found or [], priority, percent),
        )

    async def open_games(self, chat_id: int, account_id: int, page: int, state: FSMContext) -> None:
        self.ui.stop_live_refresh(chat_id)
        await state.clear()
        await state.set_state(AccountForm.games)
        await state.update_data(account_id=account_id, page=page)
        await self._render_games(chat_id, account_id, page, state)

    async def _save_games(self, account_id: int, games: list, state: FSMContext) -> None:
        if not account_id:
            await state.update_data(games=games)
            return
        # A running account picks the new list up at once, without a new login.
        self.sessions.update_live(self.database.update_account(account_id, "games", games))

    async def _add_games(self, account_id: int, app_ids: list, state: FSMContext) -> str:
        """Append to the list; returns the note to show."""
        current = await self._games_of(account_id, state)
        if current is None:
            return ""
        games = current[1]
        merged = list(dict.fromkeys(games + app_ids))
        if len(merged) > MAX_GAMES:
            return t("bot.games.limit", max=MAX_GAMES)
        if merged != games:
            await self._save_games(account_id, merged, state)
        return t("bot.games.added", count=len(merged) - len(games))

    async def change_game(self, chat_id: int, call: AccountCallback, state: FSMContext, add: bool) -> None:
        current = await self._games_of(call.account_id, state)
        if current is None or not call.arg.isdigit():
            await self.render_home(chat_id, call.page, True)
            return
        # The bot may have restarted since the screen was drawn: typed text must still reach the picker.
        await state.set_state(AccountForm.games)
        await state.update_data(account_id=call.account_id, page=call.page)
        app_id, games, note = int(call.arg), current[1], ""
        if add:
            note = await self._add_games(call.account_id, [app_id], state)
        elif call.account_id and games == [app_id]:
            note = t("bot.games.last")
        else:
            await self._save_games(call.account_id, [game for game in games if game != app_id], state)
        await self._render_games(chat_id, call.account_id, call.page, state, note=note)

    async def _priority_of(self, account_id: int, state: FSMContext):
        if account_id:
            account = self.database.get_account(account_id)
            return (account.priority_game, account.others_percent) if account else (0, 50)
        data = await state.get_data()
        return int(data.get("priority") or 0), int(data.get("percent", 50))

    async def set_priority(self, chat_id: int, call: AccountCallback, state: FSMContext) -> None:
        current = await self._games_of(call.account_id, state)
        if current is None or not call.arg.isdigit():
            await self.render_home(chat_id, call.page, True)
            return
        await state.set_state(AccountForm.games)
        await state.update_data(account_id=call.account_id, page=call.page)
        priority, percent = await self._priority_of(call.account_id, state)
        if call.action == "gshare":
            percent = min(100, int(call.arg))
        else:  # tapping the starred game again removes the priority
            priority = 0 if priority == int(call.arg) else int(call.arg)
        if call.account_id:
            self.database.set_priority(call.account_id, priority, percent)
            self.sessions.update_live(self.database.get_account(call.account_id))
        else:
            await state.update_data(priority=priority, percent=percent)
        await self._render_games(chat_id, call.account_id, call.page, state)

    async def toggle_online(self, chat_id: int, call: AccountCallback, state: FSMContext) -> None:
        account = self.database.get_account(call.account_id)
        if account is not None:
            self.database.set_online(account.id, not account.online)
            self.sessions.update_live(self.database.get_account(account.id))
        await self._render_edit_menu(chat_id, call.account_id, call.page)

    @staticmethod
    def _autopilot(account: Account) -> bool:
        return account.farm_cards and all(getattr(account, name) for name in AUTOPILOT_BONUSES)

    async def toggle_autopilot(self, chat_id: int, call: AccountCallback, state: FSMContext) -> None:
        account = self.database.get_account(call.account_id)
        if account is not None:
            self.sessions.set_autopilot(account.id, not self._autopilot(account))
        await self.render_account(chat_id, call.account_id, call.page, True)

    async def renew_login(self, chat_id: int, call: AccountCallback, state: FSMContext) -> None:
        self.sessions.renew_login(call.account_id)
        await self.render_account(chat_id, call.account_id, call.page, True)

    async def open_farm(self, chat_id: int, call: AccountCallback, state: FSMContext) -> None:
        await state.clear()
        await self.render_farm(chat_id, call.account_id, call.page, True)

    async def toggle_cards(self, chat_id: int, call: AccountCallback, state: FSMContext) -> None:
        account = self.database.get_account(call.account_id)
        if account is not None:
            self.sessions.set_farm_cards(account.id, not account.farm_cards)
        await self.render_farm(chat_id, call.account_id, call.page, True)

    async def render_farm(self, chat_id: int, account_id: int, page: int, start_refresh: bool) -> None:
        account = self.database.get_account(account_id)
        if account is None:
            await self.render_home(chat_id, page, True)
            return
        snapshot = self.sessions.get_snapshot(account.id)
        await self.ui.show_for_chat(chat_id, farm_text(account, snapshot), farm_keyboard(account, page))
        self._refresh_while(chat_id, start_refresh, snapshot.status in LIVE_STATUSES,
                            lambda: self.render_farm(chat_id, account_id, page, False))

    def _refresh_while(self, chat_id: int, start: bool, live: bool, render) -> None:
        if start and live:
            self.ui.start_live_refresh(chat_id, render)
        elif not live:
            self.ui.stop_live_refresh(chat_id)

    async def run_check(self, chat_id: int, call: AccountCallback, state: FSMContext) -> None:
        await state.clear()
        self.sessions.start_check(call.account_id)
        await self.render_check(chat_id, call.account_id, call.page, True)

    async def render_check(self, chat_id: int, account_id: int, page: int, start_refresh: bool) -> None:
        account = self.database.get_account(account_id)
        if account is None:
            await self.render_home(chat_id, page, True)
            return
        snapshot = self.sessions.get_snapshot(account.id)
        worked, detail = (snapshot.check or {}).get("achievements", (False, ""))
        names = await self.game_names.get_names([detail[0]]) if worked else {}
        if not self.ui.is_current_screen(chat_id):
            return
        await self.ui.show_for_chat(
            chat_id,
            check_text(account, snapshot, self.database.encrypted, self.sessions.login_is_saved(account.id), names),
            check_keyboard(account.id, page, snapshot.check_done or snapshot.check is None))
        self._refresh_while(chat_id, start_refresh, snapshot.check is not None and not snapshot.check_done,
                            lambda: self.render_check(chat_id, account_id, page, False))

    async def _achievements_screen(self, chat_id: int, call: AccountCallback, state: FSMContext) -> None:
        await state.clear()
        note = ""
        account = self.database.get_account(call.account_id)
        if account is not None and call.action == "achspeed" and call.arg in ("0", "1", "2"):
            self.sessions.update_live(self.database.set_option(account.id, "achievement_speed", int(call.arg)))
        elif account is not None and (call.action in ("achgo", "achlist")
                                      or (call.action == "achone" and call.arg.isdigit())):
            app_ids = {"achone": [int(call.arg)] if call.arg else None,
                       "achlist": list(account.games)}.get(call.action)
            if app_ids == []:
                note = t("bot.account.no_games")  # an empty list must not turn into "all games"
            elif app_ids and set(app_ids) <= set(account.achievement_skip):
                note = t("bot.ach.skipped")
            elif not self.sessions.start_achievements(call.account_id, app_ids):
                note = t("bot.ach.busy")
        elif call.action == "achstop":
            self.sessions.stop_achievements(call.account_id)
        await self.render_achievements(chat_id, call.account_id, call.page, True,
                                       confirm=call.action == "achall", note=note)

    async def render_achievements(self, chat_id: int, account_id: int, page: int, start_refresh: bool,
                                  confirm: bool = False, note: str = "") -> None:
        account = self.database.get_account(account_id)
        if account is None:
            await self.render_home(chat_id, page, True)
            return
        names = await self.game_names.get_names(account.games)
        if not self.ui.is_current_screen(chat_id):
            return
        snapshot = self.sessions.get_snapshot(account.id)
        if confirm and not note:
            note = t("bot.ach.confirm")
        await self.ui.show_for_chat(
            chat_id,
            achievements_text(account.title, snapshot, note, account.achievement_speed, len(account.achievement_skip)),
            achievements_keyboard(account.id, page, snapshot,
                                  [(game, names.get(game, str(game))) for game in account.games], confirm,
                                  account.achievement_speed),
        )
        if start_refresh and snapshot.achievements:
            self.ui.start_live_refresh(
                chat_id, lambda: self.render_achievements(chat_id, account_id, page, False))
        elif not snapshot.achievements:
            self.ui.stop_live_refresh(chat_id)

    # ------------------------------------------- games without achievements

    async def _render_skips(self, chat_id: int, account_id: int, page: int, found: Optional[list] = None,
                            note: str = "") -> None:
        account = self.database.get_account(account_id)
        if account is None:
            await self.render_home(chat_id, page, True)
            return
        games = list(account.achievement_skip)
        names = await self.game_names.get_names(games)
        if self.ui.is_current_screen(chat_id):
            await self.ui.show_for_chat(chat_id, skips_text(account.title, games, names, note),
                                        skips_keyboard(account.id, page, games, names, found or []))

    def _set_skips(self, account_id: int, add: list, remove: Optional[int] = None) -> str:
        """Returns the note to show."""
        account = self.database.get_account(account_id)
        if account is None:
            return ""
        games = [game for game in dict.fromkeys(list(account.achievement_skip) + add) if game != remove]
        if len(games) > MAX_SKIPS:
            return t("bot.skip.limit", max=MAX_SKIPS)
        self.sessions.update_live(self.database.set_option(account_id, "achievement_skip", games))
        return ""

    async def change_skips(self, chat_id: int, call: AccountCallback, state: FSMContext) -> None:
        await state.clear()
        await state.set_state(AccountForm.skips)
        await state.update_data(account_id=call.account_id, page=call.page)
        note = ""
        if call.arg.isdigit():
            app_id = int(call.arg)
            note = self._set_skips(call.account_id, [app_id] if call.action == "skipadd" else [],
                                   app_id if call.action == "skipdel" else None)
        await self._render_skips(chat_id, call.account_id, call.page, note=note)

    async def skips_input(self, message: Message, state: FSMContext) -> None:
        text = (message.text or "").strip()
        await self._delete_input(message)
        data = await state.get_data()
        account_id, page = int(data.get("account_id") or 0), self._page(data.get("page"))
        app_ids, found, note = await self._find_games(text)
        if app_ids:
            note = self._set_skips(account_id, app_ids)
        await self._render_skips(self._chat_id(message), account_id, page, found, note)

    async def change_bonus(self, chat_id: int, call: AccountCallback, state: FSMContext) -> None:
        await state.clear()
        account = self.database.get_account(call.account_id)
        if account is None:
            await self.render_home(chat_id, call.page, True)
            return
        if call.action == "bonus" and call.arg in BONUSES:
            self.sessions.set_bonus(account.id, call.arg, not getattr(account, call.arg))
            account = self.database.get_account(account.id)
        await self.ui.show_for_chat(chat_id, bonuses_text(account, self.sessions.get_snapshot(account.id).bonus_failed),
                                    bonuses_keyboard(account, call.page))

    async def ask_goal(self, chat_id: int, call: AccountCallback, state: FSMContext) -> None:
        account = self.database.get_account(call.account_id)
        if account is None or not call.arg.isdigit() or int(call.arg) not in account.games:
            await self.render_home(chat_id, call.page, True)
            return
        self.ui.stop_live_refresh(chat_id)
        await state.clear()
        await state.set_state(AccountForm.goal)
        await state.update_data(account_id=account.id, app_id=int(call.arg), page=call.page)
        await self._render_goal_prompt(chat_id, int(call.arg))

    async def _render_goal_prompt(self, chat_id: int, app_id: int, note: str = "") -> None:
        names = await self.game_names.get_names([app_id])
        text = t("bot.goal.prompt", name=html.escape(names.get(app_id, "App {0}".format(app_id))))
        if note:
            text += "\n<blockquote>{0}</blockquote>".format(note)
        await self.ui.show_for_chat(chat_id, text, form_keyboard())

    async def goal_input(self, message: Message, state: FSMContext) -> None:
        text = (message.text or "").strip().replace(",", ".")
        await self._delete_input(message)
        data = await state.get_data()
        chat_id = self._chat_id(message)
        try:
            hours = float(text)
            if not 0 <= hours <= 100000:
                raise ValueError
        except ValueError:
            await self._render_goal_prompt(chat_id, int(data["app_id"]), t("bot.goal.invalid"))
            return
        account_id = int(data["account_id"])
        if self.database.get_account(account_id):
            self.database.set_goal(account_id, int(data["app_id"]), hours * 3600)
        await state.clear()
        await self.render_account(chat_id, account_id, self._page(data.get("page")), True, detailed=True)

    async def games_input(self, message: Message, state: FSMContext) -> None:
        text = (message.text or "").strip()
        await self._delete_input(message)
        chat_id = self._chat_id(message)
        data = await state.get_data()
        account_id, page = int(data.get("account_id") or 0), self._page(data.get("page"))
        app_ids, found, note = await self._find_games(text)
        if app_ids:
            note = await self._add_games(account_id, app_ids, state)
        if self.ui.is_current_screen(chat_id):
            await self._render_games(chat_id, account_id, page, state, found, note)

    async def _find_games(self, text: str):
        """(App IDs given outright, search results, note) for a typed name, link or list of IDs."""
        found, note = [], ""
        app_ids = [int(value) for value in STORE_LINK.findall(text)]
        if not app_ids and ID_LIST.fullmatch(text):
            app_ids = [int(value) for value in re.findall(r"\d+", text) if 0 < int(value) < 2 ** 31]
        if not app_ids and len(text) >= 2:
            found = await self.game_names.search(text[:64])
            if found is None:
                note, found = t("bot.games.search_failed"), []
            elif not found:
                note = t("bot.games.not_found", query=html.escape(text[:64]))
            else:
                note = t("bot.games.found")
        return app_ids, found, note

    async def finish_games(self, chat_id: int, call: AccountCallback, state: FSMContext) -> None:
        if not call.account_id:
            data = await state.get_data()
            if "password" not in data:
                await self.render_home(chat_id, call.page, True)
                return
            if not data.get("games"):
                await self._render_games(chat_id, 0, 0, state, note=t("bot.games.empty"))
                return
            try:
                account = self.database.create_account(
                    self._free_title(str(data["username"])), str(data["username"]), str(data["password"]),
                    data["games"])
            except StorageError as error:
                await self._render_games(chat_id, 0, 0, state, note=html.escape(str(error)))
                return
            self.database.set_priority(account.id, int(data.get("priority") or 0), int(data.get("percent", 50)))
            self.sessions.set_autopilot(account.id, True)
            await self.start_account(chat_id, account.id, call.page, state)  # nothing else to press
            return
        await state.clear()
        await self.render_account(chat_id, call.account_id, call.page, True)

    def _free_title(self, username: str) -> str:
        """The login as the account's name, numbered when taken; it can be renamed later."""
        taken, page = set(), 0
        while True:
            accounts, total = self.database.list_accounts(page, 20)
            taken.update(account.title.casefold() for account in accounts)
            page += 1
            if page * 20 >= total:
                break
        title, number = username.strip()[:48], 1
        while title.casefold() in taken:
            number += 1
            title = "{0} {1}".format(username.strip()[:44], number)
        return title

    async def begin_import(self, chat_id: int, state: FSMContext) -> None:
        self.ui.stop_live_refresh(chat_id)
        await state.clear()
        if not self.database.list_accounts(0, 1)[1]:
            await self.render_home(chat_id, 0, True)
            return
        await state.set_state(AccountForm.import_mafiles)
        await state.update_data(page=0, import_lines=[])
        await self._render_import(chat_id, [])

    async def _render_import(self, chat_id: int, lines: list, hint: str = "") -> None:
        text = t("bot.import.text")
        if lines:
            text += "\n\n" + t("bot.import.results_header") + "\n" + "\n".join(lines)
        if hint:
            text += "\n\n" + hint
        await self.ui.show_for_chat(chat_id, text, import_keyboard())

    async def _import_one(self, message: Message) -> list:
        try:
            mafile = parse_mafile(await self._download_text(message))
        except GuardSecretError as error:
            name = html.escape((message.document.file_name or t("bot.import.file_default"))[:40])
            return [t("bot.import.unreadable", name=name, error=html.escape(str(error)))]
        accounts = self.database.find_accounts_by_username(mafile.account_name)
        if not accounts:
            return [t("bot.import.no_account", username=html.escape(mafile.account_name[:64]))]
        results = []
        for account in accounts:
            try:
                self.database.update_account(account.id, "shared_secret", mafile.shared_secret)
            except (ValueError, StorageError) as error:
                results.append("⚠️ {0}: {1}".format(html.escape(account.title), html.escape(str(error))))
            else:
                results.append("✅ {0}".format(html.escape(account.title)))
        return results

    async def import_mafiles(self, message: Message, state: FSMContext) -> None:
        await self._delete_input(message)
        chat_id = self._chat_id(message)
        # Albums arrive as separate messages; serialize them so the result list stays complete.
        async with self._import_lock:
            if await state.get_state() != AccountForm.import_mafiles.state:
                return
            data = await state.get_data()
            lines = list(data.get("import_lines") or [])
            hint = ""
            if message.document is None:
                hint = t("bot.import.document_required")
            else:
                lines.extend(await self._import_one(message))
                lines = lines[-MAX_IMPORT_LINES:]
                await state.update_data(import_lines=lines)
            await self._render_import(chat_id, lines, hint)

    async def show_edit_menu(self, chat_id: int, account_id: int, page: int, state: FSMContext) -> None:
        await state.clear()
        await self._render_edit_menu(chat_id, account_id, page)

    async def _render_edit_menu(self, chat_id: int, account_id: int, page: int, note: str = "") -> None:
        account = self.database.get_account(account_id)
        if account is None:
            await self.render_home(chat_id, page, True)
            return
        self.ui.stop_live_refresh(chat_id)
        text = t(
            "bot.edit.menu",
            title=html.escape(account.title),
            guard=t("bot.guard.mode.auto_saved" if account.shared_secret else "bot.guard.mode.manual"),
        )
        if note:
            text += "\n<blockquote>{0}</blockquote>".format(note)
        await self.ui.show_for_chat(
            chat_id,
            text,
            edit_keyboard(account_id, page, bool(account.custom_game_name), bool(account.shared_secret),
                          account.online),
        )

    async def begin_edit_field(
        self, chat_id: int, account_id: int, field: str, page: int, state: FSMContext
    ) -> None:
        account = self.database.get_account(account_id)
        prompt_fields = ("title", "username", "password", "shared_secret", "custom_game_name")
        if account is None or field not in prompt_fields:
            await self.render_home(chat_id, page, True)
            return
        if field not in LIVE_FIELDS and await self._account_is_busy(chat_id, account_id, page):
            return
        await state.clear()
        await state.set_state(AccountForm.edit_value)
        await state.update_data(account_id=account_id, field=field, page=page)
        await self.ui.show_for_chat(
            chat_id,
            t("bot.edit.field", title=html.escape(account.title), prompt=t("bot.edit.prompt." + field)),
            form_keyboard(),
        )

    async def edit_value(self, message: Message, state: FSMContext) -> None:
        value = message.text or ""
        await self._delete_input(message)
        data = await state.get_data()
        try:
            account_id = int(data["account_id"])
            field = str(data["field"])
            page = self._page(data.get("page"))
            if field not in LIVE_FIELDS and self.sessions.has_live_session(account_id):
                await state.clear()
                await self.render_account(self._chat_id(message), account_id, page, True)
                return
            if field == "custom_game_name" and not str(value).strip():
                raise StorageError(t("bot.error.custom_game_empty"))
            if field == "shared_secret":
                text = await self._download_text(message) if message.document else value
                account = self.database.get_account(account_id)
                value = resolve_shared_secret(text, account.username if account else None)
            self.sessions.update_live(self.database.update_account(account_id, field, value))
            if field in ("password", "username"):
                self.sessions.forget_account(account_id)
        except (KeyError, ValueError, StorageError) as error:
            await self.ui.show_for_chat(
                self._chat_id(message),
                t("bot.edit.error", error=html.escape(str(error))),
                form_keyboard(),
            )
            return

        await state.clear()
        await self.render_account(self._chat_id(message), account_id, page, True)

    async def start_account(self, chat_id: int, account_id: int, page: int, state: FSMContext) -> None:
        account = self.database.get_account(account_id)
        if account is None:
            await self.render_home(chat_id, 0, True)
            return
        await state.clear()
        self.sessions.start(account)
        await self.render_account(chat_id, account_id, page, True)
        await self._wait_for_login(chat_id, account_id, page, state)

    async def _wait_for_login(self, chat_id: int, account_id: int, page: int, state: FSMContext) -> None:
        for _ in range(12):
            if not self.ui.is_current_screen(chat_id):
                return
            snapshot = self.sessions.get_snapshot(account_id)
            if snapshot.status != SessionStatus.CONNECTING:
                break
            await asyncio.sleep(0.5)

        if not self.ui.is_current_screen(chat_id):
            return
        snapshot = self.sessions.get_snapshot(account_id)
        if snapshot.status in (SessionStatus.AWAITING_GUARD, SessionStatus.AWAITING_EMAIL):
            await state.set_state(GuardCode.waiting)
            await state.update_data(account_id=account_id, page=page)
        else:
            await state.clear()
        await self.render_account(chat_id, account_id, page, True)

    async def prompt_guard(self, chat_id: int, account_id: int, page: int, state: FSMContext) -> None:
        snapshot = self.sessions.get_snapshot(account_id)
        if snapshot.status in (SessionStatus.AWAITING_GUARD, SessionStatus.AWAITING_EMAIL):
            await state.set_state(GuardCode.waiting)
            await state.update_data(account_id=account_id, page=page)
        else:
            await state.clear()
        await self.render_account(chat_id, account_id, page, True)

    async def guard_code(self, message: Message, state: FSMContext) -> None:
        code = (message.text or "").strip()
        await self._delete_input(message)
        data = await state.get_data()
        if not code:
            await self.ui.show_for_chat(
                self._chat_id(message), t("bot.guard.empty"), form_keyboard()
            )
            return

        snapshot = self.sessions.submit_guard_code(code, data.get("account_id"))
        if snapshot is None:
            await state.clear()
            if data.get("account_id"):
                await self.render_account(self._chat_id(message), int(data["account_id"]), self._page(data.get("page")), True)
            else:
                await self.render_home(self._chat_id(message), self._page(data.get("page")), True)
            return

        await self.ui.show_for_chat(
            self._chat_id(message),
            t("bot.guard.checking"),
            form_keyboard(),
        )
        await self._wait_for_login(self._chat_id(message), snapshot.account_id, self._page(data.get("page")), state)

    async def stop_account(self, chat_id: int, account_id: int, page: int) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self.sessions.stop, account_id)
        await self.render_account(chat_id, account_id, page, True)

    async def confirm_delete(self, chat_id: int, account_id: int, page: int) -> None:
        account = self.database.get_account(account_id)
        if account is None:
            await self.render_home(chat_id, page, True)
            return
        if await self._account_is_busy(chat_id, account_id, page):
            return
        self.ui.stop_live_refresh(chat_id)
        text = t("bot.delete.confirm", title=html.escape(account.title))
        await self.ui.show_for_chat(chat_id, text, delete_keyboard(account_id, page))

    async def delete_account(self, chat_id: int, account_id: int, page: int, state: FSMContext) -> None:
        if await self._account_is_busy(chat_id, account_id, page):
            return
        self.database.delete_account(account_id)
        self.sessions.forget_account(account_id)
        await state.clear()
        await self.render_home(chat_id, page, True)
