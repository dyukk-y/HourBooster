import asyncio
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import InlineKeyboardMarkup

from src.bot import single_message
from src.bot.single_message import SingleMessageUI
from src.storage import Database

KEYS = InlineKeyboardMarkup(inline_keyboard=[])


def flood():
    return TelegramRetryAfter(mock.Mock(), "Flood control exceeded", 23745)


class FloodTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.database = Database(Path(temp.name) / "t.sqlite3")
        self.addCleanup(self.database.close)
        self.database.set_control_message(1, 5)
        self.bot = mock.AsyncMock()
        self.bot.send_rich_message.side_effect = [types.SimpleNamespace(message_id=n) for n in range(6, 20)]
        self.ui = SingleMessageUI(self.bot, self.database)

    async def test_buttons_keep_working_with_new_messages_while_edits_are_blocked(self):
        self.bot.edit_message_text.side_effect = flood()
        await self.ui.show_for_chat(1, "one", KEYS)
        await self.ui.show_for_chat(1, "two", KEYS)
        self.assertEqual(self.bot.edit_message_text.await_count, 1)  # not asked again while blocked
        self.assertEqual(self.bot.send_rich_message.await_count, 2)
        self.assertEqual([call.kwargs["message_id"] for call in self.bot.delete_message.await_args_list], [5, 6])
        self.assertEqual(self.database.get_control_message(1), 7)

    async def test_nothing_is_raised_when_sending_is_blocked_too(self):
        self.bot.edit_message_text.side_effect = flood()
        self.bot.send_rich_message.side_effect = flood()
        await self.ui.show_for_chat(1, "one", KEYS)
        await self.ui.show_for_chat(1, "two", KEYS)
        self.assertEqual(self.bot.send_rich_message.await_count, 1)
        self.assertEqual(self.database.get_control_message(1), 5)

    async def test_the_live_refresh_never_sends_messages_and_skips_an_unchanged_screen(self):
        texts = iter(["same", "same", "same", "new", "newer", "newest"])
        last = []

        async def render():
            last.append(next(texts, "end"))
            await self.ui.show_for_chat(1, last[-1], KEYS)

        with mock.patch.object(single_message, "REFRESH_STEPS", ((60, 0.01),)):
            self.bot.edit_message_text.side_effect = [None, flood()]
            self.ui.start_live_refresh(1, render)
            while len(last) < 8:
                await asyncio.sleep(0.01)
            self.ui.stop_live_refresh(1)
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        self.bot.send_rich_message.assert_not_awaited()

    async def test_a_screen_left_open_all_day_is_edited_rarely(self):
        now, edits = [0.0], []

        async def sleep(seconds):
            now[0] += seconds
            if now[0] > 86400:
                raise asyncio.CancelledError

        async def render():
            edits.append(now[0])

        clock = types.SimpleNamespace(monotonic=lambda: now[0])
        with mock.patch.object(single_message, "time", clock), \
                mock.patch.object(single_message.asyncio, "sleep", sleep):
            self.ui.start_live_refresh(1, render)
            await asyncio.gather(self.ui._refresh_tasks[1], return_exceptions=True)
        self.assertLess(len(edits), 200)
        self.assertEqual(edits[:2], [5, 10])


if __name__ == "__main__":
    unittest.main()
