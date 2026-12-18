"""Telegram handlers and scheduling for the ArioCoin game."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import tempfile
from datetime import date, datetime, time, timedelta
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    MessageReactionHandler,
    filters,
)

from .game import (
    ANONYMOUS_ADMIN_ID,
    GameError,
    GameStore,
    InactiveGame,
    InsufficientFunds,
    InvalidSisalBet,
    InvalidTransfer,
    SisalDayClosed,
    SisalDisabled,
    UnknownUser,
)
from .outbox import PersistentOutboxBot

LOGGER = logging.getLogger(__name__)
_SQLITE_INTEGER_MAX = (1 << 63) - 1
_POLYGEN_EXECUTABLE = Path(__file__).resolve().parents[1] / "polygen" / "polygen"
_POLYGEN_GRAMMAR = Path(__file__).resolve().parents[1] / "polygen" / "ario.grm"
_CAMUSSO_GRAMMAR = Path(__file__).resolve().parents[1] / "polygen" / "camusso.grm"
_ALBERT_COREY_GRAMMAR = Path(__file__).resolve().parents[1] / "polygen" / "albertcorey.grm"


HELP_TEXT = (
    "🎮 *ArioCoin: regole del gioco*\n\n"
    "🪙 *Come si gioca*\n"
    "• Un amministratore avvia il gioco nel gruppo con /start.\n"
    "• Chiunque scriva un messaggio dopo l'avvio diventa un partecipante e gli vengono assegnati 50 ArioCoin.\n\n"
    "💸 *Come ottengo altri ArioCoin?* \n"
    "• Tramite le reaction che gli altri mettono ai tuoi commenti (🔥, ❤️, 🎄, ecc...)\n"
    "• Non tutte le reaction danno punti, solamente _la reaction del giorno_\n\n"
    "😨 *E qual è la reaction del giorno?*\n"
    "• È un segreto!\n"
    "• Ogni reaction del giorno ricevuta su un tuo messaggio vale 10 ArioCoin; se viene rimossa, i punti vengono stornati.\n"
    "• Non puoi assegnarti punti reagendo ai tuoi messaggi... cioè, puoi reagire "
    "ai tuoi messaggi cercando di darti la reaction del giorno, _ma io non lo consiglio_ 😏.\n"
    "• La reaction cambia ogni giorno: usa /indizio e prova a indovinare quale potrebbe essere.\n"
    "• Vuoi un esempio? Ma quanto sei ricchione! (in questo caso la reaction potrebbe essere una di queste 🌭, 🍌, 💅, 🦄)\n"
    "• La classifica del giorno si chiude a mezzanotte.\n\n"
    "⚙ *Comandi*\n"
    "• `/invia @username quantità` (anche senza `@`) o `/invia ID quantità`. In alternativa, "
    "rispondi a un messaggio del destinatario con `/invia quantità`. Così puoi convincere "
    "qualcuno a darti ragione comprandone l'appoggio.\n"
    "• `/ruba @username quantità` (anche senza `@`) o `/ruba ID quantità`; puoi anche "
    "usare una menzione o rispondere a un messaggio con `/ruba quantità`. Fa partire una sfida a dadi in stile Risiko spiegata più sotto.\n"
    "• `/classifica` mostra i saldi con i nomi visualizzati, senza menzioni Telegram.\n"
    "• `/sisal` fa scegliere al bot da 1 a 5 numeri casuali per 1 ArioCoin; `/sisal 1 2 3` punta i numeri indicati, se un amministratore ha attivato il Sisal.\n"
    "• `/startSisal` e `/stopSisal` attivano o disattivano il Sisal nel gruppo (solo amministratori).\n"
    "• `/camusso` genera una frase dell'appuntato Camusso nel gruppo, anche prima dell'avvio della partita.\n"
    "• `/help` mostra queste informazioni.\n\n"
    "🎰 *Sisal*\n"
    "• Senza numeri il bot ne sceglie da 1 a 5 a caso e la puntata costa 1 ArioCoin; scegliendoli, il costo è 1, 2, 4, 8 o 16 ArioCoin per 1, 2, 3, 4 o 5 numeri.\n"
    "• Vengono estratti 6 numeri distinti tra 1 e 50; i premi per 1, 2, 3, 4 o 5 numeri indovinati sono rispettivamente 3, 11, 112, 3.220 e 353.130 ArioCoin.\n"
    "• A mezzanotte le puntate del giorno vengono redistribuite tra i partecipanti: chi ha il saldo più basso riceve una quota maggiore.\n\n"
    "🎲 *Sfida a dadi*\n"
    "• `vittoria` se i 3 dadi dell'attaccante battono i 3 del difensore e la somma indicata viene vinta dall'attaccante\n"
    "• `patta` se solo 2 dadi dell'attaccante battono quelli del difensore e nessun ArioCoin passa di mano\n"
    "• `perdita` se un solo dado dell'attaccante batte quelli del difensore l'attaccante perde la somma indicata a favore del difensore\n"
    "• `disfatta` se nessun dado dell'attaccante batte il difensore l'attaccante perde il doppio della somma indicata a favore del difensore\n"
    "• in caso di valori uguali vince chi difende (come nel Risiko)\n\n"
    "🏁 *Fine partita*\n"
    "Il gioco termina alla mezzanotte tra il 24 e il 25 dicembre: vince chi ha più ArioCoin."
    "\n\n\nNO NON SONO TAGGABILE PER RIASSUMERTI QUELLO CHE NON HAI VOGLIA DI LEGGERE, NEGRO ANALFABETA!"
)


def _store(context: ContextTypes.DEFAULT_TYPE) -> GameStore:
    return context.application.bot_data["game_store"]


def _is_group(update: Update) -> bool:
    return bool(update.effective_chat and update.effective_chat.type in ("group", "supergroup"))


def _display_name(user) -> str:
    return " ".join(part for part in (user.first_name, user.last_name) if part) or user.username or str(user.id)


def _html_user_name(user: dict) -> str:
    if user["username"]:
        return f"@{escape(user['username'])}"
    return (
        f'<a href="tg://user?id={user["user_id"]}">'
        f'{escape(user["display_name"])}</a>'
    )


def _parse_positive_sqlite_integer(value: str) -> int | None:
    if not value.isascii() or not value.isdecimal():
        return None
    try:
        number = int(value)
    except ValueError:
        return None
    return number if 0 < number <= _SQLITE_INTEGER_MAX else None


def _parse_transfer_target(value: str) -> int | str | None:
    recipient_id = _parse_positive_sqlite_integer(value)
    if recipient_id is not None:
        return recipient_id
    if value.isascii() and value.isdecimal():
        return None
    username = value[1:] if value.startswith("@") else value
    if (
        not username
        or not username.isascii()
        or not username[0].isalpha()
        or not all(character.isalnum() or character == "_" for character in username)
    ):
        return None
    return username


def _text_mention_recipient_id(message, amount: str) -> tuple[bool, int | None]:
    text = getattr(message, "text", None)
    entities = getattr(message, "entities", None) or []
    if not text:
        return False, None
    stripped_text = text.rstrip()
    if not stripped_text.endswith(amount):
        return False, None
    amount_start = len(stripped_text[: -len(amount)].encode("utf-16-le")) // 2
    command = next((entity for entity in entities if entity.type == "bot_command"), None)
    if command:
        command_end = command.offset + command.length
    else:
        command_text = text.split(maxsplit=1)[0]
        command_end = len(command_text.encode("utf-16-le")) // 2
    mentions = [
        entity
        for entity in entities
        if entity.type == "text_mention"
        and entity.offset >= command_end
        and entity.offset + entity.length <= amount_start
    ]
    if not mentions:
        return False, None
    if len(mentions) != 1:
        return True, None
    user = getattr(mentions[0], "user", None)
    user_id = _parse_positive_sqlite_integer(str(user.id)) if user else None
    return True, user_id


def _format_daily(ranking: list[dict], day_text: str) -> str:
    if not ranking:
        return f"🏁 Classifica del {day_text}: oggi nessuno ha ottenuto punti."
    lines = [f"🏁 <b>Classifica del {day_text}</b>"]
    for position, user in enumerate(ranking, start=1):
        name = _html_user_name(user)
        lines.append(f"{position}. {name} — {user['coins']} ArioCoin guadagnati")
    return "\n".join(lines)


def _format_activity_rankings(rankings: dict) -> str:
    sections = (
        ("🎰 Più giocate a /sisal", "sisal_plays", "{plays} {play_word} — {coins} ArioCoin puntati"),
        ("🪙 Più ArioCoin giocati a /sisal", "sisal_coins", "{coins} ArioCoin giocati — {plays} {play_word}"),
        ("🎲 Più vittorie cercando di rubare con /ruba", "robbery_wins", "{games} vittorie"),
        ("🎲 Più sconfitte cercando di rubare con /ruba", "robbery_losses", "{games} sconfitte"),
        ("💥 Più disfatte cercando di rubare con /ruba", "robbery_defeats", "{games} disfatte"),
        ("🎁 Più munifici con /invia", "generosity", "{coins} ArioCoin regalati"),
    )
    formatted_sections = []
    for title, ranking_name, detail_template in sections:
        ranking = rankings.get(ranking_name, [])[:3]
        lines = [f"<b>{title}</b>"]
        if not ranking:
            lines.append("Nessun partecipante.")
        else:
            for position, user in enumerate(ranking, start=1):
                name = _html_user_name(user)
                play_word = "giocata" if user.get("plays") == 1 else "giocate"
                details = detail_template.format(**user, play_word=play_word)
                lines.append(f"{position}. {name} — {details}")
        formatted_sections.append("\n".join(lines))
    return "\n\n".join(formatted_sections)


def _format_final(result: dict) -> str:
    if not result["winners"]:
        text = "🏆 L'asta è terminata, nessun negro è stato acquistato... Che vergogna..."
    else:
        names = ", ".join(_html_user_name(user) for user in result["winners"])
        text = f"🏆 <b>Il gioco è terminato!</b> Vince {names} con {result['winning_balance']} ArioCoin."
        if len(result["winners"]) > 1:
            text = f"🏆 <b>Il gioco è terminato!</b> Pareggio: {names}, con {result['winning_balance']} ArioCoin."
    return f"{text}\n\n{_format_activity_rankings(result.get('activity_rankings', {}))}"


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if _is_group(update):
        await update.effective_message.reply_text(HELP_TEXT, parse_mode=ParseMode.MARKDOWN)


async def _authorize_group_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    chat = update.effective_chat
    message = update.effective_message
    actor = update.effective_user
    if not chat or not message:
        return False

    sender_chat = message.sender_chat
    if sender_chat:
        is_anonymous_group_admin = (
            sender_chat.id == chat.id and not message.is_automatic_forward
        )
        if not is_anonymous_group_admin:
            await message.reply_text(
                "❌ Solo i master nigga del gruppo possono usare questo comando, torna a miscelare molotov con latte di suocera."
            )
            return False
        return True

    if not actor:
        return False
    try:
        administrators = await context.bot.get_chat_administrators(chat.id)
    except TelegramError as error:
        LOGGER.warning(
            "Unable to verify administrator status for chat %s: %s",
            chat.id,
            error,
        )
        await message.reply_text(
            "Non riesco a verificare i privilegi di amministratore con Telegram. "
            "Negro, chi cazzo sei?!?."
        )
        return False
    if not any(administrator.user.id == actor.id for administrator in administrators):
        await message.reply_text("❌ Solo i master nigga del gruppo possono usare questo comando, torna a miscelare molotov con latte di suocera.")
        return False
    return True


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_group(update):
        if update.effective_message:
            await update.effective_message.reply_text("Questo comando può essere usato solo in un gruppo.")
        return
    chat = update.effective_chat
    actor = update.effective_user
    message = update.effective_message
    if not chat or not message:
        return

    if not await _authorize_group_admin(update, context):
        return

    store = _store(context)
    try:
        started = store.start_game(chat.id, message.date)
    except InactiveGame as error:
        await message.reply_text(str(error))
        return
    if started:
        await message.reply_text("🎮 Il gioco è iniziato! Da ora i messaggi del gruppo partecipano al Cala Cadone Crismas Spècial!.")
    else:
        await message.reply_text("Negro, sei più in ritardo del postino cubano dissenterico! Il gioco è già stato avviato in questo gruppo!")


async def _set_sisal_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    enabled: bool,
) -> None:
    if not _is_group(update):
        if update.effective_message:
            await update.effective_message.reply_text("Questo comando può essere usato solo in un gruppo.")
        return
    if not await _authorize_group_admin(update, context):
        return
    chat = update.effective_chat
    message = update.effective_message
    _store(context).set_sisal_enabled(chat.id, enabled, message.date)
    if enabled:
        await message.reply_text("🎰 Sisal attivato in questo gruppo. Più negri entrano, più bestie si vedono!\n"
                                 "Usate `/sisal` per una giocata casuale da 1 ArioCoin o `/sisal numero numero...` per scegliere i numeri\n"
                                 "In /help ci sono costi e possibili vincite")
    else:
        await message.reply_text("🎰 Avete rotto il cazzo una volta di troppo, eh, negri? E allora basta Sisal per voi!")


async def start_sisal_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _set_sisal_command(update, context, True)


async def stop_sisal_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _set_sisal_command(update, context, False)


async def sisal_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_group(update):
        return
    message = update.effective_message
    chat = update.effective_chat
    actor = update.effective_user
    if not message:
        return
    if message.sender_chat:
        await message.reply_text("Ohi mongoplettico, questo gioco è solo per gli utenti, non per le chat.")
        return
    if not actor:
        return
    if len(context.args) > 5:
        await message.reply_text("Se non sai contare forse è meglio se non giochi... Devi scrivere così: /sisal [numero ...] — scegli da 1 a 5 numeri diversi tra 1 e 50 oppure lascia vuoto per una giocata casuale da 1 ArioCoin.")
        return
    numbers = []
    for argument in context.args:
        if not argument.isascii() or not argument.isdecimal():
            await message.reply_text("Pensa a un numero da 1 a 50. Sai cos'è un numero, negro? Ecco, usa quelli.")
            return
        try:
            number = int(argument)
        except ValueError:
            await message.reply_text("Negropagliaccio, sai cos'è un numero da 1 a 50?")
            return
        if not 1 <= number <= 50:
            await message.reply_text("Ghesboro, ma sai contare da 1 a 50?")
            return
        numbers.append(number)
    if len(set(numbers)) != len(numbers):
        await message.reply_text("È arrivato il gran visir di tutte le bestie! Devi giocare numeri diversi, coglione!")
        return

    store = _store(context)
    store.record_message(
        chat.id,
        message.message_id,
        actor.id,
        actor.username,
        _display_name(actor),
        message.date,
    )
    try:
        result = store.sisal(
            chat.id,
            actor.id,
            numbers,
            at=message.date,
            event_key=str(update.update_id) if update.update_id is not None else None,
        )
    except (
        InactiveGame,
        SisalDayClosed,
        SisalDisabled,
        InsufficientFunds,
        InvalidSisalBet,
        UnknownUser,
    ) as error:
        await message.reply_text(str(error))
        return

    matched = result["matched_numbers"]
    match_text = ", ".join(map(str, matched)) if matched else "nessuno"
    outcome = (
        f"🎉 Hai vinto {result['prize']} ArioCoin!"
        if result["prize"]
        else "Nessuna vincita questa volta."
    )
    await message.reply_text(
        f"🎰 Sisal{' (risultato già registrato)' if result['duplicate'] else ''}\n"
        f"Numeri giocati: {', '.join(map(str, result['numbers']))}\n"
        f"Numeri estratti: {', '.join(map(str, result['drawn_numbers']))}\n"
        f"Numeri indovinati ({result['matches']}): {match_text}\n"
        f"Puntata: {result['cost']} ArioCoin. {outcome}\n"
        f"Saldo: {result['user']['balance']} ArioCoin."
    )


async def hint_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_group(update):
        return
    store = _store(context)
    now = datetime.now(store.timezone)
    if not store.is_group_started(update.effective_chat.id):
        await update.effective_message.reply_text(
            "Riesci a tenerlo nelle mutande PER CINQUE MINUTI?!? Un master nigga deve avviare il gioco con /start prima!"
        )
        return
    if not store.is_group_active(update.effective_chat.id, now):
        await update.effective_message.reply_text("Il gioco non è attivo, negro! Torna a fare il tuo lavoro!")
        return
    hint = store.get_hint(update.effective_chat.id, now.date())
    await update.effective_message.reply_text(f"🕵️ Indizio di oggi: {hint}")


async def _money_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    operation: str,
) -> None:
    command_name = "transfer" if operation == "transfer" else "robbery"
    command_text = "invia" if operation == "transfer" else "ruba"
    chat = update.effective_chat
    actor = update.effective_user
    update_id = getattr(update, "update_id", None)
    chat_id = chat.id if chat else None
    sender_id = actor.id if actor else None
    LOGGER.info(
        "%s received update_id=%s chat_id=%s sender_id=%s",
        command_name,
        update_id,
        chat_id,
        sender_id,
    )
    if not _is_group(update):
        LOGGER.info("%s rejected update_id=%s chat_id=%s reason=not_group", command_name, update_id, chat_id)
        return
    message = update.effective_message
    if not message:
        LOGGER.info("%s rejected update_id=%s chat_id=%s reason=missing_message", command_name, update_id, chat_id)
        return
    if message.sender_chat:
        LOGGER.info(
            "%s rejected update_id=%s chat_id=%s reason=sender_is_chat sender_chat_id=%s",
            command_name,
            update_id,
            chat_id,
            message.sender_chat.id,
        )
        await message.reply_text("Oh, scemopagliaccio, questo è un gioco a cui partecipano gli utenti, non le chat! Ma guarda te 'sti negri...")
        return
    if not actor:
        LOGGER.info("%s rejected update_id=%s chat_id=%s reason=missing_sender", command_name, update_id, chat_id)
        return
    usage = (
        "Allora lelo, ora te lo rispiego piano piano per venire incontro alle tue facoltà mentali.\n"
        f"Il comando è: /{command_text} @username (con o senza @, dipende se il destinatario ce l'ha) numero_di_ArioCoin\n"
        f"Oppure rispondi a un suo messaggio con /{command_text} numero_di_ArioCoin senza dover specificare il nome.\n"
        "Ce la facciamo o ti serve un PowerPoint?"
    )
    recipient_log = None
    if len(context.args) >= 2:
        amount = _parse_positive_sqlite_integer(context.args[-1])
        is_text_mention, mentioned_id = _text_mention_recipient_id(message, context.args[-1])
        if is_text_mention:
            recipient_source = "text_mention"
            recipient_id = mentioned_id
            recipient_log = mentioned_id
        elif len(context.args) == 2:
            recipient_id = _parse_transfer_target(context.args[0])
            if isinstance(recipient_id, int):
                recipient_source = "user_id"
                recipient_log = recipient_id
            elif isinstance(recipient_id, str):
                recipient_source = "username"
                recipient_log = recipient_id
            else:
                recipient_source = "invalid_target"
        else:
            recipient_id = None
            recipient_source = "invalid_arguments"
    elif len(context.args) == 1:
        replied_message = message.reply_to_message
        if not replied_message:
            LOGGER.info(
                "%s rejected update_id=%s chat_id=%s sender_id=%s reason=missing_reply",
                command_name,
                update_id,
                chat_id,
                sender_id,
            )
            await message.reply_text(usage)
            return
        if replied_message.sender_chat:
            LOGGER.info(
                "%s rejected update_id=%s chat_id=%s sender_id=%s reason=reply_to_chat recipient_chat_id=%s",
                command_name,
                update_id,
                chat_id,
                sender_id,
                replied_message.sender_chat.id,
            )
            await message.reply_text("Il destinatario deve essere un utente, non una chat, mongoloide!")
            return
        recipient_user = replied_message.from_user
        recipient_id = (
            _parse_positive_sqlite_integer(str(recipient_user.id)) if recipient_user else None
        )
        recipient_source = "reply"
        recipient_log = recipient_id
        amount = _parse_positive_sqlite_integer(context.args[0])
    else:
        LOGGER.info(
            "%s rejected update_id=%s chat_id=%s sender_id=%s reason=invalid_argument_count argument_count=%s",
            command_name,
            update_id,
            chat_id,
            sender_id,
            len(context.args),
        )
        await message.reply_text(usage)
        return
    if recipient_id is None or amount is None:
        LOGGER.info(
            "%s rejected update_id=%s chat_id=%s sender_id=%s reason=invalid_input recipient_source=%s recipient=%s amount=%s",
            command_name,
            update_id,
            chat_id,
            sender_id,
            recipient_source,
            recipient_log,
            amount,
        )
        await message.reply_text("Seeeeeeeee vabbé... È arrivato il capo dei negri è arrivato...")
        return
    LOGGER.info(
        "%s parsed update_id=%s chat_id=%s sender_id=%s recipient_source=%s recipient=%s amount=%s",
        command_name,
        update_id,
        chat_id,
        sender_id,
        recipient_source,
        recipient_log,
        amount,
    )
    store = _store(context)
    try:
        if operation == "transfer":
            result = store.transfer(
                chat_id,
                actor.id,
                recipient_id,
                amount,
                at=datetime.now(store.timezone),
                event_key=str(update_id),
            )
        else:
            result = store.rob(
                chat_id,
                actor.id,
                recipient_id,
                amount,
                at=datetime.now(store.timezone),
                event_key=str(update_id),
            )
    except (GameError, InactiveGame, InsufficientFunds, InvalidTransfer, UnknownUser) as error:
        LOGGER.info(
            "%s rejected update_id=%s chat_id=%s sender_id=%s recipient=%s amount=%s reason=game_error error_type=%s",
            command_name,
            update_id,
            chat_id,
            sender_id,
            recipient_log,
            amount,
            type(error).__name__,
        )
        await message.reply_text(str(error))
        return
    except Exception:
        LOGGER.exception(
            "%s failed update_id=%s chat_id=%s sender_id=%s recipient=%s amount=%s",
            command_name,
            update_id,
            chat_id,
            sender_id,
            recipient_log,
            amount,
        )
        raise
    recipient = result["recipient"] if operation == "transfer" else result["defender"]
    if result.get("duplicate"):
        LOGGER.info(
            "%s duplicate update_id=%s chat_id=%s sender_id=%s recipient_id=%s amount=%s",
            command_name,
            update_id,
            chat_id,
            sender_id,
            recipient["user_id"],
            result["amount"],
        )
    else:
        LOGGER.info(
            "%s completed update_id=%s chat_id=%s sender_id=%s recipient_id=%s amount=%s recipient_balance=%s",
            command_name,
            update_id,
            chat_id,
            sender_id,
            recipient["user_id"],
            result["amount"],
            recipient["balance"],
        )
    if operation == "transfer":
        await update.effective_message.reply_text(
            f"✅ Inviati {result['amount']} ArioCoin a {_html_user_name(recipient)}. "
            f"Saldo destinatario: {recipient['balance']}.",
            parse_mode=ParseMode.HTML,
        )
        return

    attacker_name = _html_user_name(result["attacker"])
    defender_name = _html_user_name(result["defender"])
    outcome_messages = {
        "vittoria": f"L'attaccante ruba {result['amount']} ArioCoin.",
        "patta": "Patta: non succede nulla.",
        "perdita": f"L'attaccante perde {result['amount']} ArioCoin.",
        "disfatta": f"L'attaccante perde {result['amount'] * 2} ArioCoin.",
    }
    await update.effective_message.reply_text(
        f"🎲 Sfida tra {attacker_name} (attaccante) e {defender_name} (attaccato)\n"
        f"Dadi attaccante: {', '.join(map(str, result['attacker_dice']))}\n"
        f"Dadi attaccato: {', '.join(map(str, result['defender_dice']))}\n"
        f"Risultato: <b>{result['outcome'].capitalize()}</b>. {outcome_messages[result['outcome']]}\n"
        f"Saldi — attaccante: {result['attacker']['balance']}, "
        f"attaccato: {result['defender']['balance']} ArioCoin.",
        parse_mode=ParseMode.HTML,
    )


async def transfer_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _money_command(update, context, "transfer")


async def rob_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _money_command(update, context, "robbery")


async def leaderboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_group(update):
        return
    store = _store(context)
    if not store.is_group_started(update.effective_chat.id):
        await update.effective_message.reply_text(
            "Riesci a tenerlo nelle mutande PER CINQUE MINUTI?!? Un master nigga deve avviare il gioco con /start prima!"
        )
        return
    ranking = store.final_ranking(update.effective_chat.id)
    if not ranking:
        await update.effective_message.reply_text("Non c'è un cazzo da vedere, circolare! Negro!")
        return
    lines = ["💰 <b>Classifica ArioCoin</b>"]
    for position, user in enumerate(ranking, start=1):
        name = escape(user["display_name"])
        lines.append(f"{position}. {name} — {user['balance']} ArioCoin")
    await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def capture_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if (
        not message
        or message.sender_chat
        or not user
        or user.id == ANONYMOUS_ADMIN_ID
        or not chat
        or chat.type not in ("group", "supergroup")
    ):
        return
    store = _store(context)
    store.record_message(
        chat.id,
        message.message_id,
        user.id,
        user.username,
        _display_name(user),
        message.date,
    )


def _generate_polygen_reply(grammar_path: Path = _POLYGEN_GRAMMAR) -> str:
    with tempfile.TemporaryDirectory(prefix="ariobot-polygen-") as directory:
        grammar = Path(directory) / grammar_path.name
        shutil.copyfile(grammar_path, grammar)
        result = subprocess.run(
            [str(_POLYGEN_EXECUTABLE), str(grammar)],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        response = result.stdout.strip()
        if not response:
            raise RuntimeError("PolyGen ha prodotto una risposta vuota")
        return response


async def camusso_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not message or not _is_group(update):
        return
    try:
        response = await asyncio.to_thread(_generate_polygen_reply, _CAMUSSO_GRAMMAR)
    except (OSError, subprocess.SubprocessError, RuntimeError):
        LOGGER.exception("Impossibile generare la risposta al comando /camusso con PolyGen")
        response = "Datti una calmata, negro. Al momento sono più stupido di Emma, e ho detto tutto!"
    await message.reply_text(response)


async def sticker_response(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    sticker = getattr(message, "sticker", None) if message else None
    if (
        not _is_group(update)
        or not sticker
        or getattr(sticker, "set_name", None) != "PrliatorClub"
    ):
        return
    emoji = getattr(sticker, "emoji", None)
    if emoji == "🥷":
        await camusso_command(update, context)
        return
    if emoji == "💦":
        grammar = _ALBERT_COREY_GRAMMAR
    elif emoji == "💬":
        grammar = None
    else:
        return
    try:
        if grammar:
            response = await asyncio.to_thread(_generate_polygen_reply, grammar)
        else:
            response = await asyncio.to_thread(_generate_polygen_reply)
    except (OSError, subprocess.SubprocessError, RuntimeError):
        LOGGER.exception("Impossibile generare la risposta allo sticker con PolyGen")
        response = "Datti una calmata, negro. Al momento sono più stupido di Emma, e ho detto tutto!"
    await message.reply_text(response)


def _reaction_key(reaction) -> str:
    emoji = getattr(reaction, "emoji", None)
    if emoji:
        return emoji
    custom_id = getattr(reaction, "custom_emoji_id", None)
    return f"custom:{custom_id}" if custom_id else ""


async def reaction_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    reaction_update = update.message_reaction
    if not reaction_update:
        LOGGER.info("reaction update ignored update_id=%s reason=no_reaction_data", update.update_id)
        return

    old_reactions = tuple(_reaction_key(item) for item in reaction_update.old_reaction)
    new_reactions = tuple(_reaction_key(item) for item in reaction_update.new_reaction)
    user = getattr(reaction_update, "user", None)
    actor_chat = getattr(reaction_update, "actor_chat", None)
    user_id = user.id if user else None
    actor_chat_id = actor_chat.id if actor_chat else None
    if reaction_update.chat.type not in ("group", "supergroup"):
        LOGGER.info(
            "reaction update received update_id=%s chat_id=%s chat_type=%s message_id=%s "
            "user_id=%s actor_chat_id=%s old_reactions=%s new_reactions=%s ignored=non_group",
            update.update_id,
            reaction_update.chat.id,
            reaction_update.chat.type,
            reaction_update.message_id,
            user_id,
            actor_chat_id,
            old_reactions,
            new_reactions,
        )
        return

    store = _store(context)
    local_time = reaction_update.date.astimezone(store.timezone)
    LOGGER.info(
        "reaction update received update_id=%s chat_id=%s chat_type=%s message_id=%s "
        "user_id=%s actor_chat_id=%s date=%s old_reactions=%s new_reactions=%s",
        update.update_id,
        reaction_update.chat.id,
        reaction_update.chat.type,
        reaction_update.message_id,
        user_id,
        actor_chat_id,
        local_time.isoformat(),
        old_reactions,
        new_reactions,
    )
    result = store.process_reaction_update(
        chat_id=reaction_update.chat.id,
        message_id=reaction_update.message_id,
        day=local_time.date(),
        old_reactions=old_reactions,
        new_reactions=new_reactions,
        event_key=str(update.update_id),
        at=local_time,
        actor_user_id=user_id,
    )
    if result is None and user:
        user_name = _html_user_name(
            {
                "user_id": user.id,
                "username": user.username,
                "display_name": _display_name(user),
            }
        )
        await context.application.bot.send_message(
            reaction_update.chat.id,
            f"⚠️ L'utente {user_name} sta tentando di farsi i pompini da solo.",
            parse_mode=ParseMode.HTML,
        )


async def _close_and_publish(application: Application, store: GameStore, day: date) -> None:
    for chat_id in store.group_chat_ids():
        started_at = store.group_started_at(chat_id)
        if not started_at or day < started_at.date():
            continue
        ranking = store.close_day(chat_id, day)
        await application.bot.send_message(chat_id, _format_daily(ranking, day.isoformat()), parse_mode=ParseMode.HTML)


async def midnight_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    store = _store(context)
    now = datetime.now(store.timezone)
    previous_day = now.date() - timedelta(days=1)
    if date(store.game_year, 1, 1) <= previous_day < date(store.game_year, 12, 25):
        await _close_and_publish(context.application, store, previous_day)
    if now.date() >= date(store.game_year, 12, 25):
        for chat_id in store.group_chat_ids():
            result = store.finalize_game(chat_id, now)
            await context.application.bot.send_message(chat_id, _format_final(result), parse_mode=ParseMode.HTML)


async def _recover_missed_days(application: Application) -> None:
    store = application.bot_data["game_store"]
    flush_pending = getattr(application.bot, "flush_pending", None)
    if flush_pending:
        await flush_pending(include_delayed=True)
    now = datetime.now(store.timezone)
    for chat_id in store.group_chat_ids():
        for day_text, ranking in store.close_pending_days(chat_id, now.date()):
            await application.bot.send_message(
                chat_id,
                _format_daily(ranking, day_text),
                parse_mode=ParseMode.HTML,
            )
    if now.date() >= date(store.game_year, 12, 25):
        for chat_id in store.group_chat_ids():
            result = store.finalize_game(chat_id, now)
            await application.bot.send_message(chat_id, _format_final(result), parse_mode=ParseMode.HTML)


async def retry_outbox_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    await context.application.bot.flush_pending()


def build_application(token: str, store: GameStore) -> Application:
    application = Application.builder().bot(PersistentOutboxBot(token, store)).build()
    application.bot_data["game_store"] = store
    application.add_handler(CommandHandler("start", start_command, filters=filters.UpdateType.MESSAGE))
    application.add_handler(CommandHandler("help", help_command, filters=filters.UpdateType.MESSAGE))
    application.add_handler(
        CommandHandler(
            "camusso",
            camusso_command,
            filters=filters.UpdateType.MESSAGE & filters.ChatType.GROUPS,
        )
    )
    application.add_handler(CommandHandler("indizio", hint_command, filters=filters.UpdateType.MESSAGE))
    application.add_handler(CommandHandler("invia", transfer_command, filters=filters.UpdateType.MESSAGE))
    application.add_handler(CommandHandler("ruba", rob_command, filters=filters.UpdateType.MESSAGE))
    application.add_handler(
        CommandHandler("startSisal", start_sisal_command, filters=filters.UpdateType.MESSAGE)
    )
    application.add_handler(
        CommandHandler("stopSisal", stop_sisal_command, filters=filters.UpdateType.MESSAGE)
    )
    application.add_handler(CommandHandler("sisal", sisal_command, filters=filters.UpdateType.MESSAGE))
    application.add_handler(
        CommandHandler("classifica", leaderboard_command, filters=filters.UpdateType.MESSAGE)
    )
    application.add_handler(
        MessageHandler(filters.UpdateType.MESSAGE & filters.Sticker.ALL, sticker_response)
    )
    application.add_handler(MessageHandler(filters.ALL, capture_message), group=1)
    application.add_handler(MessageReactionHandler(reaction_update))
    application.post_init = _recover_missed_days
    zone = ZoneInfo(store.timezone.key)
    application.job_queue.run_daily(
        midnight_job,
        time=time(hour=0, minute=0, tzinfo=zone),
        name="daily-game-close",
    )
    application.job_queue.run_repeating(
        retry_outbox_job,
        interval=30,
        first=30,
        name="outbound-message-retry",
    )
    return application


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("Configura TELEGRAM_BOT_TOKEN prima di avviare il bot.")
    database = os.getenv("ARIOBOT_DATABASE", "ariobot.sqlite3")
    timezone_name = os.getenv("ARIOBOT_TIMEZONE", "Europe/Rome")
    game_year = int(os.getenv("ARIOBOT_GAME_YEAR", str(datetime.now(ZoneInfo(timezone_name)).year)))
    store = GameStore(database, timezone_name=timezone_name, game_year=game_year)
    try:
        application = build_application(token, store)
        application.run_polling(allowed_updates=Update.ALL_TYPES)
    finally:
        store.close()


if __name__ == "__main__":
    main()
