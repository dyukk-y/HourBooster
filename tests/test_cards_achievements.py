import struct
import time
import unittest
from unittest import mock

import gevent
import vdf

from src.steam import achievements, jobs, library, steam_manager
from src.steam.session import Session
from src.steam.steam_manager import SessionStatus
from src.storage import Account
from tests.test_reconnect import ManagerCase

SCHEMA = vdf.binary_dumps({"10": {"stats": {
    "1": {"type": "4", "bits": {"0": {"bit": "0"}, "1": {"bit": "1", "permission": "2"}, "2": {"bit": "2"}}},
    "2": {"type": "1"}}}})


class PureTests(unittest.TestCase):
    def test_plan_skips_unlocked_and_protected(self):
        self.assertEqual(achievements.plan(SCHEMA, 10, {}), ({1: 1}, 1, 1, 1))  # one at a time
        self.assertEqual(achievements.plan(SCHEMA, 10, {1: 1}), ({1: 5}, 1, 1, 0))
        self.assertEqual(achievements.plan(SCHEMA, 10, {1: 5}), ({}, 0, 1, 0))

    def test_badges_page(self):
        page = ('<div class="badge_row is_link"><a href="/profiles/1/gamecards/440/"></a>'
                '<span class="progress_info_bold">3 card drops remaining</span></div>'
                '<div class="badge_row is_link"><a href="/profiles/1/gamecards/570/"></a>'
                '<span>No card drops remaining</span></div>')
        self.assertEqual(library.parse_badges(page), {440: 3})

    def test_farm_warms_up_then_wants_one_game_alone(self):
        farm = jobs.CardFarm()
        self.assertEqual((farm.solo(), farm.warming()), (0, ()))
        farm.drops = {1: (3, 10), 2: (2, 0), 3: (1, 200)}
        self.assertEqual((farm.solo(), farm.warming(), farm.left()), (3, (1, 2), (6, 3)))


class GamesNowTests(unittest.TestCase):
    """What runs at a given minute of the session."""

    def games(self, minute, drops=None, playing=0, games=(730, 570), **fields):
        account = Account(1, "t", "u", "p", games, 0, None, 0, 0, farm_cards=drops is not None, **fields)
        session = Session(account=account)
        session.farm.drops = drops
        session.games_since = 1000.0
        if playing:
            session.job = jobs.AchievementJob([playing])
            session.job.playing = playing
        with mock.patch.object(steam_manager.time, "monotonic", return_value=1000.0 + minute * 60):
            return steam_manager.SteamSessionManager._games_now(session)[0]

    def test_hours_go_on_beside_achievements(self):
        self.assertEqual(self.games(0, playing=10), (10, 730, 570))

    def test_cards_and_hours_take_turns(self):
        drops = {440: (1, 500), 20: (1, 5)}
        self.assertEqual(self.games(5, drops, playing=10), (440,))
        self.assertEqual(self.games(35, drops, playing=10), (10, 730, 570, 20))
        self.assertEqual(self.games(65, drops, playing=10), (440,))

    def test_warming_games_run_with_the_owners_games(self):
        self.assertEqual(self.games(5, {20: (1, 5)}), (730, 570, 20))

    def test_a_long_list_leaves_room_for_warming_games(self):
        games = self.games(5, {900 + i: (1, 0) for i in range(5)}, games=tuple(range(1, 33)))
        self.assertEqual(len(games), 32)
        self.assertTrue(set(range(900, 905)) <= set(games))


class IdleTests(unittest.TestCase):
    def test_no_achievement_right_after_the_game_comes_back(self):
        job = jobs.AchievementJob([10])
        job.playing = 10
        with mock.patch.object(jobs.time, "monotonic", return_value=5000.0):
            job.step(None, 1, (440,))  # the card game runs alone, the achievement was due long ago
            job.step(None, 1, (10,))
        self.assertIsNone(job._call)
        self.assertEqual(job._next, 5000.0 + jobs.FIRST_UNLOCK[0])


class JobTests(ManagerCase):
    def setUp(self):
        super().setUp()

        class Yielding(steam_manager.TokenSteamClient):
            def sleep(self, seconds):
                gevent.sleep(min(seconds, 0.005))

        for patch in (mock.patch.object(steam_manager, "TokenSteamClient", Yielding),
                      mock.patch.object(jobs, "SCAN_PAUSE", 0.0),
                      mock.patch.object(jobs, "FIRST_UNLOCK", (0.05, 0.05)),
                      mock.patch.object(jobs, "NEXT_UNLOCK", (0.05, 0.05)),
                      mock.patch.object(jobs, "CARD_CHECK_SECONDS", 0.1)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_cards_replace_the_game_list_until_they_drop(self):
        drops = [{440: 1}]
        with mock.patch.object(library, "access_token", lambda *a: "web"), \
                mock.patch.object(library, "owned_games", lambda *a: {440: 500}), \
                mock.patch.object(library, "card_drops", lambda *a: drops[0]):
            self.manager.set_farm_cards(self.account.id, True)
            self.account = self.database.get_account(self.account.id)
            self.start()
            self.wait_status(SessionStatus.ACTIVE)
            client = self.world.clients[0]
            self.wait_for(lambda: client.played == [440], "card game")
            snapshot = self.manager.get_snapshot(self.account.id)
            self.assertEqual((snapshot.cards_left, snapshot.cards_now), ((1, 1), True))
            drops[0] = {}
            self.wait_for(lambda: client.played == [730, 570], "usual games")
        self.assertFalse(self.database.get_account(self.account.id).farm_cards)

    def test_unlocks_one_at_a_time_while_the_game_runs(self):
        locked = {10: 0, 20: 2}
        unlocked_while_running = []

        def unlock(client, steam_id, app_id, limit):
            if limit:
                unlocked_while_running.append(client.played[0] == app_id)
                locked[app_id] -= 1
            return limit, 0, locked[app_id]

        with mock.patch.object(library, "owned_games", lambda *a: {20: 0, 10: 5}), \
                mock.patch.object(achievements, "unlock", unlock):
            self.assertFalse(self.manager.start_achievements(self.account.id))
            self.start()
            self.wait_status(SessionStatus.ACTIVE)
            self.assertTrue(self.manager.start_achievements(self.account.id))
            self.assertEqual(self.database.get_account(self.account.id).achievement_job, "all")
            self.wait_for(lambda: self.manager.get_snapshot(self.account.id).achievements is None, "job end")
            client = self.world.clients[0]
            self.wait_for(lambda: client.played == [730, 570], "usual games")
        self.assertEqual(unlocked_while_running, [True, True])
        self.assertEqual(self.database.get_account(self.account.id).achievement_job, "")

    def test_job_is_carried_over_to_the_next_start(self):
        self.database.set_achievement_job(self.account.id, "730")
        self.account = self.database.get_account(self.account.id)
        with mock.patch.object(achievements, "unlock", lambda *a: (0, 0, 0)):
            self.start()
            self.wait_status(SessionStatus.ACTIVE)
            self.wait_for(lambda: not self.database.get_account(self.account.id).achievement_job, "job end")


if __name__ == "__main__":
    unittest.main()
