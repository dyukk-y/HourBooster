"""Telegram screen builders: texts and keyboards of the dashboard, account card, forms and Guard code."""

import html
import math
import time
from typing import Dict, Iterable, Optional

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from ..i18n import get_language, other_language, t
from ..storage import Account, AccountStats
from ..steam.steam_manager import BONUSES, SessionSnapshot, SessionStatus

PAGE_SIZE = 6
# Offered as one-tap buttons while the list is being filled.
POPULAR_GAMES = ((730, "Counter-Strike 2"), (570, "Dota 2"), (578080, "PUBG"), (252490, "Rust"),
                 (440, "Team Fortress 2"), (271590, "GTA V"))


def _button(text: str, data: str, style: Optional[str] = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data, style=style)


def _game_name(name: str, limit: int = 40) -> str:
    return name if len(name) <= limit else name[:limit - 1] + "…"


def _table(rows) -> str:
    body = "\n".join("<tr><td>{0}</td><td><b>{1}</b></td></tr>".format(k, v) for k, v in rows)
    return "<table bordered striped>\n{0}\n</table>\n".format(body)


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
    rows = [[_button("🎮 {0}".format(account.title[:40]), "account:{0}:{1}".format(account.id, page))]
            for account in accounts]

    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    if total_pages > 1:
        navigation = []
        if page > 0:
            navigation.append(_button("⬅️", "home:{0}".format(page - 1)))
        navigation.append(_button("📄 {0}/{1}".format(page + 1, total_pages), "noop"))
        if page + 1 < total_pages:
            navigation.append(_button("➡️", "home:{0}".format(page + 1)))
        rows.append(navigation)

    rows.append([_button(t("bot.button.add_account"), "new", "primary")])
    tools = [_button(t("bot.button.refresh"), "home:{0}".format(page))]
    language_name = t("bot.language.name." + other_language(get_language()))
    tools.append(_button(t("bot.button.language", name=language_name), "lang"))
    rows.append(tools)
    if total:
        rows.append([_button(t("bot.button.import_guard"), "import_guard")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def import_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("bot.button.done"), callback_data="home:0")],
            [InlineKeyboardButton(text=t("bot.button.cancel"), callback_data="cancel")],
        ]
    )


def dashboard_text(rows: Iterable[tuple], total_accounts: int, active: int, total_seconds: int) -> str:
    """``rows`` is one page; the numbers are for all accounts."""
    rows = list(rows)
    text = t("bot.dashboard.header") + "\n"
    if not rows:
        return text + t("bot.dashboard.empty")

    text += "<table bordered striped>\n<tr><th>{0}</th><th>{1}</th><th>{2}</th></tr>\n".format(
        t("bot.dashboard.col_account"), t("bot.dashboard.col_time"), t("bot.dashboard.col_games"))
    for account, stats, snapshot in rows:
        text += "<tr><td>{0} {1}</td><td>{2}</td><td align=\"right\">{3}</td></tr>\n".format(
            status_label(snapshot).split(" ")[0], html.escape(account.title),
            format_duration(stats.total_seconds), len(account.games))
    text += "</table>\n"
    text += "<footer>{0}</footer>".format(t(
        "bot.dashboard.summary", total=total_accounts, active=active, duration=format_duration(total_seconds)))
    return text


