import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from telegram.error import TelegramError

from ariobot.bot import (
    _recover_missed_days,
    build_application,
    hint_command,
    leaderboard_command,
    midnight_job,
    reaction_update,
    start_command,
)
from ariobot.game import GameStore


ROME = ZoneInfo("Europe/Rome")


class BotSeasonEndTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = GameStore(Path(self.tempdir.name) / "game.sqlite3", game_year=2026)
        last_moment = datetime(2026, 12, 24, 23, 59, 59, tzinfo=ROME)
        self.store.start_game(-500, datetime(2026, 12, 24, 0, 0, tzinfo=ROME))
        self.store.record_message(-500, 1, 50, "eve", "Eve", last_moment)
        secret = self.store.get_daily_reaction(-500, date(2026, 12, 24))
        self.store.process_reaction_update(
            -500, 1, date(2026, 12, 24), [], [secret], "last-reaction", last_moment
        )
        self.send_message = AsyncMock()
        self.application = SimpleNamespace(
            bot_data={"game_store": self.store},
            bot=SimpleNamespace(send_message=self.send_message),
        )

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    async def test_midnight_job_closes_december_24_then_announces_final_result(self):
        context = SimpleNamespace(application=self.application)
        with patch("ariobot.bot.datetime") as mocked_datetime:
            mocked_datetime.now.return_value = datetime(2026, 12, 25, 0, 0, tzinfo=ROME)
            await midnight_job(context)

        self.assertEqual(self.store.close_day(-500, date(2026, 12, 24))[0]["coins"], 1)
        self.assertEqual(self.send_message.await_count, 2)
        messages = [call.args[1] for call in self.send_message.await_args_list]
        self.assertIn("2026-12-24", messages[0])
        self.assertIn("Il gioco è terminato", messages[1])

    async def test_midnight_job_on_december_24_does_not_finalize_early(self):
        context = SimpleNamespace(application=self.application)
        with patch("ariobot.bot.datetime") as mocked_datetime:
            mocked_datetime.now.return_value = datetime(2026, 12, 24, 0, 0, tzinfo=ROME)
            await midnight_job(context)

        self.assertEqual(self.send_message.await_count, 0)
        self.assertIsNone(
            self.store._connection.execute(
                "SELECT 1 FROM final_results WHERE chat_id = -500"
            ).fetchone()
        )

    async def test_recovery_closes_last_day_and_announces_after_december_24(self):
        with patch("ariobot.bot.datetime") as mocked_datetime:
            mocked_datetime.now.return_value = datetime(2026, 12, 25, 0, 0, tzinfo=ROME)
            await _recover_missed_days(self.application)

        self.assertEqual(self.send_message.await_count, 2)
        messages = [call.args[1] for call in self.send_message.await_args_list]
        self.assertIn("2026-12-24", messages[0])
        self.assertIn("Il gioco è terminato", messages[1])

    async def test_recovery_on_december_24_does_not_announce_final_result(self):
        with patch("ariobot.bot.datetime") as mocked_datetime:
            mocked_datetime.now.return_value = datetime(2026, 12, 24, 0, 0, tzinfo=ROME)
            await _recover_missed_days(self.application)

        messages = [call.args[1] for call in self.send_message.await_args_list]
        self.assertTrue(all("Il gioco è terminato" not in message for message in messages))
        self.assertIsNone(
            self.store._connection.execute(
                "SELECT 1 FROM final_results WHERE chat_id = -500"
            ).fetchone()
        )

    async def test_registered_post_init_callback_recovers_missed_days(self):
        application = build_application("123:TEST_TOKEN", self.store)
        post_init = application.post_init
        self.assertIsNotNone(post_init)
        with patch("telegram.Bot.send_message", new_callable=AsyncMock) as mocked_sender:
            with patch("ariobot.bot.datetime") as mocked_datetime:
                mocked_datetime.now.return_value = datetime(2026, 12, 25, 0, 0, tzinfo=ROME)
                if post_init is None:
                    self.fail("build_application must register a post_init callback")
                await post_init(application)

        self.assertEqual(mocked_sender.await_count, 2)
        messages = [
            call.kwargs["text"] if "text" in call.kwargs else call.args[1]
            for call in mocked_sender.await_args_list
        ]
        self.assertIn("2026-12-24", messages[0])
        self.assertIn("Il gioco è terminato", messages[1])


class BotStartCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = GameStore(Path(self.tempdir.name) / "game.sqlite3", game_year=2026)
        self.chat = SimpleNamespace(type="supergroup", id=-600)
        self.actor = SimpleNamespace(id=60)
        self.message = SimpleNamespace(
            date=datetime(2026, 11, 12, 12, 0, tzinfo=ROME),
            reply_text=AsyncMock(),
            sender_chat=None,
            is_automatic_forward=False,
        )
        self.update = SimpleNamespace(
            effective_chat=self.chat,
            effective_user=self.actor,
            effective_message=self.message,
        )

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    def make_context(self, status):
        bot = SimpleNamespace(
            get_chat_member=AsyncMock(return_value=SimpleNamespace(status=status))
        )
        return SimpleNamespace(
            bot=bot,
            application=SimpleNamespace(bot_data={"game_store": self.store}),
        )

    async def test_non_admin_cannot_start_game(self):
        context = self.make_context("member")
        await start_command(self.update, context)

        context.bot.get_chat_member.assert_awaited_once_with(-600, 60)
        self.assertFalse(self.store.is_group_started(-600))
        self.assertIn("Solo i master", self.message.reply_text.await_args.args[0])

    async def test_admin_starts_game_and_repeat_does_not_reset_it(self):
        context = self.make_context("administrator")
        await start_command(self.update, context)
        started_at = self.store.group_started_at(-600)
        self.assertEqual(started_at, self.message.date)
        self.assertIn("Il gioco è iniziato", self.message.reply_text.await_args.args[0])

        self.message.reply_text.reset_mock()
        self.message.date += timedelta(minutes=5)
        await start_command(self.update, context)

        self.assertEqual(self.store.group_started_at(-600), started_at)
        self.assertIn("già stato avviato", self.message.reply_text.await_args.args[0])

    async def test_anonymous_group_admin_can_start_without_effective_user(self):
        context = self.make_context("member")
        self.message.sender_chat = self.chat
        self.update.effective_user = None

        await start_command(self.update, context)

        context.bot.get_chat_member.assert_not_awaited()
        self.assertTrue(self.store.is_group_started(-600))
        self.assertIn("Il gioco è iniziato", self.message.reply_text.await_args.args[0])

    async def test_anonymous_group_admin_can_start_with_effective_user(self):
        context = self.make_context("member")
        self.message.sender_chat = self.chat

        await start_command(self.update, context)

        context.bot.get_chat_member.assert_not_awaited()
        self.assertTrue(self.store.is_group_started(-600))

    async def test_automatic_forward_from_group_sender_chat_cannot_start(self):
        context = self.make_context("administrator")
        self.message.sender_chat = self.chat
        self.message.is_automatic_forward = True

        await start_command(self.update, context)

        context.bot.get_chat_member.assert_not_awaited()
        self.assertFalse(self.store.is_group_started(-600))

    async def test_message_sent_as_another_chat_cannot_start(self):
        context = self.make_context("administrator")
        self.message.sender_chat = SimpleNamespace(id=-700)

        await start_command(self.update, context)

        context.bot.get_chat_member.assert_not_awaited()
        self.assertFalse(self.store.is_group_started(-600))

    async def test_group_creator_can_start_game(self):
        context = self.make_context("creator")

        await start_command(self.update, context)

        self.assertTrue(self.store.is_group_started(-600))

    async def test_telegram_error_while_checking_admin_denies_start(self):
        context = self.make_context("member")
        context.bot.get_chat_member.side_effect = TelegramError("unavailable")

        await start_command(self.update, context)

        self.assertFalse(self.store.is_group_started(-600))
        self.assertEqual(self.message.reply_text.await_count, 1)

    async def test_hint_and_leaderboard_require_a_started_game(self):
        context = self.make_context("member")
        await hint_command(self.update, context)
        self.assertIn("Riesci a tenerlo nelle mutande", self.message.reply_text.await_args.args[0])

        self.message.reply_text.reset_mock()
        await leaderboard_command(self.update, context)
        self.assertIn("Riesci a tenerlo nelle mutande", self.message.reply_text.await_args.args[0])


class BotReactionUpdateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = GameStore(Path(self.tempdir.name) / "game.sqlite3", game_year=2026)
        self.now = datetime(2026, 11, 12, 12, 0, tzinfo=ROME)
        self.store.start_game(-700, self.now)
        self.store.record_message(-700, 1, 70, "eve", "Eve", self.now)
        self.secret = self.store.get_daily_reaction(-700, self.now.date())
        self.context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"game_store": self.store})
        )

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    async def test_logs_received_reaction_and_persists_addition_and_removal(self):
        update = SimpleNamespace(update_id=101)
        update.message_reaction = SimpleNamespace(
            chat=SimpleNamespace(type="supergroup", id=-700),
            date=self.now,
            message_id=1,
            user=SimpleNamespace(id=71),
            actor_chat=None,
            old_reaction=[],
            new_reaction=[SimpleNamespace(emoji=self.secret)],
        )

        with self.assertLogs("ariobot.bot", level="INFO") as logs:
            await reaction_update(update, self.context)

        self.assertIn("update_id=101", logs.output[0])
        self.assertIn("chat_id=-700", logs.output[0])
        self.assertIn("message_id=1", logs.output[0])
        self.assertIn("user_id=71", logs.output[0])
        self.assertIn(self.secret, logs.output[0])
        self.assertEqual(self.store.user(-700, 70)["balance"], 51)

        update.update_id = 102
        update.message_reaction.old_reaction = [SimpleNamespace(emoji=self.secret)]
        update.message_reaction.new_reaction = []
        await reaction_update(update, self.context)

        self.assertEqual(self.store.user(-700, 70)["balance"], 50)
        txs = self.store._connection.execute(
            "SELECT amount FROM transactions WHERE chat_id = -700 AND kind = 'reaction'"
        ).fetchall()
        self.assertEqual([row["amount"] for row in txs], [1, -1])


if __name__ == "__main__":
    unittest.main()
