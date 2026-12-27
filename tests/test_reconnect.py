"""Supervisor behaviour with a fake Steam: drops, rejected tokens, automatic Guard codes, kicks."""

import base64
import dataclasses
import os
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from steam.enums import EResult
from steam.enums.emsg import EMsg

from src.i18n import t
from src.steam import steam_manager
from src.steam.auth import AuthError
from src.steam.guard import generate_code
from src.steam.steam_manager import SessionStatus, SteamSessionManager
from src.storage import Database

NOW = 1700000000.0


class World:
    """Everything the fake Steam does, scripted per test."""

    def __init__(self):
        self.guard_type = None
        self.valid_codes = set()
        self.begin_calls = 0
        self.begin_errors = []
        self.submitted = []
        self.logon_results = []
        self.logon_tokens = []
        self.logon_hook = None
        self.clients = []
        self.tokens_issued = 0
        self.approved = False
        self.expire_submits = 0
        self.submit_errors = []   # raised by the next submit_code calls, before anything else
        self.poll_errors = []     # raised by the next poll calls


def make_fakes(world):
    class FakeAuth:
        def __init__(self):
            self.interval = 0.01
            self.steam_id = 76561198000000001
            self.accepted = False

        def begin(self, username, password):
            world.begin_calls += 1
            if world.begin_errors:
                raise world.begin_errors.pop(0)
            self.accepted = world.guard_type not in ("mobile", "email", "confirmation")
            return world.guard_type

        def submit_code(self, code):
            world.submitted.append(code)
            if world.submit_errors:
                raise world.submit_errors.pop(0)
            if world.guard_type == "confirmation":
                raise AuthError(t("steam.auth.confirm_in_app"))
            if world.expire_submits:
                world.expire_submits -= 1
                raise AuthError("Запрос входа истёк.", 27)
            if code not in world.valid_codes:
                raise AuthError("Неверный код Steam Guard.", 88)
            self.accepted = True

        def poll(self):
            if world.poll_errors:
                raise world.poll_errors.pop(0)
            if world.guard_type == "confirmation" and world.approved:
                self.accepted = True
            if not self.accepted:
                return None
            world.tokens_issued += 1
            return "token-{0}".format(world.tokens_issued)

        def close(self):
            pass

    class FakeClient:
        def __init__(self):
            world.clients.append(self)
            self.connected = False
            self.logged_on = False
            self.handlers = {}
            self.played = None
            self.disconnects = 0
            self.connection = types.SimpleNamespace(disconnect=lambda: None)

        def on(self, emsg, handler):
            self.handlers[emsg] = handler

        def login_token(self, username, steam_id, token, cancelled=None):
            world.logon_tokens.append(token)
            result = world.logon_results.pop(0) if world.logon_results else EResult.OK
            if result == EResult.OK:
                self.connected = self.logged_on = True
                if world.logon_hook:
                    world.logon_hook(self)
            return result

        def set_played_games(self, app_ids, custom_name=""):
            self.played = list(app_ids)

        def sleep(self, seconds):
            time.sleep(min(seconds, 0.005))

        def disconnect(self):
            self.disconnects += 1
            self.connected = self.logged_on = False

        def drop(self):
            self.connected = self.logged_on = False

        def say(self, emsg, **body):
            self.handlers[emsg](types.SimpleNamespace(body=types.SimpleNamespace(**body)))

    return FakeAuth, FakeClient


class ManagerCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.database = Database(Path(temp.name) / "test.sqlite3")
        self.addCleanup(self.database.close)
        self.world = World()
        auth_class, client_class = make_fakes(self.world)
        patches = [
            mock.patch.object(steam_manager, "SteamAuth", auth_class),
            mock.patch.object(steam_manager, "TokenSteamClient", client_class),
            mock.patch.object(steam_manager.steam_clock, "now", lambda force=False: NOW),
            mock.patch.object(steam_manager, "seconds_to_next_window", lambda moment: 0.01),
            mock.patch.object(steam_manager, "RECONNECT_FIRST_DELAY", 0.01),
            mock.patch.object(steam_manager, "RECONNECT_MAX_DELAY", 0.05),
            mock.patch.object(steam_manager, "THROTTLE_DELAY", 0.1),
            mock.patch.object(steam_manager, "STABLE_AFTER", 0.0),
            mock.patch.object(steam_manager, "LOGON_SPACING", 0.0),
            mock.patch.object(steam_manager, "OUTAGE_ALERT_AFTER", 0.05),
            mock.patch.object(steam_manager, "AUTH_TIMEOUT", 0.3),
            mock.patch.object(steam_manager, "SHUTDOWN_JOIN_TIMEOUT", 2.0),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.manager = SteamSessionManager(self.database)
        self.addCleanup(self.manager.shutdown)
        self.secret = base64.b64encode(os.urandom(20)).decode()
        self.account = self.database.create_account("Main", "login", "pw", [730, 570])

    def with_secret(self):
        self.account = self.database.update_account(self.account.id, "shared_secret", self.secret)
        self.world.valid_codes = {generate_code(self.secret, NOW)}

    def start(self):
        self.manager.start(self.account)

    def status(self):
        return self.manager.get_snapshot(self.account.id).status

    def wait_for(self, predicate, what, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.005)
        self.fail("не дождались: {0} (статус {1})".format(what, self.manager.get_snapshot(self.account.id)))

    def wait_status(self, status, timeout=5.0):
        self.wait_for(lambda: self.status() == status, "статус " + status, timeout)

    def wait_clients(self, count):
        self.wait_for(lambda: len(self.world.clients) >= count, "{0}-й клиент Steam".format(count))

    def drain_alerts(self):
        alerts = []
        while not self.manager.alerts.empty():
            alerts.append(self.manager.alerts.get_nowait())
        return alerts

    def stop_and_wait(self):
        self.manager.stop(self.account.id)
        self.wait_status(SessionStatus.STOPPED)


class ReconnectTests(ManagerCase):
    def test_drop_reconnects_with_the_token_and_no_new_login(self):
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        first = self.world.clients[0]
        self.assertEqual(first.played, [730, 570])

        first.drop()
        self.wait_clients(2)
        self.wait_status(SessionStatus.ACTIVE)

        self.assertEqual(self.world.begin_calls, 1)
        self.assertEqual(self.world.logon_tokens, ["token-1", "token-1"])
        self.assertEqual(self.world.clients[1].played, [730, 570])
        self.assertGreaterEqual(first.disconnects, 1)
        self.assertEqual(self.drain_alerts(), [])
        stats = self.database.get_account_stats(self.account.id)
        self.assertEqual(stats.completed_sessions, 1)
        self.assertTrue(stats.is_active)

        self.stop_and_wait()
        stats = self.database.get_account_stats(self.account.id)
        self.assertEqual(stats.completed_sessions, 2)
        self.assertFalse(stats.is_active)

    def test_token_survives_stop_and_start_but_not_a_password_change(self):
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.stop_and_wait()

        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.assertEqual(self.world.begin_calls, 1)
        self.stop_and_wait()

        self.account = dataclasses.replace(self.account, password="changed")
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.assertEqual(self.world.begin_calls, 2)
        self.stop_and_wait()

        self.manager.forget_account(self.account.id)
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.assertEqual(self.world.begin_calls, 3)

    def test_transient_results_retry_with_the_same_token(self):
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.world.logon_results = [EResult.Timeout, EResult.ServiceUnavailable]
        self.world.clients[0].drop()
        self.wait_clients(4)
        self.wait_status(SessionStatus.ACTIVE)
        self.assertEqual(self.world.begin_calls, 1)
        self.assertEqual(set(self.world.logon_tokens), {"token-1"})

    def test_rate_limit_waits_long_and_never_falls_back_to_password(self):
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.world.logon_results = [EResult.RateLimitExceeded]
        started = time.monotonic()
        self.world.clients[0].drop()
        self.wait_clients(3)
        self.wait_status(SessionStatus.ACTIVE)
        self.assertGreaterEqual(time.monotonic() - started, 0.1)
        self.assertEqual(self.world.begin_calls, 1)

    def test_stop_during_backoff_is_immediate(self):
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.world.logon_results = [EResult.RateLimitExceeded] * 5
        self.world.clients[0].drop()
        self.wait_status(SessionStatus.RECONNECTING)
        self.wait_clients(2)
        started = time.monotonic()
        self.stop_and_wait()
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertFalse(self.database.get_account_stats(self.account.id).is_active)

    def test_outage_alert_is_sent_once_and_recovery_follows(self):
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.world.logon_results = [EResult.Timeout] * 12
        self.world.clients[0].drop()
        self.wait_for(lambda: self.manager.alerts.qsize() >= 2, "оповещения об обрыве и восстановлении")
        self.wait_status(SessionStatus.ACTIVE)
        alerts = self.drain_alerts()
        self.assertEqual([item[3] for item in alerts], ["warning", "ok"])
        self.assertTrue(alerts[0][2].startswith(t("steam.alert.outage", duration="@", attempt=0).split("@")[0]))
        self.assertTrue(alerts[1][2].startswith(t("steam.alert.restored", duration="@").split("@")[0]))

    def test_network_errors_during_password_login_do_not_exhaust_the_budget(self):
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.world.logon_results = [EResult.AccessDenied]
        self.world.begin_errors = [AuthError("нет сети", transient=True) for _ in range(8)]
        self.world.clients[0].drop()
        self.wait_for(lambda: self.world.begin_calls >= 10, "10 попыток входа")
        self.wait_status(SessionStatus.ACTIVE)
        # 1 initial login + 8 network failures + 1 success; the hourly password-login budget is untouched.
        self.assertEqual(self.world.begin_calls, 10)


class GuardTests(ManagerCase):
    def test_rejected_token_triggers_password_login_with_automatic_code(self):
        self.world.guard_type = "mobile"
        self.with_secret()
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.assertEqual(self.world.submitted, [generate_code(self.secret, NOW)])

        self.world.logon_results = [EResult.AccessDenied]
        self.world.clients[0].drop()
        self.wait_clients(3)
        self.wait_status(SessionStatus.ACTIVE)

        self.assertEqual(self.world.begin_calls, 2)
        self.assertEqual(self.world.submitted, [generate_code(self.secret, NOW)] * 2)
        self.assertEqual(self.world.logon_tokens, ["token-1", "token-1", "token-2"])
        self.assertEqual(self.drain_alerts(), [])

    def test_rejected_automatic_code_falls_back_to_manual_entry(self):
        self.world.guard_type = "mobile"
        self.account = self.database.update_account(self.account.id, "shared_secret", self.secret)
        self.start()
        self.wait_status(SessionStatus.AWAITING_GUARD)
        self.assertEqual(len(self.world.submitted), 3)
        self.assertEqual(self.manager.get_snapshot(self.account.id).error, t("steam.session.auto_code_rejected"))
        self.assertEqual(self.drain_alerts(), [])

        self.world.valid_codes = {"ABCDE"}
        snapshot = self.manager.submit_guard_code("ABCDE", self.account.id)
        self.assertEqual(snapshot.status, SessionStatus.CONNECTING)
        self.wait_status(SessionStatus.ACTIVE)
        self.assertEqual(self.world.submitted[-1], "ABCDE")

    def test_background_manual_code_alerts_once_and_waits_without_deadline(self):
        self.world.guard_type = "mobile"
        self.world.valid_codes = {"GOOD"}
        self.start()
        self.wait_status(SessionStatus.AWAITING_GUARD)
        self.manager.submit_guard_code("GOOD", self.account.id)
        self.wait_status(SessionStatus.ACTIVE)

        self.world.logon_results = [EResult.AccessDenied]
        self.world.clients[0].drop()
        self.wait_status(SessionStatus.AWAITING_GUARD)
        alerts = self.drain_alerts()
        self.assertEqual(len(alerts), 1)
        self.assertIn(t("steam.hint.mobile"), alerts[0][2])

        time.sleep(0.6)  # twice the interactive deadline
        self.assertEqual(self.status(), SessionStatus.AWAITING_GUARD)
        self.assertEqual(self.drain_alerts(), [])

        self.manager.submit_guard_code("GOOD", self.account.id)
        self.wait_status(SessionStatus.ACTIVE)

    def test_expired_request_resubmits_the_typed_code(self):
        self.world.guard_type = "mobile"
        self.world.valid_codes = {"GOOD"}
        self.world.expire_submits = 1
        self.start()
        self.wait_status(SessionStatus.AWAITING_GUARD)
        self.manager.submit_guard_code("GOOD", self.account.id)
        self.wait_status(SessionStatus.ACTIVE)
        self.assertEqual(self.world.begin_calls, 2)
        self.assertEqual(self.world.submitted, ["GOOD", "GOOD"])

    def test_expired_request_does_not_fail_an_automatic_login(self):
        self.world.guard_type = "mobile"
        self.with_secret()
        self.world.expire_submits = 1
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.assertEqual(self.world.begin_calls, 2)

    def test_typing_a_code_while_steam_wants_an_app_confirmation_is_not_fatal(self):
        self.world.guard_type = "confirmation"
        self.start()
        self.wait_status(SessionStatus.AWAITING_GUARD)
        self.manager.submit_guard_code("123", self.account.id)
        self.wait_for(lambda: self.world.submitted == ["123"] and self.status() == SessionStatus.AWAITING_GUARD,
                      "возврат к ожиданию подтверждения")
        self.assertEqual(self.manager.get_snapshot(self.account.id).error, t("steam.auth.confirm_in_app"))
        self.world.approved = True
        self.wait_status(SessionStatus.ACTIVE)

    def test_a_code_typed_long_after_the_request_ran_out_still_works(self):
        self.world.guard_type = "mobile"
        self.world.valid_codes = {"GOOD"}
        self.start()
        self.wait_for(lambda: self.manager.get_snapshot(self.account.id).login_lapsed, "the request running out")
        self.assertEqual(self.status(), SessionStatus.AWAITING_GUARD)
        self.assertEqual(self.world.begin_calls, 1)
        self.assertTrue(self.database.get_account(self.account.id).autostart)
        self.manager.submit_guard_code("GOOD", self.account.id)
        self.wait_status(SessionStatus.ACTIVE)
        self.assertEqual(self.world.begin_calls, 2)

    def test_a_new_login_can_be_requested_after_the_old_one_ran_out(self):
        self.world.guard_type = "confirmation"
        self.start()
        self.wait_for(lambda: self.manager.get_snapshot(self.account.id).login_lapsed, "the request running out")
        self.manager.renew_login(self.account.id)
        self.wait_for(lambda: self.world.begin_calls == 2 and self.status() == SessionStatus.AWAITING_GUARD, "new one")
        self.world.approved = True
        self.wait_status(SessionStatus.ACTIVE)

    def test_the_owner_is_reminded_when_a_login_stays_unanswered(self):
        self.world.guard_type = "mobile"
        with mock.patch.object(steam_manager, "LOGIN_RENEW_SECONDS", 0.1):
            self.start()
            self.wait_for(lambda: self.manager.alerts.qsize() == 1, "reminder")
        self.assertIn(t("steam.hint.mobile"), self.drain_alerts()[0][2])

    def test_refusals_in_the_background_are_retried(self):
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        with mock.patch.object(steam_manager, "SLOW_RETRY", 0.05):
            self.world.logon_results = [EResult.AccessDenied]
            self.world.begin_errors = [AuthError("odd", 42)]
            self.world.clients[0].drop()
            self.wait_for(lambda: self.world.begin_calls == 3, "another login")
            self.wait_status(SessionStatus.ACTIVE)

    def test_too_many_password_logins_wait_instead_of_stopping(self):
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        with mock.patch.object(steam_manager, "CREDENTIAL_AUTHS_PER_HOUR", 1):
            self.world.logon_results = [EResult.AccessDenied]
            self.world.clients[0].drop()
            self.wait_for(lambda: self.world.begin_calls == 2, "second login")
            self.wait_status(SessionStatus.RECONNECTING)
            snapshot = self.manager.get_snapshot(self.account.id)
            self.assertGreater(snapshot.retry_at - time.time(), 3000)
        self.assertTrue(self.database.get_account(self.account.id).autostart)

    def test_password_rejection_is_fatal_and_not_retried(self):
        self.world.begin_errors = [AuthError("Steam не принял логин или пароль (код 5).", 5)]
        self.start()
        self.wait_status(SessionStatus.ERROR)
        time.sleep(0.1)
        self.assertEqual(self.world.begin_calls, 1)
        self.assertEqual(len(self.world.clients), 0)


class LoginRoundTests(ManagerCase):
    """Branches of the Guard/poll loop that a real Steam only reaches under load."""

    def test_transient_error_while_submitting_retries_the_same_code(self):
        self.world.guard_type = "mobile"
        self.with_secret()
        self.world.submit_errors = [AuthError(t("steam.auth.unreachable"), transient=True)]
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.assertEqual(self.world.submitted, [generate_code(self.secret, NOW)] * 2)
        self.assertEqual(self.world.begin_calls, 1)

    def test_a_few_transient_poll_failures_are_ridden_out(self):
        self.world.poll_errors = [AuthError(t("steam.auth.unreachable"), transient=True)] * 3
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.assertEqual(self.world.begin_calls, 1)

    def test_too_many_poll_failures_end_the_round_and_a_later_one_succeeds(self):
        self.world.poll_errors = [AuthError(t("steam.auth.unreachable"), transient=True)] * 3
        with mock.patch.object(steam_manager, "POLL_FAILURES_BEFORE_RETRY", 2):
            self.start()
            self.wait_status(SessionStatus.ACTIVE)
        self.assertEqual(self.world.begin_calls, 2)
        self.assertEqual(self.drain_alerts(), [])

    def test_request_expiring_during_polling_starts_a_new_login_when_a_secret_is_saved(self):
        self.with_secret()
        self.world.poll_errors = [AuthError(t("steam.auth.request_expired"), 27)]
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.assertEqual(self.world.begin_calls, 2)

    def test_a_request_expiring_before_a_code_was_needed_is_simply_repeated(self):
        for code in (27, 9):
            self.world.poll_errors.append(AuthError(t("steam.auth.request_expired"), code))
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.assertEqual(self.world.begin_calls, 3)

    def test_stopping_while_waiting_for_a_code_ends_the_login(self):
        self.world.guard_type = "mobile"
        self.start()
        self.wait_status(SessionStatus.AWAITING_GUARD)
        self.assertEqual(self.manager.cancel_pending(self.account.id), self.account.id)
        self.wait_status(SessionStatus.STOPPED)
        self.assertIsNone(self.manager.cancel_pending(self.account.id))
        self.assertIsNone(self.manager.submit_guard_code("X", self.account.id))


class KickAndPauseTests(ManagerCase):
    def test_logged_in_elsewhere_comes_back_later(self):
        with mock.patch.object(steam_manager, "KICKED_DELAY", 0.2):
            self.start()
            self.wait_status(SessionStatus.ACTIVE)
            client = self.world.clients[0]
            client.say(EMsg.ClientLoggedOff, eresult=int(EResult.LoggedInElsewhere))
            client.drop()
            self.wait_for(lambda: len(self.world.clients) == 2, "second client")
            self.wait_status(SessionStatus.ACTIVE)
        self.assertEqual(self.drain_alerts(), [])

    def test_boosting_resumes_after_the_owner_quits_the_game(self):
        with mock.patch.object(steam_manager, "RESUME_GAMES_INTERVAL", 0.3):
            self.start()
            self.wait_status(SessionStatus.ACTIVE)
            client = self.world.clients[0]
            for blocked in (True, False):  # also twice in a row, faster than the resume interval
                client.say(EMsg.ClientPlayingSessionState, playing_blocked=True, playing_app=730)
                self.wait_status(SessionStatus.PAUSED)
                client.say(EMsg.ClientPlayingSessionState, playing_blocked=False, playing_app=0)
                self.wait_status(SessionStatus.ACTIVE)

    def test_an_unexpected_error_is_retried_not_fatal(self):
        failures = []

        def fail_once(client):
            if not failures:
                failures.append(1)
                raise KeyError("odd")

        original = self.manager._activate

        def activate(session, client):
            fail_once(client)
            original(session, client)

        with mock.patch.object(self.manager, "_activate", activate):
            self.start()
            self.wait_status(SessionStatus.ACTIVE)
        self.assertEqual(len(self.world.clients), 2)
        self.assertTrue(self.database.get_account(self.account.id).autostart)

    def test_first_start_while_another_device_plays_waits_for_it(self):
        self.world.logon_hook = lambda client: client.say(
            EMsg.ClientPlayingSessionState, playing_blocked=True, playing_app=0)
        self.start()
        self.wait_status(SessionStatus.PAUSED)
        self.assertIsNone(self.world.clients[0].played)
        self.assertEqual(len(self.world.clients), 1)

    def test_reconnect_while_another_device_plays_pauses_then_resumes(self):
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.drain_alerts()

        self.world.logon_hook = lambda client: client.say(
            EMsg.ClientPlayingSessionState, playing_blocked=True, playing_app=0)
        self.world.clients[0].drop()
        self.wait_status(SessionStatus.PAUSED)
        second = self.world.clients[1]
        self.assertIsNone(second.played)
        self.assertFalse(self.database.get_account_stats(self.account.id).is_active)

        second.say(EMsg.ClientPlayingSessionState, playing_blocked=False, playing_app=0)
        self.assertEqual(second.played, [730, 570])
        second.say(EMsg.ClientPlayingSessionState, playing_blocked=False, playing_app=730)
        self.assertEqual(self.status(), SessionStatus.ACTIVE)
        self.assertTrue(self.database.get_account_stats(self.account.id).is_active)

    def test_resuming_does_not_depend_on_how_long_the_computer_is_on(self):
        booted, real = time.monotonic(), time.monotonic
        with mock.patch.object(time, "monotonic", lambda: real() - booted):
            self.test_reconnect_while_another_device_plays_pauses_then_resumes()

    def test_games_edited_while_running_are_sent_at_once(self):
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.manager.update_live(self.database.update_account(self.account.id, "games", [440]))
        client = self.world.clients[0]
        self.wait_for(lambda: client.played == [440], "new games")
        self.assertEqual(len(self.world.clients), 1)

    def test_priority_game_runs_alone_after_the_others_had_their_share(self):
        self.database.set_priority(self.account.id, 570, 50)
        self.account = self.database.get_account(self.account.id)
        with mock.patch.object(steam_manager, "ROTATION_SECONDS", 1.0):
            self.start()
            self.wait_status(SessionStatus.ACTIVE)
            client = self.world.clients[0]
            self.wait_for(lambda: client.played == [570], "priority only")
            self.wait_for(lambda: client.played == [570, 730], "everything again")

    def test_hours_are_booked_per_game_and_a_reached_goal_removes_the_game(self):
        self.database.set_goal(self.account.id, 570, 0.5)
        with mock.patch.object(steam_manager, "HOURS_FLUSH_SECONDS", 0.2):
            self.start()
            self.wait_status(SessionStatus.ACTIVE)
            client = self.world.clients[0]
            self.wait_for(lambda: client.played == [730], "goal reached")
        self.assertEqual(self.database.get_account(self.account.id).games, (730,))
        self.manager.stop(self.account.id)
        self.wait_status(SessionStatus.STOPPED)
        hours = self.database.game_hours(self.account.id)
        self.assertGreater(hours[730][0], hours[570][0])
        self.assertGreaterEqual(hours[570][0], 0.5)
        self.assertEqual(hours[570][2], 0)

    def reach_the_last_goal(self):
        self.account = self.database.update_account(self.account.id, "games", [730])
        self.database.set_goal(self.account.id, 730, 0.3)
        self.start()

    def test_the_last_goal_stops_an_account_with_nothing_else_to_do(self):
        with mock.patch.object(steam_manager, "HOURS_FLUSH_SECONDS", 0.1):
            self.reach_the_last_goal()
            self.wait_status(SessionStatus.STOPPED)
        self.assertEqual(self.database.get_account(self.account.id).games, (730,))
        self.assertIn("[app:730]", self.drain_alerts()[0][2])

    def test_the_last_goal_does_not_stop_the_farming(self):
        with mock.patch.object(steam_manager, "HOURS_FLUSH_SECONDS", 0.1), \
                mock.patch.object(self.manager, "_run_jobs"):
            self.account = self.database.set_option(self.account.id, "sticker", True)
            self.reach_the_last_goal()
            client = None
            self.wait_for(lambda: self.world.clients and self.world.clients[0].played == [], "no games")
            client = self.world.clients[0]
            client.say(EMsg.ClientPlayingSessionState, playing_blocked=False, playing_app=0)
            time.sleep(0.1)
            self.assertEqual((self.status(), client.played), (SessionStatus.ACTIVE, []))
            self.assertFalse(self.database.get_account_stats(self.account.id).is_active)  # no empty hours
            self.assertEqual(self.drain_alerts(), [])
            self.assertEqual(self.database.list_events()[0][2],
                             t("steam.alert.goal_farm", game="[app:730]", hours="{0:g}".format(0.3 / 3600)))

            self.database.update_account(self.account.id, "title", "Renamed")  # still editable with no games
            self.manager.update_live(self.database.update_account(self.account.id, "games", [570]))
            self.wait_for(lambda: client.played == [570], "a new game")
            self.wait_for(lambda: self.database.get_account_stats(self.account.id).is_active, "hours again")

            self.manager.update_live(self.database.update_account(self.account.id, "games", []))
            self.wait_for(lambda: client.played == [], "no games again")
            self.manager.set_bonus(self.account.id, "sticker", False)
            self.wait_status(SessionStatus.STOPPED)
        self.assertEqual(self.drain_alerts()[0][2], t("steam.alert.nothing_left"))

    def test_events_of_a_replaced_client_are_ignored(self):
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        first = self.world.clients[0]
        first.drop()
        self.wait_clients(2)
        self.wait_status(SessionStatus.ACTIVE)
        first.say(EMsg.ClientPlayingSessionState, playing_blocked=True, playing_app=0)
        self.assertEqual(self.status(), SessionStatus.ACTIVE)

    def test_shutdown_ends_active_sessions_and_closes_accounting(self):
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.manager.shutdown()
        self.assertFalse(self.database.get_account_stats(self.account.id).is_active)
        self.assertEqual(self.status(), SessionStatus.STOPPED)


class AutostartTests(ManagerCase):
    def remembered(self, account_id=None):
        return self.database.get_account(account_id or self.account.id).autostart

    def test_start_is_remembered_and_a_manual_stop_forgets_it(self):
        self.assertFalse(self.remembered())
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.assertTrue(self.remembered())
        self.stop_and_wait()
        self.assertFalse(self.remembered())

    def test_autopilot_is_switched_on_once_for_older_accounts(self):
        self.manager.autostart()
        self.assertTrue(self.database.get_account(self.account.id).farm_cards)
        self.manager.set_autopilot(self.account.id, False)
        self.manager.autostart()  # the owner's choice stays
        self.assertFalse(self.database.get_account(self.account.id).farm_cards)

    def test_restart_of_the_bot_resumes_only_the_accounts_that_were_running(self):
        other = self.database.create_account("Other", "other", "pw", [440])
        self.start()
        self.wait_status(SessionStatus.ACTIVE)
        self.manager.shutdown()
        self.assertTrue(self.remembered())
        self.assertFalse(self.remembered(other.id))

        restarted = SteamSessionManager(self.database)
        self.addCleanup(restarted.shutdown)
        self.assertEqual(restarted.autostart(), 1)
        self.wait_for(lambda: restarted.get_snapshot(self.account.id).status == SessionStatus.ACTIVE,
                      "автозапуск аккаунта после перезапуска")
        self.assertEqual(restarted.get_snapshot(other.id).status, SessionStatus.IDLE)
        self.assertEqual(restarted.autostart(), 0)

    def test_hard_failure_does_not_repeat_on_every_restart(self):
        self.world.begin_errors = [AuthError("Steam не принял логин или пароль (код 5).", 5)]
        self.start()
        self.wait_status(SessionStatus.ERROR)
        self.assertFalse(self.remembered())

    def test_unattended_start_waits_for_a_code_and_tells_the_owner(self):
        self.world.guard_type = "mobile"
        self.world.valid_codes = {"GOOD"}
        self.database.set_autostart(self.account.id, True)
        self.assertEqual(self.manager.autostart(), 1)
        self.wait_status(SessionStatus.AWAITING_GUARD)
        alerts = self.drain_alerts()
        self.assertEqual(len(alerts), 1)
        self.assertIn(t("steam.hint.mobile"), alerts[0][2])

        time.sleep(0.6)  # twice the deadline of a start the owner is watching
        self.assertEqual(self.status(), SessionStatus.AWAITING_GUARD)
        self.manager.submit_guard_code("GOOD", self.account.id)
        self.wait_status(SessionStatus.ACTIVE)
        self.assertTrue(self.remembered())

    def test_unattended_start_with_a_secret_needs_nobody(self):
        self.world.guard_type = "mobile"
        self.with_secret()
        self.database.set_autostart(self.account.id, True)
        self.manager.autostart()
        self.wait_status(SessionStatus.ACTIVE)
        self.assertEqual(self.drain_alerts(), [])

    def test_unattended_start_while_another_device_plays_pauses_instead_of_failing(self):
        self.world.logon_hook = lambda client: client.say(
            EMsg.ClientPlayingSessionState, playing_blocked=True, playing_app=0)
        self.database.set_autostart(self.account.id, True)
        self.manager.autostart()
        self.wait_status(SessionStatus.PAUSED)
        self.assertTrue(self.remembered())

    def test_unattended_outage_alerts_even_before_the_first_login(self):
        self.world.logon_results = [EResult.Timeout] * 12
        self.database.set_autostart(self.account.id, True)
        self.manager.autostart()
        self.wait_for(lambda: self.manager.alerts.qsize() >= 2, "оповещения об обрыве и восстановлении")
        self.assertEqual([item[3] for item in self.drain_alerts()], ["warning", "ok"])


if __name__ == "__main__":
    unittest.main()