def account_keyboard(account_id: int, snapshot: SessionSnapshot, page: int,
                     has_guard_secret: bool = False, goals: Iterable[tuple] = (),
                     autopilot: bool = False) -> InlineKeyboardMarkup:
    suffix = "{0}:{1}".format(account_id, page)
    awaiting = snapshot.status in (SessionStatus.AWAITING_GUARD, SessionStatus.AWAITING_EMAIL)
    if snapshot.status in (SessionStatus.ACTIVE, SessionStatus.CONNECTING, SessionStatus.RECONNECTING,
                           SessionStatus.STOPPING, SessionStatus.PAUSED):
        primary = _button(t("bot.button.stop"), "stop:" + suffix, "danger")
    elif awaiting:
        primary = _button(t("bot.button.enter_code"), "guard:" + suffix, "primary")
    else:
        primary = _button(t("bot.button.start"), "start:" + suffix, "success")

    rows = [[primary]]
    if awaiting:
        if snapshot.login_lapsed:
            rows.append([_button(t("bot.button.renew_login"), "renew:" + suffix)])
        rows.append([_button(t("bot.button.cancel_login"), "cancel_login:" + suffix)])
    if has_guard_secret:
        rows.append([_button(t("bot.button.show_code"), "code:" + suffix)])
    rows.append([_button(t("bot.button.autopilot_on" if autopilot else "bot.button.autopilot_off"), "auto:" + suffix,
                         "success" if autopilot else None)])
    rows.extend([
        [_button(t("bot.button.games"), "games:" + suffix, "primary"),
         _button(t("bot.button.stats"), "stats:" + suffix)],
        [_button(t("bot.button.farm"), "farm:" + suffix, "primary"),
         _button(t("bot.button.edit"), "edit:" + suffix)],
        [_button(t("bot.button.all_accounts"), "home:{0}".format(page))],
    ])
    rows[1:1] = [[_button("🏁 " + _game_name(name, 30), "goal:{0}:{1}:{2}".format(account_id, app_id, page))]
                 for app_id, name in goals]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def farm_lines(account: Account, snapshot: SessionSnapshot) -> str:
    """What cards and achievements are doing now; nothing when both are off."""
    text = ""
    if account.farm_cards:
        cards, games = snapshot.cards_left
        if cards:
            text += t("bot.cards.left", cards=cards, games=games, now=t(
                "bot.cards.now_" + snapshot.cards_now)) + "\n"
        if snapshot.cards_dropped:
            text += t("bot.cards.dropped", count=snapshot.cards_dropped) + "\n"
        if not cards or snapshot.cards_state == "failing":
            text += t("bot.cards." + (snapshot.cards_state or "waiting")) + "\n"
    if snapshot.achievements:
        text += achievements_line(snapshot.achievements) + "\n"
    return text


def farm_text(account: Account, snapshot: SessionSnapshot) -> str:
    bonuses = ", ".join(t("bot.bonus." + name) for name in BONUSES if getattr(account, name))
    text = "<h3>{0}</h3>\n".format(t("bot.farm.title", title=html.escape(account.title)))
    text += farm_lines(account, snapshot) or t("bot.farm.off") + "\n"
    return text + t("bot.farm.bonuses", names=bonuses or t("bot.farm.none"))


def farm_keyboard(account: Account, page: int) -> InlineKeyboardMarkup:
    suffix = "{0}:{1}".format(account.id, page)
    return InlineKeyboardMarkup(inline_keyboard=[
        [_button(t("bot.button.cards_on" if account.farm_cards else "bot.button.cards_off"), "cards:" + suffix,
                 "success" if account.farm_cards else None)],
        [_button(t("bot.button.achievements"), "ach:" + suffix), _button(t("bot.button.bonuses"), "bonuses:" + suffix)],
        [_button(t("bot.button.check"), "check:" + suffix)],
        [_button(t("bot.button.back"), "account:" + suffix)],
    ])


def check_text(account: Account, snapshot: SessionSnapshot, encrypted: bool, login_saved: bool,
               names: Dict[int, str]) -> str:
    """The self-check: one line per thing the bot depends on."""
    online = snapshot.status in (SessionStatus.ACTIVE, SessionStatus.PAUSED)
    results = snapshot.check or {}

    def line(mark: str, key: str, detail: str) -> str:
        return "<li>{0} <b>{1}</b>: {2}</li>\n".format(mark, t("bot.check." + key), detail)

    text = "<h3>{0}</h3>\n<ul>\n".format(t("bot.check.title", title=html.escape(account.title)))
    text += line("✅" if online else "❌", "login", t("bot.check.online") if online else status_label(snapshot))
    text += line("✅" if login_saved else "⚠️" if encrypted else "❌", "token", t(
        "bot.check.token_saved" if login_saved else "bot.check.token_later" if encrypted else "bot.check.no_key"))
    if snapshot.status == SessionStatus.PAUSED:
        text += line("⏸", "hours", t("bot.check.hours_paused"))
    elif online:
        text += line("✅", "hours", t("bot.check.hours_on")) if snapshot.game_seen else line(
            "⚠️", "hours", t("bot.check.hours_wait") if snapshot.boost_recorded else t("bot.check.hours_idle"))
    for name in ("library", "access", "cards", "store", "achievements"):
        if name not in results:
            text += line("⏳" if online else "➖", name, t("bot.check.pending" if online else "bot.check.offline"))
            continue
        worked, detail = results[name]
        if not worked:
            text += line("❌", name, t("bot.check.failed", reason=html.escape(str(detail)) or "—"))
        elif name == "library":
            text += line("✅" if detail else "⚠️", name, t("bot.check.games", count=detail))
        elif name == "cards":
            text += line("✅", name, t("bot.check.cards_left", cards=detail[0], games=detail[1]))
        elif name == "achievements":
            game = html.escape(_game_name(names.get(detail[0], "App {0}".format(detail[0]))))
            text += line("✅", name, t("bot.check.locked", game=game, count=detail[1]))
        else:
            text += line("✅", name, t("bot.check.ok"))
    text += "</ul>\n"
    if not online:
        text += "<blockquote>{0}</blockquote>".format(t("bot.check.start_first"))
    elif snapshot.check_done:
        text += t("bot.check.note")
    return text


