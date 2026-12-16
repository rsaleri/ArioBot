import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from ariobot.game import (
    AmbiguousUser,
    GameError,
    GameStore,
    InactiveGame,
    InsufficientFunds,
    InvalidSisalBet,
    InvalidTransfer,
    SisalDisabled,
    UnknownUser,
)


ROME = ZoneInfo("Europe/Rome")


class GameStoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = GameStore(Path(self.tempdir.name) / "game.sqlite3", game_year=2026)
        self.now = datetime(2026, 11, 12, 12, 0, tzinfo=ROME)
        self.store.start_game(-100, self.now)
        self.store.record_message(-100, 1, 10, "alice", "Alice", self.now)
        self.store.record_message(-100, 2, 20, "bob", "Bob", self.now)

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    def _reaction_store(self, name, reactions):
        return GameStore(
            Path(self.tempdir.name) / name, game_year=2026, reactions=reactions
        )

    def test_records_only_message_metadata_and_initializes_users(self):
        alice = self.store.user(-100, 10)
        self.assertEqual(alice["balance"], 50)
        message_columns = {
            row["name"] for row in self.store._connection.execute("PRAGMA table_info(messages)")
        }
        self.assertEqual(message_columns, {"chat_id", "message_id", "sender_id", "sent_at", "day"})

    def test_reserved_anonymous_admin_id_cannot_be_registered(self):
        self.store.record_message(-100, 3, 1087968824, None, "Group anonymous", self.now)

        self.assertIsNone(self.store.user(-100, 1087968824))
        message = self.store._connection.execute(
            "SELECT 1 FROM messages WHERE chat_id = ? AND message_id = ?", (-100, 3)
        ).fetchone()
        self.assertIsNone(message)

    def test_anonymous_admin_migration_removes_records_and_filters_snapshots_idempotently(self):
        database = Path(self.tempdir.name) / "anonymous-migration.sqlite3"
        seeded_store = GameStore(database, game_year=2026)
        try:
            seeded_store.start_game(-201, self.now)
            seeded_store.record_message(-201, 1, 101, "realone", "Real One", self.now)
            seeded_store.start_game(-202, self.now)
            seeded_store.record_message(-202, 1, 202, "realtwo", "Real Two", self.now)
            for chat_id, real_user_id in ((-201, 101), (-202, 202)):
                with seeded_store._connection:
                    seeded_store._connection.execute(
                        "INSERT INTO users(chat_id, user_id, username, display_name, balance) "
                        "VALUES (?, ?, NULL, ?, 83)",
                        (chat_id, 1087968824, "Anonymous admin"),
                    )
                    seeded_store._connection.execute(
                        "INSERT INTO messages(chat_id, message_id, sender_id, sent_at, day) "
                        "VALUES (?, 2, 1087968824, ?, ?)",
                        (chat_id, self.now.isoformat(), self.now.date().isoformat()),
                    )
                    seeded_store._connection.executemany(
                        """INSERT INTO transactions
                           (chat_id, user_id, kind, amount, day, event_key, reference, created_at)
                           VALUES (?, ?, 'reaction', ?, ?, ?, NULL, ?)""",
                        (
                            (chat_id, 1087968824, 1, self.now.date().isoformat(), f"anon-{chat_id}", self.now.isoformat()),
                            (chat_id, real_user_id, 2, self.now.date().isoformat(), f"real-{chat_id}", self.now.isoformat()),
                        ),
                    )
                    daily_ranking = [
                        {"user_id": 1087968824, "username": None, "display_name": "Anonymous admin", "coins": 1},
                        {"user_id": real_user_id, "username": "real", "display_name": "Real user", "coins": 2},
                    ]
                    final_ranking = [
                        {"user_id": 1087968824, "username": None, "display_name": "Anonymous admin", "balance": 83},
                        {"user_id": real_user_id, "username": "real", "display_name": "Real user", "balance": 52},
                    ]
                    seeded_store._connection.execute(
                        "INSERT INTO daily_closures(chat_id, day, ranking_json, closed_at) VALUES (?, ?, ?, ?)",
                        (chat_id, self.now.date().isoformat(), json.dumps(daily_ranking), self.now.isoformat()),
                    )
                    seeded_store._connection.execute(
                        "INSERT INTO final_results(chat_id, ranking_json, finished_at) VALUES (?, ?, ?)",
                        (chat_id, json.dumps(final_ranking), self.now.isoformat()),
                    )
        finally:
            seeded_store.close()

        for _ in range(2):
            migrated_store = GameStore(database, game_year=2026)
            try:
                for chat_id, real_user_id in ((-201, 101), (-202, 202)):
                    self.assertIsNone(migrated_store.user(chat_id, 1087968824))
                    self.assertEqual(migrated_store.user(chat_id, real_user_id)["balance"], 50)
                    self.assertEqual(
                        migrated_store._connection.execute(
                            "SELECT COUNT(*) FROM messages WHERE chat_id = ? AND sender_id = 1087968824",
                            (chat_id,),
                        ).fetchone()[0],
                        0,
                    )
                    self.assertEqual(
                        migrated_store._connection.execute(
                            "SELECT COUNT(*) FROM transactions WHERE chat_id = ? AND user_id = 1087968824",
                            (chat_id,),
                        ).fetchone()[0],
                        0,
                    )
                    self.assertEqual(
                        migrated_store._connection.execute(
                            "SELECT COUNT(*) FROM transactions WHERE chat_id = ? AND user_id = ?",
                            (chat_id, real_user_id),
                        ).fetchone()[0],
                        1,
                    )
                    daily_row = migrated_store._connection.execute(
                        "SELECT ranking_json FROM daily_closures WHERE chat_id = ?", (chat_id,)
                    ).fetchone()
                    final_row = migrated_store._connection.execute(
                        "SELECT ranking_json FROM final_results WHERE chat_id = ?", (chat_id,)
                    ).fetchone()
                    self.assertEqual(json.loads(daily_row["ranking_json"])[0]["user_id"], real_user_id)
                    self.assertEqual(json.loads(daily_row["ranking_json"])[0]["coins"], 2)
                    self.assertEqual(json.loads(final_row["ranking_json"])[0]["user_id"], real_user_id)
                    self.assertEqual(json.loads(final_row["ranking_json"])[0]["balance"], 52)
            finally:
                migrated_store.close()

    def test_group_requires_explicit_start_and_restart_keeps_original_start(self):
        unstarted = Path(self.tempdir.name) / "unstarted.sqlite3"
        store = GameStore(unstarted, game_year=2026)
        try:
            store.record_message(-101, 1, 11, "carol", "Carol", self.now)
            self.assertFalse(store.is_group_started(-101))
            self.assertIsNone(store.user(-101, 11))
            with self.assertRaises(InactiveGame):
                store.transfer(-101, 11, 12, 1, at=self.now)

            self.assertTrue(store.start_game(-101, self.now))
            self.assertFalse(store.start_game(-101, self.now + timedelta(minutes=1)))
            self.assertEqual(store.group_started_at(-101), self.now)
            store.record_message(-101, 2, 11, "carol", "Carol", self.now)
            self.assertEqual(store.user(-101, 11)["balance"], 50)
        finally:
            store.close()

    def test_existing_database_migrates_as_unstarted_without_losing_balances(self):
        database = Path(self.tempdir.name) / "legacy.sqlite3"
        connection = sqlite3.connect(database)
        connection.executescript(
            """
            CREATE TABLE groups (
                chat_id INTEGER PRIMARY KEY,
                tracking_start_day TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE users (
                chat_id INTEGER NOT NULL REFERENCES groups(chat_id),
                user_id INTEGER NOT NULL,
                username TEXT,
                display_name TEXT NOT NULL,
                balance INTEGER NOT NULL DEFAULT 50,
                PRIMARY KEY (chat_id, user_id)
            );
            INSERT INTO groups(chat_id, tracking_start_day) VALUES (-102, '2026-01-01');
            INSERT INTO users(chat_id, user_id, username, display_name, balance)
                VALUES (-102, 12, 'dave', 'Dave', 83);
            """
        )
        connection.close()

        store = GameStore(database, game_year=2026)
        try:
            self.assertFalse(store.is_group_started(-102))
            self.assertFalse(store.is_sisal_enabled(-102))
            self.assertEqual(store.user(-102, 12)["balance"], 83)
            self.assertEqual(store.group_chat_ids(), [])
            self.assertIsNotNone(
                store._connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'robberies'"
                ).fetchone()
            )
        finally:
            store.close()

    def test_messages_and_reactions_before_group_start_are_ignored(self):
        chat_id = -103
        before_start = self.now - timedelta(minutes=1)
        self.store._connection.execute(
            "INSERT INTO groups(chat_id, tracking_start_day, started_at) VALUES (?, ?, ?)",
            (chat_id, before_start.date().isoformat(), None),
        )
        self.store._connection.execute(
            """INSERT INTO transactions
               (chat_id, user_id, kind, amount, day, event_key, reference, created_at)
               VALUES (?, ?, 'reaction', 7, ?, 'legacy-reaction', '1', ?)""",
            (chat_id, 13, before_start.date().isoformat(), before_start.isoformat()),
        )
        self.store.record_message(chat_id, 1, 13, "erin", "Erin", before_start)
        self.assertIsNone(self.store.user(chat_id, 13))

        start = self.store.start_game(chat_id, self.now)
        self.assertTrue(start)
        self.store._connection.execute(
            "INSERT INTO users(chat_id, user_id, username, display_name) VALUES (?, ?, ?, ?)",
            (chat_id, 13, "erin", "Erin"),
        )
        self.store._connection.execute(
            "INSERT INTO messages(chat_id, message_id, sender_id, sent_at, day) VALUES (?, ?, ?, ?, ?)",
            (chat_id, 99, 13, before_start.isoformat(), before_start.date().isoformat()),
        )
        secret = self.store.get_daily_reaction(chat_id, self.now.date())
        self.assertEqual(
            self.store.process_reaction_update(
                chat_id, 99, self.now.date(), [], [secret], "old-message", self.now
            ),
            0,
        )
        self.assertEqual(self.store.user(chat_id, 13)["balance"], 50)
        self.assertEqual(self.store.daily_ranking(chat_id, self.now.date()), [])

    def test_start_is_rejected_outside_the_season(self):
        with self.assertRaises(InactiveGame):
            self.store.start_game(-104, datetime(2026, 12, 25, 0, 0, tzinfo=ROME))

    def test_reaction_add_remove_and_duplicate_update_are_atomic(self):
        day = date(2026, 11, 12)
        secret = self.store.get_daily_reaction(-100, day)
        with self.assertLogs("ariobot.game", level="INFO") as logs:
            self.assertEqual(
                self.store.process_reaction_update(-100, 1, day, [], [secret], "u1", self.now),
                10,
            )
        self.assertTrue(any("matches_daily_reaction=True" in entry for entry in logs.output))
        self.assertTrue(any("transaction committed" in entry for entry in logs.output))
        self.assertEqual(self.store.user(-100, 10)["balance"], 60)
        with self.assertLogs("ariobot.game", level="INFO") as logs:
            self.assertEqual(
                self.store.process_reaction_update(-100, 1, day, [], [secret], "u1", self.now),
                0,
            )
        self.assertTrue(any("duplicate" in entry for entry in logs.output))
        self.assertEqual(self.store.process_reaction_update(-100, 1, day, [secret], [], "u2", self.now), -10)
        self.assertEqual(self.store.user(-100, 10)["balance"], 50)
        txs = self.store._connection.execute(
            "SELECT amount FROM transactions WHERE chat_id = -100 AND kind = 'reaction'"
        ).fetchall()
        self.assertEqual([row["amount"] for row in txs], [10, -10])

    def test_self_daily_reaction_does_not_change_balance_or_debit_on_removal(self):
        day = date(2026, 11, 12)
        secret = self.store.get_daily_reaction(-100, day)

        self.assertIsNone(
            self.store.process_reaction_update(
                -100, 1, day, [], [secret], "self-add", self.now, actor_user_id=10
            )
        )
        self.assertEqual(self.store.user(-100, 10)["balance"], 50)

        self.assertEqual(
            self.store.process_reaction_update(
                -100, 1, day, [secret], [], "self-remove", self.now, actor_user_id=10
            ),
            0,
        )
        self.assertEqual(self.store.user(-100, 10)["balance"], 50)
        self.assertEqual(
            self.store._connection.execute(
                "SELECT COUNT(*) FROM transactions WHERE chat_id = -100 AND kind = 'reaction'"
            ).fetchone()[0],
            0,
        )

    def test_group_data_is_isolated_and_daily_secret_changes(self):
        day = date(2026, 11, 12)
        first = self.store.get_daily_reaction(-100, day)
        next_day = self.store.get_daily_reaction(-100, date(2026, 11, 13))
        other_group = self.store.get_daily_reaction(-200, day)
        self.assertNotEqual(first, next_day)
        self.store.start_game(-200, self.now)
        self.store.record_message(-200, 1, 10, "alice", "Alice", self.now)
        self.assertEqual(self.store.user(-200, 10)["balance"], 50)
        self.assertEqual(self.store.daily_ranking(-100, day), [])
        self.assertEqual(other_group in {reaction for reaction, _ in self.store.reactions}, True)

    def test_daily_secret_uses_the_pool_before_repeating(self):
        reactions = (("A", "hint A"), ("B", "hint B"), ("C", "hint C"))
        store = self._reaction_store("reaction-cycle.sqlite3", reactions)
        try:
            with patch("ariobot.game.random.SystemRandom") as system_random:
                system_random.return_value.choice.side_effect = lambda candidates: candidates[0]
                cycle = [
                    store.get_daily_reaction(-301, date(2026, 1, 1) + timedelta(days=offset))
                    for offset in range(len(reactions))
                ]
                next_reaction = store.get_daily_reaction(-301, date(2026, 1, 4))

            self.assertEqual(set(cycle), {"A", "B", "C"})
            self.assertNotEqual(next_reaction, cycle[-1])
        finally:
            store.close()

    def test_daily_secret_cycle_continues_after_reopening_store(self):
        reactions = (("A", "hint A"), ("B", "hint B"), ("C", "hint C"))
        database = Path(self.tempdir.name) / "reaction-restart.sqlite3"
        store = GameStore(database, game_year=2026, reactions=reactions)
        with patch("ariobot.game.random.SystemRandom") as system_random:
            system_random.return_value.choice.side_effect = lambda candidates: candidates[0]
            first = store.get_daily_reaction(-302, date(2026, 1, 1))
            second = store.get_daily_reaction(-302, date(2026, 1, 2))
        store.close()

        reopened = GameStore(database, game_year=2026, reactions=reactions)
        try:
            with patch("ariobot.game.random.SystemRandom") as system_random:
                system_random.return_value.choice.side_effect = lambda candidates: candidates[0]
                third = reopened.get_daily_reaction(-302, date(2026, 1, 3))

            self.assertEqual({first, second, third}, {"A", "B", "C"})
        finally:
            reopened.close()

    def test_daily_secret_pools_are_isolated_between_groups(self):
        reactions = (("A", "hint A"), ("B", "hint B"), ("C", "hint C"))
        store = self._reaction_store("reaction-groups.sqlite3", reactions)
        try:
            with patch("ariobot.game.random.SystemRandom") as system_random:
                system_random.return_value.choice.side_effect = lambda candidates: candidates[0]
                group_cycles = [
                    [
                        store.get_daily_reaction(chat_id, date(2026, 1, 1) + timedelta(days=offset))
                        for offset in range(len(reactions))
                    ]
                    for chat_id in (-303, -304)
                ]

            self.assertEqual(set(group_cycles[0]), {"A", "B", "C"})
            self.assertEqual(set(group_cycles[1]), {"A", "B", "C"})
        finally:
            store.close()

    def test_daily_secret_uses_legacy_history_and_ignores_removed_reactions(self):
        reactions = (("A", "hint A"), ("B", "hint B"), ("C", "hint C"))
        store = self._reaction_store("reaction-history.sqlite3", reactions)
        try:
            store.start_game(-305, datetime(2026, 1, 1, tzinfo=ROME))
            with store._connection:
                store._connection.executemany(
                    "INSERT INTO daily_secrets(chat_id, day, reaction, hint) VALUES (?, ?, ?, ?)",
                    (
                        (-305, "2026-01-01", "A", "old hint A"),
                        (-305, "2026-01-02", "A", "old hint A"),
                        (-305, "2026-01-03", "B", "old hint B"),
                        (-305, "2026-01-04", "removed", "old hint"),
                    ),
                )

            with patch("ariobot.game.random.SystemRandom") as system_random:
                system_random.return_value.choice.side_effect = lambda candidates: candidates[0]
                reaction = store.get_daily_reaction(-305, date(2026, 1, 5))

            self.assertEqual(reaction, "C")
        finally:
            store.close()

    def test_single_reaction_pool_repeats_only_because_it_has_no_alternative(self):
        store = self._reaction_store("reaction-single.sqlite3", (("A", "hint A"),))
        try:
            reactions = [
                store.get_daily_reaction(-306, date(2026, 1, 1) + timedelta(days=offset))
                for offset in range(3)
            ]

            self.assertEqual(reactions, ["A", "A", "A"])
        finally:
            store.close()

    def test_out_of_order_daily_secret_requests_do_not_change_saved_secrets(self):
        reactions = (("A", "hint A"), ("B", "hint B"), ("C", "hint C"))
        store = self._reaction_store("reaction-out-of-order.sqlite3", reactions)
        try:
            with patch("ariobot.game.random.SystemRandom") as system_random:
                system_random.return_value.choice.side_effect = lambda candidates: candidates[0]
                future = store.get_daily_reaction(-307, date(2026, 1, 3))
                first = store.get_daily_reaction(-307, date(2026, 1, 1))
                second = store.get_daily_reaction(-307, date(2026, 1, 2))
                saved_future = store.get_daily_reaction(-307, date(2026, 1, 3))

            self.assertEqual(first, "A")
            self.assertNotEqual(first, second)
            self.assertEqual(saved_future, future)
        finally:
            store.close()

    def test_unknown_message_reaction_is_ignored(self):
        with self.assertLogs("ariobot.game", level="INFO") as logs:
            self.assertEqual(
                self.store.process_reaction_update(
                    -100, 99, date(2026, 11, 12), [], ["🎃"], "unknown", self.now
                ),
                0,
            )
        self.assertTrue(any("unknown message" in entry for entry in logs.output))
        self.assertEqual(self.store.user(-100, 10)["balance"], 50)

    def test_non_daily_reaction_is_logged_without_creating_a_transaction(self):
        daily_reaction = self.store.get_daily_reaction(-100, self.now.date())
        other_reaction = next(item[0] for item in self.store.reactions if item[0] != daily_reaction)
        with self.assertLogs("ariobot.game", level="INFO") as logs:
            result = self.store.process_reaction_update(
                -100, 1, self.now.date(), [], [other_reaction], "not-daily", self.now
            )

        self.assertEqual(result, 0)
        self.assertTrue(any("matches_daily_reaction=False" in entry for entry in logs.output))
        self.assertTrue(any("no transaction" in entry for entry in logs.output))
        self.assertEqual(self.store.user(-100, 10)["balance"], 50)
        self.assertEqual(
            self.store._connection.execute(
                "SELECT COUNT(*) FROM transactions WHERE chat_id = -100 AND kind = 'reaction'"
            ).fetchone()[0],
            0,
        )

    def test_failed_reaction_transaction_is_not_logged_as_committed(self):
        secret = self.store.get_daily_reaction(-100, self.now.date())
        self.store._connection.execute(
            """CREATE TRIGGER reject_reaction_transaction
               BEFORE INSERT ON transactions WHEN NEW.kind = 'reaction'
               BEGIN SELECT RAISE(ABORT, 'rejected reaction transaction'); END"""
        )

        with self.assertLogs("ariobot.game", level="INFO") as logs:
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.process_reaction_update(
                    -100, 1, self.now.date(), [], [secret], "failed", self.now
                )

        self.assertFalse(any("transaction committed" in entry for entry in logs.output))
        self.assertEqual(self.store.user(-100, 10)["balance"], 50)

    def test_transfer_by_user_id_supports_recipients_without_username(self):
        self.store.record_message(-100, 3, 30, None, "No Username", self.now)
        result = self.store.transfer(-100, 10, 30, 12, at=self.now, event_key="transfer1")
        self.assertEqual(result["recipient"]["user_id"], 30)
        self.assertEqual(result["recipient"]["balance"], 62)
        self.assertEqual(self.store.user(-100, 10)["balance"], 38)
        duplicate = self.store.transfer(-100, 10, 30, 12, at=self.now, event_key="transfer1")
        self.assertTrue(duplicate["duplicate"])
        with self.assertRaises(InsufficientFunds):
            self.store.transfer(-100, 10, 30, 100, at=self.now)
        with self.assertRaises(InvalidTransfer):
            self.store.transfer(-100, 10, 30, 0, at=self.now)
        with self.assertRaises(InvalidTransfer):
            self.store.transfer(-100, 10, 30, 2**63, at=self.now)
        with self.assertRaises(InvalidTransfer):
            self.store.transfer(-100, 10, 2**63, 1, at=self.now)
        with self.assertRaises(InvalidTransfer):
            self.store.transfer(-100, 10, 0, 1, at=self.now)

        self.store.start_game(-200, self.now)
        self.store.record_message(-200, 1, 40, "other", "Other Group User", self.now)
        with self.assertRaises(UnknownUser):
            self.store.transfer(-100, 10, 40, 1, at=self.now)
        with self.assertRaises(InvalidTransfer):
            self.store.transfer(-100, 10, 10, 1, at=self.now)
        self.store._connection.execute(
            "UPDATE users SET balance = ? WHERE chat_id = ? AND user_id = ?",
            (2**63 - 1, -100, 30),
        )
        with self.assertRaises(InvalidTransfer):
            self.store.transfer(-100, 10, 30, 1, at=self.now)

    def test_sisal_costs_and_prizes_for_each_number_count(self):
        self.store.set_sisal_enabled(-100, True, self.now)
        expected = ((1, 1, 3), (2, 2, 11), (3, 4, 112), (4, 8, 3220), (5, 16, 353130))

        for count, cost, prize in expected:
            with self.subTest(count=count):
                with self.store._connection:
                    self.store._connection.execute(
                        "UPDATE users SET balance = 500000 WHERE chat_id = -100 AND user_id = 10"
                    )
                numbers = list(range(1, count + 1))
                drawn_numbers = numbers + list(range(10, 16 - count))
                with patch("ariobot.game.random.sample", return_value=drawn_numbers) as draw:
                    result = self.store.sisal(
                        -100, 10, numbers, at=self.now, event_key=f"sisal-{count}"
                    )

                draw.assert_called_once_with(range(1, 51), 6)
                self.assertEqual(result["matches"], count)
                self.assertEqual(result["cost"], cost)
                self.assertEqual(result["prize"], prize)
                self.assertEqual(result["matched_numbers"], numbers)
                self.assertEqual(result["user"]["balance"], 500000 - cost + prize)
                self.assertEqual(self.store.user(-100, 10)["balance"], 500000 - cost + prize)

    def test_sisal_random_bet_selects_one_to_five_numbers_for_one_coin(self):
        self.store.set_sisal_enabled(-100, True, self.now)
        expected_prizes = (0, 3, 11, 112, 3220, 353130)

        for count in range(1, 6):
            with self.subTest(count=count):
                with self.store._connection:
                    self.store._connection.execute(
                        "UPDATE users SET balance = 500000 WHERE chat_id = -100 AND user_id = 10"
                    )
                numbers = list(range(1, count + 1))
                drawn_numbers = numbers + list(range(10, 16 - count))
                with (
                    patch("ariobot.game.random.randint", return_value=count) as choose_count,
                    patch(
                        "ariobot.game.random.sample",
                        side_effect=[numbers, drawn_numbers],
                    ) as choose_numbers,
                ):
                    result = self.store.sisal(
                        -100, 10, [], at=self.now, event_key=f"sisal-random-{count}"
                    )

                choose_count.assert_called_once_with(1, 5)
                self.assertEqual(
                    choose_numbers.call_args_list,
                    [
                        unittest.mock.call(range(1, 51), count),
                        unittest.mock.call(range(1, 51), 6),
                    ],
                )
                self.assertEqual(result["numbers"], numbers)
                self.assertEqual(result["cost"], 1)
                self.assertEqual(result["matches"], count)
                self.assertEqual(result["prize"], expected_prizes[count])
                self.assertEqual(result["user"]["balance"], 500000 - 1 + expected_prizes[count])
                saved_bet = self.store._connection.execute(
                    "SELECT numbers, cost FROM sisal_bets WHERE chat_id = ? AND event_key = ?",
                    (-100, f"sisal-random-{count}"),
                ).fetchone()
                self.assertEqual((saved_bet["numbers"], saved_bet["cost"]), (json.dumps(numbers), 1))

    def test_sisal_random_duplicate_reuses_saved_numbers_without_charging_twice(self):
        self.store.set_sisal_enabled(-100, True, self.now)
        with (
            patch("ariobot.game.random.randint", return_value=3) as choose_count,
            patch(
                "ariobot.game.random.sample",
                side_effect=[[1, 2, 3], [10, 11, 12, 13, 14, 15]],
            ) as choose_numbers,
        ):
            first = self.store.sisal(-100, 10, [], at=self.now, event_key="sisal-random-duplicate")
            self.store.set_sisal_enabled(-100, False, self.now)
            duplicate = self.store.sisal(-100, 10, [], at=self.now, event_key="sisal-random-duplicate")

        choose_count.assert_called_once_with(1, 5)
        self.assertEqual(choose_numbers.call_count, 2)
        self.assertEqual(first["numbers"], duplicate["numbers"])
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(self.store.user(-100, 10)["balance"], 49)

    def test_sisal_without_matches_deducts_only_the_stake(self):
        self.store.set_sisal_enabled(-100, True, self.now)
        with patch("ariobot.game.random.sample", return_value=[10, 11, 12, 13, 14, 15]):
            result = self.store.sisal(-100, 10, [1, 2], at=self.now, event_key="sisal-loss")

        self.assertEqual(result["matches"], 0)
        self.assertEqual(result["prize"], 0)
        self.assertEqual(self.store.user(-100, 10)["balance"], 48)
        transactions = self.store._connection.execute(
            "SELECT kind, amount FROM transactions WHERE event_key LIKE 'sisal:-100:sisal-loss:%'"
        ).fetchall()
        self.assertEqual([(row["kind"], row["amount"]) for row in transactions], [("sisal_out", -2)])

    def test_sisal_validates_enablement_numbers_and_funds_before_drawing(self):
        with self.assertRaises(SisalDisabled):
            self.store.sisal(-100, 10, [1], at=self.now, event_key="disabled")
        self.store.set_sisal_enabled(-100, True, self.now)
        for numbers in ([1, 2, 3, 4, 5, 6], [0], [51], [1, 1], [True]):
            with self.subTest(numbers=numbers):
                with self.assertRaises(InvalidSisalBet):
                    self.store.sisal(-100, 10, numbers, at=self.now)

        with self.store._connection:
            self.store._connection.execute(
                "UPDATE users SET balance = 1 WHERE chat_id = -100 AND user_id = 10"
            )
        with patch("ariobot.game.random.sample") as draw:
            with self.assertRaises(InsufficientFunds):
                self.store.sisal(-100, 10, [1, 2], at=self.now)
        draw.assert_not_called()
        self.assertEqual(self.store.user(-100, 10)["balance"], 1)
        self.assertEqual(
            self.store._connection.execute("SELECT COUNT(*) FROM sisal_bets").fetchone()[0], 0
        )

        with self.store._connection:
            self.store._connection.execute(
                "UPDATE users SET balance = 0 WHERE chat_id = -100 AND user_id = 10"
            )
        with (
            patch("ariobot.game.random.randint") as choose_count,
            patch("ariobot.game.random.sample") as choose_numbers,
        ):
            with self.assertRaises(InsufficientFunds):
                self.store.sisal(-100, 10, [], at=self.now, event_key="random-insufficient")
        choose_count.assert_not_called()
        choose_numbers.assert_not_called()

    def test_sisal_requires_active_season_and_is_enabled_separately_per_group(self):
        self.store.start_game(-200, self.now)
        self.store.record_message(-200, 1, 30, "other", "Other", self.now)
        self.store.set_sisal_enabled(-100, True, self.now)
        self.assertTrue(self.store.is_sisal_enabled(-100))
        self.assertFalse(self.store.is_sisal_enabled(-200))
        with self.assertRaises(SisalDisabled):
            self.store.sisal(-200, 30, [1], at=self.now)

        with self.assertRaises(InactiveGame):
            self.store.sisal(
                -100,
                10,
                [1],
                at=datetime(2026, 12, 25, 0, 0, tzinfo=ROME),
            )

    def test_sisal_duplicate_returns_saved_result_without_charging_twice_even_after_stop(self):
        self.store.set_sisal_enabled(-100, True, self.now)
        with patch("ariobot.game.random.sample", return_value=[1, 10, 11, 12, 13, 14]) as draw:
            first = self.store.sisal(-100, 10, [1], at=self.now, event_key="sisal-duplicate")
            self.store.set_sisal_enabled(-100, False, self.now)
            duplicate = self.store.sisal(-100, 10, [1], at=self.now, event_key="sisal-duplicate")

        draw.assert_called_once_with(range(1, 51), 6)
        self.assertEqual(first["drawn_numbers"], duplicate["drawn_numbers"])
        self.assertEqual(first["prize"], duplicate["prize"])
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(self.store.user(-100, 10)["balance"], 52)

    def test_sisal_storage_failure_rolls_back_balance_bet_and_transactions(self):
        self.store.set_sisal_enabled(-100, True, self.now)
        self.store._connection.execute(
            """CREATE TRIGGER reject_sisal_transaction
               BEFORE INSERT ON transactions WHEN NEW.kind = 'sisal_out'
               BEGIN SELECT RAISE(ABORT, 'rejected Sisal transaction'); END"""
        )

        with patch("ariobot.game.random.sample", return_value=[1, 10, 11, 12, 13, 14]):
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.sisal(-100, 10, [1], at=self.now, event_key="sisal-rollback")

        self.assertEqual(self.store.user(-100, 10)["balance"], 50)
        self.assertEqual(self.store._connection.execute("SELECT COUNT(*) FROM sisal_bets").fetchone()[0], 0)
        self.assertEqual(
            self.store._connection.execute(
                "SELECT COUNT(*) FROM transactions WHERE kind LIKE 'sisal_%'"
            ).fetchone()[0],
            0,
        )

    def test_sisal_enabled_state_defaults_off_and_survives_reopen(self):
        database = Path(self.tempdir.name) / "sisal-state.sqlite3"
        store = GameStore(database, game_year=2026)
        store.start_game(-300, self.now)
        self.assertFalse(store.is_sisal_enabled(-300))
        store.set_sisal_enabled(-300, True, self.now)
        store.close()

        reopened = GameStore(database, game_year=2026)
        try:
            self.assertTrue(reopened.is_sisal_enabled(-300))
        finally:
            reopened.close()

    def test_transfer_by_username_is_case_insensitive_and_group_scoped(self):
        result = self.store.transfer(-100, 10, "@BoB", 3, at=self.now)

        self.assertEqual(result["recipient"]["user_id"], 20)
        self.assertEqual(result["recipient"]["balance"], 53)
        self.store.start_game(-200, self.now)
        self.store.record_message(-200, 1, 30, "onlythere", "Other Group User", self.now)
        with self.assertRaises(UnknownUser):
            self.store.transfer(-100, 10, "onlythere", 1, at=self.now)

    def test_transfer_by_username_uses_latest_username_and_rejects_ambiguity(self):
        self.store.record_message(-100, 3, 20, "newbob", "Bob Updated", self.now)

        with self.assertRaises(UnknownUser):
            self.store.transfer(-100, 10, "bob", 1, at=self.now)
        result = self.store.transfer(-100, 10, "NEWBOB", 2, at=self.now)
        self.assertEqual(result["recipient"]["user_id"], 20)

        self.store.record_message(-100, 4, 30, "newbob", "Another Bob", self.now)
        with self.assertRaises(AmbiguousUser):
            self.store.transfer(-100, 10, "newbob", 1, at=self.now)

    def test_robbery_outcomes_apply_the_expected_transfers(self):
        cases = (
            ([6, 5, 4], [3, 2, 1], "vittoria", 55, 45),
            ([6, 5, 2], [5, 4, 3], "patta", 50, 50),
            ([6, 2, 1], [5, 4, 3], "perdita", 45, 55),
            ([3, 2, 1], [6, 5, 4], "disfatta", 40, 60),
        )
        for index, (attacker_dice, defender_dice, outcome, attacker_balance, defender_balance) in enumerate(cases):
            with self.subTest(outcome=outcome):
                with self.store._connection:
                    self.store._connection.execute(
                        "UPDATE users SET balance = 50 WHERE chat_id = -100"
                    )
                rolls = attacker_dice + defender_dice
                with patch("ariobot.game.random.randint", side_effect=rolls):
                    result = self.store.rob(-100, 10, 20, 5, at=self.now, event_key=f"rob-{index}")

                self.assertEqual(result["outcome"], outcome)
                self.assertEqual(result["attacker_dice"], sorted(attacker_dice, reverse=True))
                self.assertEqual(result["defender_dice"], sorted(defender_dice, reverse=True))
                self.assertEqual(result["wins"], {"vittoria": 3, "patta": 2, "perdita": 1, "disfatta": 0}[outcome])
                self.assertEqual(self.store.user(-100, 10)["balance"], attacker_balance)
                self.assertEqual(self.store.user(-100, 20)["balance"], defender_balance)

    def test_robbery_ties_count_as_defender_wins(self):
        with patch("ariobot.game.random.randint", side_effect=[6, 5, 4, 6, 5, 3]):
            result = self.store.rob(-100, 10, 20, 5, at=self.now, event_key="rob-tie")

        self.assertEqual(result["wins"], 1)
        self.assertEqual(result["outcome"], "perdita")
        self.assertEqual(self.store.user(-100, 10)["balance"], 45)
        self.assertEqual(self.store.user(-100, 20)["balance"], 55)

    def test_robbery_ties_in_each_position_and_all_ties_favor_the_defender(self):
        cases = (
            ([2, 6, 4], [1, 6, 3], [6, 4, 2], [6, 3, 1], 2, "patta", 50, 50),
            ([2, 6, 4], [1, 5, 4], [6, 4, 2], [5, 4, 1], 2, "patta", 50, 50),
            ([2, 6, 5], [2, 5, 4], [6, 5, 2], [5, 4, 2], 2, "patta", 50, 50),
            ([5, 3, 1], [5, 3, 1], [5, 3, 1], [5, 3, 1], 0, "disfatta", 40, 60),
            ([4, 6, 2], [5, 6, 3], [6, 4, 2], [6, 5, 3], 0, "disfatta", 40, 60),
        )
        for index, (attacker_rolls, defender_rolls, attacker_dice, defender_dice,
                    wins, outcome, attacker_balance, defender_balance) in enumerate(cases):
            with self.subTest(attacker_rolls=attacker_rolls, defender_rolls=defender_rolls):
                with self.store._connection:
                    self.store._connection.execute(
                        "UPDATE users SET balance = 50 WHERE chat_id = -100"
                    )
                with patch(
                    "ariobot.game.random.randint",
                    side_effect=attacker_rolls + defender_rolls,
                ):
                    result = self.store.rob(
                        -100, 10, 20, 5, at=self.now, event_key=f"rob-tie-position-{index}"
                    )

                self.assertEqual(result["attacker_dice"], attacker_dice)
                self.assertEqual(result["defender_dice"], defender_dice)
                self.assertEqual(result["wins"], wins)
                self.assertEqual(result["outcome"], outcome)
                self.assertEqual(self.store.user(-100, 10)["balance"], attacker_balance)
                self.assertEqual(self.store.user(-100, 20)["balance"], defender_balance)

    def test_robbery_checks_both_possible_stakes_before_rolling(self):
        with patch("ariobot.game.random.randint") as randint:
            with self.assertRaises(InsufficientFunds):
                self.store.rob(-100, 10, 20, 26, at=self.now, event_key="rob-too-poor")
            self.assertFalse(randint.called)

        with self.store._connection:
            self.store._connection.execute(
                "UPDATE users SET balance = 4 WHERE chat_id = -100 AND user_id = 20"
            )
        with patch("ariobot.game.random.randint") as randint:
            with self.assertRaises(InsufficientFunds):
                self.store.rob(-100, 10, 20, 5, at=self.now, event_key="rob-defender-poor")
            self.assertFalse(randint.called)

    def test_robbery_rejects_non_distinct_users_invalid_amount_and_balance_overflow(self):
        with self.assertRaises(InvalidTransfer):
            self.store.rob(-100, 10, 10, 5, at=self.now)
        with self.assertRaises(InvalidTransfer):
            self.store.rob(-100, 10, 20, 2**62, at=self.now)

        with self.store._connection:
            self.store._connection.execute(
                "UPDATE users SET balance = ? WHERE chat_id = -100 AND user_id = 20",
                (2**63 - 2,),
            )
        with patch("ariobot.game.random.randint", side_effect=[6, 2, 1, 5, 4, 3]):
            with self.assertRaises(InvalidTransfer):
                self.store.rob(-100, 10, 20, 5, at=self.now, event_key="rob-overflow")
        self.assertEqual(self.store.user(-100, 10)["balance"], 50)
        self.assertEqual(self.store.user(-100, 20)["balance"], 2**63 - 2)
        self.assertIsNone(
            self.store._connection.execute(
                "SELECT 1 FROM robberies WHERE chat_id = -100 AND event_key = 'rob-overflow'"
            ).fetchone()
        )

    def test_robbery_duplicate_returns_original_rolls_without_applying_again(self):
        with patch("ariobot.game.random.randint", side_effect=[6, 5, 4, 3, 2, 1]):
            first = self.store.rob(-100, 10, 20, 5, at=self.now, event_key="rob-duplicate")

        with patch("ariobot.game.random.randint", side_effect=AssertionError("must not roll again")):
            duplicate = self.store.rob(
                -100,
                10,
                20,
                5,
                at=self.now.replace(year=self.now.year + 1),
                event_key="rob-duplicate",
            )

        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["attacker_dice"], first["attacker_dice"])
        self.assertEqual(duplicate["defender_dice"], first["defender_dice"])
        self.assertEqual(duplicate["outcome"], first["outcome"])
        self.assertEqual(self.store.user(-100, 10)["balance"], 55)
        self.assertEqual(self.store.user(-100, 20)["balance"], 45)

    def test_robbery_rolls_and_balance_changes_roll_back_together_on_storage_error(self):
        with self.store._connection:
            self.store._connection.execute(
                """CREATE TRIGGER reject_robbery BEFORE INSERT ON robberies
                   BEGIN SELECT RAISE(ABORT, 'storage error'); END"""
            )

        with patch("ariobot.game.random.randint", side_effect=[6, 5, 4, 3, 2, 1]):
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.rob(-100, 10, 20, 5, at=self.now, event_key="rob-rollback")

        self.assertEqual(self.store.user(-100, 10)["balance"], 50)
        self.assertEqual(self.store.user(-100, 20)["balance"], 50)
        self.assertEqual(
            self.store._connection.execute(
                "SELECT COUNT(*) FROM transactions WHERE event_key LIKE 'robbery:-100:rob-rollback:%'"
            ).fetchone()[0],
            0,
        )

    def test_daily_ranking_uses_net_reaction_transactions_and_close_is_idempotent(self):
        day = date(2026, 11, 12)
        secret = self.store.get_daily_reaction(-100, day)
        self.store.process_reaction_update(-100, 1, day, [], [secret], "a", self.now)
        self.store.process_reaction_update(-100, 2, day, [], [secret, secret], "b", self.now)
        ranking = self.store.daily_ranking(-100, day)
        self.assertEqual([entry["user_id"] for entry in ranking], [20, 10])
        self.assertEqual([entry["coins"] for entry in ranking], [20, 10])
        first_close = self.store.close_day(-100, day)
        self.store.process_reaction_update(-100, 1, day, [secret], [], "c", self.now)
        second_close = self.store.close_day(-100, day)
        self.assertEqual(first_close, second_close)

    def test_sisal_stakes_are_redistributed_by_inverse_balance_rank(self):
        self.store.record_message(-100, 3, 30, "carol", "Carol", self.now)
        self.store.set_sisal_enabled(-100, True, self.now)
        with self.store._connection:
            self.store._connection.executemany(
                "UPDATE users SET balance = ? WHERE chat_id = -100 AND user_id = ?",
                ((100, 10), (200, 20), (300, 30)),
            )

        draw = [12, 13, 14, 15, 16, 17]
        with patch("ariobot.game.random.sample", return_value=draw):
            self.store.sisal(-100, 10, [1, 2, 3, 4, 5], self.now, "pool-alice")
            self.store.sisal(-100, 20, [6, 7, 8, 9, 10], self.now, "pool-bob")

        ranking = self.store.close_day(-100, self.now.date())
        self.assertEqual(ranking, [])
        self.assertEqual(
            [self.store.user(-100, user_id)["balance"] for user_id in (10, 20, 30)],
            [100, 195, 305],
        )
        payouts = self.store._connection.execute(
            "SELECT user_id, amount FROM transactions "
            "WHERE chat_id = -100 AND day = ? AND kind = 'sisal_daily_distribution' "
            "ORDER BY user_id",
            (self.now.date().isoformat(),),
        ).fetchall()
        self.assertEqual([(row["user_id"], row["amount"]) for row in payouts], [(10, 16), (20, 11), (30, 5)])
        self.assertEqual(sum(row["amount"] for row in payouts), 32)
        self.assertEqual(self.store.close_day(-100, self.now.date()), ranking)
        self.assertEqual(
            self.store._connection.execute(
                "SELECT COUNT(*) FROM transactions WHERE kind = 'sisal_daily_distribution'"
            ).fetchone()[0],
            3,
        )

    def test_sisal_distribution_breaks_equal_balance_remainders_by_user_id(self):
        self.store.record_message(-100, 3, 30, "carol", "Carol", self.now)
        self.store.set_sisal_enabled(-100, True, self.now)
        with self.store._connection:
            self.store._connection.execute(
                "UPDATE users SET balance = 51 WHERE chat_id = -100 AND user_id = 20"
            )

        with patch("ariobot.game.random.sample", return_value=[2, 3, 4, 5, 6, 7]):
            self.store.sisal(-100, 20, [1], self.now, "pool-tie")

        self.store.close_day(-100, self.now.date())
        self.assertEqual(
            [self.store.user(-100, user_id)["balance"] for user_id in (10, 20, 30)],
            [51, 50, 50],
        )

    def test_sisal_distributions_are_scoped_to_group_and_local_day(self):
        next_day = datetime(2026, 11, 13, 12, 0, tzinfo=ROME)
        self.store.record_message(-100, 3, 30, "carol", "Carol", next_day)
        self.store.set_sisal_enabled(-100, True, self.now)
        self.store.start_game(-101, self.now)
        self.store.record_message(-101, 1, 40, "dave", "Dave", self.now)
        self.store.set_sisal_enabled(-101, True, self.now)

        with patch("ariobot.game.random.sample", return_value=[6, 7, 8, 9, 10, 11]):
            self.store.sisal(-100, 10, [1], self.now, "group-day-one")
            self.store.sisal(-100, 20, [1, 2], next_day, "group-day-two")
            self.store.sisal(-101, 40, [1], self.now, "other-group")

        self.store.close_day(-100, self.now.date())
        self.assertEqual(
            self.store._connection.execute(
                "SELECT SUM(amount) FROM transactions WHERE chat_id = -100 "
                "AND day = ? AND kind = 'sisal_daily_distribution'",
                (self.now.date().isoformat(),),
            ).fetchone()[0],
            1,
        )
        self.assertIsNone(
            self.store._connection.execute(
                "SELECT 1 FROM transactions WHERE chat_id = -100 AND user_id = 30 "
                "AND kind = 'sisal_daily_distribution'"
            ).fetchone()
        )
        self.assertIsNone(
            self.store._connection.execute(
                "SELECT 1 FROM transactions WHERE chat_id = -101 "
                "AND kind = 'sisal_daily_distribution'"
            ).fetchone()
        )

        self.store.close_day(-100, next_day.date())
        self.store.close_day(-101, self.now.date())
        self.assertEqual(
            self.store._connection.execute(
                "SELECT SUM(amount) FROM transactions WHERE chat_id = -100 "
                "AND day = ? AND kind = 'sisal_daily_distribution'",
                (next_day.date().isoformat(),),
            ).fetchone()[0],
            2,
        )
        self.assertEqual(
            self.store._connection.execute(
                "SELECT SUM(amount) FROM transactions WHERE chat_id = -101 "
                "AND day = ? AND kind = 'sisal_daily_distribution'",
                (self.now.date().isoformat(),),
            ).fetchone()[0],
            1,
        )

    def test_closed_day_rejects_late_sisal_bets_and_duplicate_bets_remain_idempotent(self):
        self.store.set_sisal_enabled(-100, True, self.now)
        with patch("ariobot.game.random.sample", return_value=[2, 3, 4, 5, 6, 7]):
            bet = self.store.sisal(-100, 10, [1], self.now, "late-sisal")
        self.store.close_day(-100, self.now.date())
        balance_after_close = self.store.user(-100, 10)["balance"]

        duplicate = self.store.sisal(
            -100, 10, [1], self.now, "late-sisal"
        )
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["drawn_numbers"], bet["drawn_numbers"])
        with self.assertRaisesRegex(GameError, "chiusa"):
            self.store.sisal(-100, 20, [1], self.now, "new-after-close")
        self.assertEqual(self.store.user(-100, 10)["balance"], balance_after_close)
        self.assertEqual(self.store.user(-100, 20)["balance"], 50)

    def test_sisal_distribution_overflow_rolls_back_payouts_and_daily_closure(self):
        self.store.set_sisal_enabled(-100, True, self.now)
        max_balance = (1 << 63) - 1
        with self.store._connection:
            self.store._connection.execute(
                "UPDATE users SET balance = ? WHERE chat_id = -100 AND user_id = 10",
                (max_balance - 4,),
            )
            self.store._connection.execute(
                "UPDATE users SET balance = 100 WHERE chat_id = -100 AND user_id = 20"
            )
        with patch("ariobot.game.random.sample", return_value=[6, 7, 8, 9, 10, 11]):
            self.store.sisal(-100, 20, [1, 2, 3, 4, 5], self.now, "overflow-pool")
        balances_before_close = [self.store.user(-100, user_id)["balance"] for user_id in (10, 20)]

        with self.assertRaises(GameError):
            self.store.close_day(-100, self.now.date())

        self.assertEqual(
            [self.store.user(-100, user_id)["balance"] for user_id in (10, 20)],
            balances_before_close,
        )
        self.assertEqual(
            self.store._connection.execute(
                "SELECT COUNT(*) FROM transactions WHERE kind = 'sisal_daily_distribution'"
            ).fetchone()[0],
            0,
        )
        self.assertIsNone(
            self.store._connection.execute(
                "SELECT 1 FROM daily_closures WHERE chat_id = -100 AND day = ?",
                (self.now.date().isoformat(),),
            ).fetchone()
        )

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
        self.store.start_game(-300, datetime(2026, 12, 9, 12, 0, tzinfo=ROME))
        self.store.record_message(
            -300,
            2,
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
            10,
        )
        self.store.transfer(-100, 10, 20, 1, at=last_message, event_key="last-day-transfer")
        with self.assertRaises(InactiveGame):
            self.store.transfer(
                -100, 10, 20, 1, at=datetime(2026, 12, 25, 0, 0, tzinfo=ROME)
            )
        self.assertEqual(
            self.store.process_reaction_update(
                -100, 3, date(2026, 12, 25), [], [secret], "after-season",
                datetime(2026, 12, 25, 0, 0, tzinfo=ROME),
            ),
            0,
        )

    def test_recovery_closes_december_24_only_after_it_has_ended(self):
        self.store.start_game(-400, datetime(2026, 12, 24, 23, 59, 59, tzinfo=ROME))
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
            self.store.transfer(-100, 10, 20, 1, at=datetime(2026, 12, 25, 0, 0, tzinfo=ROME))
        result = self.store.finalize_game(-100, datetime(2026, 12, 25, 0, 0, tzinfo=ROME))
        self.assertEqual(result["winning_balance"], 50)
        self.assertEqual(len(result["winners"]), 2)

    def test_finalize_game_aggregates_top_activity_rankings_per_group(self):
        for user_id, username, name in (
            (30, "carol", "Carol"),
            (40, "dave", "Dave"),
            (50, "eve", "Eve"),
        ):
            self.store.record_message(-100, user_id, user_id, username, name, self.now)

        other_group_at = self.now + timedelta(minutes=1)
        self.store.start_game(-101, other_group_at)
        self.store.record_message(-101, 1, 60, "frank", "Frank", other_group_at)

        with self.store._connection:
            self.store._connection.executemany(
                """INSERT INTO sisal_bets
                   (chat_id, event_key, user_id, numbers, drawn_numbers, matches, cost, prize, created_at)
                   VALUES (-100, ?, ?, '[]', '[]', 0, ?, 0, ?)""",
                (
                    (f"bet-{index}", user_id, cost, self.now.isoformat())
                    for index, (user_id, cost) in enumerate(
                        ((10, 1), (10, 1), (10, 1), (20, 1), (20, 2), (30, 1), (40, 8), (50, 4))
                    )
                ),
            )
            self.store._connection.execute(
                """INSERT INTO sisal_bets
                   (chat_id, event_key, user_id, numbers, drawn_numbers, matches, cost, prize, created_at)
                   VALUES (-100, 'old-bet', 50, '[]', '[]', 0, 100, 0, ?)""",
                ((self.now - timedelta(days=1)).isoformat(),),
            )
            self.store._connection.execute(
                """INSERT INTO sisal_bets
                   (chat_id, event_key, user_id, numbers, drawn_numbers, matches, cost, prize, created_at)
                   VALUES (-101, 'other-group-bet', 60, '[]', '[]', 0, 100, 0, ?)""",
                (other_group_at.isoformat(),),
            )

            robbery_outcomes = (
                (10, "vittoria", 3),
                (20, "vittoria", 2),
                (30, "vittoria", 1),
                (40, "vittoria", 1),
                (20, "perdita", 1),
                (30, "perdita", 2),
                (40, "perdita", 2),
                (50, "perdita", 1),
                (30, "disfatta", 2),
                (20, "disfatta", 1),
                (40, "disfatta", 1),
                (50, "disfatta", 1),
                (10, "disfatta", 1),
            )
            self.store._connection.executemany(
                """INSERT INTO robberies
                   (chat_id, event_key, attacker_id, defender_id, amount,
                    attacker_dice, defender_dice, wins, outcome, created_at)
                   VALUES (-100, ?, ?, ?, 1, '[]', '[]', 0, ?, ?)""",
                (
                    (
                        f"rob-{index}-{attempt}",
                        attacker_id,
                        10 if attacker_id == 20 else 20,
                        outcome,
                        self.now.isoformat(),
                    )
                    for index, (attacker_id, outcome, count) in enumerate(robbery_outcomes)
                    for attempt in range(count)
                ),
            )
            self.store._connection.executemany(
                """INSERT INTO transactions
                   (chat_id, user_id, kind, amount, day, event_key, reference, created_at)
                   VALUES (-100, ?, 'transfer_out', ?, ?, ?, NULL, ?)""",
                (
                    (user_id, -amount, self.now.date().isoformat(), f"gift-{user_id}", self.now.isoformat())
                    for user_id, amount in ((10, 20), (20, 15), (30, 4), (40, 15), (50, 1))
                ),
            )
            self.store._connection.execute(
                """INSERT INTO transactions
                   (chat_id, user_id, kind, amount, day, event_key, reference, created_at)
                   VALUES (-101, 60, 'transfer_out', -100, ?, 'other-group-gift', NULL, ?)""",
                (other_group_at.date().isoformat(), other_group_at.isoformat()),
            )

        result = self.store.finalize_game(-100, self.now + timedelta(days=43))
        rankings = result["activity_rankings"]

        self.assertEqual(
            [(entry["user_id"], entry["plays"], entry["coins"]) for entry in rankings["sisal_plays"]],
            [(10, 3, 3), (20, 2, 3), (30, 1, 1)],
        )
        self.assertEqual(
            [(entry["user_id"], entry["coins"], entry["plays"]) for entry in rankings["sisal_coins"]],
            [(40, 8, 1), (50, 4, 1), (10, 3, 3)],
        )
        self.assertEqual(
            [(entry["user_id"], entry["games"]) for entry in rankings["robbery_wins"]],
            [(10, 3), (20, 2), (30, 1)],
        )
        self.assertEqual(
            [(entry["user_id"], entry["games"]) for entry in rankings["robbery_losses"]],
            [(30, 2), (40, 2), (20, 1)],
        )
        self.assertEqual(
            [(entry["user_id"], entry["games"]) for entry in rankings["robbery_defeats"]],
            [(30, 2), (10, 1), (20, 1)],
        )
        self.assertEqual(
            [(entry["user_id"], entry["coins"]) for entry in rankings["generosity"]],
            [(10, 20), (20, 15), (40, 15)],
        )
        all_ranked_user_ids = {
            entry["user_id"]
            for ranking in rankings.values()
            for entry in ranking
        }
        self.assertNotIn(60, all_ranked_user_ids)

    def test_duplicate_activity_events_are_counted_once_in_final_rankings(self):
        self.store.set_sisal_enabled(-100, True, self.now)
        with patch("ariobot.game.random.sample", return_value=[2, 3, 4, 5, 6, 7]):
            self.store.sisal(-100, 10, [1], self.now, "final-sisal-duplicate")
            duplicate_bet = self.store.sisal(-100, 10, [1], self.now, "final-sisal-duplicate")
        self.assertTrue(duplicate_bet["duplicate"])

        with patch("ariobot.game.random.randint", side_effect=[6, 5, 4, 3, 2, 1]):
            self.store.rob(-100, 10, 20, 5, self.now, "final-robbery-duplicate")
            duplicate_robbery = self.store.rob(-100, 10, 20, 5, self.now, "final-robbery-duplicate")
        self.assertTrue(duplicate_robbery["duplicate"])

        self.store.transfer(-100, 10, 20, 3, self.now, "final-transfer-duplicate")
        duplicate_transfer = self.store.transfer(-100, 10, 20, 3, self.now, "final-transfer-duplicate")
        self.assertTrue(duplicate_transfer["duplicate"])

        rankings = self.store.finalize_game(-100, self.now + timedelta(days=43))["activity_rankings"]

        self.assertEqual(rankings["sisal_plays"], [{
            "user_id": 10,
            "username": "alice",
            "display_name": "Alice",
            "plays": 1,
            "coins": 1,
        }])
        self.assertEqual(rankings["robbery_wins"][0]["games"], 1)
        self.assertEqual(rankings["generosity"][0]["coins"], 3)

    def test_final_activity_rankings_are_empty_when_no_activity_was_recorded(self):
        rankings = self.store.finalize_game(-100, self.now + timedelta(days=43))["activity_rankings"]

        self.assertEqual(
            rankings,
            {
                "sisal_plays": [],
                "sisal_coins": [],
                "robbery_wins": [],
                "robbery_losses": [],
                "robbery_defeats": [],
                "generosity": [],
            },
        )


if __name__ == "__main__":
    unittest.main()
