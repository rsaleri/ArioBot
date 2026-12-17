"""Persistent delivery of Telegram text messages."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from datetime import timedelta
from typing import Any

import telegram
from telegram import TelegramObject
from telegram._utils import defaultvalue
from telegram._utils.defaultvalue import DefaultValue
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError
from telegram.ext import ExtBot

from .game import GameStore


LOGGER = logging.getLogger(__name__)
_BASE_RETRY_SECONDS = 5
_MAX_RETRY_SECONDS = 60 * 60
_TELEGRAM_TYPE_KEY = "__telegram_type__"
_DEFAULT_VALUE_KEY = "__default_value__"
_DEFAULT_VALUE_SENTINELS = {
    name: getattr(defaultvalue, name)
    for name in dir(defaultvalue)
    if isinstance(getattr(defaultvalue, name), DefaultValue)
}
_DEFAULT_VALUE_NAMES = {
    id(value): name for name, value in _DEFAULT_VALUE_SENTINELS.items()
}
_SEND_MESSAGE_SIGNATURE = inspect.signature(ExtBot.send_message)


def _encode_value(value: Any) -> Any:
    if isinstance(value, DefaultValue):
        sentinel_name = _DEFAULT_VALUE_NAMES.get(id(value))
        if sentinel_name is None:
            raise TypeError("DefaultValue Telegram non riconosciuto")
        return {_DEFAULT_VALUE_KEY: sentinel_name}
    if isinstance(value, TelegramObject):
        return {
            _TELEGRAM_TYPE_KEY: type(value).__name__,
            "data": _encode_value(value.to_dict()),
        }
    if isinstance(value, dict):
        return {key: _encode_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_encode_value(item) for item in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    raise TypeError(f"Parametro Telegram non serializzabile: {type(value).__name__}")


def _decode_value(value: Any, bot: ExtBot) -> Any:
    if isinstance(value, dict):
        if set(value) == {_DEFAULT_VALUE_KEY}:
            return _DEFAULT_VALUE_SENTINELS[value[_DEFAULT_VALUE_KEY]]
        if set(value) == {_TELEGRAM_TYPE_KEY, "data"}:
            telegram_type = getattr(telegram, value[_TELEGRAM_TYPE_KEY], None)
            if not isinstance(telegram_type, type) or not issubclass(
                telegram_type, TelegramObject
            ):
                raise ValueError(f"Tipo Telegram non supportato: {value[_TELEGRAM_TYPE_KEY]}")
            return telegram_type.de_json(_decode_value(value["data"], bot), bot=bot)
        return {key: _decode_value(item, bot) for key, item in value.items()}
    if isinstance(value, list):
        return [_decode_value(item, bot) for item in value]
    return value


class PersistentOutboxBot(ExtBot):
    """Stores text sends in SQLite and retries them independently of updates."""

    def __init__(self, token: str, store: GameStore) -> None:
        super().__init__(token)
        self._outbox_store = store
        self._outbox_lock = asyncio.Lock()

    async def send_message(self, chat_id: int | str, text: str, *args, **kwargs):
        arguments = _SEND_MESSAGE_SIGNATURE.bind(self, chat_id, text, *args, **kwargs).arguments
        arguments = dict(arguments)
        arguments.pop("self", None)
        chat_id = arguments.pop("chat_id")
        text = arguments.pop("text")
        options_json = json.dumps(
            _encode_value(arguments), ensure_ascii=False, separators=(",", ":")
        )

        async with self._outbox_lock:
            message_id = self._outbox_store.enqueue_outbound_message(
                chat_id, text, options_json
            )
            queued_message = {
                "id": message_id,
                "chat_id": chat_id,
                "text": text,
                "options_json": options_json,
                "attempts": 0,
            }
            return await self._deliver(queued_message)

    async def flush_pending(self, *, include_delayed: bool = False) -> int:
        """Attempts queued messages in order and returns the successful send count."""
        sent = 0
        async with self._outbox_lock:
            messages = self._outbox_store.list_pending_outbound_messages(
                include_delayed=include_delayed
            )
            for message in messages:
                if await self._deliver(message) is not None:
                    sent += 1
        return sent

    async def _deliver(self, message: dict) -> Any:
        try:
            options = _decode_value(json.loads(message["options_json"]), self)
            result = await super().send_message(
                chat_id=message["chat_id"], text=message["text"], **options
            )
        except (BadRequest, Forbidden) as error:
            error_text = f"{type(error).__name__}: {error}"[:1000]
            self._outbox_store.fail_outbound_message(message["id"], error_text)
            LOGGER.error(
                "Errore Telegram permanente; messaggio outbox=%s conservato: %s",
                message["id"],
                error_text,
            )
            return None
        except (RetryAfter, NetworkError) as error:
            attempts = message["attempts"] + 1
            if isinstance(error, RetryAfter):
                retry_after = error.retry_after
                if isinstance(retry_after, timedelta):
                    delay = retry_after.total_seconds()
                else:
                    delay = float(retry_after)
                delay = max(1.0, delay)
            else:
                delay = min(_BASE_RETRY_SECONDS * 2 ** (attempts - 1), _MAX_RETRY_SECONDS)
            error_text = f"{type(error).__name__}: {error}"[:1000]
            self._outbox_store.retry_outbound_message(message["id"], delay, error_text)
            LOGGER.warning(
                "Invio Telegram non riuscito; messaggio outbox=%s riprovabile tra %.0f s: %s",
                message["id"],
                delay,
                error_text,
            )
            return None
        except TelegramError as error:
            error_text = f"{type(error).__name__}: {error}"[:1000]
            self._outbox_store.fail_outbound_message(message["id"], error_text)
            LOGGER.error(
                "Errore Telegram permanente; messaggio outbox=%s conservato: %s",
                message["id"],
                error_text,
            )
            return None
        except Exception as error:
            error_text = f"{type(error).__name__}: {error}"[:1000]
            self._outbox_store.fail_outbound_message(message["id"], error_text)
            LOGGER.exception(
                "Impossibile elaborare il messaggio outbox=%s; conservato come fallito",
                message["id"],
            )
            return None

        self._outbox_store.delete_outbound_message(message["id"])
        return result