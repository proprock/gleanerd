import json
import re
from contextlib import closing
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


class BotSender:
    def __init__(self, token: str, *, timeout: float = 20) -> None:
        if not _TOKEN.fullmatch(token):
            raise ConfigError(
                "Set GLEANERD_TELEGRAM_BOT_TOKEN to the export bot token."
            )
        self._token = token
        self._timeout = timeout

    def send(self, destination: Destination, html: str, /) -> int:
        result = self._request(
            "sendMessage",
            {
                "chat_id": destination,
                "text": html,
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
            },
        )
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

    def _request(self, method: str, data: dict[str, object]) -> object:
        payload = json.dumps(data, ensure_ascii=False).encode()
        with closing(
            HTTPSConnection("api.telegram.org", timeout=self._timeout)
        ) as connection:
            try:
                connection.connect()
            except OSError, HTTPException:
                raise RetryDelivery(
                    "Could not connect to Telegram before sending."
                ) from None
            try:
                connection.request(
                    "POST",
                    f"/bot{self._token}/{method}",
                    body=payload,
                    headers={"Content-Type": "application/json"},
                )
                response = connection.getresponse()
                body = response.read(_MAX_REPLY + 1)
            except OSError, HTTPException:
                raise UncertainDelivery(
                    "Telegram confirmation was interrupted."
                ) from None
            return _response_result(response.status, body)


def _positive_message_id(result: object) -> int | None:
    message_id = result.get("message_id") if isinstance(result, dict) else None
    return message_id if type(message_id) is int and message_id > 0 else None


def _response_result(status: int, body: bytes) -> object:
    try:
        reply = json.loads(body) if len(body) <= _MAX_REPLY else None
    except UnicodeError, ValueError:
        reply = None
    if isinstance(reply, dict):
        if 200 <= status < 300 and reply.get("ok") is True:
            return reply.get("result")
        if reply.get("ok") is False and reply.get("error_code") == status:
            if status == 429:
                params = reply.get("parameters")
                seconds = (
                    params.get("retry_after") if isinstance(params, dict) else None
                )
                retry_after = (
                    seconds if type(seconds) is int and 0 < seconds <= 2**31 - 1 else 0
                )
                raise RetryDelivery("Telegram rate limit.", retry_after=retry_after)
            if status in {401, 404}:
                raise TelegramAuthenticationError(
                    "Telegram rejected the bot credentials. Check GLEANERD_TELEGRAM_BOT_TOKEN."
                )
            if status in {400, 403}:
                raise RejectDelivery(f"Telegram rejected the message (HTTP {status}).")
    raise UncertainDelivery("Telegram returned no reliable delivery confirmation.")
