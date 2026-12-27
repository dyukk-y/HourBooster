import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from src import i18n
from src.bot.controller import AccountCallback, BoosterController, parse_account_callback
from src.steam.steam_manager import SteamSessionManager
from src.storage import Database


class ParseCallbackTests(unittest.TestCase):
    def test_page_is_optional_and_never_negative(self):
        self.assertEqual(parse_account_callback("stop:7"), AccountCallback("stop", 7, 0))
        self.assertEqual(parse_account_callback("stop:7:3"), AccountCallback("stop", 7, 3))
        self.assertEqual(parse_account_callback("stop:7:-2"), AccountCallback("stop", 7, 0))

    def test_field_buttons_carry_the_field_name_before_the_page(self):
        self.assertEqual(parse_account_callback("field:7:games:2"), AccountCallback("field", 7, 2, "games"))
        self.assertEqual(parse_account_callback("field:7:title"), AccountCallback("field", 7, 0, "title"))

    def test_malformed_data_is_rejected(self):
        for data in ("", "stop", "stop:x", "stop:1:y", "stop:1:2:3", "field:1", "field:1:a:b:c", "field:x:a"):
            with self.subTest(data=data):
                self.assertIsNone(parse_account_callback(data))


class ControllerCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Database(Path(self.temp.name) / "t.sqlite3")
        self.addCleanup(self.database.close)
        self.addCleanup(i18n.set_language, os.environ.get("TEST_LANG", "en"))
        i18n.set_language("en")
        self.bot = mock.AsyncMock()
        self.bot.send_message.return_value = types.SimpleNamespace(message_id=5)
        self.database.set_control_message(1, 5)
        self.sessions = SteamSessionManager(self.database)
        self.controller = BoosterController(self.bot, self.database, self.sessions)
        self.account = self.database.create_account("Main", "login", "pw", [730])

    def callback(self, data):
        return types.SimpleNamespace(
            data=data, answer=mock.AsyncMock(), from_user=types.SimpleNamespace(id=1),
            message=types.SimpleNamespace(chat=types.SimpleNamespace(id=1), message_id=5),
        )

    def last_screen(self):
        call = self.bot.edit_message_text.call_args
        return call.kwargs["rich_message"].html, [b.text for row in call.kwargs["reply_markup"].inline_keyboard for b in row]


class CallbackDispatchTests(ControllerCase):
    async def test_broken_or_unknown_buttons_fall_back_to_the_home_screen(self):
        for data in ("start:oops", "field:1", "mystery:1:0", "stop"):
            with self.subTest(data=data):
                self.bot.edit_message_text.reset_mock()
                await self.controller.handle_callback(self.callback(data), mock.AsyncMock())
                self.assertIn("Steam Hour Booster", self.last_screen()[0])

    async def test_stats_keeps_the_pending_code_prompt_but_opening_the_card_clears_it(self):
        state = mock.AsyncMock()
        await self.controller.handle_callback(self.callback("stats:{0}:0".format(self.account.id)), state)
        state.clear.assert_not_called()
        await self.controller.handle_callback(self.callback("account:{0}:0".format(self.account.id)), state)
        state.clear.assert_awaited_once()

    async def test_a_running_account_says_why_it_cannot_be_changed(self):
        with mock.patch.object(self.sessions, "has_live_session", return_value=True):
            for data in ("delete:{0}:0", "confirm_delete:{0}:0", "clear_secret:{0}:0",
                         "field:{0}:password:0"):
                with self.subTest(data=data):
                    self.bot.edit_message_text.reset_mock()
                    await self.controller.handle_callback(self.callback(data.format(self.account.id)), mock.AsyncMock())
                    self.assertIn("Stop the account first", self.last_screen()[0])
            await self.controller.handle_callback(self.callback("edit:{0}:0".format(self.account.id)), mock.AsyncMock())
            self.assertIn(i18n.t("bot.button.title"), self.last_screen()[1])
        self.assertIsNotNone(self.database.get_account(self.account.id))


