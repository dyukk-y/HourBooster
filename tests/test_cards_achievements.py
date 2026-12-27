import base64
import json
import time
import unittest
from unittest import mock

import gevent
import vdf
from steam.enums.emsg import EMsg

from src.i18n import t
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
        self.assertEqual((farm.solo(), farm.together()), (0, ()))
        farm.drops = {1: (3, 10), 2: (2, 0), 3: (1, 200)}
        self.assertEqual((farm.solo(), farm.together(), farm.left()), (3, (3, 1, 2), (6, 3)))
        farm.steady_until = 1e9
        self.assertEqual(farm.together(), (1, 2))


class FarmTurnTests(unittest.TestCase):
    """The order in which card games run, minute by minute."""

    def run_farm(self, farm, seconds, others=True, start=0):
        """[(second, game running alone or 0)], one entry per change."""
        turns = []
        for now in range(start, start + seconds):
            farm.tick(float(now), farm.together() + (730,), others)
            if not turns or turns[-1][1] != farm.alone:
                turns.append((now - start, farm.alone))
        return turns

    def farm(self, count, minutes=500):
        farm = jobs.CardFarm()
        farm.drops = {app: (3, minutes) for app in range(1, count + 1)}
        return farm

    def check(self, farm, dropped, now):
        before = farm.drops
        farm.drops = {app: (left - dropped.get(app, 0), minutes) for app, (left, minutes) in before.items()}
        return farm._judge(before, float(now))

    def test_the_fast_way_runs_all_together_then_each_alone(self):
        self.assertEqual(self.run_farm(self.farm(3), 1900), [(0, 0), (1800, 1), (1815, 2), (1830, 3), (1845, 0)])

    def test_the_fast_way_goes_on_while_it_brings_cards(self):
        farm = self.farm(3)
        self.run_farm(farm, 5600)
        self.assertEqual(self.check(farm, {1: 2, 2: 1}, 5600), 3)
        self.assertTrue(farm.fast)

    def test_without_cards_the_steady_way_takes_over_and_the_fast_one_is_tried_again_later(self):
        farm = self.farm(3)
        self.run_farm(farm, 5600)
        self.check(farm, {1: 1}, 5600)
        self.assertFalse(farm.fast)
        self.assertEqual(self.run_farm(farm, 5000, start=5600), [(0, 1), (2700, 0), (3600, 1)])
        farm.tick(5600 + jobs.STEADY_FOR, (), True)
        self.assertTrue(farm.fast)

    def test_a_single_game_runs_alone_all_the_time_when_there_is_nothing_else(self):
        self.assertEqual(self.run_farm(self.farm(1), 9000, others=False), [(0, 1)])

    def test_warming_up_is_not_held_against_the_fast_way(self):
        farm = self.farm(3, minutes=5)
        self.run_farm(farm, 8000)
        self.check(farm, {}, 8000)
        self.assertTrue(farm.fast)

    def test_an_early_card_shows_that_no_warm_up_is_needed(self):
        farm = self.farm(2, minutes=5)
        self.assertEqual(farm.solo(), 0)
        self.check(farm, {1: 1}, 10)
        self.assertEqual(farm.solo(), 1)

    def test_an_interruption_starts_the_round_anew(self):
        farm = self.farm(3)
        self.run_farm(farm, 1820)
        farm.restart()
        self.assertEqual(self.run_farm(farm, 1000, start=2000), [(0, 0)])


class AccessTokenTests(unittest.TestCase):
    def test_a_web_token_is_reused_until_it_fails_or_runs_out(self):
        issued = []

        def ask(client, method, params):
            lifetime = 86400 if len(issued) < 3 else 60
            payload = base64.urlsafe_b64encode(json.dumps(
                {"exp": int(time.time()) + lifetime, "n": len(issued)}).encode()).decode()
            issued.append("h.{0}.s".format(payload))
            return mock.Mock(access_token=issued[-1])

        self.addCleanup(library.forget_access, 7)
        with mock.patch.object(library, "_ask", ask):
            first = library.access_token(None, 7, "refresh")
            self.assertEqual(library.access_token(None, 7, "refresh"), first)
            self.assertNotEqual(library.access_token(None, 7, "other login"), first)
            library.forget_access(7)
            for _ in range(3):
                library.access_token(None, 7, "other login")
            self.assertEqual(len(issued), 3)
            library.forget_access(7)
            library.access_token(None, 7, "refresh")
            library.access_token(None, 7, "refresh")
        self.assertEqual(len(issued), 5)  # a token about to run out is not reused


