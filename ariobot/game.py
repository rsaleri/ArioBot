"""SQLite-backed game rules and accounting for the ArioBot Telegram game."""

from __future__ import annotations

import json
import logging
import random
import sqlite3
import threading
import time
import uuid
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo


LOGGER = logging.getLogger(__name__)
_SQLITE_INTEGER_MAX = (1 << 63) - 1
ANONYMOUS_ADMIN_ID = 1087968824
REACTION_REWARD = 10


DEFAULT_REACTIONS = (
    ("🎃", "È la reaction preferita di Mario Giordano."),
    ("💩", "L'India."),
    ("❤️", "Ciò che conta davvero è che le sborra qua dentro."),
    ("🔥", "Lotta armata? Lotta armata!"),
    ("🌚", "E vorrebbero dar fuoco ad ogni zingara. Ma l'unica che accendono è quella che dà loro l'elemosina ogni sera. Quando mi nascondo sulla faccia oscura della loro..."),
    ("🦄", "Le lesbiche lo cavalcano sedendo sulla sua fronte."),
    ("🗿", "EHI TU SCEMO SCEMO! DAI ME GOMMA GOMMA!"),
    ("🤔", "Is it bait or just plain stupid?"),
    ("☃", "L'Europa secondo la Russia da 4 anni a questa parte."),
    ("🎉", "È quello che si usa quando in Russia esplode qualcosa."),
    ("🍾", "Sboccia e squirta 🎶 Squirta e sboccia 🎶"),
    ("🎄", "PAIGE NO!"),
)


class GameError(Exception):
    """Base class for expected game-rule errors."""


class InactiveGame(GameError):
    """Raised when an operation is requested outside the active season."""


class UnknownUser(GameError):
    """Raised when a Telegram user or username is not known in this group."""


class AmbiguousUser(GameError):
    """Raised when a username matches multiple users in this group."""


class InsufficientFunds(GameError):
    """Raised when a transfer would exceed the sender's balance."""


class InvalidTransfer(GameError):
    """Raised when a transfer amount or target is invalid."""


class SisalDisabled(GameError):
    """Raised when Sisal is not enabled for the group."""


class InvalidSisalBet(GameError):
    """Raised when a Sisal bet contains invalid numbers."""


class SisalDayClosed(GameError):
    """Raised when a Sisal bet is submitted for a day that has been closed."""


class SisalDistributionError(GameError):
    """Raised when the daily Sisal pool cannot be credited safely."""