class GamePickerTests(ControllerCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        patcher = mock.patch.object(self.controller.game_names, "get_names", mock.AsyncMock(return_value={}))
        patcher.start()
        self.addCleanup(patcher.stop)
        storage = MemoryStorage()
        self.state = FSMContext(storage, StorageKey(bot_id=1, chat_id=1, user_id=1))

    def message(self, text):
        return types.SimpleNamespace(text=text, chat=types.SimpleNamespace(id=1), delete=mock.AsyncMock())

    async def test_achievement_settings_and_left_out_games(self):
        account = self.account.id
        await self.press("ach:{0}:0".format(account))
        self.assertIn(i18n.t("bot.ach.start_first"), self.last_screen()[0])
        await self.press("achspeed:{0}:2:0".format(account))
        self.assertIn("✅ " + i18n.t("bot.ach.speed.2"), self.last_screen()[1])

        await self.press("skips:{0}:0".format(account))
        await self.controller.skips_input(self.message("https://store.steampowered.com/app/440/x/"), self.state)
        with mock.patch.object(self.controller.game_names, "search", mock.AsyncMock(return_value=[(570, "Dota 2")])):
            await self.controller.skips_input(self.message("dota"), self.state)
        self.assertIn("🚫 Dota 2", self.last_screen()[1])
        await self.press("skipadd:{0}:570:0".format(account))
        await self.press("skipdel:{0}:440:0".format(account))
        saved = self.database.get_account(account)
        self.assertEqual((saved.achievement_skip, saved.achievement_speed), ((570,), 2))
        self.assertEqual(saved.games, (730,))

    async def test_unlocking_can_be_limited_to_the_chosen_games(self):
        with mock.patch.object(self.sessions, "start_achievements", return_value=True) as start:
            for data, games in (("achlist:{0}:0", [730]), ("achgo:{0}:0", None), ("achone:{0}:440:0", [440])):
                await self.press(data.format(self.account.id))
                start.assert_called_with(self.account.id, games)

    async def test_autopilot_is_one_button(self):
        await self.press("auto:{0}:0".format(self.account.id))
        self.assertIn(i18n.t("bot.button.autopilot_on"), self.last_screen()[1])
        await self.press("auto:{0}:0".format(self.account.id))
        self.assertIn(i18n.t("bot.button.autopilot_off"), self.last_screen()[1])
        self.assertFalse(self.database.get_account(self.account.id).farm_cards)

    async def test_the_card_is_short_and_farming_has_its_own_screen(self):
        account = self.account.id
        await self.press("account:{0}:0".format(account))
        self.assertLessEqual(len(self.last_screen()[1]), 7)
        await self.press("farm:{0}:0".format(account))
        self.assertIn(i18n.t("bot.button.check"), self.last_screen()[1])
        await self.press("cards:{0}:0".format(account))
        self.assertIn(i18n.t("bot.button.cards_on"), self.last_screen()[1])
        self.assertTrue(self.database.get_account(account).farm_cards)
        await self.press("check:{0}:0".format(account))
        self.assertIn(i18n.t("bot.check.start_first"), self.last_screen()[0])
        await self.press("edit:{0}:0".format(account))
        self.assertIn(i18n.t("bot.button.delete"), self.last_screen()[1])
        await self.press("online:{0}:0".format(account))
        self.assertIn(i18n.t("bot.button.online"), self.last_screen()[1])

    async def test_an_empty_list_never_means_all_games(self):
        self.database.update_account(self.account.id, "games", [])
        with mock.patch.object(self.sessions, "start_achievements") as start:
            await self.press("achlist:{0}:0".format(self.account.id))
        start.assert_not_called()

    async def test_a_left_out_game_is_explained(self):
        self.database.set_option(self.account.id, "achievement_skip", [730])
        await self.press("achone:{0}:730:0".format(self.account.id))
        self.assertIn(i18n.t("bot.ach.skipped"), self.last_screen()[0])

    async def test_bonuses_are_off_until_switched_on(self):
        account = self.account.id
        await self.press("bonuses:{0}:0".format(account))
        self.assertFalse(any(text.startswith("✅") for text in self.last_screen()[1]))
        await self.press("bonus:{0}:free_games:0".format(account))
        self.assertIn("✅ " + i18n.t("bot.bonus.free_games"), self.last_screen()[1])
        await self.press("bonus:{0}:password:0".format(account))  # not a bonus: nothing happens
        saved = self.database.get_account(account)
        self.assertEqual((saved.sticker, saved.free_games, saved.craft_badges), (False, True, False))

    async def press(self, data):
        await self.controller.handle_callback(self.callback(data), self.state)

    def games(self):
        return list(self.database.get_account(self.account.id).games)

    async def test_add_by_ids_and_link_then_remove_but_keep_one(self):
        await self.press("games:{0}:0".format(self.account.id))
        await self.controller.games_input(self.message("570, 440"), self.state)
        await self.controller.games_input(self.message("https://store.steampowered.com/app/252490/Rust/"), self.state)
        self.assertEqual(self.games(), [730, 570, 440, 252490])
        for app_id in (730, 570, 440, 252490):
            await self.press("gdel:{0}:{1}:0".format(self.account.id, app_id))
        self.assertEqual(self.games(), [252490])

    async def test_priority_is_set_and_cleared_by_tapping(self):
        await self.press("games:{0}:0".format(self.account.id))
        await self.press("gpri:{0}:730:0".format(self.account.id))
        await self.press("gshare:{0}:25:0".format(self.account.id))
        account = self.database.get_account(self.account.id)
        self.assertEqual((account.priority_game, account.others_percent), (730, 25))
        await self.press("gpri:{0}:730:0".format(self.account.id))
        self.assertEqual(self.database.get_account(self.account.id).priority_game, 0)

    async def test_goal_and_online_status(self):
        await self.press("online:{0}:0".format(self.account.id))
        self.assertTrue(self.database.get_account(self.account.id).online)
        await self.press("goal:{0}:730:0".format(self.account.id))
        await self.controller.goal_input(self.message("abc"), self.state)
        await self.controller.goal_input(self.message("1,5"), self.state)
        self.assertEqual(self.database.game_hours(self.account.id)[730][2], 5400)
        self.assertIn("0.0 / 1.5", self.last_screen()[0])

    async def test_search_offers_buttons_and_more_than_32_is_refused(self):
        await self.press("games:{0}:0".format(self.account.id))
        found = mock.AsyncMock(return_value=[(620, "Portal 2")])
        with mock.patch.object(self.controller.game_names, "search", found):
            await self.controller.games_input(self.message("portal"), self.state)
        self.assertIn("➕ Portal 2", self.last_screen()[1])
        await self.controller.games_input(self.message(",".join(map(str, range(1000, 1040)))), self.state)
        self.assertEqual(self.games(), [730])

    async def test_new_account_is_login_password_games(self):
        await self.press("new")
        await self.controller.add_username(self.message("login"), self.state)
        await self.controller.add_password(self.message("secret"), self.state)
        await self.press("gdone:0:0")
        self.assertEqual(self.database.count_accounts(), 1)
        await self.press("gadd:0:570:0")
        with mock.patch.object(self.sessions, "start") as start:
            await self.press("gdone:0:0")
        started = start.call_args.args[0]
        self.assertEqual(started.username, "login")  # nothing else to press: it starts by itself
        self.assertTrue(self.database.get_account(started.id).farm_cards)
        accounts = self.database.find_accounts_by_username("login")
        self.assertEqual(sorted((a.title, a.games) for a in accounts), [("Main", (730,)), ("login", (570,))])


class CancelTests(ControllerCase):
    async def test_cancel_button_of_a_login_cancels_exactly_that_account(self):
        with mock.patch.object(self.sessions, "cancel_pending", return_value=self.account.id) as cancel:
            await self.controller.handle_callback(
                self.callback("cancel_login:{0}:0".format(self.account.id)), mock.AsyncMock())
        cancel.assert_called_once_with(self.account.id)

    async def test_cancelling_an_unrelated_form_never_touches_a_login(self):
        state = mock.AsyncMock()
        state.get_data.return_value = {"page": 0}  # the add-account form has no account
        with mock.patch.object(self.sessions, "cancel_pending") as cancel:
            await self.controller.handle_callback(self.callback("cancel"), state)
        cancel.assert_not_called()
        self.assertIn("Steam Hour Booster", self.last_screen()[0])

    async def test_cancelling_the_code_prompt_cancels_its_login(self):
        state = mock.AsyncMock()
        state.get_data.return_value = {"account_id": self.account.id, "page": 0}
        with mock.patch.object(self.sessions, "cancel_pending", return_value=self.account.id) as cancel:
            await self.controller.handle_callback(self.callback("cancel"), state)
        cancel.assert_called_once_with(self.account.id)
        self.assertIn("Login", self.last_screen()[0])


if __name__ == "__main__":
    unittest.main()