class GamesNowTests(unittest.TestCase):
    """What runs at a given minute of the session."""

    def games(self, alone=0, drops=None, playing=0, games=(730, 570), **fields):
        account = Account(1, "t", "u", "p", games, 0, None, 0, 0, farm_cards=drops is not None, **fields)
        session = Session(account=account)
        session.farm.drops = drops
        session.farm.steady_until = 1e12
        session.farm.alone = alone
        session.games_since = 1000.0
        if playing:
            session.job = jobs.AchievementJob([playing])
            session.job.playing = playing
        with mock.patch.object(steam_manager.time, "monotonic", return_value=1000.0):
            return steam_manager.SteamSessionManager._games_now(session)[0]

    def test_hours_go_on_beside_achievements(self):
        self.assertEqual(self.games(0, playing=10), (10, 730, 570))

    def test_a_card_game_runs_alone_or_beside_the_others(self):
        drops = {440: (1, 500), 20: (1, 5)}
        self.assertEqual(self.games(440, drops, playing=10), (440,))
        self.assertEqual(self.games(0, drops, playing=10), (10, 730, 570, 20))

    def test_a_long_list_leaves_room_for_warming_games(self):
        games = self.games(0, {900 + i: (1, 0) for i in range(5)}, games=tuple(range(1, 33)))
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
                      mock.patch.object(jobs, "NEXT_UNLOCK", ((0.05, 0.05),) * 3),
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
            self.assertEqual((snapshot.cards_left, snapshot.cards_now), ((1, 1), "cards"))
            drops[0] = {}
            self.wait_for(lambda: client.played == [730, 570], "usual games")
        self.assertTrue(self.database.get_account(self.account.id).farm_cards)  # new games may bring new cards
        self.assertEqual(self.manager.get_snapshot(self.account.id).cards_state, "done")
        self.assertEqual([event[2] for event in self.database.list_events()], [t("steam.alert.cards_done")])
        self.assertEqual(self.drain_alerts(), [])

    def test_the_fast_way_over_a_session(self):
        drops = [{10: 2, 20: 1, 30: 1}]
        with mock.patch.object(library, "access_token", lambda *a: "web"), \
                mock.patch.object(library, "owned_games", lambda *a: {10: 500, 20: 500, 30: 500}), \
                mock.patch.object(library, "card_drops", lambda *a: drops[0]), \
                mock.patch.object(jobs, "TOGETHER_SECONDS", 0.3), mock.patch.object(jobs, "SWEEP_SECONDS", 0.1), \
                mock.patch.object(jobs, "SWEEP_CHECK_DELAY", 0.0):
            self.manager.set_farm_cards(self.account.id, True)
            self.manager.set_bonus(self.account.id, "craft_badges", True)
            self.account = self.database.get_account(self.account.id)
            self.start()
            self.wait_status(SessionStatus.ACTIVE)
            client = self.world.clients[0]
            self.wait_for(lambda: client.played == [730, 570, 10, 20, 30], "all together")
            for game in (10, 20, 30):
                self.wait_for(lambda: client.played == [game], "one alone")
                client.say(EMsg.ClientPlayingSessionState, playing_blocked=False, playing_app=game)
                client.say(EMsg.ClientPlayingSessionState, playing_blocked=False, playing_app=0)
                self.assertEqual(self.status(), SessionStatus.ACTIVE)  # our own switching is not a pause
            drops[0] = {10: 1, 20: 1, 30: 1}
            self.wait_for(lambda: self.manager.get_snapshot(self.account.id).cards_dropped == 1, "a card")
            self.assertEqual(self.manager.get_snapshot(self.account.id).cards_now, "fast")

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

    def test_left_out_games_are_not_touched(self):
        self.database.set_option(self.account.id, "achievement_skip", [20])
        self.account = self.database.get_account(self.account.id)
        visited = []

        def unlock(client, steam_id, app_id, limit):
            visited.append(app_id)
            return 0, 0, 0

        with mock.patch.object(library, "owned_games", lambda *a: {20: 0, 10: 5}), \
                mock.patch.object(achievements, "unlock", unlock):
            self.start()
            self.wait_status(SessionStatus.ACTIVE)
            self.manager.start_achievements(self.account.id)
            self.wait_for(lambda: self.manager.get_snapshot(self.account.id).achievements is None, "job end")
        self.assertEqual(visited, [10])

    def test_bonuses_run_only_when_wanted_and_report(self):
        asked = []

        def bonuses(steam_id, token, wanted, owned):
            asked.append((wanted, owned))
            return {"free_games": ["Some Game"], "craft_badges": None}

        with mock.patch.object(library, "access_token", lambda *a: "web"), \
                mock.patch.object(library, "owned_games", lambda *a: {5: 1}), \
                mock.patch.object(library, "bonuses", bonuses):
            self.start()
            self.wait_status(SessionStatus.ACTIVE)
            time.sleep(0.1)
            self.assertEqual(asked, [])
            self.database.set_option(self.account.id, "craft_badges", True)
            self.manager.set_bonus(self.account.id, "free_games", True)
            self.wait_for(lambda: self.manager.get_snapshot(self.account.id).bonus_failed, "the check")
        self.assertEqual(asked, [(("free_games", "craft_badges"), (5,))])
        self.assertIn("Some Game", self.database.list_events()[0][2])
        self.assertEqual(self.drain_alerts(), [])

    def test_achievement_errors_are_retried_and_do_not_end_the_job(self):
        asked, broken = [], [True, True]

        def unlock(client, steam_id, app_id, limit):
            asked.append(app_id)
            if app_id == 10 or (app_id == 20 and broken and broken.pop()):
                raise achievements.AchievementError("no answer")
            return 0, 0, 0

        with mock.patch.object(library, "owned_games", lambda *a: {10: 0, 20: 0, 30: 0}), \
                mock.patch.object(achievements, "unlock", unlock), \
                mock.patch.object(jobs, "RETRY_SECONDS", 0.0), mock.patch.object(jobs, "ACHIEVEMENT_BREAK", 0.0):
            self.start()
            self.wait_status(SessionStatus.ACTIVE)
            self.manager.start_achievements(self.account.id)
            self.wait_for(lambda: self.manager.get_snapshot(self.account.id).achievements is None, "job end")
        self.assertEqual((asked.count(10), asked.count(20), asked.count(30)), (3, 3, 1))
        self.assertEqual(self.drain_alerts(), [])

    def test_two_bonus_checks_never_run_together(self):
        running, most, checks = [], [], []

        def bonuses(steam_id, token, wanted, owned):
            running.append(1)
            most.append(len(running))
            time.sleep(0.1)
            running.pop()
            checks.append(wanted)
            return {name: False for name in wanted}

        with mock.patch.object(library, "access_token", lambda *a: "web"), \
                mock.patch.object(library, "owned_games", lambda *a: {}), \
                mock.patch.object(library, "bonuses", bonuses):
            self.start()
            self.wait_status(SessionStatus.ACTIVE)
            self.manager.set_bonus(self.account.id, "craft_badges", True)
            self.wait_for(lambda: running, "first check")
            self.manager.set_bonus(self.account.id, "sticker", True)
            self.stop_and_wait()
            self.account = self.database.get_account(self.account.id)
            self.start()
            self.wait_for(lambda: len(checks) == 2, "second check")
        self.assertEqual((max(most), checks[1]), (1, ("sticker", "craft_badges")))

    def test_a_broken_extra_never_interrupts_the_boost(self):
        with mock.patch.object(library, "access_token", lambda *a: "web"), \
                mock.patch.object(library, "owned_games", lambda *a: {}), \
                mock.patch.object(library, "card_drops", mock.Mock(side_effect=RuntimeError)), \
                mock.patch.object(library, "bonuses", mock.Mock(side_effect=RuntimeError)):
            self.manager.set_autopilot(self.account.id, True)
            self.account = self.database.get_account(self.account.id)
            self.start()
            self.wait_for(lambda: self.manager.get_snapshot(self.account.id).cards_state == "failing"
                          and self.manager.get_snapshot(self.account.id).bonus_failed, "both failures")
            with mock.patch.object(self.manager, "_run_jobs", side_effect=RuntimeError) as run, \
                    self.assertLogs("src.steam.steam_manager", "ERROR"):
                self.wait_for(lambda: run.called, "a bug in the extras")
            time.sleep(0.1)
        self.assertEqual((self.status(), len(self.world.clients)), (SessionStatus.ACTIVE, 1))

    def test_the_check_reads_everything_and_reports_what_failed(self):
        unlock = mock.Mock(return_value=(0, 1, 4))
        with mock.patch.object(library, "access_token", lambda *a: "web"), \
                mock.patch.object(library, "owned_games", lambda *a: {1: 1, 2: 2}), \
                mock.patch.object(library, "card_drops", lambda *a: {440: 3, 10: 1}), \
                mock.patch.object(library, "check_store", mock.Mock(side_effect=library.LibraryError("HTTP 401"))), \
                mock.patch.object(achievements, "unlock", unlock):
            self.manager.start_check(self.account.id)  # not connected: nothing happens
            self.assertIsNone(self.manager.get_snapshot(self.account.id).check)
            self.start()
            self.wait_status(SessionStatus.ACTIVE)
            self.manager.start_check(self.account.id)
            self.wait_for(lambda: self.manager.get_snapshot(self.account.id).check_done, "the check")
            self.assertEqual(self.manager.get_snapshot(self.account.id).check, {
                "library": (True, 2), "access": (True, True), "cards": (True, (4, 2)),
                "store": (False, "HTTP 401"), "achievements": (True, (730, 4))})
            unlock.assert_called_once_with(mock.ANY, mock.ANY, 730, 0)  # 0: look, do not unlock

            with mock.patch.object(library, "access_token", mock.Mock(side_effect=ValueError("secret"))):
                self.manager.start_check(self.account.id)
                self.wait_for(lambda: self.manager.get_snapshot(self.account.id).check_done, "second check")
            check = self.manager.get_snapshot(self.account.id).check
        self.assertEqual((check["access"], check["cards"][0], check["library"]), ((False, "ValueError"), False, (True, 2)))

    def test_autopilot_does_everything_but_achievements(self):
        self.manager.set_autopilot(self.account.id, True)
        account = self.database.get_account(self.account.id)
        self.assertEqual((account.farm_cards, account.sticker, account.free_games), (True, True, True))
        self.assertEqual((account.craft_badges, account.achievement_job), (True, ""))


