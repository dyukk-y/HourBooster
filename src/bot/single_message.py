"""The one persistent bot message per chat: edits it in place and keeps its live refresh tasks."""

import asyncio
import logging
import time
from contextvars import ContextVar
from typing import Awaitable, Callable, Dict, Optional

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError,
    TelegramRetryAfter, TelegramServerError,
)
from aiogram.types import InlineKeyboardMarkup, Message

from ..i18n import t
from ..storage import Database
from .rich import to_plain, to_rich

logger = logging.getLogger(__name__)

# Telegram blocks edits for hours when one message is edited all day long, so an open screen that
# nobody touches is refreshed less and less often: (up to this many seconds after opening, interval).
REFRESH_STEPS = ((60, 5), (600, 30))
REFRESH_IDLE = 600


class SingleMessageUI:
    """Keeps a single persistent bot message per chat and refreshes it in place."""

    def __init__(self, bot: Bot, database: Database) -> None:
        self._bot = bot
        self._database = database
        self._refresh_tasks: Dict[int, asyncio.Task] = {}
        self._screen_versions: Dict[int, int] = {}
        self._screen_context = ContextVar("screen_context", default=None)
        self._message_locks: Dict[int, asyncio.Lock] = {}
        self._shown: Dict[int, tuple] = {}  # chat -> (message ID, text, keyboard) as last sent
        self._edits_blocked: Dict[int, float] = {}  # chat -> monotonic time when edits are allowed again
        self._sends_blocked: Dict[int, float] = {}

    async def navigation_middleware(self, handler, event, data):
        message = getattr(event, "message", None) or event
        if not hasattr(message, "chat") or getattr(event, "data", None) == "noop":
            return await handler(event, data)
        chat_id = int(message.chat.id)
        version = self._screen_versions.get(chat_id, 0) + 1
        self._screen_versions[chat_id] = version
        context = self._screen_context.set((chat_id, version))
        self.stop_live_refresh(chat_id)
        try:
            return await handler(event, data)
        finally:
            self._screen_context.reset(context)

    def is_current_screen(self, chat_id: int) -> bool:
        context = self._screen_context.get()
        return context is None or context == (int(chat_id), self._screen_versions.get(int(chat_id), 0))

    async def show_for_chat(
        self, chat_id: int, text: str, keyboard: InlineKeyboardMarkup
    ) -> None:
        background = self._refresh_tasks.get(int(chat_id)) is asyncio.current_task()
        async with self._message_locks.setdefault(int(chat_id), asyncio.Lock()):
            if not self.is_current_screen(chat_id):
                return
            # Finish an in-flight Telegram edit before allowing the next screen
            # to send its edit, even if its refresh task was just cancelled.
            update = asyncio.create_task(self._show_for_chat(chat_id, text, keyboard, background))
            try:
                await asyncio.shield(update)
            except asyncio.CancelledError:
                try:
                    await update
                finally:
                    raise

    async def _show_for_chat(
        self, chat_id: int, text: str, keyboard: InlineKeyboardMarkup, background: bool = False
    ) -> None:
        message_id = self._database.get_control_message(chat_id)
        screen = (message_id, text, keyboard)
        if background and self._shown.get(chat_id) == screen:
            return
        blocked = time.monotonic() < self._edits_blocked.get(chat_id, float("-inf"))
        if blocked and background:
            return
        if message_id is not None and not blocked:
            try:
                await self._edit(chat_id, message_id, text, keyboard)
                self._shown[chat_id] = screen
                return
            except TelegramRetryAfter as error:
                self._edits_blocked[chat_id] = time.monotonic() + error.retry_after
                logger.warning(t("bot.log.edits_blocked", seconds=error.retry_after))
                if background:
                    return
                blocked = True
            except TelegramBadRequest as error:
                if "message is not modified" in str(error).lower():
                    return
                logger.info(t("bot.log.control_message_unavailable", message_id=message_id, error=error))
            except TelegramForbiddenError:
                raise

        if not self.is_current_screen(chat_id):
            return
        if time.monotonic() < self._sends_blocked.get(chat_id, float("-inf")):
            return
        try:
            message = await self._send(chat_id, text, keyboard)
        except TelegramRetryAfter as error:
            self._sends_blocked[chat_id] = time.monotonic() + error.retry_after
            logger.warning(t("bot.log.sends_blocked", seconds=error.retry_after))
            return
        self._database.set_control_message(chat_id, message.message_id)
        self._shown[chat_id] = (message.message_id, text, keyboard)
        if blocked and message_id is not None:  # the new message replaces the one that cannot be edited
            try:
                await self._bot.delete_message(chat_id=chat_id, message_id=message_id)
            except TelegramAPIError:
                pass

    async def _send(self, chat_id: int, text: str, keyboard: InlineKeyboardMarkup) -> Message:
        try:
            return await self._bot.send_rich_message(
                chat_id=chat_id, rich_message=to_rich(text), reply_markup=keyboard)
        except TelegramBadRequest as error:
            logger.info("Rich message refused, sending plain text: %s", error)
            return await self._bot.send_message(
                chat_id=chat_id, text=to_plain(text), reply_markup=keyboard, parse_mode="HTML")

    async def _edit(self, chat_id: int, message_id: int, text: str, keyboard: InlineKeyboardMarkup) -> None:
        try:
            await self._bot.edit_message_text(
                chat_id=chat_id, message_id=message_id, rich_message=to_rich(text), reply_markup=keyboard)
        except TelegramBadRequest as error:
            if "message is not modified" in str(error).lower():
                raise
            logger.info("Rich edit refused, trying plain text: %s", error)
            await self._bot.edit_message_text(
                chat_id=chat_id, message_id=message_id, text=to_plain(text), reply_markup=keyboard,
                parse_mode="HTML")

    def start_live_refresh(
        self, chat_id: int, renderer: Callable[[], Awaitable[None]], interval: Optional[int] = None
    ) -> None:
        """Refresh the screen by REFRESH_STEPS, or every ``interval`` seconds for a screen that ends by itself."""
        if not self.is_current_screen(chat_id):
            return
        self.stop_live_refresh(chat_id)
        self._refresh_tasks[int(chat_id)] = asyncio.create_task(
            self._refresh_loop(int(chat_id), renderer, interval)
        )

    def stop_live_refresh(self, chat_id: int) -> None:
        if not self.is_current_screen(chat_id):
            return
        task = self._refresh_tasks.pop(int(chat_id), None)
        if task and task is not asyncio.current_task():
            task.cancel()

    async def _refresh_loop(
        self, chat_id: int, renderer: Callable[[], Awaitable[None]], fixed: Optional[int]
    ) -> None:
        opened_at = time.monotonic()

        def pace() -> int:
            open_for = time.monotonic() - opened_at
            return fixed or next((step for limit, step in REFRESH_STEPS if open_for < limit), REFRESH_IDLE)

        failures = 0
        delay = pace()
        try:
            while True:
                await asyncio.sleep(delay)
                if (not self.is_current_screen(chat_id)
                        or self._refresh_tasks.get(chat_id) is not asyncio.current_task()):
                    return
                try:
                    await renderer()
                except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter) as error:
                    failures += 1
                    interval = pace()
                    if isinstance(error, TelegramRetryAfter):
                        delay = max(interval, error.retry_after)
                    else:
                        delay = min(60, max(2, interval) * 2 ** min(failures - 1, 5))
                    logger.warning(
                        t("bot.log.refresh_failed", chat_id=chat_id, error=type(error).__name__,
                          delay=delay, attempt=failures)
                    )
                    continue
                if failures:
                    logger.info(t("bot.log.refresh_restored", chat_id=chat_id, failures=failures))
                failures = 0
                delay = pace()
        except asyncio.CancelledError:
            raise
        except TelegramForbiddenError:
            logger.warning(t("bot.log.refresh_forbidden", chat_id=chat_id))
        except Exception:
            logger.exception(t("bot.log.live_refresh_failed", chat_id=chat_id))
        finally:
            if self._refresh_tasks.get(chat_id) is asyncio.current_task():
                self._refresh_tasks.pop(chat_id, None)
