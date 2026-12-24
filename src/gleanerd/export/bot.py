import json
import re
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection

from gleanerd.config import ConfigError, Destination
from gleanerd.export.telegram import (
    RejectDelivery,
    RetryDelivery,
    TelegramAuthenticationError,
    UncertainDelivery,
)

_TOKEN = re.compile(r"[0-9]+:[A-Za-z0-9_-]+")
_MAX_REPLY = 32768
# Updates may carry whole channel posts, so a poll asks for few at a time and
# accepts a larger reply.
_POLL_UPDATES = 20
_MAX_POLL_REPLY = 1 << 20
# A long poll holds the connection open this long before Telegram answers.
_POLL_SECONDS = 25
READ_CALLBACK = "read"
CONFIRM_PREFIX = "confirm:"
CANCEL_CALLBACK = "cancel"
READ_ALL_CALLBACK = "read_all"
CONFIRM_ALL_PREFIX = "confirm_all:"
SUBMIT_CALLBACK = "label"
SUBMIT_CONFIRM_PREFIX = "label_confirm:"
SUBMIT_CANCEL_CALLBACK = "label_cancel"


def submit_keyboard(*, confirm_stamp: int | None = None) -> dict[str, object]:
    """The «Submit» button under a labeling questionnaire, or its confirmation."""
    if confirm_stamp is not None:
        return {
            "inline_keyboard": [
                [
                    {
                        "text": "⚠️ Confirm submit",
                        "callback_data": f"{SUBMIT_CONFIRM_PREFIX}{confirm_stamp}",
                        "style": "danger",
                    },
                    {"text": "Cancel", "callback_data": SUBMIT_CANCEL_CALLBACK},
                ]
            ]
        }
    return {
        "inline_keyboard": [[{"text": "📨 Submit", "callback_data": SUBMIT_CALLBACK}]]
    }


def summary_keyboard(
    top: str | None,
    *,
    delete: bool = False,
    read_label: str | None = None,
    confirm_stamp: int | None = None,
    confirm_count: int | None = None,
) -> dict[str, object]:
    """The buttons under an export summary.

    A link to the top of the channel, then the action: «Mark read», or with
    ``delete`` a red «Read & delete all» for every export up to this one.
    ``confirm_stamp`` shows the confirmation step of a delete
    instead, of ``confirm_count`` exports when given; ``read_label`` replaces
    the action after a press.
    """
    if confirm_stamp is not None:
        confirm = (
            {
                "text": "⚠️ Confirm delete",
                "callback_data": f"{CONFIRM_PREFIX}{confirm_stamp}",
            }
            if confirm_count is None
            else {
                "text": f"⚠️ Delete {confirm_count} exports",
                "callback_data": f"{CONFIRM_ALL_PREFIX}{confirm_stamp}",
            }
        )
        return {
            "inline_keyboard": [
                [
                    {**confirm, "style": "danger"},
                    {"text": "Cancel", "callback_data": CANCEL_CALLBACK},
                ]
            ]
        }
    row: list[dict[str, object]] = []
    if top:
        row.append({"text": "⏫ Top", "url": top})
    if delete and read_label is None:
        row.append(
            {
                "text": "🗑 Read & delete all",
                "callback_data": READ_ALL_CALLBACK,
                "style": "danger",
            }
        )
    else:
        row.append(
            {"text": read_label or "✅ Mark read", "callback_data": READ_CALLBACK}
        )
    return {"inline_keyboard": [row]}


@dataclass(frozen=True)
class ButtonPress:
    update_id: int
    callback_id: str
    user_id: int
    data: str
    chat_id: int | None
    message_id: int | None


@dataclass(frozen=True)
class BotCommand:
    """A slash command sent to the bot in a private chat."""

    update_id: int
    user_id: int
    chat_id: int
    name: str


