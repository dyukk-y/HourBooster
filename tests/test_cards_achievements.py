import struct
import time
import unittest
from unittest import mock

import gevent
import vdf

from src.steam import achievements, jobs, library, steam_manager
from src.steam.steam_manager import SessionStatus
from tests.test_reconnect import ManagerCase

SCHEMA = vdf.binary_dumps({"10": {"stats": {
    "1": {"type": "4", "bits": {"0": {"bit": "0"}, "1": {"bit": "1", "permission": "2"}, "2": {"bit": "2"}}},
    "2": {"type": "1"}}}})


class PureTests(unittest.TestCase):
    def test_plan_skips_unlocked_and_protected(self):
        self.assertEqual(achievements.plan(SCHEMA, 10, {1: 1}), ({1: 5}, 1, 1))
        self.assertEqual(achievements.plan(SCHEMA, 10, {1: 5}), ({}, 0, 1))

    def test_badges_page(self):
        page = ('<div class="badge_row is_link"><a href="/profiles/1/gamecards/440/"></a>'
                '<span class="progress_info_bold">3 card drops remaining</span></div>'
                '<div class="badge_row is_link"><a href="/profiles/1/gamecards/570/"></a>'
                '<span>No card drops remaining</span></div>')
        self.assertEqual(library.parse_badges(page), {440: 3})

    def test_farm_warms_up_together_then_one_at_a_time(self):
        farm = jobs.CardFarm()
        farm.drops = {1: (3, 10), 2: (2, 0)}
        self.assertEqual(farm.games(), (1, 2))
        farm.drops = {1: (3, 10), 2: (2, 130)}
        self.assertEqual(farm.games(), (2,))
        self.assertEqual(farm.left(), (5, 2))


class JobTests(ManagerCase):
    def setUp(self):
        super().setUp()

        class Yielding(steam_manager.TokenSteamClient):
            def sleep(self, seconds):
                gevent.sleep(min(seconds, 0.005))

        for patch in (mock.patch.object(steam_manager, "TokenSteamClient", Yielding),
                      mock.patch.object(jobs, "ACHIEVEMENT_PAUSE", 0.0),
                      mock.patch.object(jobs, "CARD_CHECK_SECONDS", 0.1)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_cards_replace_the_game_list_until_they_drop(self):
        drops = [{440: (1, 500)}]
        with mock.patch.object(library, "card_drops", lambda *a: drops[0]):
            self.manager.set_farm_cards(self.account.id, True)
            self.account = self.database.get_account(self.account.id)
            self.start()
            self.wait_status(SessionStatus.ACTIVE)
            client = self.world.clients[0]
            self.wait_for(lambda: client.played == [440], "card game")
            self.assertEqual(self.manager.get_snapshot(self.account.id).cards_left, (1, 1))
            drops[0] = {}
            self.wait_for(lambda: client.played == [730, 570], "usual games")
        self.assertFalse(self.database.get_account(self.account.id).farm_cards)

    def test_unlocks_every_owned_game_and_reports(self):
        visited = []

        def unlock(client, steam_id, app_id):
            visited.append(app_id)
            return 2, 1

        with mock.patch.object(library, "owned_games", lambda *a: {20: 0, 10: 5}), \
                mock.patch.object(achievements, "unlock_all", unlock):
            self.assertFalse(self.manager.start_achievements(self.account.id))
            self.start()
            self.wait_status(SessionStatus.ACTIVE)
            self.assertTrue(self.manager.start_achievements(self.account.id))
            self.wait_for(lambda: self.manager.get_snapshot(self.account.id).achievements is None, "job end")
        self.assertEqual(visited, [10, 20])
        self.assertIn("4", self.drain_alerts()[-1][2])


if __name__ == "__main__":
    unittest.main()