class GameStore:
    """Stores users, message metadata, reaction transactions and rankings."""

    def __init__(
        self,
        database_path: str | Path,
        timezone_name: str = "Europe/Rome",
        game_year: int | None = None,
        reactions: Iterable[tuple[str, str]] = DEFAULT_REACTIONS,
    ) -> None:
        self.timezone = ZoneInfo(timezone_name)
        self.game_year = game_year or datetime.now(self.timezone).year
        self.reactions = tuple(reactions)
        if not self.reactions:
            raise ValueError("At least one daily reaction is required")
        path = str(database_path)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._create_schema()
        self._migrate_anonymous_admin()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def _create_schema(self) -> None:
        with self._lock, self._connection:
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS groups (
                    chat_id INTEGER PRIMARY KEY,
                    tracking_start_day TEXT,
                    started_at TEXT,
                    sisal_enabled INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS outbound_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    options_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at REAL NOT NULL DEFAULT 0,
                    last_error TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS outbound_messages_pending_idx
                    ON outbound_messages(status, next_attempt_at, id);
                CREATE TABLE IF NOT EXISTS users (
                    chat_id INTEGER NOT NULL REFERENCES groups(chat_id),
                    user_id INTEGER NOT NULL,
                    username TEXT,
                    display_name TEXT NOT NULL,
                    balance INTEGER NOT NULL DEFAULT 50,
                    PRIMARY KEY (chat_id, user_id)
                );
                CREATE INDEX IF NOT EXISTS users_username_idx
                    ON users(chat_id, username COLLATE NOCASE);
                CREATE TABLE IF NOT EXISTS messages (
                    chat_id INTEGER NOT NULL REFERENCES groups(chat_id),
                    message_id INTEGER NOT NULL,
                    sender_id INTEGER NOT NULL,
                    sent_at TEXT NOT NULL,
                    day TEXT NOT NULL,
                    PRIMARY KEY (chat_id, message_id)
                );
                CREATE TABLE IF NOT EXISTS daily_secrets (
                    chat_id INTEGER NOT NULL REFERENCES groups(chat_id),
                    day TEXT NOT NULL,
                    reaction TEXT NOT NULL,
                    hint TEXT NOT NULL,
                    PRIMARY KEY (chat_id, day)
                );
                CREATE TABLE IF NOT EXISTS processed_updates (
                    chat_id INTEGER NOT NULL,
                    event_key TEXT NOT NULL,
                    PRIMARY KEY (chat_id, event_key)
                );
                CREATE TABLE IF NOT EXISTS transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL REFERENCES groups(chat_id),
                    user_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    amount INTEGER NOT NULL,
                    day TEXT NOT NULL,
                    event_key TEXT UNIQUE,
                    reference TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS transactions_day_idx
                    ON transactions(chat_id, day, kind);
                CREATE TABLE IF NOT EXISTS robberies (
                    chat_id INTEGER NOT NULL REFERENCES groups(chat_id),
                    event_key TEXT NOT NULL,
                    attacker_id INTEGER NOT NULL,
                    defender_id INTEGER NOT NULL,
                    amount INTEGER NOT NULL,
                    attacker_dice TEXT NOT NULL,
                    defender_dice TEXT NOT NULL,
                    wins INTEGER NOT NULL,
                    outcome TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (chat_id, event_key)
                );
                CREATE TABLE IF NOT EXISTS sisal_bets (
                    chat_id INTEGER NOT NULL REFERENCES groups(chat_id),
                    event_key TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    numbers TEXT NOT NULL,
                    drawn_numbers TEXT NOT NULL,
                    matches INTEGER NOT NULL,
                    cost INTEGER NOT NULL,
                    prize INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (chat_id, event_key)
                );
                CREATE TABLE IF NOT EXISTS daily_closures (
                    chat_id INTEGER NOT NULL REFERENCES groups(chat_id),
                    day TEXT NOT NULL,
                    ranking_json TEXT NOT NULL,
                    closed_at TEXT NOT NULL,
                    PRIMARY KEY (chat_id, day)
                );
                CREATE TABLE IF NOT EXISTS final_results (
                    chat_id INTEGER PRIMARY KEY REFERENCES groups(chat_id),
                    ranking_json TEXT NOT NULL,
                    finished_at TEXT NOT NULL
                );
                """
            )
            group_columns = {
                row["name"] for row in self._connection.execute("PRAGMA table_info(groups)")
            }
            if "tracking_start_day" not in group_columns:
                self._connection.execute("ALTER TABLE groups ADD COLUMN tracking_start_day TEXT")
            if "started_at" not in group_columns:
                self._connection.execute("ALTER TABLE groups ADD COLUMN started_at TEXT")
            if "sisal_enabled" not in group_columns:
                self._connection.execute(
                    "ALTER TABLE groups ADD COLUMN sisal_enabled INTEGER NOT NULL DEFAULT 0"
                )
            self._connection.execute(
                """UPDATE groups SET tracking_start_day = COALESCE(
                       (SELECT MIN(messages.day) FROM messages WHERE messages.chat_id = groups.chat_id),
                       substr(created_at, 1, 10)
                   ) WHERE tracking_start_day IS NULL"""
            )

    def _migrate_anonymous_admin(self) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "DELETE FROM messages WHERE sender_id = ?", (ANONYMOUS_ADMIN_ID,)
            )
            self._connection.execute(
                "DELETE FROM transactions WHERE user_id = ?", (ANONYMOUS_ADMIN_ID,)
            )
            self._connection.execute(
                "DELETE FROM users WHERE user_id = ?", (ANONYMOUS_ADMIN_ID,)
            )

            daily_rows = self._connection.execute(
                "SELECT chat_id, day, ranking_json FROM daily_closures"
            ).fetchall()
            for row in daily_rows:
                ranking = json.loads(row["ranking_json"])
                filtered_ranking = [
                    entry for entry in ranking if entry.get("user_id") != ANONYMOUS_ADMIN_ID
                ]
                if len(filtered_ranking) != len(ranking):
                    self._connection.execute(
                        "UPDATE daily_closures SET ranking_json = ? WHERE chat_id = ? AND day = ?",
                        (
                            json.dumps(filtered_ranking, ensure_ascii=False),
                            row["chat_id"],
                            row["day"],
                        ),
                    )

            final_rows = self._connection.execute(
                "SELECT chat_id, ranking_json FROM final_results"
            ).fetchall()
            for row in final_rows:
                ranking = json.loads(row["ranking_json"])
                filtered_ranking = [
                    entry for entry in ranking if entry.get("user_id") != ANONYMOUS_ADMIN_ID
                ]
                if len(filtered_ranking) != len(ranking):
                    self._connection.execute(
                        "UPDATE final_results SET ranking_json = ? WHERE chat_id = ?",
                        (json.dumps(filtered_ranking, ensure_ascii=False), row["chat_id"]),
                    )

    def _local_datetime(self, value: datetime | None = None) -> datetime:
        value = value or datetime.now(self.timezone)
        if value.tzinfo is None:
            value = value.replace(tzinfo=self.timezone)
        return value.astimezone(self.timezone)

    def _day_text(self, value: date | datetime | str) -> str:
        if isinstance(value, str):
            return date.fromisoformat(value[:10]).isoformat()
        if isinstance(value, datetime):
            return self._local_datetime(value).date().isoformat()
        return value.isoformat()

    def is_game_active(self, at: datetime | None = None) -> bool:
        current_day = self._local_datetime(at).date()
        return date(self.game_year, 1, 1) <= current_day < date(self.game_year, 12, 25)

    def group_started_at(self, chat_id: int) -> datetime | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT started_at FROM groups WHERE chat_id = ?", (chat_id,)
            ).fetchone()
        if not row or not row["started_at"]:
            return None
        return self._local_datetime(datetime.fromisoformat(row["started_at"]))

    def is_group_started(self, chat_id: int) -> bool:
        return self.group_started_at(chat_id) is not None

    def is_group_active(self, chat_id: int, at: datetime | None = None) -> bool:
        local_time = self._local_datetime(at)
        started_at = self.group_started_at(chat_id)
        return bool(started_at and started_at <= local_time and self.is_game_active(local_time))

    def start_game(self, chat_id: int, at: datetime | None = None) -> bool:
        local_time = self._local_datetime(at)
        if not self.is_game_active(local_time):
            raise InactiveGame("La stagione del gioco non è attiva.")
        started_at = local_time.isoformat()
        start_day = local_time.date().isoformat()
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT started_at FROM groups WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            if row and row["started_at"]:
                return False
            if row:
                self._connection.execute(
                    "UPDATE groups SET started_at = ?, tracking_start_day = ? WHERE chat_id = ?",
                    (started_at, start_day, chat_id),
                )
            else:
                self._connection.execute(
                    "INSERT INTO groups(chat_id, tracking_start_day, started_at) VALUES (?, ?, ?)",
                    (chat_id, start_day, started_at),
                )
            return True

    def set_sisal_enabled(self, chat_id: int, enabled: bool, at: datetime | None = None) -> None:
        local_time = self._local_datetime(at)
        with self._lock, self._connection:
            self._ensure_group(self._connection, chat_id, local_time.date().isoformat())
            self._connection.execute(
                "UPDATE groups SET sisal_enabled = ? WHERE chat_id = ?",
                (int(enabled), chat_id),
            )

    def is_sisal_enabled(self, chat_id: int) -> bool:
        with self._lock:
            row = self._connection.execute(
                "SELECT sisal_enabled FROM groups WHERE chat_id = ?", (chat_id,)
            ).fetchone()
        return bool(row and row["sisal_enabled"])

    def _sisal_bet_result(
        self, row: sqlite3.Row, user: sqlite3.Row, duplicate: bool
    ) -> dict:
        numbers = json.loads(row["numbers"])
        drawn_numbers = json.loads(row["drawn_numbers"])
        return {
            "user": self._user_dict(user),
            "numbers": numbers,
            "drawn_numbers": drawn_numbers,
            "matched_numbers": sorted(set(numbers).intersection(drawn_numbers)),
            "matches": row["matches"],
            "cost": row["cost"],
            "prize": row["prize"],
            "duplicate": duplicate,
        }

    def sisal(
        self,
        chat_id: int,
        user_id: int,
        numbers: Iterable[int],
        at: datetime | None = None,
        event_key: str | None = None,
    ) -> dict:
        chosen = tuple(numbers)
        automatic = not chosen
        if not automatic and (not 1 <= len(chosen) <= 5 or any(
            not isinstance(number, int)
            or isinstance(number, bool)
            or not 1 <= number <= 50
            for number in chosen
        ) or len(set(chosen)) != len(chosen)):
            raise InvalidSisalBet("Scegli da 1 a 5 numeri diversi, compresi tra 1 e 50.")

        costs = (0, 1, 2, 4, 8, 16)
        prizes = (0, 3, 11, 112, 3220, 353130)
        cost = 1 if automatic else costs[len(chosen)]
        event_key = event_key or str(uuid.uuid4())
        local_time = self._local_datetime(at)
        with self._lock, self._connection:
            existing = self._connection.execute(
                "SELECT * FROM sisal_bets WHERE chat_id = ? AND event_key = ?",
                (chat_id, event_key),
            ).fetchone()
            if existing:
                user = self._user_row(chat_id, existing["user_id"])
                return self._sisal_bet_result(existing, user, True)

            if self._connection.execute(
                "SELECT 1 FROM daily_closures WHERE chat_id = ? AND day = ?",
                (chat_id, local_time.date().isoformat()),
            ).fetchone():
                raise SisalDayClosed("La giornata Sisal è già chiusa: la puntata non è stata addebitata.")
            if not self.is_sisal_enabled(chat_id):
                raise SisalDisabled("Sisal non è attivo in questo gruppo.")
            if not self.is_group_active(chat_id, local_time):
                raise InactiveGame("Il gioco deve essere avviato e la stagione deve essere attiva per giocare a Sisal.")
            user = self._user_row(chat_id, user_id)
            if not user:
                raise UnknownUser("Devi prima scrivere un messaggio nel gruppo per partecipare.")
            if user["balance"] < cost:
                raise InsufficientFunds(f"Non hai abbastanza ArioCoin: la puntata costa {cost}.")
            if automatic:
                chosen = tuple(sorted(random.sample(range(1, 51), random.randint(1, 5))))
            if user["balance"] - cost > _SQLITE_INTEGER_MAX - prizes[len(chosen)]:
                raise InvalidSisalBet("Il saldo non può superare il limite degli interi SQLite in caso di vincita.")

            drawn_numbers = sorted(random.sample(range(1, 51), 6))
            matches = len(set(chosen).intersection(drawn_numbers))
            prize = prizes[matches]
            day_text = local_time.date().isoformat()
            bet_key = f"sisal:{chat_id}:{event_key}"
            self._connection.execute(
                "UPDATE users SET balance = balance - ? WHERE chat_id = ? AND user_id = ?",
                (cost, chat_id, user_id),
            )
            if prize:
                self._connection.execute(
                    "UPDATE users SET balance = balance + ? WHERE chat_id = ? AND user_id = ?",
                    (prize, chat_id, user_id),
                )
            self._connection.execute(
                """INSERT INTO sisal_bets
                   (chat_id, event_key, user_id, numbers, drawn_numbers, matches, cost, prize, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    chat_id,
                    event_key,
                    user_id,
                    json.dumps(chosen),
                    json.dumps(drawn_numbers),
                    matches,
                    cost,
                    prize,
                    local_time.isoformat(),
                ),
            )
            transactions = [
                (
                    chat_id,
                    user_id,
                    "sisal_out",
                    -cost,
                    day_text,
                    f"{bet_key}:out",
                    str(event_key),
                    local_time.isoformat(),
                )
            ]
            if prize:
                transactions.append(
                    (
                        chat_id,
                        user_id,
                        "sisal_in",
                        prize,
                        day_text,
                        f"{bet_key}:in",
                        str(event_key),
                        local_time.isoformat(),
                    )
                )
            self._connection.executemany(
                """INSERT INTO transactions
                   (chat_id, user_id, kind, amount, day, event_key, reference, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                transactions,
            )
            saved_bet = self._connection.execute(
                "SELECT * FROM sisal_bets WHERE chat_id = ? AND event_key = ?",
                (chat_id, event_key),
            ).fetchone()
            updated_user = self._user_row(chat_id, user_id)
            return self._sisal_bet_result(saved_bet, updated_user, False)

    def _ensure_group(
        self, connection: sqlite3.Connection, chat_id: int, tracking_start_day: str | None = None
    ) -> None:
        start_day = tracking_start_day or self._local_datetime().date().isoformat()
        connection.execute(
            "INSERT OR IGNORE INTO groups(chat_id, tracking_start_day) VALUES (?, ?)",
            (chat_id, start_day),
        )

    def _upsert_user(
        self,
        connection: sqlite3.Connection,
        chat_id: int,
        user_id: int,
        username: str | None,
        display_name: str,
    ) -> None:
        self._ensure_group(connection, chat_id)
        connection.execute(
            """INSERT INTO users(chat_id, user_id, username, display_name)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(chat_id, user_id) DO UPDATE SET
                   username = excluded.username,
                   display_name = excluded.display_name""",
            (chat_id, user_id, username, display_name),
        )

    def record_message(
        self,
        chat_id: int,
        message_id: int,
        user_id: int,
        username: str | None,
        display_name: str,
        sent_at: datetime,
    ) -> None:
        """Record sender and date only; message text and media are never persisted."""
        if user_id == ANONYMOUS_ADMIN_ID:
            return
        local_time = self._local_datetime(sent_at)
        if not self.is_game_active(local_time):
            return
        with self._lock, self._connection:
            group = self._connection.execute(
                "SELECT started_at FROM groups WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            if not group or not group["started_at"]:
                return
            started_at = self._local_datetime(datetime.fromisoformat(group["started_at"]))
            if local_time < started_at:
                return
            self._upsert_user(self._connection, chat_id, user_id, username, display_name)
            self._connection.execute(
                """INSERT OR IGNORE INTO messages(chat_id, message_id, sender_id, sent_at, day)
                   VALUES (?, ?, ?, ?, ?)""",
                (chat_id, message_id, user_id, local_time.isoformat(), local_time.date().isoformat()),
            )

    def _daily_secret(
        self, connection: sqlite3.Connection, chat_id: int, day: str
    ) -> tuple[str, str]:
        row = connection.execute(
            "SELECT reaction, hint FROM daily_secrets WHERE chat_id = ? AND day = ?",
            (chat_id, day),
        ).fetchone()
        if row:
            return row["reaction"], row["hint"]

        pool = {}
        for item in self.reactions:
            pool.setdefault(item[0], item)
        configured_reactions = set(pool)
        used = set()
        previous_reaction = None
        previous_secrets = connection.execute(
            """SELECT reaction FROM daily_secrets
               WHERE chat_id = ? AND day < ? ORDER BY day DESC""",
            (chat_id, day),
        )
        for previous in previous_secrets:
            if previous_reaction is None:
                previous_reaction = previous["reaction"]
            reaction = previous["reaction"]
            if reaction not in configured_reactions:
                continue
            if reaction in used:
                break
            used.add(reaction)
            if len(used) == len(configured_reactions):
                break

        candidates = [item for reaction, item in pool.items() if reaction not in used]
        if not candidates:
            candidates = [
                item for reaction, item in pool.items() if reaction != previous_reaction
            ] or list(pool.values())
        reaction, hint = random.SystemRandom().choice(candidates)
        connection.execute(
            "INSERT INTO daily_secrets(chat_id, day, reaction, hint) VALUES (?, ?, ?, ?)",
            (chat_id, day, reaction, hint),
        )
        return reaction, hint

    def get_hint(self, chat_id: int, day: date | datetime | str) -> str:
        day_text = self._day_text(day)
        with self._lock, self._connection:
            self._ensure_group(self._connection, chat_id, day_text)
            return self._daily_secret(self._connection, chat_id, day_text)[1]

    def get_daily_reaction(self, chat_id: int, day: date | datetime | str) -> str:
        """Return the secret for internal use and tests; never call from public handlers."""
        day_text = self._day_text(day)
        with self._lock, self._connection:
            self._ensure_group(self._connection, chat_id, day_text)
            return self._daily_secret(self._connection, chat_id, day_text)[0]

    def process_reaction_update(
        self,
        chat_id: int,
        message_id: int,
        day: date | datetime | str,
        old_reactions: Iterable[str],
        new_reactions: Iterable[str],
        event_key: str,
        at: datetime | None = None,
        actor_user_id: int | None = None,
    ) -> int | None:
        """Apply a daily-reaction change to the message author's coin balance."""
        day_text = self._day_text(day)
        event_time = self._local_datetime(at)
        old_reactions = tuple(old_reactions)
        new_reactions = tuple(new_reactions)
        LOGGER.info(
            "processing reaction update chat_id=%s message_id=%s event_key=%s day=%s "
            "old_reactions=%s new_reactions=%s",
            chat_id,
            message_id,
            event_key,
            day_text,
            old_reactions,
            new_reactions,
        )
        if not self._day_in_season(day_text):
            LOGGER.info(
                "reaction update ignored chat_id=%s message_id=%s event_key=%s "
                "reason=outside_season daily_reaction_comparison=skipped transaction=none",
                chat_id,
                message_id,
                event_key,
            )
            return 0
        if not self.is_game_active(event_time):
            LOGGER.info(
                "reaction update ignored chat_id=%s message_id=%s event_key=%s "
                "reason=game_inactive daily_reaction_comparison=skipped transaction=none",
                chat_id,
                message_id,
                event_key,
            )
            return 0
        old_counts, new_counts = Counter(old_reactions), Counter(new_reactions)
        transaction_user_id = None
        transaction_amount = 0
        with self._lock, self._connection:
            group = self._connection.execute(
                "SELECT started_at FROM groups WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            if not group or not group["started_at"]:
                LOGGER.info(
                    "reaction update ignored chat_id=%s message_id=%s event_key=%s "
                    "reason=game_not_started daily_reaction_comparison=skipped transaction=none",
                    chat_id,
                    message_id,
                    event_key,
                )
                return 0
            started_at = self._local_datetime(datetime.fromisoformat(group["started_at"]))
            if event_time < started_at:
                LOGGER.info(
                    "reaction update ignored chat_id=%s message_id=%s event_key=%s "
                    "reason=before_game_start daily_reaction_comparison=skipped transaction=none",
                    chat_id,
                    message_id,
                    event_key,
                )
                return 0
            message = self._connection.execute(
                "SELECT sender_id, sent_at FROM messages WHERE chat_id = ? AND message_id = ?",
                (chat_id, message_id),
            ).fetchone()
            if not message:
                LOGGER.info(
                    "reaction update ignored chat_id=%s message_id=%s event_key=%s "
                    "reason=unknown_message (unknown message) daily_reaction_comparison=skipped transaction=none",
                    chat_id,
                    message_id,
                    event_key,
                )
                return 0
            if self._local_datetime(datetime.fromisoformat(message["sent_at"])) < started_at:
                LOGGER.info(
                    "reaction update ignored chat_id=%s message_id=%s event_key=%s "
                    "reason=message_before_game_start daily_reaction_comparison=skipped transaction=none",
                    chat_id,
                    message_id,
                    event_key,
                )
                return 0
            reaction, _ = self._daily_secret(self._connection, chat_id, day_text)
            delta = new_counts[reaction] - old_counts[reaction]
            LOGGER.info(
                "daily reaction comparison chat_id=%s message_id=%s event_key=%s "
                "daily_reaction=%s matches_daily_reaction=%s daily_reaction_present=%s delta=%s",
                chat_id,
                message_id,
                event_key,
                reaction,
                bool(old_counts[reaction] or new_counts[reaction]),
                bool(old_counts[reaction] or new_counts[reaction]),
                delta,
            )
            cursor = self._connection.execute(
                "INSERT OR IGNORE INTO processed_updates(chat_id, event_key) VALUES (?, ?)",
                (chat_id, str(event_key)),
            )
            if cursor.rowcount == 0:
                LOGGER.info(
                    "reaction update ignored chat_id=%s message_id=%s event_key=%s "
                    "reason=duplicate_event transaction=none",
                    chat_id,
                    message_id,
                    event_key,
                )
                return 0
            if not delta:
                LOGGER.info(
                    "reaction update processed chat_id=%s message_id=%s event_key=%s "
                    "daily_reaction_present=%s no transaction reason=no_net_change",
                    chat_id,
                    message_id,
                    event_key,
                    bool(old_counts[reaction] or new_counts[reaction]),
                )
                return 0
            if actor_user_id == message["sender_id"]:
                if delta > 0:
                    LOGGER.info(
                        "reaction update ignored chat_id=%s message_id=%s event_key=%s "
                        "reason=self_reaction transaction=none",
                        chat_id,
                        message_id,
                        event_key,
                    )
                    return None
                LOGGER.info(
                    "reaction update ignored chat_id=%s message_id=%s event_key=%s "
                    "reason=self_reaction_removal transaction=none",
                    chat_id,
                    message_id,
                    event_key,
                )
                return 0
            amount = delta * REACTION_REWARD
            self._connection.execute(
                "UPDATE users SET balance = balance + ? WHERE chat_id = ? AND user_id = ?",
                (amount, chat_id, message["sender_id"]),
            )
            self._connection.execute(
                """INSERT INTO transactions
                   (chat_id, user_id, kind, amount, day, event_key, reference, created_at)
                   VALUES (?, ?, 'reaction', ?, ?, ?, ?, ?)""",
                (
                    chat_id,
                    message["sender_id"],
                    amount,
                    day_text,
                    f"reaction:{chat_id}:{event_key}",
                    str(message_id),
                    event_time.isoformat(),
                ),
            )
            transaction_user_id = message["sender_id"]
            transaction_amount = amount
        LOGGER.info(
            "reaction transaction committed chat_id=%s message_id=%s event_key=%s "
            "user_id=%s amount=%s day=%s",
            chat_id,
            message_id,
            event_key,
            transaction_user_id,
            transaction_amount,
            day_text,
        )
        return transaction_amount

    def _day_in_season(self, day_text: str) -> bool:
        day_value = date.fromisoformat(day_text)
        return date(self.game_year, 1, 1) <= day_value < date(self.game_year, 12, 25)

    def _user_row(self, chat_id: int, user_id: int) -> sqlite3.Row | None:
        return self._connection.execute(
            "SELECT * FROM users WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)
        ).fetchone()

    def _user_dict(self, row: sqlite3.Row) -> dict:
        return {
            "user_id": row["user_id"],
            "username": row["username"],
            "display_name": row["display_name"],
            "balance": row["balance"],
        }

    def user(self, chat_id: int, user_id: int) -> dict | None:
        with self._lock:
            row = self._user_row(chat_id, user_id)
            return self._user_dict(row) if row else None

    def _resolve_recipient_id(self, chat_id: int, recipient_id: int | str) -> int:
        if isinstance(recipient_id, int) and not isinstance(recipient_id, bool):
            if recipient_id <= 0 or recipient_id > _SQLITE_INTEGER_MAX:
                raise InvalidTransfer("Indica un ID Telegram valido per il destinatario.")
            recipient = self._connection.execute(
                "SELECT user_id FROM users WHERE chat_id = ? AND user_id = ?",
                (chat_id, recipient_id),
            ).fetchone()
            if not recipient:
                raise UnknownUser(
                    f"L'utente con ID Telegram {recipient_id} non è ancora registrato in questo gruppo."
                )
            return recipient["user_id"]
        if isinstance(recipient_id, str):
            recipient_username = recipient_id.removeprefix("@").strip()
            if not recipient_username:
                raise InvalidTransfer("Indica uno username o un ID Telegram valido per il destinatario.")
            matches = self._connection.execute(
                "SELECT user_id FROM users WHERE chat_id = ? AND username = ? COLLATE NOCASE",
                (chat_id, recipient_username),
            ).fetchall()
            if not matches:
                raise UnknownUser(
                    f"@{recipient_username} non è ancora registrato in questo gruppo."
                )
            if len(matches) > 1:
                raise AmbiguousUser(
                    f"@{recipient_username} corrisponde a più partecipanti: usa una risposta o l'ID Telegram."
                )
            return matches[0]["user_id"]
        raise InvalidTransfer("Indica uno username o un ID Telegram valido per il destinatario.")

    def transfer(
        self,
        chat_id: int,
        sender_id: int,
        recipient_id: int | str,
        amount: int,
        at: datetime | None = None,
        event_key: str | None = None,
    ) -> dict:
        if (
            not isinstance(amount, int)
            or isinstance(amount, bool)
            or amount <= 0
            or amount > _SQLITE_INTEGER_MAX
        ):
            raise InvalidTransfer("Oh, ma sai come funzionano i numeri?")
        if isinstance(recipient_id, int) and not isinstance(recipient_id, bool):
            if recipient_id <= 0 or recipient_id > _SQLITE_INTEGER_MAX:
                raise InvalidTransfer("Indica un ID Telegram valido per il destinatario.")
        elif isinstance(recipient_id, str):
            if not recipient_id.removeprefix("@").strip():
                raise InvalidTransfer("Indica uno username o un ID Telegram valido per il destinatario.")
        else:
            raise InvalidTransfer("Indica uno username o un ID Telegram valido per il destinatario.")
        if not self.is_group_active(chat_id, at):
            raise InactiveGame("Cazzo vuoi, negro?")
        event_key = event_key or str(uuid.uuid4())
        local_time = self._local_datetime(at)
        with self._lock, self._connection:
            recipient_id = self._resolve_recipient_id(chat_id, recipient_id)
            if recipient_id == sender_id:
                raise InvalidTransfer("Ma stai bene? Devo iniziare a trattenere una commissione?")
            sender = self._user_row(chat_id, sender_id)
            recipient = self._user_row(chat_id, recipient_id)
            if not sender or not recipient:
                raise UnknownUser("Entrambi gli utenti devono aver scritto almeno un messaggio nel gruppo, altrimenti non li conosco. Negro.")
            out_key = f"transfer:{chat_id}:{event_key}:out"
            existing = self._connection.execute(
                "SELECT 1 FROM transactions WHERE event_key = ?", (out_key,)
            ).fetchone()
            if existing:
                return {"recipient": self._user_dict(recipient), "amount": amount, "duplicate": True}
            if sender["balance"] < amount:
                raise InsufficientFunds("Negro, sei povero! Non hai abbastanza ArioCoin per questo invio.")
            if recipient["balance"] > _SQLITE_INTEGER_MAX - amount:
                raise InvalidTransfer("Il saldo del destinatario supererebbe il limite degli interi SQLite.")
            day_text = local_time.date().isoformat()
            self._connection.execute(
                "UPDATE users SET balance = balance - ? WHERE chat_id = ? AND user_id = ?",
                (amount, chat_id, sender_id),
            )
            self._connection.execute(
                "UPDATE users SET balance = balance + ? WHERE chat_id = ? AND user_id = ?",
                (amount, chat_id, recipient_id),
            )
            self._connection.executemany(
                """INSERT INTO transactions
                   (chat_id, user_id, kind, amount, day, event_key, reference, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    (chat_id, sender_id, "transfer_out", -amount, day_text, out_key, str(recipient_id), local_time.isoformat()),
                    (chat_id, recipient_id, "transfer_in", amount, day_text, f"transfer:{chat_id}:{event_key}:in", str(sender_id), local_time.isoformat()),
                ),
            )
            updated_recipient = self._user_row(chat_id, recipient_id)
            return {"recipient": self._user_dict(updated_recipient), "amount": amount, "duplicate": False}

    def rob(
        self,
        chat_id: int,
        attacker_id: int,
        defender_id: int | str,
        amount: int,
        at: datetime | None = None,
        event_key: str | None = None,
    ) -> dict:
        if (
            not isinstance(amount, int)
            or isinstance(amount, bool)
            or amount <= 0
            or amount > _SQLITE_INTEGER_MAX // 2
        ):
            raise InvalidTransfer("L'importo deve essere positivo e il doppio deve rientrare nel limite SQLite.")
        if isinstance(defender_id, int) and not isinstance(defender_id, bool):
            if defender_id <= 0 or defender_id > _SQLITE_INTEGER_MAX:
                raise InvalidTransfer("Negro, non ho capito chi vuoi derubare...")
        elif isinstance(defender_id, str):
            if not defender_id.removeprefix("@").strip():
                raise InvalidTransfer("Negro, davvero, non ho capito chi vuoi derubare...")
        else:
            raise InvalidTransfer("Allora negro, capiamoci, non capisco chi cazzo vorresti derubare...")
        event_key = event_key or str(uuid.uuid4())
        local_time = self._local_datetime(at)
        with self._lock, self._connection:
            existing = self._connection.execute(
                "SELECT * FROM robberies WHERE chat_id = ? AND event_key = ?",
                (chat_id, event_key),
            ).fetchone()
            if existing:
                attacker = self._user_row(chat_id, existing["attacker_id"])
                defender = self._user_row(chat_id, existing["defender_id"])
                return {
                    "attacker": self._user_dict(attacker),
                    "defender": self._user_dict(defender),
                    "amount": existing["amount"],
                    "attacker_dice": json.loads(existing["attacker_dice"]),
                    "defender_dice": json.loads(existing["defender_dice"]),
                    "wins": existing["wins"],
                    "outcome": existing["outcome"],
                    "duplicate": True,
                }

            if not self.is_group_active(chat_id, at):
                raise InactiveGame("Cazzo vuoi, negro?")
            defender_id = self._resolve_recipient_id(chat_id, defender_id)
            if defender_id == attacker_id:
                raise InvalidTransfer("Non puoi sfidare te stesso, genio.")
            attacker = self._user_row(chat_id, attacker_id)
            defender = self._user_row(chat_id, defender_id)
            if not attacker or not defender:
                raise UnknownUser("Entrambi i negri devono essere registrati in questo gruppo.")
            double_amount = amount * 2
            if attacker["balance"] < double_amount:
                raise InsufficientFunds(
                    "Sei troppo povero, negro! Per affrontare il rischio di una disfatta devi avere "
                    f"almeno {double_amount} ArioCoin."
                )
            if defender["balance"] < amount:
                raise InsufficientFunds(
                    "Negro, stai tentando di cavare sangue da una rapa..."
                )
            if attacker["balance"] > _SQLITE_INTEGER_MAX - amount:
                raise InvalidTransfer("Mi spiace negro, ma se il colpo ti andasse a buon fine avresti più ArioCoin di quelli che posso contare, cazzo!")
            if defender["balance"] > _SQLITE_INTEGER_MAX - double_amount:
                raise InvalidTransfer("Ohi mongoplettico, sai che se la perdi male la vittima fa campare di rendita pure i suoi pronipoti? Calati di meno!")

            attacker_dice = sorted((random.randint(1, 6) for _ in range(3)), reverse=True)
            defender_dice = sorted((random.randint(1, 6) for _ in range(3)), reverse=True)
            wins = sum(
                attacker_roll > defender_roll
                for attacker_roll, defender_roll in zip(attacker_dice, defender_dice)
            )
            outcome = {3: "vittoria", 2: "patta", 1: "perdita", 0: "disfatta"}[wins]
            transfer_amount = amount if wins in (3, 1) else double_amount if wins == 0 else 0
            if transfer_amount:
                payer_id, payee_id = (
                    (defender_id, attacker_id) if wins == 3 else (attacker_id, defender_id)
                )
                day_text = local_time.date().isoformat()
                self._connection.execute(
                    "UPDATE users SET balance = balance - ? WHERE chat_id = ? AND user_id = ?",
                    (transfer_amount, chat_id, payer_id),
                )
                self._connection.execute(
                    "UPDATE users SET balance = balance + ? WHERE chat_id = ? AND user_id = ?",
                    (transfer_amount, chat_id, payee_id),
                )
                self._connection.executemany(
                    """INSERT INTO transactions
                       (chat_id, user_id, kind, amount, day, event_key, reference, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        (
                            chat_id,
                            payer_id,
                            "robbery_out",
                            -transfer_amount,
                            day_text,
                            f"robbery:{chat_id}:{event_key}:out",
                            str(payee_id),
                            local_time.isoformat(),
                        ),
                        (
                            chat_id,
                            payee_id,
                            "robbery_in",
                            transfer_amount,
                            day_text,
                            f"robbery:{chat_id}:{event_key}:in",
                            str(payer_id),
                            local_time.isoformat(),
                        ),
                    ),
                )
            self._connection.execute(
                """INSERT INTO robberies
                   (chat_id, event_key, attacker_id, defender_id, amount,
                    attacker_dice, defender_dice, wins, outcome, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    chat_id,
                    event_key,
                    attacker_id,
                    defender_id,
                    amount,
                    json.dumps(attacker_dice),
                    json.dumps(defender_dice),
                    wins,
                    outcome,
                    local_time.isoformat(),
                ),
            )
            return {
                "attacker": self._user_dict(self._user_row(chat_id, attacker_id)),
                "defender": self._user_dict(self._user_row(chat_id, defender_id)),
                "amount": amount,
                "attacker_dice": attacker_dice,
                "defender_dice": defender_dice,
                "wins": wins,
                "outcome": outcome,
                "duplicate": False,
            }

    def _daily_ranking(self, connection: sqlite3.Connection, chat_id: int, day_text: str) -> list[dict]:
        rows = connection.execute(
            """SELECT u.user_id, u.username, u.display_name, SUM(t.amount) AS coins
               FROM transactions t JOIN users u
                 ON u.chat_id = t.chat_id AND u.user_id = t.user_id
               WHERE t.chat_id = ? AND t.day = ? AND t.kind = 'reaction'
                 AND julianday(t.created_at) >= julianday(
                     (SELECT started_at FROM groups WHERE chat_id = t.chat_id)
                 )
               GROUP BY u.user_id, u.username, u.display_name
               HAVING SUM(t.amount) > 0
               ORDER BY coins DESC, u.display_name COLLATE NOCASE, u.user_id""",
            (chat_id, day_text),
        ).fetchall()
        return [
            {
                "user_id": row["user_id"],
                "username": row["username"],
                "display_name": row["display_name"],
                "coins": row["coins"],
            }
            for row in rows
        ]

    def _distribute_sisal_pool(
        self,
        connection: sqlite3.Connection,
        chat_id: int,
        day_text: str,
        closed_at: str,
    ) -> None:
        stake_rows = connection.execute(
            "SELECT amount FROM transactions WHERE chat_id = ? AND day = ? AND kind = 'sisal_out'",
            (chat_id, day_text),
        ).fetchall()
        pool = sum(-row["amount"] for row in stake_rows)
        if pool <= 0:
            return

        participants = connection.execute(
            """SELECT u.user_id, u.balance
               FROM users u
               WHERE u.chat_id = ? AND EXISTS (
                   SELECT 1 FROM messages m
                   WHERE m.chat_id = u.chat_id AND m.sender_id = u.user_id AND m.day <= ?
               )
               ORDER BY u.balance, u.user_id""",
            (chat_id, day_text),
        ).fetchall()
        if not participants:
            raise SisalDistributionError("Il montepremi Sisal non ha partecipanti registrati.")

        weights = []
        participant_count = len(participants)
        current_weight = participant_count
        previous_balance = None
        for index, participant in enumerate(participants):
            if previous_balance is not None and participant["balance"] != previous_balance:
                current_weight = participant_count - index
            weights.append((participant, current_weight))
            previous_balance = participant["balance"]

        total_weight = sum(weight for _, weight in weights)
        allocations = []
        for participant, weight in weights:
            share, remainder = divmod(pool * weight, total_weight)
            allocations.append((participant, share, remainder))

        remaining = pool - sum(share for _, share, _ in allocations)
        remainder_order = sorted(
            range(len(allocations)),
            key=lambda index: (
                -allocations[index][2],
                allocations[index][0]["balance"],
                allocations[index][0]["user_id"],
            ),
        )
        for index in remainder_order[:remaining]:
            participant, share, remainder = allocations[index]
            allocations[index] = (participant, share + 1, remainder)

        for participant, share, _ in allocations:
            if participant["balance"] > _SQLITE_INTEGER_MAX - share:
                raise SisalDistributionError(
                    "La distribuzione Sisal supererebbe il limite degli interi SQLite."
                )

        for participant, share, _ in allocations:
            if not share:
                continue
            user_id = participant["user_id"]
            connection.execute(
                "UPDATE users SET balance = balance + ? WHERE chat_id = ? AND user_id = ?",
                (share, chat_id, user_id),
            )
            connection.execute(
                """INSERT INTO transactions
                   (chat_id, user_id, kind, amount, day, event_key, reference, created_at)
                   VALUES (?, ?, 'sisal_daily_distribution', ?, ?, ?, ?, ?)""",
                (
                    chat_id,
                    user_id,
                    share,
                    day_text,
                    f"sisal:daily:{chat_id}:{day_text}:{user_id}",
                    f"sisal:daily:{day_text}",
                    closed_at,
                ),
            )

    def daily_ranking(self, chat_id: int, day: date | datetime | str) -> list[dict]:
        day_text = self._day_text(day)
        with self._lock:
            group = self._connection.execute(
                "SELECT started_at FROM groups WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            if not group or not group["started_at"]:
                return []
            started_day = self._local_datetime(datetime.fromisoformat(group["started_at"])).date()
            if date.fromisoformat(day_text) < started_day:
                return []
            return self._daily_ranking(self._connection, chat_id, day_text)

    def close_day(
        self, chat_id: int, day: date | datetime | str, at: datetime | None = None
    ) -> list[dict]:
        day_text = self._day_text(day)
        closed_at = self._local_datetime(at).isoformat()
        with self._lock, self._connection:
            group = self._connection.execute(
                "SELECT started_at FROM groups WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            if not group or not group["started_at"]:
                return []
            started_day = self._local_datetime(datetime.fromisoformat(group["started_at"])).date()
            if date.fromisoformat(day_text) < started_day or not self._day_in_season(day_text):
                return []
            row = self._connection.execute(
                "SELECT ranking_json FROM daily_closures WHERE chat_id = ? AND day = ?",
                (chat_id, day_text),
            ).fetchone()
            if row:
                return json.loads(row["ranking_json"])
            self._distribute_sisal_pool(self._connection, chat_id, day_text, closed_at)
            ranking = self._daily_ranking(self._connection, chat_id, day_text)
            self._connection.execute(
                """INSERT INTO daily_closures(chat_id, day, ranking_json, closed_at)
                   VALUES (?, ?, ?, ?)""",
                (chat_id, day_text, json.dumps(ranking, ensure_ascii=False), closed_at),
            )
            return ranking

    def close_pending_days(self, chat_id: int, today: date | datetime) -> list[tuple[str, list[dict]]]:
        today_value = self._local_datetime(today).date() if isinstance(today, datetime) else today
        last_day = min(today_value - timedelta(days=1), date(self.game_year, 12, 24))
        first_day = date(self.game_year, 1, 1)
        with self._lock:
            group = self._connection.execute(
                "SELECT tracking_start_day, started_at FROM groups WHERE chat_id = ?", (chat_id,)
            ).fetchone()
        if not group or not group["started_at"]:
            return []
        if group["tracking_start_day"]:
            first_day = max(first_day, date.fromisoformat(group["tracking_start_day"]))
        first_day = max(first_day, self._local_datetime(datetime.fromisoformat(group["started_at"])).date())
        if last_day < first_day:
            return []
        with self._lock:
            closed = {
                row["day"]
                for row in self._connection.execute(
                    "SELECT day FROM daily_closures WHERE chat_id = ?", (chat_id,)
                ).fetchall()
            }
        results = []
        day_value = first_day
        while day_value <= last_day:
            day_text = day_value.isoformat()
            if day_text not in closed:
                results.append((day_text, self.close_day(chat_id, day_value)))
            day_value += timedelta(days=1)
        return results

    def group_chat_ids(self) -> list[int]:
        with self._lock:
            return [
                row["chat_id"]
                for row in self._connection.execute(
                    "SELECT chat_id FROM groups WHERE started_at IS NOT NULL"
                )
            ]

    def _final_ranking(self, connection: sqlite3.Connection, chat_id: int) -> list[dict]:
        rows = connection.execute(
            """SELECT user_id, username, display_name, balance
               FROM users WHERE chat_id = ?
               ORDER BY balance DESC, display_name COLLATE NOCASE, user_id""",
            (chat_id,),
        ).fetchall()
        return [self._user_dict(row) for row in rows]

    def final_ranking(self, chat_id: int) -> list[dict]:
        with self._lock:
            return self._final_ranking(self._connection, chat_id)

    def _final_activity_rankings(
        self, connection: sqlite3.Connection, chat_id: int
    ) -> dict[str, list[dict]]:
        ranking_queries = {
            "sisal_plays": """SELECT u.user_id, u.username, u.display_name,
                                      COUNT(*) AS plays, SUM(b.cost) AS coins
                               FROM sisal_bets b
                               JOIN users u ON u.chat_id = b.chat_id AND u.user_id = b.user_id
                               JOIN groups g ON g.chat_id = b.chat_id
                               WHERE b.chat_id = ? AND g.started_at IS NOT NULL
                                 AND julianday(b.created_at) >= julianday(g.started_at)
                               GROUP BY u.user_id, u.username, u.display_name
                               ORDER BY plays DESC, u.display_name COLLATE NOCASE, u.user_id
                               LIMIT 3""",
            "sisal_coins": """SELECT u.user_id, u.username, u.display_name,
                                      SUM(b.cost) AS coins, COUNT(*) AS plays
                               FROM sisal_bets b
                               JOIN users u ON u.chat_id = b.chat_id AND u.user_id = b.user_id
                               JOIN groups g ON g.chat_id = b.chat_id
                               WHERE b.chat_id = ? AND g.started_at IS NOT NULL
                                 AND julianday(b.created_at) >= julianday(g.started_at)
                               GROUP BY u.user_id, u.username, u.display_name
                               ORDER BY coins DESC, u.display_name COLLATE NOCASE, u.user_id
                               LIMIT 3""",
            "robbery_wins": """SELECT u.user_id, u.username, u.display_name,
                                       COUNT(*) AS games
                                FROM robberies r
                                JOIN users u ON u.chat_id = r.chat_id AND u.user_id = r.attacker_id
                                JOIN groups g ON g.chat_id = r.chat_id
                                WHERE r.chat_id = ? AND r.outcome = 'vittoria'
                                  AND g.started_at IS NOT NULL
                                  AND julianday(r.created_at) >= julianday(g.started_at)
                                GROUP BY u.user_id, u.username, u.display_name
                                ORDER BY games DESC, u.display_name COLLATE NOCASE, u.user_id
                                LIMIT 3""",
            "robbery_losses": """SELECT u.user_id, u.username, u.display_name,
                                          COUNT(*) AS games
                                   FROM robberies r
                                   JOIN users u ON u.chat_id = r.chat_id AND u.user_id = r.attacker_id
                                   JOIN groups g ON g.chat_id = r.chat_id
                                   WHERE r.chat_id = ? AND r.outcome = 'perdita'
                                     AND g.started_at IS NOT NULL
                                     AND julianday(r.created_at) >= julianday(g.started_at)
                                   GROUP BY u.user_id, u.username, u.display_name
                                   ORDER BY games DESC, u.display_name COLLATE NOCASE, u.user_id
                                   LIMIT 3""",
            "robbery_defeats": """SELECT u.user_id, u.username, u.display_name,
                                           COUNT(*) AS games
                                    FROM robberies r
                                    JOIN users u ON u.chat_id = r.chat_id AND u.user_id = r.attacker_id
                                    JOIN groups g ON g.chat_id = r.chat_id
                                    WHERE r.chat_id = ? AND r.outcome = 'disfatta'
                                      AND g.started_at IS NOT NULL
                                      AND julianday(r.created_at) >= julianday(g.started_at)
                                    GROUP BY u.user_id, u.username, u.display_name
                                    ORDER BY games DESC, u.display_name COLLATE NOCASE, u.user_id
                                    LIMIT 3""",
            "generosity": """SELECT u.user_id, u.username, u.display_name,
                                      SUM(-t.amount) AS coins
                               FROM transactions t
                               JOIN users u ON u.chat_id = t.chat_id AND u.user_id = t.user_id
                               JOIN groups g ON g.chat_id = t.chat_id
                               WHERE t.chat_id = ? AND t.kind = 'transfer_out'
                                 AND g.started_at IS NOT NULL
                                 AND julianday(t.created_at) >= julianday(g.started_at)
                               GROUP BY u.user_id, u.username, u.display_name
                               ORDER BY coins DESC, u.display_name COLLATE NOCASE, u.user_id
                               LIMIT 3""",
        }
        return {
            ranking_name: [dict(row) for row in connection.execute(query, (chat_id,)).fetchall()]
            for ranking_name, query in ranking_queries.items()
        }

    def finalize_game(self, chat_id: int, at: datetime | None = None) -> dict:
        finished_at = self._local_datetime(at).isoformat()
        with self._lock, self._connection:
            existing = self._connection.execute(
                "SELECT ranking_json FROM final_results WHERE chat_id = ?", (chat_id,)
            ).fetchone()
            if existing:
                ranking = json.loads(existing["ranking_json"])
            else:
                ranking = self._final_ranking(self._connection, chat_id)
                self._connection.execute(
                    "INSERT INTO final_results(chat_id, ranking_json, finished_at) VALUES (?, ?, ?)",
                    (chat_id, json.dumps(ranking, ensure_ascii=False), finished_at),
                )
            activity_rankings = self._final_activity_rankings(self._connection, chat_id)
        winner_balance = ranking[0]["balance"] if ranking else None
        winners = [user for user in ranking if user["balance"] == winner_balance] if ranking else []
        return {
            "ranking": ranking,
            "winners": winners,
            "winning_balance": winner_balance,
            "activity_rankings": activity_rankings,
        }

    def enqueue_outbound_message(self, chat_id: int, text: str, options_json: str) -> int:
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """INSERT INTO outbound_messages(chat_id, text, options_json)
                   VALUES (?, ?, ?)""",
                (chat_id, text, options_json),
            )
            return int(cursor.lastrowid)

    def list_pending_outbound_messages(
        self, *, now: float | None = None, include_delayed: bool = True
    ) -> list[dict]:
        query = "SELECT * FROM outbound_messages WHERE status = 'pending'"
        parameters = ()
        if not include_delayed:
            query += " AND next_attempt_at <= ?"
            parameters = (time.time() if now is None else now,)
        query += " ORDER BY id"
        with self._lock:
            rows = self._connection.execute(query, parameters).fetchall()
            return [dict(row) for row in rows]

    def list_failed_outbound_messages(self) -> list[dict]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM outbound_messages WHERE status = 'failed' ORDER BY id"
            ).fetchall()
            return [dict(row) for row in rows]

    def delete_outbound_message(self, message_id: int) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "DELETE FROM outbound_messages WHERE id = ?", (message_id,)
            )

    def retry_outbound_message(
        self, message_id: int, delay: float, error: str
    ) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                """UPDATE outbound_messages
                   SET attempts = attempts + 1, next_attempt_at = ?, last_error = ?
                   WHERE id = ? AND status = 'pending'""",
                (time.time() + delay, error, message_id),
            )

    def fail_outbound_message(self, message_id: int, error: str) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                """UPDATE outbound_messages
                   SET status = 'failed', attempts = attempts + 1, last_error = ?
                   WHERE id = ? AND status = 'pending'""",
                (error, message_id),
            )
