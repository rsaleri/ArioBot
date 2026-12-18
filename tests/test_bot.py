import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from telegram import Bot, Update, User
from telegram.error import TelegramError
from telegram.ext import CommandHandler

from ariobot.bot import (
    _format_daily,
    _format_final,
    _recover_missed_days,
    build_application,
    camusso_command,
    capture_message,
    hint_command,
    leaderboard_command,
    midnight_job,
    reaction_update,
    rob_command,
    sisal_command,
    start_command,
    start_sisal_command,
    stop_sisal_command,
    sticker_response,
    transfer_command,
)
from ariobot.game import GameStore


ROME = ZoneInfo("Europe/Rome")


class BotCommandUpdateFilterTests(unittest.IsolatedAsyncioTestCase):
    COMMANDS = (
        "start",
        "help",
        "camusso",
        "indizio",
        "invia",
        "ruba",
        "startSisal",
        "stopSisal",
        "sisal",
        "classifica",
    )

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = GameStore(Path(self.tempdir.name) / "game.sqlite3", game_year=2026)
        self.bot = Bot("123:TEST_TOKEN")
        self.bot._bot_user = User(id=123, first_name="Test Bot", is_bot=True, username="testbot")

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    def make_update(self, update_type, message, chat_type="supergroup"):
        return Update.de_json(
            {
                "update_id": 1,
                update_type: {
                    "message_id": 10,
                    "date": int(datetime(2026, 11, 12, 12, 0, tzinfo=ROME).timestamp()),
                    "chat": {
                        "id": 60 if chat_type == "private" else -600,
                        "type": chat_type,
                    },
                    "from": {"id": 60, "is_bot": False, "first_name": "Alice"},
                    "text": message,
                    "entities": [
                        {
                            "type": "bot_command",
                            "offset": 0,
                            "length": len(message.split()[0]),
                        }
                    ],
                },
            },
            self.bot,
        )

    def test_all_commands_accept_new_messages_but_not_edits_or_reactions(self):
        application = build_application("123:TEST_TOKEN", self.store)
        command_handlers = {
            next(iter(handler.commands)): handler
            for handlers in application.handlers.values()
            for handler in handlers
            if isinstance(handler, CommandHandler)
        }
        reaction = Update.de_json(
            {
                "update_id": 2,
                "message_reaction": {
                    "chat": {"id": -600, "type": "supergroup"},
                    "message_id": 10,
                    "date": int(datetime(2026, 11, 12, 12, 1, tzinfo=ROME).timestamp()),
                    "old_reaction": [],
                    "new_reaction": [{"type": "emoji", "emoji": "🔥"}],
                    "user": {"id": 61, "is_bot": False, "first_name": "Bob"},
                },
            },
            self.bot,
        )

        self.assertEqual(set(command_handlers), {command.lower() for command in self.COMMANDS})
        for command in self.COMMANDS:
            with self.subTest(command=command):
                message = f"/{command}"
                self.assertIsNotNone(command_handlers[command.lower()].check_update(
                    self.make_update("message", message)
                ))
                self.assertFalse(command_handlers[command.lower()].check_update(
                    self.make_update("edited_message", message)
                ))
                self.assertFalse(command_handlers[command.lower()].check_update(reaction))

        self.assertFalse(
            command_handlers["camusso"].check_update(
                self.make_update("message", "/camusso", chat_type="private")
            )
        )
        self.assertIsNotNone(
            command_handlers["camusso"].check_update(
                self.make_update("message", "/camusso", chat_type="group")
            )
        )

    async def test_reaction_after_command_still_scores_without_matching_a_command(self):
        application = build_application("123:TEST_TOKEN", self.store)
        command_handlers = [
            handler
            for handlers in application.handlers.values()
            for handler in handlers
            if isinstance(handler, CommandHandler)
        ]
        now = datetime(2026, 11, 12, 12, 0, tzinfo=ROME)
        self.store.start_game(-600, now)
        self.store.record_message(-600, 10, 60, "alice", "Alice", now)
        secret = self.store.get_daily_reaction(-600, now.date())
        command = self.make_update("message", "/classifica")
        reaction = Update.de_json(
            {
                "update_id": 2,
                "message_reaction": {
                    "chat": {"id": -600, "type": "supergroup"},
                    "message_id": 10,
                    "date": int(datetime(2026, 11, 12, 12, 1, tzinfo=ROME).timestamp()),
                    "old_reaction": [],
                    "new_reaction": [{"type": "emoji", "emoji": secret}],
                    "user": {"id": 61, "is_bot": False, "first_name": "Bob"},
                },
            },
            self.bot,
        )
        context = SimpleNamespace(
            application=SimpleNamespace(
                bot_data={"game_store": self.store},
                bot=SimpleNamespace(send_message=AsyncMock()),
            )
        )

        self.assertIsNotNone(next(
            handler for handler in command_handlers if "classifica" in handler.commands
        ).check_update(command))
        await reaction_update(reaction, context)

        self.assertTrue(all(not handler.check_update(reaction) for handler in command_handlers))
        self.assertEqual(self.store.user(-600, 60)["balance"], 60)
        reaction_transactions = self.store._connection.execute(
            "SELECT COUNT(*) FROM transactions WHERE chat_id = -600 AND kind = 'reaction'"
        ).fetchone()[0]
        self.assertEqual(reaction_transactions, 1)


class BotSeasonEndTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = GameStore(Path(self.tempdir.name) / "game.sqlite3", game_year=2026)
        last_moment = datetime(2026, 12, 24, 23, 59, 59, tzinfo=ROME)
        self.store.start_game(-500, datetime(2026, 12, 24, 0, 0, tzinfo=ROME))
        self.store.record_message(-500, 1, 50, None, 'Zoë <Admin> & "Friends"', last_moment)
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

        self.assertEqual(self.store.close_day(-500, date(2026, 12, 24))[0]["coins"], 10)
        self.assertEqual(self.send_message.await_count, 2)
        messages = [call.args[1] for call in self.send_message.await_args_list]
        self.assertIn("2026-12-24", messages[0])
        self.assertIn("Il gioco è terminato", messages[1])
        self.assertIn(
            '<a href="tg://user?id=50">Zoë &lt;Admin&gt; &amp; &quot;Friends&quot;</a>',
            messages[0],
        )
        self.assertIn(
            '<a href="tg://user?id=50">Zoë &lt;Admin&gt; &amp; &quot;Friends&quot;</a>',
            messages[1],
        )
        self.assertIn("Più giocate a /sisal", messages[1])
        self.assertEqual(messages[1].count("Nessun partecipante."), 6)
        self.assertEqual(
            [call.kwargs["parse_mode"] for call in self.send_message.await_args_list],
            ["HTML", "HTML"],
        )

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
        self.assertIn(
            '<a href="tg://user?id=50">Zoë &lt;Admin&gt; &amp; &quot;Friends&quot;</a>',
            messages[0],
        )
        self.assertIn(
            '<a href="tg://user?id=50">Zoë &lt;Admin&gt; &amp; &quot;Friends&quot;</a>',
            messages[1],
        )

    async def test_midnight_and_recovery_distribute_sisal_before_announcing_final_ranking(self):
        last_moment = datetime(2026, 12, 24, 23, 59, 59, tzinfo=ROME)
        self.store.record_message(-500, 2, 51, "bob", "Bob", last_moment)
        self.store.set_sisal_enabled(-500, True, last_moment)
        with patch("ariobot.game.random.sample", return_value=[6, 7, 8, 9, 10, 11]):
            self.store.sisal(-500, 50, [1, 2, 3, 4, 5], last_moment, "midnight-pool")

        async def verify_settlement_before_announcement(*args, **kwargs):
            self.assertEqual(self.store.user(-500, 50)["balance"], 55)
            self.assertEqual(self.store.user(-500, 51)["balance"], 55)

        self.send_message.side_effect = verify_settlement_before_announcement
        context = SimpleNamespace(application=self.application)
        with patch("ariobot.bot.datetime") as mocked_datetime:
            mocked_datetime.now.return_value = datetime(2026, 12, 25, 0, 0, tzinfo=ROME)
            await midnight_job(context)

        self.assertEqual(self.send_message.await_count, 2)
        self.assertIn("10 ArioCoin guadagnati", self.send_message.await_args_list[0].args[1])
        self.assertNotIn("@bob", self.send_message.await_args_list[0].args[1])
        self.assertIn("Pareggio:", self.send_message.await_args_list[1].args[1])
        self.assertIn("@bob", self.send_message.await_args_list[1].args[1])
        self.assertIn("tg://user?id=50", self.send_message.await_args_list[1].args[1])
        self.assertIn("Più giocate a /sisal", self.send_message.await_args_list[1].args[1])
        self.assertIn("1 giocata — 16 ArioCoin puntati", self.send_message.await_args_list[1].args[1])
        self.assertEqual(
            self.store._connection.execute(
                "SELECT SUM(amount) FROM transactions "
                "WHERE chat_id = -500 AND kind = 'sisal_daily_distribution'"
            ).fetchone()[0],
            16,
        )

        recovered_store = GameStore(Path(self.tempdir.name) / "recovered.sqlite3", game_year=2026)
        try:
            recovered_store.start_game(-501, datetime(2026, 12, 24, 0, 0, tzinfo=ROME))
            recovered_store.record_message(-501, 1, 52, "alice", "Alice", last_moment)
            recovered_store.record_message(-501, 2, 53, "bob", "Bob", last_moment)
            recovered_store.set_sisal_enabled(-501, True, last_moment)
            with patch("ariobot.game.random.sample", return_value=[6, 7, 8, 9, 10, 11]):
                recovered_store.sisal(-501, 52, [1, 2, 3, 4, 5], last_moment, "recovery-pool")
            recovery_send = AsyncMock()
            recovery_application = SimpleNamespace(
                bot_data={"game_store": recovered_store},
                bot=SimpleNamespace(send_message=recovery_send),
            )
            with patch("ariobot.bot.datetime") as mocked_datetime:
                mocked_datetime.now.return_value = datetime(2026, 12, 25, 0, 0, tzinfo=ROME)
                await _recover_missed_days(recovery_application)

            self.assertEqual(recovery_send.await_count, 2)
            self.assertIn("Vince @bob", recovery_send.await_args_list[1].args[1])
            self.assertIn("1 giocata — 16 ArioCoin puntati", recovery_send.await_args_list[1].args[1])
            self.assertEqual(recovered_store.user(-501, 52)["balance"], 45)
            self.assertEqual(recovered_store.user(-501, 53)["balance"], 55)
        finally:
            recovered_store.close()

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

    def test_daily_formatter_uses_html_user_names(self):
        ranking = [
            {
                "user_id": 50,
                "username": None,
                "display_name": 'Zoë <Admin> & "Friends"',
                "coins": 2,
            },
            {"user_id": 51, "username": "alice&bob", "display_name": "Alice", "coins": 1},
        ]

        text = _format_daily(ranking, "2026-12-24")

        self.assertIn("<b>Classifica del 2026-12-24</b>", text)
        self.assertIn(
            '<a href="tg://user?id=50">Zoë &lt;Admin&gt; &amp; &quot;Friends&quot;</a>',
            text,
        )
        self.assertIn("@alice&amp;bob", text)

    def test_final_formatter_uses_html_user_names_for_winner_and_tie(self):
        no_username = {
            "user_id": 50,
            "username": None,
            "display_name": 'Zoë <Admin> & "Friends"',
        }
        winner = _format_final({"winners": [no_username], "winning_balance": 100})
        tie = _format_final(
            {
                "winners": [no_username, {"user_id": 51, "username": "alice&bob", "display_name": "Alice"}],
                "winning_balance": 100,
            }
        )

        self.assertIn("<b>Il gioco è terminato!</b> Vince", winner)
        self.assertIn(
            '<a href="tg://user?id=50">Zoë &lt;Admin&gt; &amp; &quot;Friends&quot;</a>',
            winner,
        )
        self.assertIn("Pareggio:", tie)
        self.assertIn("@alice&amp;bob", tie)
        self.assertEqual(tie.count("Nessun partecipante."), 6)

    def test_final_formatter_shows_activity_rankings_with_escaped_names_and_empty_sections(self):
        result = {
            "winners": [{
                "user_id": 50,
                "username": None,
                "display_name": 'Zoë <Admin> & "Friends"',
            }],
            "winning_balance": 100,
            "activity_rankings": {
                "sisal_plays": [{
                    "user_id": 50,
                    "username": None,
                    "display_name": 'Zoë <Admin> & "Friends"',
                    "plays": 4,
                    "coins": 12,
                }],
            },
        }

        text = _format_final(result)

        self.assertIn("4 giocate — 12 ArioCoin puntati", text)
        self.assertEqual(text.count("Nessun partecipante."), 5)
        self.assertEqual(text.count("Zoë &lt;Admin&gt; &amp; &quot;Friends&quot;"), 2)
        for title in (
            "Più giocate a /sisal",
            "Più ArioCoin giocati a /sisal",
            "Più vittorie cercando di rubare con /ruba",
            "Più sconfitte cercando di rubare con /ruba",
            "Più disfatte cercando di rubare con /ruba",
            "Più munifici con /invia",
        ):
            self.assertIn(title, text)


class BotStartCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = GameStore(Path(self.tempdir.name) / "game.sqlite3", game_year=2026)
        self.chat = SimpleNamespace(type="supergroup", id=-600)
        self.actor = SimpleNamespace(id=60)
        self.message = SimpleNamespace(
            date=datetime(2026, 11, 12, 12, 0, tzinfo=ROME),
            message_id=1,
            reply_text=AsyncMock(),
            sender_chat=None,
            is_automatic_forward=False,
        )
        self.actor.username = "alice"
        self.actor.first_name = "Alice"
        self.actor.last_name = None
        self.update = SimpleNamespace(
            update_id=6001,
            effective_chat=self.chat,
            effective_user=self.actor,
            effective_message=self.message,
        )

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    def make_context(self, administrators):
        bot = SimpleNamespace(get_chat_administrators=AsyncMock(return_value=administrators))
        return SimpleNamespace(
            bot=bot,
            application=SimpleNamespace(bot_data={"game_store": self.store}),
        )

    @staticmethod
    def make_admin(user_id, status="administrator"):
        return SimpleNamespace(user=SimpleNamespace(id=user_id), status=status)

    async def test_non_admin_cannot_start_game(self):
        context = self.make_context([self.make_admin(61)])
        await start_command(self.update, context)

        context.bot.get_chat_administrators.assert_awaited_once_with(-600)
        self.assertFalse(self.store.is_group_started(-600))
        self.assertIn("Solo i master", self.message.reply_text.await_args.args[0])

    async def test_admin_starts_game_and_repeat_does_not_reset_it(self):
        context = self.make_context([self.make_admin(60)])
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
        context = self.make_context([self.make_admin(61)])
        self.message.sender_chat = self.chat
        self.update.effective_user = None

        await start_command(self.update, context)

        context.bot.get_chat_administrators.assert_not_awaited()
        self.assertTrue(self.store.is_group_started(-600))
        self.assertIn("Il gioco è iniziato", self.message.reply_text.await_args.args[0])

    async def test_anonymous_group_admin_can_start_with_effective_user(self):
        context = self.make_context([self.make_admin(61)])
        self.message.sender_chat = self.chat

        await start_command(self.update, context)

        context.bot.get_chat_administrators.assert_not_awaited()
        self.assertTrue(self.store.is_group_started(-600))

    async def test_automatic_forward_from_group_sender_chat_cannot_start(self):
        context = self.make_context([self.make_admin(60)])
        self.message.sender_chat = self.chat
        self.message.is_automatic_forward = True

        await start_command(self.update, context)

        context.bot.get_chat_administrators.assert_not_awaited()
        self.assertFalse(self.store.is_group_started(-600))

    async def test_message_sent_as_another_chat_cannot_start(self):
        context = self.make_context([self.make_admin(60)])
        self.message.sender_chat = SimpleNamespace(id=-700)

        await start_command(self.update, context)

        context.bot.get_chat_administrators.assert_not_awaited()
        self.assertFalse(self.store.is_group_started(-600))

    async def test_group_creator_can_start_game(self):
        context = self.make_context([self.make_admin(60, "creator")])

        await start_command(self.update, context)

        self.assertTrue(self.store.is_group_started(-600))

    async def test_telegram_error_while_checking_admin_denies_start(self):
        context = self.make_context([])
        context.bot.get_chat_administrators.side_effect = TelegramError("unavailable")

        with patch("ariobot.bot.LOGGER.warning") as logger_warning:
            await start_command(self.update, context)

        context.bot.get_chat_administrators.assert_awaited_once_with(-600)
        self.assertFalse(self.store.is_group_started(-600))
        self.assertEqual(self.message.reply_text.await_count, 1)
        self.assertIn("chi cazzo sei", self.message.reply_text.await_args.args[0])
        self.assertIn("unavailable", str(logger_warning.call_args.args))

    async def test_sisal_toggle_commands_are_admin_only_and_group_scoped(self):
        context = self.make_context([self.make_admin(61)])
        await start_sisal_command(self.update, context)

        context.bot.get_chat_administrators.assert_awaited_once_with(-600)
        self.assertFalse(self.store.is_sisal_enabled(-600))
        self.assertIn("Solo i master", self.message.reply_text.await_args.args[0])

        context = self.make_context([self.make_admin(60)])
        self.message.reply_text.reset_mock()
        await start_sisal_command(self.update, context)
        self.assertTrue(self.store.is_sisal_enabled(-600))
        self.assertIn("Sisal attivato", self.message.reply_text.await_args.args[0])

        self.message.reply_text.reset_mock()
        await stop_sisal_command(self.update, context)
        self.assertFalse(self.store.is_sisal_enabled(-600))
        self.assertIn("basta Sisal per voi", self.message.reply_text.await_args.args[0])

    async def test_anonymous_group_admin_can_toggle_sisal(self):
        context = self.make_context([self.make_admin(61)])
        self.message.sender_chat = self.chat
        self.update.effective_user = None

        await start_sisal_command(self.update, context)

        context.bot.get_chat_administrators.assert_not_awaited()
        self.assertTrue(self.store.is_sisal_enabled(-600))
        self.assertIn("Sisal attivato", self.message.reply_text.await_args.args[0])

    async def test_sisal_first_bet_registers_user_and_duplicate_update_does_not_repeat(self):
        self.store.start_game(-600, self.message.date)
        self.store.set_sisal_enabled(-600, True, self.message.date)
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"game_store": self.store}),
            args=["1"],
        )
        with patch("ariobot.game.random.sample", return_value=[1, 10, 11, 12, 13, 14]) as draw:
            await sisal_command(self.update, context)
            balance_after_bet = self.store.user(-600, 60)["balance"]
            self.message.reply_text.reset_mock()
            await sisal_command(self.update, context)

        draw.assert_called_once_with(range(1, 51), 6)
        self.assertEqual(balance_after_bet, 52)
        self.assertEqual(self.store.user(-600, 60)["balance"], balance_after_bet)
        self.assertIn("risultato già registrato", self.message.reply_text.await_args.args[0])
        self.assertIn("Numeri estratti: 1, 10, 11, 12, 13, 14", self.message.reply_text.await_args.args[0])

    async def test_sisal_without_numbers_uses_random_numbers_for_one_coin(self):
        self.store.start_game(-600, self.message.date)
        self.store.set_sisal_enabled(-600, True, self.message.date)
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"game_store": self.store}),
            args=[],
        )
        with (
            patch("ariobot.game.random.randint", return_value=2) as choose_count,
            patch(
                "ariobot.game.random.sample",
                side_effect=[[3, 7], [3, 20, 21, 22, 23, 24]],
            ) as choose_numbers,
        ):
            await sisal_command(self.update, context)

        choose_count.assert_called_once_with(1, 5)
        self.assertEqual(choose_numbers.call_count, 2)
        self.assertIn("Numeri giocati: 3, 7", self.message.reply_text.await_args.args[0])
        self.assertIn("Puntata: 1 ArioCoin", self.message.reply_text.await_args.args[0])
        self.assertEqual(self.store.user(-600, 60)["balance"], 52)

    async def test_sisal_command_rejects_duplicate_or_out_of_range_numbers(self):
        self.store.start_game(-600, self.message.date)
        self.store.set_sisal_enabled(-600, True, self.message.date)
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"game_store": self.store}),
            args=["1", "1"],
        )

        with patch("ariobot.game.random.sample") as draw:
            await sisal_command(self.update, context)

        draw.assert_not_called()
        self.assertIsNone(self.store.user(-600, 60))
        self.assertIn("numeri diversi", self.message.reply_text.await_args.args[0])

    async def test_sisal_command_reports_a_closed_day_without_drawing(self):
        self.store.start_game(-600, self.message.date)
        self.store.set_sisal_enabled(-600, True, self.message.date)
        self.store.record_message(-600, self.message.message_id, 60, "alice", "Alice", self.message.date)
        self.store.close_day(-600, self.message.date.date())
        context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"game_store": self.store}),
            args=["1"],
        )

        with patch("ariobot.game.random.sample") as draw:
            await sisal_command(self.update, context)

        draw.assert_not_called()
        self.assertEqual(self.store.user(-600, 60)["balance"], 50)
        self.assertIn("giornata Sisal è già chiusa", self.message.reply_text.await_args.args[0])

    async def test_application_registers_all_sisal_commands(self):
        application = build_application("123:TEST_TOKEN", self.store)
        commands = {
            command
            for handlers in application.handlers.values()
            for handler in handlers
            if isinstance(handler, CommandHandler)
            for command in handler.commands
        }

        self.assertTrue({"startsisal", "stopsisal", "sisal"}.issubset(commands))

    async def test_hint_and_leaderboard_require_a_started_game(self):
        context = self.make_context([])
        await hint_command(self.update, context)
        self.assertIn("Riesci a tenerlo nelle mutande", self.message.reply_text.await_args.args[0])

        self.message.reply_text.reset_mock()
        await leaderboard_command(self.update, context)
        self.assertIn("Riesci a tenerlo nelle mutande", self.message.reply_text.await_args.args[0])


class BotTransferCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = GameStore(Path(self.tempdir.name) / "game.sqlite3", game_year=2026)
        self.now = datetime(2026, 11, 12, 12, 0, tzinfo=ROME)
        self.store.start_game(-800, self.now)
        self.store.record_message(-800, 1, 80, "sender", "Sender", self.now)
        self.store.record_message(-800, 2, 90, None, "No Username", self.now)
        self.store.record_message(-800, 3, 91, "recipient", "Recipient", self.now)
        self.chat = SimpleNamespace(type="supergroup", id=-800)
        self.actor = SimpleNamespace(id=80)
        self.message = SimpleNamespace(
            sender_chat=None,
            reply_to_message=None,
            reply_text=AsyncMock(),
        )
        self.update = SimpleNamespace(
            effective_chat=self.chat,
            effective_user=self.actor,
            effective_message=self.message,
            update_id=1234,
        )
        self.context = SimpleNamespace(
            application=SimpleNamespace(bot_data={"game_store": self.store}),
            args=[],
        )

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    async def test_leaderboard_uses_escaped_display_names_without_mentions(self):
        self.store.record_message(
            -800,
            4,
            90,
            "new_username",
            'Zoë <Admin> & "Friends"',
            self.now,
        )

        await leaderboard_command(self.update, self.context)

        text = self.message.reply_text.await_args.args[0]
        self.assertIn("Zoë &lt;Admin&gt; &amp; &quot;Friends&quot;", text)
        self.assertIn("Recipient", text)
        self.assertNotIn("@new_username", text)
        self.assertNotIn("tg://user?id=", text)

    async def test_leaderboard_reports_when_empty(self):
        self.store.start_game(-801, self.now)
        self.update.effective_chat.id = -801

        await leaderboard_command(self.update, self.context)

        self.assertEqual(self.message.reply_text.await_args.args[0], "Non c'è un cazzo da vedere, circolare! Negro!")

    async def test_rob_command_reports_dice_outcome_and_links_names_without_usernames(self):
        self.store.record_message(-800, 4, 80, None, 'Attacker <&>', self.now)
        self.store.record_message(-800, 5, 90, None, 'Defender <&>', self.now)
        self.context.args = ["90", "5"]

        with patch("ariobot.game.random.randint", side_effect=[6, 5, 4, 3, 2, 1]):
            await rob_command(self.update, self.context)

        self.assertEqual(self.store.user(-800, 80)["balance"], 55)
        self.assertEqual(self.store.user(-800, 90)["balance"], 45)
        text = self.message.reply_text.await_args.args[0]
        self.assertIn('<a href="tg://user?id=80">Attacker &lt;&amp;&gt;</a>', text)
        self.assertIn('<a href="tg://user?id=90">Defender &lt;&amp;&gt;</a>', text)
        self.assertIn("6, 5, 4", text)
        self.assertIn("3, 2, 1", text)
        self.assertIn("Vittoria", text)
        self.assertEqual(self.message.reply_text.await_args.kwargs["parse_mode"], "HTML")

    async def test_rob_command_reports_insufficient_attacker_funds_without_rolling(self):
        with self.store._connection:
            self.store._connection.execute(
                "UPDATE users SET balance = 9 WHERE chat_id = -800 AND user_id = 80"
            )
        self.context.args = ["90", "5"]

        with patch("ariobot.game.random.randint") as randint:
            await rob_command(self.update, self.context)

        self.assertIn("Sei troppo povero", self.message.reply_text.await_args.args[0])
        self.assertFalse(randint.called)

    async def test_rob_command_repeats_saved_result_for_duplicate_update(self):
        self.context.args = ["90", "5"]
        with patch("ariobot.game.random.randint", side_effect=[3, 2, 1, 6, 5, 4]):
            await rob_command(self.update, self.context)
        first_message = self.message.reply_text.await_args.args[0]
        first_balances = (self.store.user(-800, 80)["balance"], self.store.user(-800, 90)["balance"])

        self.message.reply_text.reset_mock()
        with patch("ariobot.game.random.randint", side_effect=AssertionError("must not roll again")):
            await rob_command(self.update, self.context)

        self.assertEqual(self.message.reply_text.await_args.args[0], first_message)
        self.assertEqual(
            (self.store.user(-800, 80)["balance"], self.store.user(-800, 90)["balance"]),
            first_balances,
        )

    async def test_rob_command_accepts_username_reply_and_text_mention(self):
        cases = (
            (["recipient", "5"], None, None, 91),
            (["5"], SimpleNamespace(sender_chat=None, from_user=SimpleNamespace(id=90)), None, 90),
            (["No", "Username", "5"], None, "text_mention", 90),
        )
        for args, reply_to, mention, recipient_id in cases:
            with self.subTest(recipient_id=recipient_id, mention=mention):
                self.context.args = args
                self.message.reply_to_message = reply_to
                self.message.entities = []
                self.message.text = "/ruba " + " ".join(args)
                if mention:
                    mention_start = len("/ruba ".encode("utf-16-le")) // 2
                    mention_length = len("No Username".encode("utf-16-le")) // 2
                    self.message.entities = [
                        SimpleNamespace(type="bot_command", offset=0, length=5),
                        SimpleNamespace(
                            type="text_mention",
                            offset=mention_start,
                            length=mention_length,
                            user=SimpleNamespace(id=recipient_id),
                        ),
                    ]
                with patch("ariobot.game.random.randint", side_effect=[6, 5, 2, 5, 4, 3]):
                    await rob_command(self.update, self.context)
                self.assertIn("Patta", self.message.reply_text.await_args.args[0])
                self.update.update_id += 1
                self.message.reply_text.reset_mock()

    async def test_rob_command_is_registered(self):
        application = build_application("123:TEST_TOKEN", self.store)

        handler = next(
            handler
            for group_handlers in application.handlers.values()
            for handler in group_handlers
            if getattr(handler, "commands", None) == {"ruba"}
        )

        self.assertIs(handler.callback, rob_command)

    async def test_transfer_command_uses_numeric_user_id(self):
        self.context.args = ["90", "12"]

        await transfer_command(self.update, self.context)

        self.assertEqual(self.store.user(-800, 80)["balance"], 38)
        self.assertEqual(self.store.user(-800, 90)["balance"], 62)
        self.assertIn("No Username", self.message.reply_text.await_args.args[0])

    async def test_transfer_logs_success_without_logging_display_name_or_message_text(self):
        self.context.args = ["90", "3"]
        self.message.text = "/invia 90 3"

        with self.assertLogs("ariobot.bot", level="INFO") as logs:
            await transfer_command(self.update, self.context)

        output = "\n".join(logs.output)
        self.assertIn("transfer received update_id=1234 chat_id=-800 sender_id=80", output)
        self.assertIn("transfer parsed update_id=1234", output)
        self.assertIn("recipient_source=user_id recipient=90 amount=3", output)
        self.assertIn("transfer completed update_id=1234", output)
        self.assertIn("recipient_id=90 amount=3", output)
        self.assertNotIn("No Username", output)
        self.assertNotIn("/invia 90 3", output)

    async def test_transfer_logs_duplicate_update_without_applying_it_twice(self):
        self.context.args = ["90", "3"]
        await transfer_command(self.update, self.context)

        with self.assertLogs("ariobot.bot", level="INFO") as logs:
            await transfer_command(self.update, self.context)

        self.assertIn("transfer duplicate update_id=1234", "\n".join(logs.output))
        self.assertEqual(self.store.user(-800, 80)["balance"], 47)
        self.assertEqual(self.store.user(-800, 90)["balance"], 53)

    async def test_transfer_logs_recipient_resolution_modes(self):
        cases = (
            ("username", ["@recipient", "1"], None),
            ("reply", ["1"], SimpleNamespace(sender_chat=None, from_user=SimpleNamespace(id=90))),
        )
        for expected_source, args, reply_to in cases:
            with self.subTest(source=expected_source):
                self.context.args = args
                self.message.reply_to_message = reply_to
                with self.assertLogs("ariobot.bot", level="INFO") as logs:
                    await transfer_command(self.update, self.context)
                self.assertIn(f"recipient_source={expected_source}", "\n".join(logs.output))
                self.update.update_id += 1

        self.context.args = ["Zoë", "🌟", "1"]
        self.message.reply_to_message = None
        self.message.text = "/invia Zoë 🌟 1"
        self.message.entities = [
            SimpleNamespace(type="bot_command", offset=0, length=6),
            SimpleNamespace(
                type="text_mention",
                offset=7,
                length=len("Zoë 🌟".encode("utf-16-le")) // 2,
                user=SimpleNamespace(id=90),
            ),
        ]
        with self.assertLogs("ariobot.bot", level="INFO") as logs:
            await transfer_command(self.update, self.context)
        self.assertIn("recipient_source=text_mention recipient=90 amount=1", "\n".join(logs.output))

    async def test_transfer_logs_invalid_input_and_game_rejection(self):
        self.context.args = ["not-an-id", "1"]
        with self.assertLogs("ariobot.bot", level="INFO") as logs:
            await transfer_command(self.update, self.context)
        self.assertIn("reason=invalid_input recipient_source=invalid_target", "\n".join(logs.output))

        self.message.reply_text.reset_mock()
        self.context.args = ["999", "1"]
        self.update.update_id += 1
        with self.assertLogs("ariobot.bot", level="INFO") as logs:
            await transfer_command(self.update, self.context)
        self.assertIn("reason=game_error error_type=UnknownUser", "\n".join(logs.output))

    async def test_transfer_command_uses_user_replied_to_without_username(self):
        self.context.args = ["5"]
        self.message.reply_to_message = SimpleNamespace(
            sender_chat=None,
            from_user=SimpleNamespace(id=90),
        )

        await transfer_command(self.update, self.context)

        self.assertEqual(self.store.user(-800, 80)["balance"], 45)
        self.assertEqual(self.store.user(-800, 90)["balance"], 55)

    async def test_transfer_command_accepts_username_with_or_without_at_sign(self):
        for username in ("@Recipient", "recipient"):
            with self.subTest(username=username):
                self.context.args = [username, "5"]
                self.message.text = f"/invia {username} 5"

                await transfer_command(self.update, self.context)
                self.update.update_id += 1

        self.assertEqual(self.store.user(-800, 80)["balance"], 40)
        self.assertEqual(self.store.user(-800, 91)["balance"], 60)

    async def test_transfer_command_accepts_text_mention_with_unicode_display_name(self):
        self.context.args = ["Zoë", "🌟", "5"]
        self.message.text = "/invia Zoë 🌟 5"
        self.message.entities = [
            SimpleNamespace(type="bot_command", offset=0, length=6),
            SimpleNamespace(
                type="text_mention",
                offset=7,
                length=len("Zoë 🌟".encode("utf-16-le")) // 2,
                user=SimpleNamespace(id=90),
            ),
        ]

        await transfer_command(self.update, self.context)

        self.assertEqual(self.store.user(-800, 80)["balance"], 45)
        self.assertEqual(self.store.user(-800, 90)["balance"], 55)

    async def test_transfer_command_rejects_unlinked_name_and_unknown_username(self):
        self.context.args = ["Some", "Name", "1"]
        self.message.text = "/invia Some Name 1"

        await transfer_command(self.update, self.context)

        self.assertEqual(self.store.user(-800, 80)["balance"], 50)
        self.message.reply_text.reset_mock()
        self.context.args = ["@missing", "1"]
        self.message.text = "/invia @missing 1"

        await transfer_command(self.update, self.context)

        self.assertEqual(self.store.user(-800, 80)["balance"], 50)
        self.assertEqual(self.store.user(-800, 90)["balance"], 50)

    async def test_transfer_command_rejects_malformed_and_out_of_range_numbers(self):
        for args in (
            ["not-an-id", "1"],
            ["90", "1.5"],
            ["0", "1"],
            ["90", "0"],
            ["9223372036854775808", "1"],
            ["90", "9223372036854775808"],
        ):
            with self.subTest(args=args):
                self.context.args = args
                self.message.reply_text.reset_mock()

                await transfer_command(self.update, self.context)

                self.assertEqual(self.store.user(-800, 80)["balance"], 50)
                self.assertEqual(self.store.user(-800, 90)["balance"], 50)
                self.assertEqual(self.message.reply_text.await_count, 1)

    async def test_transfer_command_rejects_messages_sent_as_chats(self):
        self.context.args = ["90", "1"]
        self.message.sender_chat = SimpleNamespace(id=-800)
        with self.assertLogs("ariobot.bot", level="INFO") as logs:
            await transfer_command(self.update, self.context)
        self.assertIn("reason=sender_is_chat sender_chat_id=-800", "\n".join(logs.output))
        self.assertEqual(self.store.user(-800, 80)["balance"], 50)
        self.assertEqual(self.store.user(-800, 90)["balance"], 50)

        self.message.reply_text.reset_mock()
        self.message.sender_chat = None
        self.context.args = ["1"]
        self.message.reply_to_message = SimpleNamespace(
            sender_chat=SimpleNamespace(id=-800),
            from_user=SimpleNamespace(id=90),
        )
        await transfer_command(self.update, self.context)
        self.assertEqual(self.store.user(-800, 80)["balance"], 50)
        self.assertEqual(self.store.user(-800, 90)["balance"], 50)

    async def test_leaderboard_shows_display_names_without_tagging_users(self):
        await leaderboard_command(self.update, self.context)

        text = self.message.reply_text.await_args.args[0]
        self.assertEqual(self.message.reply_text.await_args.kwargs["parse_mode"], "HTML")
        self.assertIn("Sender", text)
        self.assertIn("No Username", text)
        self.assertIn("Recipient", text)
        self.assertNotIn("@sender", text)
        self.assertNotIn("@recipient", text)
        self.assertNotIn("tg://user?id=", text)
        self.assertNotIn("(ID:", text)
        self.assertLess(text.index("No Username"), text.index("Recipient"))

class BotReactionUpdateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = GameStore(Path(self.tempdir.name) / "game.sqlite3", game_year=2026)
        self.now = datetime(2026, 11, 12, 12, 0, tzinfo=ROME)
        self.store.start_game(-700, self.now)
        self.store.record_message(-700, 1, 70, "eve", "Eve", self.now)
        self.secret = self.store.get_daily_reaction(-700, self.now.date())
        self.send_message = AsyncMock()
        self.context = SimpleNamespace(
            application=SimpleNamespace(
                bot_data={"game_store": self.store},
                bot=SimpleNamespace(send_message=self.send_message),
            )
        )

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    async def test_capture_ignores_chat_sender_with_or_without_apparent_user_but_accepts_real_user(self):
        anonymous_user = SimpleNamespace(
            id=1087968824,
            username=None,
            first_name="Anonymous",
            last_name=None,
        )
        for index, user in enumerate((None, anonymous_user), start=2):
            message = SimpleNamespace(
                sender_chat=SimpleNamespace(id=-700),
                message_id=index,
                date=self.now,
            )
            update = SimpleNamespace(
                effective_message=message,
                effective_user=user,
                effective_chat=SimpleNamespace(type="supergroup", id=-700),
            )
            await capture_message(update, self.context)

        self.assertIsNone(self.store.user(-700, 1087968824))
        self.assertIsNone(self.store.user(-700, 72))

        update = SimpleNamespace(
            effective_message=SimpleNamespace(
                sender_chat=None,
                message_id=4,
                date=self.now,
            ),
            effective_user=SimpleNamespace(
                id=72, username="realuser", first_name="Real", last_name=None
            ),
            effective_chat=SimpleNamespace(type="supergroup", id=-700),
        )
        await capture_message(update, self.context)

        self.assertEqual(self.store.user(-700, 72)["balance"], 50)
        self.assertIsNotNone(
            self.store._connection.execute(
                "SELECT 1 FROM messages WHERE chat_id = -700 AND message_id = 4"
            ).fetchone()
        )

    async def test_anonymous_reaction_on_real_message_still_scores_and_chat_message_does_not(self):
        await capture_message(
            SimpleNamespace(
                effective_message=SimpleNamespace(
                    sender_chat=SimpleNamespace(id=-700),
                    message_id=2,
                    date=self.now,
                ),
                effective_user=SimpleNamespace(
                    id=1087968824,
                    username=None,
                    first_name="Anonymous",
                    last_name=None,
                ),
                effective_chat=SimpleNamespace(type="supergroup", id=-700),
            ),
            self.context,
        )

        real_message_update = SimpleNamespace(
            update_id=201,
            message_reaction=SimpleNamespace(
                chat=SimpleNamespace(type="supergroup", id=-700),
                date=self.now,
                message_id=1,
                user=None,
                actor_chat=SimpleNamespace(id=-700),
                old_reaction=[],
                new_reaction=[SimpleNamespace(emoji=self.secret)],
            ),
        )
        await reaction_update(real_message_update, self.context)

        chat_message_update = SimpleNamespace(
            update_id=202,
            message_reaction=SimpleNamespace(
                chat=SimpleNamespace(type="supergroup", id=-700),
                date=self.now,
                message_id=2,
                user=SimpleNamespace(id=71),
                actor_chat=None,
                old_reaction=[],
                new_reaction=[SimpleNamespace(emoji=self.secret)],
            ),
        )
        await reaction_update(chat_message_update, self.context)

        self.assertEqual(self.store.user(-700, 70)["balance"], 60)
        self.assertIsNone(self.store.user(-700, 1087968824))
        self.assertEqual(
            self.store._connection.execute(
                "SELECT COUNT(*) FROM transactions WHERE chat_id = -700 AND kind = 'reaction'"
            ).fetchone()[0],
            1,
        )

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
        self.assertEqual(self.store.user(-700, 70)["balance"], 60)

        update.update_id = 102
        update.message_reaction.old_reaction = [SimpleNamespace(emoji=self.secret)]
        update.message_reaction.new_reaction = []
        await reaction_update(update, self.context)

        self.assertEqual(self.store.user(-700, 70)["balance"], 50)
        txs = self.store._connection.execute(
            "SELECT amount FROM transactions WHERE chat_id = -700 AND kind = 'reaction'"
        ).fetchall()
        self.assertEqual([row["amount"] for row in txs], [10, -10])

    async def test_self_reaction_warns_once_and_does_not_score_username(self):
        update = SimpleNamespace(
            update_id=301,
            message_reaction=SimpleNamespace(
                chat=SimpleNamespace(type="supergroup", id=-700),
                date=self.now,
                message_id=1,
                user=SimpleNamespace(
                    id=70, username="eve", first_name="Eve", last_name=None
                ),
                actor_chat=None,
                old_reaction=[],
                new_reaction=[SimpleNamespace(emoji=self.secret)],
            ),
        )

        await reaction_update(update, self.context)
        await reaction_update(update, self.context)

        self.assertEqual(self.send_message.await_count, 1)
        self.assertEqual(self.send_message.await_args.args[0], -700)
        self.assertIn("@eve", self.send_message.await_args.args[1])
        self.assertIn("pompini", self.send_message.await_args.args[1])
        self.assertEqual(self.store.user(-700, 70)["balance"], 50)
        self.assertEqual(
            self.store._connection.execute(
                "SELECT COUNT(*) FROM transactions WHERE chat_id = -700 AND kind = 'reaction'"
            ).fetchone()[0],
            0,
        )

    async def test_self_reaction_warning_uses_display_name_without_username(self):
        self.store.record_message(-700, 2, 70, None, "Eve Example", self.now)
        update = SimpleNamespace(
            update_id=302,
            message_reaction=SimpleNamespace(
                chat=SimpleNamespace(type="supergroup", id=-700),
                date=self.now,
                message_id=2,
                user=SimpleNamespace(
                    id=70,
                    username=None,
                    first_name="Zoë <Admin>",
                    last_name='& "Friends"',
                ),
                actor_chat=None,
                old_reaction=[],
                new_reaction=[SimpleNamespace(emoji=self.secret)],
            ),
        )

        await reaction_update(update, self.context)

        self.assertEqual(self.send_message.await_count, 1)
        self.assertIn(
            '<a href="tg://user?id=70">Zoë &lt;Admin&gt; &amp; &quot;Friends&quot;</a>',
            self.send_message.await_args.args[1],
        )
        self.assertEqual(self.send_message.await_args.kwargs["parse_mode"], "HTML")
        self.assertEqual(self.store.user(-700, 70)["balance"], 50)

    async def test_non_self_or_non_daily_reaction_does_not_warn(self):
        other_user_update = SimpleNamespace(
            update_id=303,
            message_reaction=SimpleNamespace(
                chat=SimpleNamespace(type="supergroup", id=-700),
                date=self.now,
                message_id=1,
                user=SimpleNamespace(
                    id=71, username="other", first_name="Other", last_name=None
                ),
                actor_chat=None,
                old_reaction=[],
                new_reaction=[SimpleNamespace(emoji=self.secret)],
            ),
        )
        other_reaction = next(item[0] for item in self.store.reactions if item[0] != self.secret)
        self_reaction_update = SimpleNamespace(
            update_id=304,
            message_reaction=SimpleNamespace(
                chat=SimpleNamespace(type="supergroup", id=-700),
                date=self.now,
                message_id=1,
                user=SimpleNamespace(
                    id=70, username="eve", first_name="Eve", last_name=None
                ),
                actor_chat=None,
                old_reaction=[],
                new_reaction=[SimpleNamespace(emoji=other_reaction)],
            ),
        )

        await reaction_update(other_user_update, self.context)
        await reaction_update(self_reaction_update, self.context)

        self.assertEqual(self.send_message.await_count, 0)
        self.assertEqual(self.store.user(-700, 70)["balance"], 60)


class BotCamussoCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.reply_text = AsyncMock()
        self.update = SimpleNamespace(
            effective_message=SimpleNamespace(reply_text=self.reply_text),
            effective_chat=SimpleNamespace(type="supergroup"),
        )

    async def test_camusso_generates_a_reply_in_groups_before_game_start(self):
        with patch(
            "ariobot.bot._generate_polygen_reply",
            return_value="Una frase di Camusso.",
        ) as generate_reply:
            for chat_type in ("group", "supergroup"):
                self.update.effective_chat = SimpleNamespace(type=chat_type)
                await camusso_command(self.update, SimpleNamespace())

        self.assertEqual(generate_reply.call_count, 2)
        grammar_path = generate_reply.call_args.args[0]
        self.assertEqual(grammar_path.name, "camusso.grm")
        self.assertEqual(self.reply_text.await_count, 2)
        self.assertTrue(all(
            call.args == ("Una frase di Camusso.",)
            for call in self.reply_text.await_args_list
        ))

    async def test_camusso_ignores_private_and_missing_chats(self):
        with patch("ariobot.bot._generate_polygen_reply") as generate_reply:
            for chat in (SimpleNamespace(type="private"), None):
                self.update.effective_chat = chat
                await camusso_command(self.update, SimpleNamespace())

        generate_reply.assert_not_called()
        self.reply_text.assert_not_awaited()

    async def test_polygen_failure_sends_fallback_reply(self):
        self.update.effective_chat = SimpleNamespace(type="group")
        with patch(
            "ariobot.bot._generate_polygen_reply",
            side_effect=OSError("PolyGen non disponibile"),
        ) as generate_reply:
            with self.assertLogs("ariobot.bot", level="ERROR"):
                await camusso_command(self.update, SimpleNamespace())

        generate_reply.assert_called_once()
        self.reply_text.assert_awaited_once_with(
            "Datti una calmata, negro. Al momento sono più stupido di Emma, e ho detto tutto!"
        )


class BotStickerResponseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = GameStore(Path(self.tempdir.name) / "game.sqlite3", game_year=2026)
        self.application = build_application("123:TEST_TOKEN", self.store)

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    async def test_prliator_club_speech_bubble_sticker_gets_a_reply_in_groups(self):
        with patch(
            "ariobot.bot._generate_polygen_reply",
            create=True,
            return_value="Una risposta generata da PolyGen.\nUn'altra riga del monologo.",
        ) as generate_reply:
            for chat_type in ("group", "supergroup"):
                reply_text = AsyncMock()
                update = SimpleNamespace(
                    effective_message=SimpleNamespace(
                        sticker=SimpleNamespace(set_name="PrliatorClub", emoji="💬"),
                        reply_text=reply_text,
                    ),
                    effective_chat=SimpleNamespace(type=chat_type),
                )

                await sticker_response(update, SimpleNamespace())

                reply_text.assert_awaited_once_with(
                    "Una risposta generata da PolyGen.\nUn'altra riga del monologo."
                )

        self.assertEqual(generate_reply.call_count, 2)

    async def test_prliator_club_water_droplets_sticker_uses_albert_corey_grammar(self):
        with patch(
            "ariobot.bot._generate_polygen_reply",
            create=True,
            return_value="Una risposta di Albert Corey.",
        ) as generate_reply:
            for chat_type in ("group", "supergroup"):
                reply_text = AsyncMock()
                update = SimpleNamespace(
                    effective_message=SimpleNamespace(
                        sticker=SimpleNamespace(set_name="PrliatorClub", emoji="💦"),
                        reply_text=reply_text,
                    ),
                    effective_chat=SimpleNamespace(type=chat_type),
                )

                await sticker_response(update, SimpleNamespace())

                reply_text.assert_awaited_once_with("Una risposta di Albert Corey.")

        self.assertEqual(generate_reply.call_count, 2)
        self.assertTrue(all(
            call.args[0].name == "albertcorey.grm"
            for call in generate_reply.call_args_list
        ))

    async def test_prliator_club_ninja_sticker_gets_a_camusso_reply_in_groups(self):
        with patch(
            "ariobot.bot._generate_polygen_reply",
            create=True,
            return_value="Una risposta di Camusso.",
        ) as generate_reply:
            for chat_type in ("group", "supergroup"):
                reply_text = AsyncMock()
                update = SimpleNamespace(
                    effective_message=SimpleNamespace(
                        sticker=SimpleNamespace(set_name="PrliatorClub", emoji="🥷"),
                        reply_text=reply_text,
                    ),
                    effective_chat=SimpleNamespace(type=chat_type),
                )

                await sticker_response(update, SimpleNamespace())

                reply_text.assert_awaited_once_with("Una risposta di Camusso.")

        self.assertEqual(generate_reply.call_count, 2)
        self.assertTrue(all(
            call.args[0].name == "camusso.grm"
            for call in generate_reply.call_args_list
        ))

    async def test_polygen_failure_sends_fallback_reply(self):
        with patch(
            "ariobot.bot._generate_polygen_reply",
            create=True,
            side_effect=OSError("PolyGen non disponibile"),
        ) as generate_reply:
            for emoji in ("💬", "💦", "🥷"):
                reply_text = AsyncMock()
                update = SimpleNamespace(
                    effective_message=SimpleNamespace(
                        sticker=SimpleNamespace(set_name="PrliatorClub", emoji=emoji),
                        reply_text=reply_text,
                    ),
                    effective_chat=SimpleNamespace(type="group"),
                )
                with self.assertLogs("ariobot.bot", level="ERROR"):
                    await sticker_response(update, SimpleNamespace())
                reply_text.assert_awaited_once_with(
                    "Datti una calmata, negro. Al momento sono più stupido di Emma, e ho detto tutto!"
                )

        self.assertEqual(generate_reply.call_count, 3)
        self.assertEqual(
            [call.args[0].name if call.args else None for call in generate_reply.call_args_list],
            [None, "albertcorey.grm", "camusso.grm"],
        )

    async def test_other_stickers_and_private_messages_are_ignored(self):
        cases = (
            ("group", SimpleNamespace(set_name="OtherSet", emoji="💬")),
            ("group", SimpleNamespace(set_name="OtherSet", emoji="🥷")),
            ("group", SimpleNamespace(set_name="PrliatorClub", emoji="❤️")),
            ("group", SimpleNamespace()),
            ("group", None),
            ("private", SimpleNamespace(set_name="PrliatorClub", emoji="💬")),
            ("private", SimpleNamespace(set_name="PrliatorClub", emoji="💦")),
            ("private", SimpleNamespace(set_name="PrliatorClub", emoji="🥷")),
        )
        with patch(
            "ariobot.bot._generate_polygen_reply", create=True
        ) as generate_reply:
            for chat_type, sticker in cases:
                reply_text = AsyncMock()
                update = SimpleNamespace(
                    effective_message=SimpleNamespace(
                        sticker=sticker,
                        reply_text=reply_text,
                    ),
                    effective_chat=SimpleNamespace(type=chat_type),
                )

                await sticker_response(update, SimpleNamespace())

                reply_text.assert_not_awaited()

        generate_reply.assert_not_called()

    def test_handler_only_matches_new_messages_not_edits(self):
        handler = next(
            handler
            for group_handlers in self.application.handlers.values()
            for handler in group_handlers
            if handler.callback is sticker_response
        )
        message = {
            "message_id": 1,
            "date": 1_700_000_000,
            "chat": {"id": -10012345, "type": "supergroup"},
            "sticker": {
                "file_id": "file-id",
                "file_unique_id": "unique-id",
                "width": 512,
                "height": 512,
                "is_animated": False,
                "is_video": False,
                "type": "regular",
                "emoji": "💬",
                "set_name": "PrliatorClub",
            },
        }
        new_update = Update.de_json(
            {"update_id": 1, "message": message}, self.application.bot
        )
        edited_update = Update.de_json(
            {"update_id": 2, "edited_message": message}, self.application.bot
        )

        self.assertTrue(handler.check_update(new_update))
        self.assertFalse(handler.check_update(edited_update))

    def test_sticker_handler_is_separate_from_game_message_registration(self):
        handlers = self.application.handlers
        callbacks_by_group = {
            group: [handler.callback for handler in group_handlers]
            for group, group_handlers in handlers.items()
        }

        self.assertIn(sticker_response, callbacks_by_group[0])
        self.assertIn(capture_message, callbacks_by_group[1])


if __name__ == "__main__":
    unittest.main()
