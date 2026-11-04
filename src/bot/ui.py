"""Telegram screen builders: texts and keyboards of the dashboard, account card, forms and Guard code."""

import html
import math
import time
from typing import Dict, Iterable, Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from ..i18n import get_language, other_language, t
from ..storage import Account, AccountStats
from ..steam.steam_manager import SessionSnapshot, SessionStatus

PAGE_SIZE = 6


def format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    days, remainder = divmod(seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, seconds = divmod(remainder, 60)
    if days:
        return t("bot.duration.days_clock", days=days, hours=hours, minutes=minutes, seconds=seconds)
    return "{0:02d}:{1:02d}:{2:02d}".format(hours, minutes, seconds)


def format_outage(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds >= 3600:
        return format_duration(seconds)
    return "{0:02d}:{1:02d}".format(*divmod(seconds, 60))


def status_label(snapshot: SessionSnapshot) -> str:
    keys = {
        SessionStatus.ACTIVE: "bot.status.active",
        SessionStatus.PAUSED: "bot.status.paused",
        SessionStatus.CONNECTING: "bot.status.connecting",
        SessionStatus.RECONNECTING: "bot.status.reconnecting",
        SessionStatus.AWAITING_GUARD: "bot.status.awaiting_guard",
        SessionStatus.AWAITING_EMAIL: "bot.status.awaiting_email",
        SessionStatus.STOPPING: "bot.status.stopping",
        SessionStatus.ERROR: "bot.status.error",
        SessionStatus.STOPPED: "bot.status.stopped",
        SessionStatus.IDLE: "bot.status.stopped",
    }
    return t(keys.get(snapshot.status, "bot.status.unknown"))


def dashboard_keyboard(accounts: Iterable[Account], page: int, total: int) -> InlineKeyboardMarkup:
    rows = []
    for account in accounts:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🎮 {0}".format(account.title[:40]),
                    callback_data="account:{0}:{1}".format(account.id, page),
                )
            ]
        )

    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    if total_pages > 1:
        navigation = []
        if page > 0:
            navigation.append(InlineKeyboardButton(text="⬅️", callback_data="home:{0}".format(page - 1)))
        navigation.append(InlineKeyboardButton(text="📄 {0}/{1}".format(page + 1, total_pages), callback_data="noop"))
        if page + 1 < total_pages:
            navigation.append(InlineKeyboardButton(text="➡️", callback_data="home:{0}".format(page + 1)))
        rows.append(navigation)

    rows.append([InlineKeyboardButton(text=t("bot.button.add_account"), callback_data="new")])
    if total:
        rows.append([InlineKeyboardButton(text=t("bot.button.import_guard"), callback_data="import_guard")])
    language_name = t("bot.language.name." + other_language(get_language()))
    rows.append([InlineKeyboardButton(text=t("bot.button.language", name=language_name), callback_data="lang")])
    rows.append([InlineKeyboardButton(text=t("bot.button.refresh"), callback_data="home:{0}".format(page))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def import_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("bot.button.done"), callback_data="home:0")],
            [InlineKeyboardButton(text=t("bot.button.cancel"), callback_data="cancel")],
        ]
    )


def dashboard_text(rows: Iterable[tuple], total_accounts: int) -> str:
    rows = list(rows)
    active = sum(1 for _, _, snapshot in rows if snapshot.status == SessionStatus.ACTIVE)
    total_seconds = sum(stats.total_seconds for _, stats, _ in rows)
    text = t("bot.dashboard.header")
    text += t("bot.dashboard.counts", total=total_accounts, active=active)
    text += t("bot.dashboard.time", duration=format_duration(total_seconds))

    if not rows:
        text += t("bot.dashboard.empty")
        return text

    text += t("bot.dashboard.choose")
    for account, stats, snapshot in rows:
        text += "\n{0} <b>{1}</b>\n".format(status_label(snapshot).split(" ")[0], html.escape(account.title))
        text += t("bot.dashboard.row_stats", duration=format_duration(stats.total_seconds), games=len(account.games))
    return text


