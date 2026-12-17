import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from telegram import Message, ReplyParameters
from telegram.error import BadRequest, NetworkError
from telegram.ext import ExtBot

from ariobot.bot import build_application
from ariobot.game import GameStore
from ariobot.outbox import PersistentOutboxBot


class PersistentOutboxBotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.database = Path(self.tempdir.name) / "game.sqlite3"
        self.store = GameStore(self.database, game_year=2026)
        self.bot = PersistentOutboxBot("123:TEST_TOKEN", self.store)

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    async def test_successful_send_is_removed_only_after_telegram_confirms(self):
        async def send_and_check_queue(*args, **kwargs):
            messages = self.store.list_pending_outbound_messages()
            self.assertEqual(len(messages), 1)
            self.assertEqual(messages[0]["text"], "classifica")
            return "sent"

        with patch.object(ExtBot, "send_message", new=AsyncMock(side_effect=send_and_check_queue)):
            result = await self.bot.send_message(
                -100,
                "classifica",
                parse_mode="HTML",
                reply_parameters=ReplyParameters(message_id=42),
            )

        self.assertEqual(result, "sent")
        self.assertEqual(self.store.list_pending_outbound_messages(), [])

    async def test_reply_text_preserves_the_original_message_reference(self):
        message = Message.de_json(
            {
                "message_id": 42,
                "date": 1797441600,
                "chat": {"id": -100, "type": "supergroup"},
                "text": "/classifica",
            },
            self.bot,
        )
        send_message = AsyncMock(return_value="delivered")

        with patch.object(ExtBot, "send_message", new=send_message):
            await message.reply_text("Classifica", parse_mode="HTML")

        reply_parameters = send_message.await_args.kwargs["reply_parameters"]
        self.assertIsInstance(reply_parameters, ReplyParameters)
        self.assertEqual(reply_parameters.message_id, 42)
        self.assertEqual(send_message.await_args.kwargs["parse_mode"], "HTML")

    async def test_network_error_is_persisted_and_retried_after_store_reopens(self):
        with patch.object(
            ExtBot, "send_message", new=AsyncMock(side_effect=NetworkError("offline"))
        ):
            result = await self.bot.send_message(
                -100,
                "risposta",
                parse_mode="HTML",
                reply_parameters=ReplyParameters(message_id=42),
            )

        self.assertIsNone(result)
        pending = self.store.list_pending_outbound_messages()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["chat_id"], -100)

        self.store.close()
        self.store = GameStore(self.database, game_year=2026)
        self.bot = PersistentOutboxBot("123:TEST_TOKEN", self.store)
        send_message = AsyncMock(return_value="delivered")
        with patch.object(ExtBot, "send_message", new=send_message):
            await self.bot.flush_pending(include_delayed=True)

        self.assertEqual(self.store.list_pending_outbound_messages(), [])
        self.assertEqual(send_message.await_args.args, ())
        self.assertEqual(send_message.await_args.kwargs["chat_id"], -100)
        self.assertEqual(send_message.await_args.kwargs["text"], "risposta")
        self.assertEqual(send_message.await_args.kwargs["parse_mode"], "HTML")
        reply_parameters = send_message.await_args.kwargs["reply_parameters"]
        self.assertIsInstance(reply_parameters, ReplyParameters)
        self.assertEqual(reply_parameters.message_id, 42)

    async def test_permanent_error_is_retained_and_does_not_block_next_message(self):
        send_message = AsyncMock(
            side_effect=[BadRequest("chat not found"), "next delivered"]
        )
        with patch.object(ExtBot, "send_message", new=send_message):
            await self.bot.send_message(-100, "permanente")
            result = await self.bot.send_message(-100, "successivo")

        self.assertEqual(result, "next delivered")
        failed = self.store.list_failed_outbound_messages()
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["text"], "permanente")
        self.assertIn("chat not found", failed[0]["last_error"])
        self.assertEqual(self.store.list_pending_outbound_messages(), [])

    async def test_concurrent_sends_are_serialized(self):
        active = 0
        maximum_active = 0
        sent = []

        async def send(*args, **kwargs):
            nonlocal active, maximum_active
            active += 1
            maximum_active = max(maximum_active, active)
            sent.append(kwargs["text"])
            await asyncio.sleep(0.01)
            active -= 1
            return kwargs["text"]

        with patch.object(ExtBot, "send_message", new=AsyncMock(side_effect=send)):
            results = await asyncio.gather(
                *(self.bot.send_message(-100, str(number)) for number in range(3))
            )

        self.assertEqual(results, ["0", "1", "2"])
        self.assertEqual(maximum_active, 1)
        self.assertEqual(sent, ["0", "1", "2"])

    def test_application_uses_persistent_bot_and_schedules_retries(self):
        application = build_application("123:TEST_TOKEN", self.store)

        self.assertIsInstance(application.bot, PersistentOutboxBot)
        self.assertIs(application.bot._outbox_store, self.store)
        job_names = {job.name for job in application.job_queue.jobs()}
        self.assertIn("outbound-message-retry", job_names)


if __name__ == "__main__":
    unittest.main()