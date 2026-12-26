"""Messages to the owner: urgent ones at once, everything else in one quiet summary a day."""

import asyncio
import html
import logging
import queue
import re
import time

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter, TelegramServerError

from ..i18n import t
from .rich import to_plain, to_rich

logger = logging.getLogger(__name__)


GAME_TAG = re.compile(r"\[app:(\d+)\]")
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


async def name_games(text: str, game_names) -> str:
    """Put game names in place of the ``[app:ID]`` tags; the ID stays when Steam does not tell the name."""
    app_ids = [int(app_id) for app_id in GAME_TAG.findall(text)]
    if not app_ids:
        return text
    names = await game_names.get_names(app_ids)
    return GAME_TAG.sub(lambda tag: html.escape(names.get(int(tag[1]), "App " + tag[1])), text)


def digest_text(events: list) -> str:
    text = "<h3>{0}</h3>\n".format(t("bot.digest.title"))
    for title in dict.fromkeys(title for _, title, _ in events):
        text += "<h4>{0}</h4>\n<ul>\n".format(html.escape(title))
        for message in dict.fromkeys(message for _, owner, message in events if owner == title):
            text += "<li>{0}</li>\n".format(html.escape(message))
        text += "</ul>\n"
    return text


async def send_digest(bot, owner_id: int, database, game_names) -> bool:
    """Send the collected news unless a summary went out less than a day ago."""
    if time.time() - float(database.get_setting("digest_at") or 0) < DIGEST_SECONDS:
        return False
    events = database.list_events()
    if not events:
        return False
    await _deliver(bot, owner_id, await name_games(digest_text(events), game_names), "-", silent=True)
    database.delete_events(events[-1][0])
    database.set_settings({"digest_at": str(int(time.time()))})
    return True


async def send_session_alerts(bot, owner_id: int, alerts: queue.Queue, database, game_names) -> None:
    next_digest = time.monotonic() + DIGEST_CHECK_SECONDS
    while True:
        try:
            account_id, title, reason, kind = alerts.get_nowait()
        except queue.Empty:
            if time.monotonic() >= next_digest:
                next_digest = time.monotonic() + DIGEST_CHECK_SECONDS
                await send_digest(bot, owner_id, database, game_names)
            await asyncio.sleep(0.5)
            continue
        icon = "✅" if kind == "ok" else "⚠️"
        text = await name_games(html.escape(reason), game_names)
        await _deliver(bot, owner_id, "<h3>{0} {1}</h3>\n{2}".format(icon, html.escape(title), text), account_id)
