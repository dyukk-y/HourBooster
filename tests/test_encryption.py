import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.steam.session import fingerprint
from src.steam.steam_manager import SteamSessionManager
from src.storage import Database, StorageError

SECRET = "c2VjcmV0c2VjcmV0c2VjcmV0"
KEY = "a-long-test-passphrase"


class EncryptionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "t.sqlite3"

    def open(self, key=KEY):
        with mock.patch.dict(os.environ, {"SECRET_KEY": key}):
            database = Database(self.path)
        self.addCleanup(database.close)
        return database

    def on_disk(self):
        return b"".join(p.read_bytes() for p in self.path.parent.iterdir())

    def test_old_plain_database_is_encrypted_and_still_readable(self):
        plain = self.open("")
        account = plain.create_account("Main", "login", "hunter2-password", [730])
        plain.update_account(account.id, "shared_secret", SECRET)
        plain.set_settings({"telegram_token": "123:telegram-token"})
        plain.save_token(account.id, "print", "refresh-token", 1)
        self.assertIsNone(plain.load_token(account.id))
        plain.close()

        database = self.open()
        for secret in (b"hunter2-password", SECRET.encode(), b"123:telegram-token"):
            self.assertNotIn(secret, self.on_disk())
        loaded = database.get_account(account.id)
        self.assertEqual((loaded.password, loaded.shared_secret), ("hunter2-password", SECRET))
        self.assertEqual(database.get_setting("telegram_token"), "123:telegram-token")

    def test_token_survives_a_restart_and_is_deleted_with_the_account(self):
        database = self.open()
        account = database.create_account("Main", "login", "pw", [730])
        database.save_token(account.id, fingerprint(account), "refresh-token", 42)
        database.close()
        self.assertNotIn(b"refresh-token", self.on_disk())

        database = self.open()
        manager = SteamSessionManager(database)
        stored = manager._usable_token(database.get_account(account.id))
        self.assertEqual((stored.token, stored.steam_id), ("refresh-token", 42))
        manager.forget_account(account.id)
        self.assertIsNone(database.load_token(account.id))

    def test_time_after_a_crash_is_not_counted(self):
        database = self.open("")
        account = database.create_account("Main", "login", "pw", [730])
        with mock.patch("time.time", return_value=1000.0):
            database.start_boost(account.id)
        with mock.patch("time.time", return_value=1600.0):
            database.add_game_seconds(account.id, [730], 600)
        with mock.patch("time.time", return_value=90000.0):
            database.recover_interrupted_sessions()
        self.assertEqual(database.get_account(account.id).total_boost_seconds, 600)

    def test_missing_wrong_or_short_key_is_refused(self):
        self.open().close()
        for key in ("", "another-long-passphrase", "short"):
            with self.subTest(key=key), self.assertRaises(StorageError):
                self.open(key)


if __name__ == "__main__":
    unittest.main()
