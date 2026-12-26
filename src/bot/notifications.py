"""Messages to the owner: urgent ones at once, everything else in one quiet summary a day."""

import asyncio
import html
import logging
import queue
import time

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter, TelegramServerError

from ..i18n import t
from .rich import to_plain, to_rich

logger = logging.getLogger(__name__)


DIGEST_SECONDS = 24 * 3600
DIGEST_CHECK_SECONDS = 60.0


async def _deliver(bot, owner_id: int, text: str, label: object, silent: bool = False) -> None:
    delay = 2
    while True:
        try:
            # Do not change the control-message ID or navigate away from the open screen.
            try:
                await bot.send_rich_message(chat_id=owner_id, rich_message=to_rich(text), disable_notification=silent)
            except TelegramBadRequest:
                await bot.send_message(owner_id, to_plain(text), parse_mode="HTML", disable_notification=silent)
            return
        except TelegramRetryAfter as error:
            await asyncio.sleep(error.retry_after)
        except (TelegramNetworkError, TelegramServerError):
            logger.warning(t("bot.log.alert_waiting", account=label, delay=delay))
            await asyncio.sleep(delay)
            delay = min(60, delay * 2)
        except TelegramAPIError as error:
            logger.error(t("bot.log.alert_failed", account=label, error=type(error).__name__))
            return


def digest_text(events: list) -> str:
    text = "<h3>{0}</h3>\n".format(t("bot.digest.title"))
    for title in dict.fromkeys(title for _, title, _ in events):
        text += "<h4>{0}</h4>\n<ul>\n".format(html.escape(title))
        for message in dict.fromkeys(message for _, owner, message in events if owner == title):
            text += "<li>{0}</li>\n".format(html.escape(message))
        text += "</ul>\n"
    return text


async def send_digest(bot, owner_id: int, database) -> bool:
    """Send the collected news unless a summary went out less than a day ago."""
    if time.time() - float(database.get_setting("digest_at") or 0) < DIGEST_SECONDS:
        return False
    events = database.list_events()
    if not events:
        return False
    await _deliver(bot, owner_id, digest_text(events), "-", silent=True)
    database.delete_events(events[-1][0])
    database.set_settings({"digest_at": str(int(time.time()))})
    return True


async def send_session_alerts(bot, owner_id: int, alerts: queue.Queue, database) -> None:
    next_digest = time.monotonic() + DIGEST_CHECK_SECONDS
    while True:
        try:
            account_id, title, reason, kind = alerts.get_nowait()
        except queue.Empty:
            if time.monotonic() >= next_digest:
                next_digest = time.monotonic() + DIGEST_CHECK_SECONDS
                await send_digest(bot, owner_id, database)
            await asyncio.sleep(0.5)
            continue
        icon = "✅" if kind == "ok" else "⚠️"
        await _deliver(bot, owner_id, "<h3>{0} {1}</h3>\n{2}".format(icon, html.escape(title), html.escape(reason)),
                       account_id)