def account_keyboard(account_id: int, snapshot: SessionSnapshot, page: int,
                     has_guard_secret: bool = False) -> InlineKeyboardMarkup:
    if snapshot.status in (SessionStatus.ACTIVE, SessionStatus.CONNECTING, SessionStatus.RECONNECTING,
                           SessionStatus.STOPPING, SessionStatus.PAUSED):
        primary = InlineKeyboardButton(text=t("bot.button.stop"), callback_data="stop:{0}:{1}".format(account_id, page))
    elif snapshot.status in (SessionStatus.AWAITING_GUARD, SessionStatus.AWAITING_EMAIL):
        primary = InlineKeyboardButton(text=t("bot.button.enter_code"), callback_data="guard:{0}:{1}".format(account_id, page))
    else:
        primary = InlineKeyboardButton(text=t("bot.button.start"), callback_data="start:{0}:{1}".format(account_id, page))

    rows = [[primary]]
    if snapshot.status in (SessionStatus.AWAITING_GUARD, SessionStatus.AWAITING_EMAIL):
        rows.append([InlineKeyboardButton(text=t("bot.button.cancel_login"), callback_data="cancel_login:{0}:{1}".format(account_id, page))])
    if has_guard_secret:
        rows.append([InlineKeyboardButton(text=t("bot.button.show_code"), callback_data="code:{0}:{1}".format(account_id, page))])
    rows.extend(
        [
            [
                InlineKeyboardButton(text=t("bot.button.stats"), callback_data="stats:{0}:{1}".format(account_id, page)),
                InlineKeyboardButton(text=t("bot.button.edit"), callback_data="edit:{0}:{1}".format(account_id, page)),
            ],
            [InlineKeyboardButton(text=t("bot.button.delete"), callback_data="delete:{0}:{1}".format(account_id, page))],
            [InlineKeyboardButton(text=t("bot.button.all_accounts"), callback_data="home:{0}".format(page))],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def account_text(account: Account, stats: AccountStats, snapshot: SessionSnapshot, detailed: bool = False,
                 game_names: Optional[Dict[int, str]] = None) -> str:
    text = "<b>🎮 {0}</b>\n\n".format(html.escape(account.title))
    text += t("bot.account.login", username=html.escape(account.username))
    text += t("bot.account.status", status=status_label(snapshot))
    if snapshot.status == SessionStatus.RECONNECTING:
        text += t("bot.account.reconnect_attempt", attempt=snapshot.reconnect_attempt)
        if snapshot.down_since is not None:
            text += t("bot.account.reconnect_down", duration=format_outage(time.time() - snapshot.down_since))
        if snapshot.retry_at is not None and snapshot.retry_at > time.time():
            text += t("bot.account.reconnect_next", seconds=int(math.ceil(snapshot.retry_at - time.time())))
        text += "\n"
    text += t("bot.account.guard", mode=t("bot.guard.mode.auto" if account.shared_secret else "bot.guard.mode.manual"))
    text += t("bot.account.games_header")
    if account.custom_game_name:
        text += t("bot.account.custom_game", name=html.escape(account.custom_game_name))
    for game in account.games:
        name = (game_names or {}).get(game, t("bot.account.name_unavailable"))
        # Bound even a 50-game card in Telegram's UTF-16 message budget.
        if len(name.encode("utf-16-le")) > 64:
            name = name.encode("utf-16-le")[:60].decode("utf-16-le", errors="ignore") + "…"
        text += "• {0} — <code>{1}</code>\n".format(html.escape(name), game)
    text += "\n"
    text += t("bot.account.total", duration=format_duration(stats.total_seconds))

    if stats.is_active:
        text += t("bot.account.session_active", duration=format_duration(stats.current_session_seconds))
    else:
        text += t("bot.account.session_idle")

    if detailed:
        text += t("bot.account.completed", count=stats.completed_sessions)
        text += t("bot.account.stats_note")

    if snapshot.guard_type == "confirmation":
        text += t("bot.account.guard_confirmation")
    elif snapshot.guard_type == "mobile":
        text += t("bot.account.guard_mobile")
    elif snapshot.guard_type == "email":
        text += t("bot.account.guard_email")

    if snapshot.error:
        text += t("bot.account.state", error=html.escape(snapshot.error))
    return text


def code_text(title: str, code: Optional[str], seconds_left: int = 0) -> str:
    if code is None:
        return t("bot.code.expired", title=html.escape(title))
    return t("bot.code.text", title=html.escape(title), code=code, seconds=seconds_left)


def code_keyboard(account_id: int, page: int, expired: bool = False) -> InlineKeyboardMarkup:
    rows = []
    if expired:
        rows.append([InlineKeyboardButton(text=t("bot.button.show_code"), callback_data="code:{0}:{1}".format(account_id, page))])
    rows.append([InlineKeyboardButton(text=t("bot.button.back"), callback_data="account:{0}:{1}".format(account_id, page))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def edit_keyboard(account_id: int, page: int, has_custom_game: bool = False,
                  has_guard_secret: bool = False) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("bot.button.title"), callback_data="field:{0}:title:{1}".format(account_id, page))],
            [InlineKeyboardButton(text=t("bot.button.username"), callback_data="field:{0}:username:{1}".format(account_id, page))],
            [InlineKeyboardButton(text=t("bot.button.password"), callback_data="field:{0}:password:{1}".format(account_id, page))],
            [InlineKeyboardButton(text=t("bot.button.guard_secret"), callback_data="field:{0}:shared_secret:{1}".format(account_id, page))],
            *([[InlineKeyboardButton(text=t("bot.button.clear_secret"), callback_data="clear_secret:{0}:{1}".format(account_id, page))]] if has_guard_secret else []),
            [InlineKeyboardButton(text=t("bot.button.app_id"), callback_data="field:{0}:games:{1}".format(account_id, page))],
            [InlineKeyboardButton(text=t("bot.button.custom_game"), callback_data="field:{0}:custom_game_name:{1}".format(account_id, page))],
            *([[InlineKeyboardButton(text=t("bot.button.clear_custom"), callback_data="clear_custom:{0}:{1}".format(account_id, page))]] if has_custom_game else []),
            [InlineKeyboardButton(text=t("bot.button.back"), callback_data="account:{0}:{1}".format(account_id, page))],
        ]
    )


def form_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t("bot.button.cancel"), callback_data="cancel")]]
    )


def delete_keyboard(account_id: int, page: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("bot.button.delete_confirm"), callback_data="confirm_delete:{0}:{1}".format(account_id, page))],
            [InlineKeyboardButton(text=t("bot.button.cancel_back"), callback_data="account:{0}:{1}".format(account_id, page))],
        ]
    )
