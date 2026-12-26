import asyncio
import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiogram.exceptions import TelegramNetworkError

import HourBooster
from src.bot import notifications
from src.storage import Database


class DigestTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.database = Database(Path(temp.name) / "t.sqlite3")
        self.addCleanup(self.database.close)
        self.account = self.database.create_account("Main", "login", "pw", [730])
        self.bot = mock.AsyncMock()
        self.names = mock.Mock(get_names=mock.AsyncMock(return_value={730: "Counter <2>"}))

    async def send(self, now):
        with mock.patch.object(notifications.time, "time", return_value=now):
            return await notifications.send_digest(self.bot, 1, self.database, self.names)

    async def test_news_come_silently_and_at_most_once_a_day(self):
        self.assertFalse(await self.send(1_000_000))
        self.database.add_event(self.account.id, "one <b>")
        self.database.add_event(self.account.id, "two")
        self.assertTrue(await self.send(1_000_000))
        call = self.bot.send_rich_message.call_args
        self.assertTrue(call.kwargs["disable_notification"])
        self.assertIn("one &lt;b&gt;", call.kwargs["rich_message"].html)
        self.assertIn("two", call.kwargs["rich_message"].html)

        self.database.add_event(self.account.id, "three")
        self.assertFalse(await self.send(1_000_000 + 3600))
        self.assertTrue(await self.send(1_000_000 + 86400))
        self.assertEqual(self.bot.send_rich_message.await_count, 2)
        self.assertEqual(self.database.list_events(), [])

    async def test_games_are_called_by_name(self):
        text = await notifications.name_games("a [app:730] b [app:5]", self.names)
        self.assertEqual(text, "a Counter &lt;2&gt; b App 5")

    async def test_urgent_messages_are_sent_at_once_with_sound(self):
        alerts = queue.Queue()
        alerts.put((1, "Main", "code needed", "warning"))
        task = asyncio.create_task(notifications.send_session_alerts(self.bot, 1, alerts, self.database, self.names))
        await asyncio.sleep(0.05)
        task.cancel()
        self.assertFalse(self.bot.send_rich_message.call_args.kwargs["disable_notification"])

    async def test_totals_cover_every_account(self):
        other = self.database.create_account("Other", "login2", "pw", [730])
        for account in (self.account, other):
            self.database.start_boost(account.id, 100)
            self.database.stop_boost(account.id, 160)
        self.assertEqual(self.database.total_boost_seconds(), 120)


class StartTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_bot_waits_for_telegram_at_the_start(self):
        bot = mock.AsyncMock()
        bot.me.side_effect = [TelegramNetworkError(None, "down"), TelegramNetworkError(None, "down"), None]
        await HourBooster.wait_for_telegram(bot, 0.0)
        self.assertEqual(bot.me.await_count, 3)


if __name__ == "__main__":
    unittest.main()