def check_keyboard(account_id: int, page: int, can_run: bool) -> InlineKeyboardMarkup:
    suffix = "{0}:{1}".format(account_id, page)
    rows = [[_button(t("bot.button.check_again"), "check:" + suffix)]] if can_run else []
    return InlineKeyboardMarkup(inline_keyboard=rows + [[_button(t("bot.button.back"), "farm:" + suffix)]])


def account_text(account: Account, stats: AccountStats, snapshot: SessionSnapshot, detailed: bool = False,
                 game_names: Optional[Dict[int, str]] = None, hours: Optional[dict] = None) -> str:
    text = "<h3>🎮 {0}</h3>\n".format(html.escape(account.title))
    status = status_label(snapshot)
    info = [
        (t("bot.account.login"), "<code>{0}</code>".format(html.escape(account.username))),
        (t("bot.account.status"), status),
        (t("bot.account.guard"), t("bot.guard.mode.auto" if account.shared_secret else "bot.guard.mode.manual")),
        (t("bot.account.total"), format_duration(stats.total_seconds)),
        (t("bot.account.session"), format_duration(stats.current_session_seconds)
         if stats.is_active else t("bot.account.session_idle")),
    ]
    if detailed:
        info.append((t("bot.account.completed"), stats.completed_sessions))
    text += _table(info)

    if snapshot.status == SessionStatus.RECONNECTING:
        line = t("bot.account.reconnect_attempt", attempt=snapshot.reconnect_attempt)
        if snapshot.down_since is not None:
            line += t("bot.account.reconnect_down", duration=format_outage(time.time() - snapshot.down_since))
        if snapshot.retry_at is not None and snapshot.retry_at > time.time():
            line += t("bot.account.reconnect_next", seconds=int(math.ceil(snapshot.retry_at - time.time())))
        text += line + "\n"

    text += farm_lines(account, snapshot)

    if snapshot.login_lapsed:
        pass  # the message below says what to do
    elif snapshot.guard_type == "confirmation":
        text += t("bot.account.guard_confirmation") + "\n"
    elif snapshot.guard_type == "mobile":
        text += t("bot.account.guard_mobile") + "\n"
    elif snapshot.guard_type == "email":
        text += t("bot.account.guard_email") + "\n"
    if snapshot.error:
        text += "<blockquote>{0}</blockquote>\n".format(html.escape(snapshot.error))

    text += "<h4>{0}</h4>\n<ul>\n".format(t("bot.account.games_header", count=len(account.games)))
    if account.custom_game_name:
        text += "<li>{0}</li>\n".format(t("bot.account.custom_game", name=html.escape(account.custom_game_name)))
    for game in sorted(account.games, key=lambda game: game != account.priority_game):
        name = (game_names or {}).get(game, "App {0}".format(game))
        # Bounded so that even a long list fits the plain-text fallback.
        star = "⭐ " if game == account.priority_game else ""
        text += "<li>{0}{1}</li>\n".format(star, html.escape(_game_name(name)))
    text += "</ul>"
    if not account.games:
        text += "\n" + t("bot.account.no_games")
    if account.priority_game in account.games:
        text += "\n" + t("bot.games.share_note", percent=account.others_percent)
    if detailed and hours:
        text += "\n<h4>{0}</h4>\n<table bordered striped>\n<tr><th>{1}</th><th>{2}</th><th>{3}</th></tr>\n".format(
            t("bot.hours.header"), t("bot.hours.game"), t("bot.hours.done"), t("bot.hours.goal"))
        for app_id, (seconds, done, goal) in sorted(hours.items(), key=lambda item: -item[1][0]):
            name = (game_names or {}).get(app_id, "App {0}".format(app_id))
            progress = "{0:.1f} / {1:g}".format(done / 3600, round(goal / 3600, 2)) if goal else "—"
            text += "<tr><td>{0}</td><td>{1}</td><td>{2}</td></tr>\n".format(
                html.escape(_game_name(name, 30)), format_duration(seconds), progress)
        text += "</table>"
    if detailed:
        text += "\n" + t("bot.goal.help")
        text += "\n<footer>{0}</footer>".format(t("bot.account.stats_note"))
    return text