class BotSender:
    def __init__(self, token: str, *, timeout: float = 20) -> None:
        if not _TOKEN.fullmatch(token):
            raise ConfigError(
                "Set GLEANERD_TELEGRAM_BOT_TOKEN to the export bot token."
            )
        self._token = token
        self._timeout = timeout

    def send(
        self,
        destination: Destination,
        html: str,
        /,
        *,
        reply_markup: dict[str, object] | None = None,
    ) -> int:
        data: dict[str, object] = {
            "chat_id": destination,
            "text": html,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if reply_markup is not None:
            data["reply_markup"] = reply_markup
        result = self._request("sendMessage", data)
        message_id = _positive_message_id(result)
        if message_id is None:
            raise UncertainDelivery(
                "Telegram returned no reliable delivery confirmation."
            )
        return message_id

    def username(self) -> str:
        """The bot's username, for making it a channel administrator."""
        result = self._request("getMe", {})
        name = result.get("username") if isinstance(result, dict) else None
        if not isinstance(name, str) or not name:
            raise UncertainDelivery("Telegram did not report the bot's username.")
        return name

    def set_commands(self, commands: Sequence[tuple[str, str]]) -> None:
        """Set the command menu shown in private chats with the bot."""
        self._request(
            "setMyCommands",
            {
                "commands": [
                    {"command": name, "description": text} for name, text in commands
                ],
                "scope": {"type": "all_private_chats"},
            },
        )

    def button_presses(self, offset: int | None) -> list[ButtonPress | BotCommand]:
        """Wait up to a long poll for button presses and commands after ``offset``."""
        data: dict[str, object] = {
            "timeout": _POLL_SECONDS,
            "limit": _POLL_UPDATES,
            "allowed_updates": ["callback_query", "message"],
        }
        if offset is not None:
            data["offset"] = offset
        result = self._request(
            "getUpdates",
            data,
            timeout=_POLL_SECONDS + 10,
            max_reply=_MAX_POLL_REPLY,
        )
        presses: list[ButtonPress | BotCommand] = []
        for update in result if isinstance(result, list) else []:
            press = _button_press(update) or _bot_command(update)
            if press is not None:
                presses.append(press)
            elif isinstance(update, dict) and type(update.get("update_id")) is int:
                presses.append(ButtonPress(update["update_id"], "", 0, "", None, None))
        return presses

    def answer(self, callback_id: str, text: str) -> None:
        self._request(
            "answerCallbackQuery", {"callback_query_id": callback_id, "text": text}
        )

    def set_keyboard(
        self, chat_id: int, message_id: int, keyboard: dict[str, object]
    ) -> None:
        try:
            self._request(
                "editMessageReplyMarkup",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "reply_markup": keyboard,
                },
            )
        except RejectDelivery as error:
            if "message is not modified" not in str(error).casefold():
                raise

    def _request(
        self,
        method: str,
        data: dict[str, object],
        *,
        timeout: float | None = None,
        max_reply: int = _MAX_REPLY,
    ) -> object:
        payload = json.dumps(data, ensure_ascii=False).encode()
        with closing(
            HTTPSConnection("api.telegram.org", timeout=timeout or self._timeout)
        ) as connection:
            try:
                connection.connect()
            except (OSError, HTTPException) as error:
                # Only the class: the request path carries the bot token.
                raise RetryDelivery(
                    f"Could not connect to Telegram before {method} "
                    f"({type(error).__name__})."
                ) from None
            try:
                connection.request(
                    "POST",
                    f"/bot{self._token}/{method}",
                    body=payload,
                    headers={"Content-Type": "application/json"},
                )
                response = connection.getresponse()
                body = response.read(max_reply + 1)
            except (OSError, HTTPException) as error:
                raise UncertainDelivery(
                    f"Telegram confirmation of {method} was interrupted "
                    f"({type(error).__name__})."
                ) from None
            return _response_result(
                response.status, body, max_reply, method=method, secret=self._token
            )


def _button_press(update: object) -> ButtonPress | None:
    if not isinstance(update, dict) or type(update.get("update_id")) is not int:
        return None
    query = update.get("callback_query")
    if not isinstance(query, dict):
        return None
    sender = query.get("from")
    user_id = sender.get("id") if isinstance(sender, dict) else None
    callback_id = query.get("id")
    if type(user_id) is not int or not isinstance(callback_id, str):
        return None
    message = query.get("message")
    chat = message.get("chat") if isinstance(message, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    message_id = message.get("message_id") if isinstance(message, dict) else None
    data = query.get("data")
    return ButtonPress(
        update["update_id"],
        callback_id,
        user_id,
        data if isinstance(data, str) else "",
        chat_id if type(chat_id) is int else None,
        message_id if type(message_id) is int else None,
    )


def _bot_command(update: object) -> BotCommand | None:
    """A ``/name`` or ``/name@bot`` message; a command's arguments are ignored."""
    if not isinstance(update, dict) or type(update.get("update_id")) is not int:
        return None
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    sender = message.get("from")
    chat = message.get("chat")
    text = message.get("text")
    user_id = sender.get("id") if isinstance(sender, dict) else None
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    private = isinstance(chat, dict) and chat.get("type") == "private"
    if (
        not private
        or type(user_id) is not int
        or type(chat_id) is not int
        or not isinstance(text, str)
        or not text.startswith("/")
    ):
        return None
    return BotCommand(update["update_id"], user_id, chat_id, command_name(text))


def command_name(text: str) -> str:
    """The name in a ``/name`` or ``/name@bot`` message, without arguments."""
    return text.split(maxsplit=1)[0][1:].split("@", 1)[0].casefold()


def _positive_message_id(result: object) -> int | None:
    message_id = result.get("message_id") if isinstance(result, dict) else None
    return message_id if type(message_id) is int and message_id > 0 else None


def _response_result(
    status: int,
    body: bytes,
    max_reply: int = _MAX_REPLY,
    *,
    method: str = "request",
    secret: str | None = None,
) -> object:
    try:
        reply = json.loads(body) if len(body) <= max_reply else None
    except UnicodeError, ValueError:
        reply = None
    description = ""
    if isinstance(reply, dict):
        if 200 <= status < 300 and reply.get("ok") is True:
            return reply.get("result")
        if isinstance(reply.get("description"), str):
            text = reply["description"][:200]
            if secret:
                text = text.replace(secret, "<token>")
            description = f": {text}"
        if reply.get("ok") is False and reply.get("error_code") == status:
            if status == 429:
                params = reply.get("parameters")
                seconds = (
                    params.get("retry_after") if isinstance(params, dict) else None
                )
                retry_after = (
                    seconds if type(seconds) is int and 0 < seconds <= 2**31 - 1 else 0
                )
                raise RetryDelivery(
                    f"Telegram rate limit on {method}, retry after {retry_after} s.",
                    retry_after=retry_after,
                )
            if status in {401, 404}:
                raise TelegramAuthenticationError(
                    f"Telegram rejected the bot credentials on {method} "
                    f"(HTTP {status}{description}). Check GLEANERD_TELEGRAM_BOT_TOKEN."
                )
            if status in {400, 403}:
                raise RejectDelivery(
                    f"Telegram rejected {method} (HTTP {status}{description})."
                )
    raise UncertainDelivery(
        f"Telegram returned no reliable confirmation of {method} "
        f"(HTTP {status}{description}, {len(body)} bytes)."
    )
