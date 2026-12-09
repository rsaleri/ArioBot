import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ariobot.game import (
    GameStore,
    InactiveGame,
    InsufficientFunds,
    InvalidTransfer,
    UnknownUser,
)


ROME = ZoneInfo("Europe/Rome")


class GameStoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = GameStore(Path(self.tempdir.name) / "game.sqlite3", game_year=2026)
        self.now = datetime(2026, 11, 12, 12, 0, tzinfo=ROME)
        self.store.record_message(-100, 1, 10, "alice", "Alice", self.now)
        self.store.record_message(-100, 2, 20, "bob", "Bob", self.now)

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    def test_records_only_message_metadata_and_initializes_users(self):
        alice = self.store.user(-100, 10)
        self.assertEqual(alice["balance"], 50)
        message_columns = {
            row["name"] for row in self.store._connection.execute("PRAGMA table_info(messages)")
        }
        self.assertEqual(message_columns, {"chat_id", "message_id", "sender_id", "sent_at", "day"})

    def test_reaction_add_remove_and_duplicate_update_are_atomic(self):
        day = date(2026, 11, 12)
        secret = self.store.get_daily_reaction(-100, day)
        self.assertEqual(self.store.process_reaction_update(-100, 1, day, [], [secret], "u1", self.now), 1)
        self.assertEqual(self.store.user(-100, 10)["balance"], 51)
        self.assertEqual(self.store.process_reaction_update(-100, 1, day, [], [secret], "u1", self.now), 0)
        self.assertEqual(self.store.process_reaction_update(-100, 1, day, [secret], [], "u2", self.now), -1)
        self.assertEqual(self.store.user(-100, 10)["balance"], 50)
        txs = self.store._connection.execute(
            "SELECT amount FROM transactions WHERE chat_id = -100 AND kind = 'reaction'"
        ).fetchall()
        self.assertEqual([row["amount"] for row in txs], [1, -1])

    def test_group_data_is_isolated_and_daily_secret_changes(self):
        day = date(2026, 11, 12)
        first = self.store.get_daily_reaction(-100, day)
        next_day = self.store.get_daily_reaction(-100, date(2026, 11, 13))
        other_group = self.store.get_daily_reaction(-200, day)
        self.assertNotEqual(first, next_day)
        self.store.record_message(-200, 1, 10, "alice", "Alice", self.now)
        self.assertEqual(self.store.user(-200, 10)["balance"], 50)
        self.assertEqual(self.store.daily_ranking(-100, day), [])
        self.assertEqual(other_group in {reaction for reaction, _ in self.store.reactions}, True)

    def test_unknown_message_reaction_is_ignored(self):
        self.assertEqual(
            self.store.process_reaction_update(-100, 99, date(2026, 11, 12), [], ["🎃"], "unknown", self.now),
            0,
        )
        self.assertEqual(self.store.user(-100, 10)["balance"], 50)

    def test_transfer_success_and_invalid_cases(self):
        result = self.store.transfer(-100, 10, "@bob", 12, at=self.now, event_key="transfer1")
        self.assertEqual(result["recipient"]["balance"], 62)
        self.assertEqual(self.store.user(-100, 10)["balance"], 38)
        duplicate = self.store.transfer(-100, 10, "bob", 12, at=self.now, event_key="transfer1")
        self.assertTrue(duplicate["duplicate"])
        with self.assertRaises(InsufficientFunds):
            self.store.transfer(-100, 10, "bob", 100, at=self.now)
        with self.assertRaises(InvalidTransfer):
            self.store.transfer(-100, 10, "bob", 0, at=self.now)
        with self.assertRaises(UnknownUser):
            self.store.transfer(-100, 10, "nobody", 1, at=self.now)
        with self.assertRaises(InvalidTransfer):
            self.store.transfer(-100, 10, "alice", 1, at=self.now)

    def test_daily_ranking_uses_net_reaction_transactions_and_close_is_idempotent(self):
        day = date(2026, 11, 12)
        secret = self.store.get_daily_reaction(-100, day)
        self.store.process_reaction_update(-100, 1, day, [], [secret], "a", self.now)
        self.store.process_reaction_update(-100, 2, day, [], [secret, secret], "b", self.now)
        ranking = self.store.daily_ranking(-100, day)
        self.assertEqual([entry["user_id"] for entry in ranking], [20, 10])
        first_close = self.store.close_day(-100, day)
        self.store.process_reaction_update(-100, 1, day, [secret], [], "c", self.now)
        second_close = self.store.close_day(-100, day)
        self.assertEqual(first_close, second_close)

    def test_recovery_closes_missing_days_without_closing_today(self):
        recovered = self.store.close_pending_days(-100, date(2026, 11, 14))
        self.assertEqual([day for day, _ in recovered], ["2026-11-12", "2026-11-13"])
        self.assertEqual(self.store.close_pending_days(-100, date(2026, 11, 14)), [])

    def test_recovery_does_not_backfill_days_before_group_tracking_started(self):
        self.store.record_message(
            -300,
            1,
            30,
            "carol",
            "Carol",
            datetime(2026, 12, 9, 12, 0, tzinfo=ROME),
        )
        self.assertEqual(self.store.close_pending_days(-300, date(2026, 12, 9)), [])

    def test_season_cutoff_is_exclusive_at_december_25_midnight(self):
        self.assertTrue(self.store.is_game_active(datetime(2026, 12, 24, 23, 59, 59, tzinfo=ROME)))
        self.assertFalse(self.store.is_game_active(datetime(2026, 12, 25, 0, 0, tzinfo=ROME)))
        self.assertTrue(self.store.is_game_active(datetime(2026, 12, 24, 21, 30, tzinfo=ZoneInfo("UTC"))))
        self.assertFalse(self.store.is_game_active(datetime(2026, 12, 24, 23, 30, tzinfo=ZoneInfo("UTC"))))

        last_day = date(2026, 12, 24)
        secret = self.store.get_daily_reaction(-100, last_day)
        last_message = datetime(2026, 12, 24, 23, 59, 59, tzinfo=ROME)
        self.store.record_message(-100, 3, 10, "alice", "Alice", last_message)
        self.assertEqual(
            self.store.process_reaction_update(-100, 3, last_day, [], [secret], "last-day", last_message),
            1,
        )
        self.store.transfer(-100, 10, "bob", 1, at=last_message, event_key="last-day-transfer")
        with self.assertRaises(InactiveGame):
            self.store.transfer(
                -100, 10, "bob", 1, at=datetime(2026, 12, 25, 0, 0, tzinfo=ROME)
            )
        self.assertEqual(
            self.store.process_reaction_update(
                -100, 3, date(2026, 12, 25), [], [secret], "after-season",
                datetime(2026, 12, 25, 0, 0, tzinfo=ROME),
            ),
            0,
        )

    def test_recovery_closes_december_24_only_after_it_has_ended(self):
        self.store.record_message(
            -400,
            1,
            40,
            "dave",
            "Dave",
            datetime(2026, 12, 24, 23, 59, 59, tzinfo=ROME),
        )
        self.assertEqual(self.store.close_pending_days(-400, date(2026, 12, 24)), [])
        recovered = self.store.close_pending_days(-400, date(2026, 12, 25))
        self.assertEqual([day for day, _ in recovered], ["2026-12-24"])

        with self.assertRaises(InactiveGame):
            self.store.transfer(-100, 10, "bob", 1, at=datetime(2026, 12, 25, 0, 0, tzinfo=ROME))
        result = self.store.finalize_game(-100, datetime(2026, 12, 25, 0, 0, tzinfo=ROME))
        self.assertEqual(result["winning_balance"], 50)
        self.assertEqual(len(result["winners"]), 2)


if __name__ == "__main__":
    unittest.main()