def games_text(title: str, games: list, names: Dict[int, str], max_games: int, note: str = "",
               draft: bool = False, priority: int = 0, percent: int = 50) -> str:
    text = "<h3>{0}</h3>\n".format(t("bot.games.title", title=html.escape(title)))
    text += t("bot.games.count", count=len(games), max=max_games) + "\n"
    if games:
        text += "<ul>\n" + "".join(
            "<li>{0}{1} <code>{2}</code></li>\n".format(
                "⭐ " if app_id == priority else "",
                html.escape(_game_name(names.get(app_id, "App {0}".format(app_id)))), app_id)
            for app_id in games) + "</ul>\n"
    text += (t("bot.games.share_note", percent=percent) if priority else t("bot.games.priority_help")) + "\n"
    text += t("bot.games.help") + "\n"
    if draft:
        text += t("bot.games.draft") + "\n"
    if note:
        text += "<blockquote>{0}</blockquote>".format(note)
    return text


def games_keyboard(account_id: int, page: int, games: list, names: Dict[int, str],
                   found: list, priority: int = 0, percent: int = 50) -> InlineKeyboardMarkup:
    """Search results (or popular games) to add, then one remove button per chosen game."""
    def data(action: str, app_id: int) -> str:
        return "{0}:{1}:{2}:{3}".format(action, account_id, app_id, page)

    rows = [[_button("➕ " + _game_name(name), data("gadd", app_id), "success")]
            for app_id, name in found if app_id not in games]
    if not found:
        popular = [_button("➕ " + name, data("gadd", app_id)) for app_id, name in POPULAR_GAMES
                   if app_id not in games]
        rows.extend(popular[i:i + 2] for i in range(0, len(popular), 2))
    for app_id in games:
        star = "⭐ " if app_id == priority else "☆ "
        rows.append([_button(star + _game_name(names.get(app_id, str(app_id)), 30), data("gpri", app_id)),
                     _button("✖️", data("gdel", app_id))])
    if priority:
        rows.append([_button(("✅ " if value == percent else "") + "{0}%".format(value), data("gshare", value))
                     for value in (0, 25, 50, 75)])
    rows.append([_button(t("bot.button.done"), "gdone:{0}:{1}".format(account_id, page), "primary")])
    if not account_id:
        rows.append([_button(t("bot.button.cancel"), "cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def achievements_line(progress: tuple) -> str:
    done, total, unlocked, protected, failed = progress
    if not total:
        return t("bot.ach.listing")
    return t("bot.ach.progress", done=done, total=total, unlocked=unlocked, protected=protected, failed=failed)


def achievements_text(title: str, snapshot: SessionSnapshot, note: str = "", speed: int = 1,
                      skipped: int = 0) -> str:
    text = "<h3>{0}</h3>\n{1}\n".format(t("bot.ach.title", title=html.escape(title)), t("bot.ach.help"))
    text += t("bot.ach.settings", speed=t("bot.ach.speed.{0}".format(speed)), skipped=skipped) + "\n"
    if snapshot.achievements:
        text += achievements_line(snapshot.achievements) + "\n"
    elif snapshot.status not in (SessionStatus.ACTIVE, SessionStatus.PAUSED):
        note = note or t("bot.ach.start_first")
    if note:
        text += "<blockquote>{0}</blockquote>".format(note)
    return text


def achievements_keyboard(account_id: int, page: int, snapshot: SessionSnapshot, games: list,
                          confirm: bool = False, speed: int = 1) -> InlineKeyboardMarkup:
    suffix = "{0}:{1}".format(account_id, page)
    rows = []
    if snapshot.achievements:
        rows.append([_button(t("bot.button.ach_stop"), "achstop:" + suffix, "danger")])
    elif snapshot.status in (SessionStatus.ACTIVE, SessionStatus.PAUSED):
        if confirm:
            rows.append([_button(t("bot.button.ach_confirm"), "achgo:" + suffix, "danger")])
        else:
            rows.append([_button(t("bot.button.ach_all"), "achall:" + suffix, "primary")])
            if games:
                rows.append([_button(t("bot.button.ach_chosen", count=len(games)), "achlist:" + suffix, "primary")])
            rows.extend([_button("🏆 " + _game_name(name, 30), "achone:{0}:{1}:{2}".format(account_id, app_id, page))]
                        for app_id, name in games)
    rows.append([_button(("✅ " if value == speed else "") + t("bot.ach.speed.{0}".format(value)),
                         "achspeed:{0}:{1}:{2}".format(account_id, value, page)) for value in (0, 1, 2)])
    rows.append([_button(t("bot.button.ach_skip"), "skips:" + suffix)])
    rows.append([_button(t("bot.button.back"), "farm:" + suffix)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def skips_text(title: str, games: list, names: Dict[int, str], note: str = "") -> str:
    text = "<h3>{0}</h3>\n{1}\n".format(t("bot.skip.title", title=html.escape(title)), t("bot.skip.help"))
    if games:
        text += "<ul>\n" + "".join("<li>{0}</li>\n".format(html.escape(_game_name(
            names.get(app_id, "App {0}".format(app_id))))) for app_id in games) + "</ul>\n"
    if note:
        text += "<blockquote>{0}</blockquote>".format(note)
    return text


def skips_keyboard(account_id: int, page: int, games: list, names: Dict[int, str],
                   found: list) -> InlineKeyboardMarkup:
    rows = [[_button("🚫 " + _game_name(name), "skipadd:{0}:{1}:{2}".format(account_id, app_id, page), "success")]
            for app_id, name in found if app_id not in games]
    rows.extend([_button("✖️ " + _game_name(names.get(app_id, str(app_id)), 30),
                         "skipdel:{0}:{1}:{2}".format(account_id, app_id, page))] for app_id in games)
    rows.append([_button(t("bot.button.back"), "ach:{0}:{1}".format(account_id, page))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def bonuses_text(account: Account, failed: tuple = ()) -> str:
    text = "<h3>{0}</h3>\n{1}".format(t("bot.bonus.title", title=html.escape(account.title)), t("bot.bonus.help"))
    failed = [name for name in failed if getattr(account, name)]
    if failed:
        text += "\n<blockquote>{0}</blockquote>".format(t("bot.bonus.failed", names=", ".join(
            t("bot.bonus." + name) for name in failed)))
    return text


def bonuses_keyboard(account: Account, page: int) -> InlineKeyboardMarkup:
    rows = [[_button(("✅ " if getattr(account, name) else "▫️ ") + t("bot.bonus." + name),
                     "bonus:{0}:{1}:{2}".format(account.id, name, page))] for name in BONUSES]
    rows.append([_button(t("bot.button.back"), "farm:{0}:{1}".format(account.id, page))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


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
                  has_guard_secret: bool = False, online: bool = False) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("bot.button.title"), callback_data="field:{0}:title:{1}".format(account_id, page))],
            [InlineKeyboardButton(text=t("bot.button.username"), callback_data="field:{0}:username:{1}".format(account_id, page))],
            [InlineKeyboardButton(text=t("bot.button.password"), callback_data="field:{0}:password:{1}".format(account_id, page))],
            [InlineKeyboardButton(text=t("bot.button.guard_secret"), callback_data="field:{0}:shared_secret:{1}".format(account_id, page))],
            *([[InlineKeyboardButton(text=t("bot.button.clear_secret"), callback_data="clear_secret:{0}:{1}".format(account_id, page))]] if has_guard_secret else []),
            [InlineKeyboardButton(text=t("bot.button.custom_game"), callback_data="field:{0}:custom_game_name:{1}".format(account_id, page))],
            *([[InlineKeyboardButton(text=t("bot.button.clear_custom"), callback_data="clear_custom:{0}:{1}".format(account_id, page))]] if has_custom_game else []),
            [_button(t("bot.button.online" if online else "bot.button.invisible"), "online:{0}:{1}".format(account_id, page))],
            [_button(t("bot.button.delete"), "delete:{0}:{1}".format(account_id, page), "danger")],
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
