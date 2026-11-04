"""The one persistent bot message per chat: edits it in place and keeps its live refresh tasks."""

import asyncio
import logging
from contextvars import ContextVar
from typing import Awaitable, Callable, Dict

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError,
    TelegramRetryAfter, TelegramServerError,
)
from aiogram.types import InlineKeyboardMarkup, Message

from ..i18n import t
from ..storage import Database

logger = logging.getLogger(__name__)


class SingleMessageUI:
    """Keeps a single persistent bot message per chat and refreshes it in place."""

    def __init__(self, bot: Bot, database: Database) -> None:
        self._bot = bot
        self._database = database
        self._refresh_tasks: Dict[int, asyncio.Task] = {}
        self._screen_versions: Dict[int, int] = {}
        self._screen_context = ContextVar("screen_context", default=None)
        self._message_locks: Dict[int, asyncio.Lock] = {}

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
        async with self._message_locks.setdefault(int(chat_id), asyncio.Lock()):
            if not self.is_current_screen(chat_id):
                return
            # Finish an in-flight Telegram edit before allowing the next screen
            # to send its edit, even if its refresh task was just cancelled.
            update = asyncio.create_task(self._show_for_chat(chat_id, text, keyboard))
            try:
                await asyncio.shield(update)
            except asyncio.CancelledError:
                try:
                    await update
                finally:
                    raise

    async def _show_for_chat(
        self, chat_id: int, text: str, keyboard: InlineKeyboardMarkup
    ) -> None:
        message_id = self._database.get_control_message(chat_id)
        if message_id is not None:
            try:
                await self._bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=text,
                    reply_markup=keyboard,
                    parse_mode="HTML",
                )
                return
            except TelegramBadRequest as error:
                if "message is not modified" in str(error).lower():
                    return
                logger.info(t("bot.log.control_message_unavailable", message_id=message_id, error=error))
            except TelegramForbiddenError:
                raise

        if not self.is_current_screen(chat_id):
            return
        message = await self._bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=keyboard,
            parse_mode="HTML",
        )
        self._database.set_control_message(chat_id, message.message_id)
        return

    async def adopt_and_show(
        self, message: Message, text: str, keyboard: InlineKeyboardMarkup
    ) -> None:
        self._database.set_control_message(message.chat.id, message.message_id)
        try:
            await message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
        except TelegramBadRequest as error:
            if "message is not modified" not in str(error).lower():
                raise

    def start_live_refresh(
        self, chat_id: int, renderer: Callable[[], Awaitable[None]], interval: int = 2
    ) -> None:
        if not self.is_current_screen(chat_id):
            return
        self.stop_live_refresh(chat_id)
        self._refresh_tasks[int(chat_id)] = asyncio.create_task(
            self._refresh_loop(int(chat_id), renderer, max(2, int(interval)))
        )

    def stop_live_refresh(self, chat_id: int) -> None:
        if not self.is_current_screen(chat_id):
            return
        task = self._refresh_tasks.pop(int(chat_id), None)
        if task and task is not asyncio.current_task():
            task.cancel()

    async def _refresh_loop(
        self, chat_id: int, renderer: Callable[[], Awaitable[None]], interval: int
    ) -> None:
        failures = 0
        delay = interval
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
                delay = interval
        except asyncio.CancelledError:
            raise
        except TelegramForbiddenError:
            logger.warning(t("bot.log.refresh_forbidden", chat_id=chat_id))
        except Exception:
            logger.exception(t("bot.log.live_refresh_failed", chat_id=chat_id))
        finally:
            if self._refresh_tasks.get(chat_id) is asyncio.current_task():
                self._refresh_tasks.pop(chat_id, None)