class FakeWeb:
    """Answers requests by the end of the path and records what was posted."""

    def __init__(self, answers):
        self.answers, self.posted = answers, []
        self.cookies = library._web(1, "x").cookies

    def get(self, url, **kwargs):
        return self.answer(url)

    def post(self, url, **kwargs):
        self.posted.append((url, kwargs.get("data")))
        return self.answer(url)

    def answer(self, url):
        body = next(value for key, value in self.answers.items() if key in url)
        return mock.Mock(ok=True, status_code=200, text=body, json=lambda: body)


class BonusWebTests(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(library, "WEB_PAUSE", 0)
        patch.start()
        self.addCleanup(patch.stop)
        for memory in (library._queue_walked, library._shop, library._claimed_packages):
            memory.clear()

    def test_only_a_paid_game_given_away_is_added(self):
        def details(kind, price=0, saving="-100% ", licence=True):
            return {"type": kind, "name": "N", "package_groups": [{"subs": [
                {"packageid": 1, "percent_savings_text": " ", "price_in_cents_with_discount": 699, "is_free_license": False},
                {"packageid": 77, "percent_savings_text": saving, "price_in_cents_with_discount": price,
                 "is_free_license": licence}]}]}

        self.assertEqual(library.giveaway_package(details("game")), 77)
        self.assertIsNone(library.giveaway_package(details("dlc")))
        dlc = {**details("dlc"), "fullgame": {"appid": "10", "name": "Base"}}
        self.assertEqual((library.giveaway_package(dlc, {10}), library.giveaway_package(dlc, {11})), (77, None))
        self.assertIsNone(library.giveaway_package(details("game", 599, "-80% ", False)))

        rows = "".join('<a href="#" data-ds-appid="{0}"><div data-price-final="0" data-discount="{1}"></div></a>'.format(
            app, discount) for app, discount in ((10, 100), (20, 100), (30, 80)))
        http = FakeWeb({"search/results": {"results_html": rows}, "addfreelicense": [],
                        "appdetails": {"20": {"success": True, "data": details("game")}}})
        self.assertEqual(library.claim_giveaways(http, {10}), ["N"])
        (url, data), = http.posted
        self.assertTrue(url.endswith("/addfreelicense/77"))
        self.assertTrue(data["sessionid"])
        self.assertEqual(library.claim_giveaways(http, {10}), [])  # not twice, even when it is not listed as owned

    def test_ordinary_badges_are_crafted_and_foil_ones_are_not(self):
        page = ('g_steamID = "1" <a class="badge_craft_button" href="https://steamcommunity.com/id/x/gamecards/440/">'
                '<a class="badge_craft_button" href="https://steamcommunity.com/id/x/gamecards/570/?border=1">')
        pages = [page, page.replace("440", "2000"), 'g_steamID = "1"']  # crafting brought a set of sale cards
        http = FakeWeb({"ajaxcraftbadge": {"success": 1}})
        http.get = lambda url, **kwargs: mock.Mock(text=pages.pop(0))
        self.assertEqual(library.craft_badges(http, 1), 2)
        self.assertEqual([data["appid"] for _, data in http.posted], [440, 2000])

    def test_a_refused_badge_is_not_tried_forever(self):
        page = 'g_steamID = "1" <a class="badge_craft_button" href="https://steamcommunity.com/id/x/gamecards/440/">'
        http = FakeWeb({"ajaxcraftbadge": {"success": 2}, "/badges/": page})
        self.assertEqual((library.craft_badges(http, 1), len(http.posted)), (0, 1))

    def gifts(self, claimable, redeem_status=200):
        """The posted addresses and the number of gifts; ``claimable`` answers "is there a sale item" in turn."""
        shop = [{"defid": 1, "type": 1, "active": True, "point_cost": "0"},
                {"defid": 2, "type": 1, "active": True, "point_cost": "100"},
                {"defid": 3, "type": 6, "active": True, "point_cost": "0"}]
        http = FakeWeb({"/ClaimItem": {"response": {"communityitemid": "9"}}, "SkipDiscoveryQueueItem": {},
                        "GetDiscoveryQueue": {"response": {"appids": [10, 20]}},
                        "QueryRewardItems": {"response": {"definitions": shop, "next_cursor": ""}},
                        "RedeemPoints": {"response": {"communityitemid": "5"}}})
        answer = http.answer

        def answers(url):
            if "CanClaimItem" in url:
                return mock.Mock(json=lambda: {"response": {"can_claim": claimable.pop(0)}})
            reply = answer(url)
            if "RedeemPoints" in url:
                reply.status_code = redeem_status
                reply.ok = redeem_status == 200
            return reply

        http.answer = answers
        taken = library.claim_gifts(http, 1, "t")
        return taken, [(url.split("/")[4], (data or {}).get("defid")) for url, data in http.posted]

    def test_gifts_walk_the_queue_once_a_day_and_never_spend_points(self):
        taken, posted = self.gifts([False, True, True, True, False])
        self.assertEqual(taken, 4)  # three stickers and one free shop item
        self.assertEqual([name for name, _ in posted],
                         ["SkipDiscoveryQueueItem"] * 2 + ["ClaimItem"] * 3 + ["RedeemPoints"])
        self.assertEqual(posted[-1][1], 1)
        self.assertEqual(self.gifts([False]), (0, []))

    def test_a_gift_is_tried_again_after_an_access_error(self):
        self.assertEqual(self.gifts([False, False], redeem_status=401)[0], 0)
        self.assertEqual(self.gifts([False])[0], 1)


if __name__ == "__main__":
    unittest.main()
