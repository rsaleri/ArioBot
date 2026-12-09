import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from ariobot.bot import _recover_missed_days, midnight_job
from ariobot.game import GameStore


ROME = ZoneInfo("Europe/Rome")


class BotSeasonEndTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = GameStore(Path(self.tempdir.name) / "game.sqlite3", game_year=2026)
        last_moment = datetime(2026, 12, 24, 23, 59, 59, tzinfo=ROME)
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

        self.assertEqual(self.send_message.await_count, 1)
        self.assertIn("2026-12-23", self.send_message.await_args.args[1])
        self.assertIsNone(
            self.store._connection.execute(
                "SELECT 1 FROM final_results WHERE chat_id = -500"
            ).fetchone()
        )

    async def test_recovery_closes_last_day_and_announces_after_december_24(self):
        with patch("ariobot.bot.datetime") as mocked_datetime:
            mocked_datetime.now.return_value = datetime(2026, 12, 25, 0, 0, tzinfo=ROME)
            await _recover_missed_days(self.application, self.store)

        self.assertEqual(self.send_message.await_count, 2)
        messages = [call.args[1] for call in self.send_message.await_args_list]
        self.assertIn("2026-12-24", messages[0])
        self.assertIn("Il gioco è terminato", messages[1])

    async def test_recovery_on_december_24_does_not_announce_final_result(self):
        with patch("ariobot.bot.datetime") as mocked_datetime:
            mocked_datetime.now.return_value = datetime(2026, 12, 24, 0, 0, tzinfo=ROME)
            await _recover_missed_days(self.application, self.store)

        messages = [call.args[1] for call in self.send_message.await_args_list]
        self.assertTrue(all("Il gioco è terminato" not in message for message in messages))
        self.assertIsNone(
            self.store._connection.execute(
                "SELECT 1 FROM final_results WHERE chat_id = -500"
            ).fetchone()
        )


if __name__ == "__main__":
    unittest.main()
