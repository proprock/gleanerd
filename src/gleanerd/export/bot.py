import json
import re
from contextlib import closing
from http.client import HTTPException, HTTPSConnection

from gleanerd.config import ConfigError, Destination
from gleanerd.export.telegram import (
    BotAuthenticationError,
    RejectDelivery,
    RetryDelivery,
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
        payload = json.dumps(
            {
                "chat_id": destination,
                "text": html,
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
            },
            ensure_ascii=False,
        ).encode()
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
                    f"/bot{self._token}/sendMessage",
                    body=payload,
                    headers={"Content-Type": "application/json"},
                )
                response = connection.getresponse()
                body = response.read(_MAX_REPLY + 1)
            except OSError, HTTPException:
                raise UncertainDelivery(
                    "Telegram confirmation was interrupted."
                ) from None
            return _message_id(response.status, body)


def _message_id(status: int, body: bytes) -> int:
    try:
        reply = json.loads(body) if len(body) <= _MAX_REPLY else None
    except UnicodeError, ValueError:
        reply = None
    if isinstance(reply, dict):
        if 200 <= status < 300 and reply.get("ok") is True:
            result = reply.get("result")
            message_id = result.get("message_id") if isinstance(result, dict) else None
            if type(message_id) is int and message_id > 0:
                return message_id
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
                raise BotAuthenticationError(
                    "Telegram rejected the bot credentials. Check GLEANERD_TELEGRAM_BOT_TOKEN."
                )
            if status in {400, 403}:
                raise RejectDelivery(f"Telegram rejected the message (HTTP {status}).")
    raise UncertainDelivery("Telegram returned no reliable delivery confirmation.")
