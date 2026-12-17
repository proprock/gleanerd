import json
import re
from contextlib import closing
from http.client import HTTPException, HTTPSConnection
from itertools import pairwise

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

    def copy_album(
        self,
        destination: Destination,
        from_chat_id: int,
        message_ids: tuple[int, ...],
        /,
    ) -> int:
        confirmed = self.copy_album_messages(destination, from_chat_id, message_ids)
        if len(confirmed) != len(message_ids):
            raise UncertainDelivery("Telegram did not confirm the entire album.")
        return confirmed[0]

    def copy_album_messages(
        self,
        destination: Destination,
        from_chat_id: int,
        message_ids: tuple[int, ...],
        /,
    ) -> tuple[int, ...]:
        if (
            not 1 <= len(message_ids) <= 10
            or any(type(mid) is not int or mid <= 0 for mid in message_ids)
            or any(a >= b for a, b in pairwise(message_ids))
        ):
            raise RejectDelivery(
                "Provide 1 to 10 strictly increasing positive Telegram message IDs."
            )
        result = self._request(
            "copyMessages",
            {
                "chat_id": destination,
                "from_chat_id": from_chat_id,
                "message_ids": message_ids,
                "remove_caption": True,
            },
        )
        if result == []:
            raise RejectDelivery("Telegram could not copy any album items.")
        if not isinstance(result, list) or not 1 <= len(result) <= len(message_ids):
            raise UncertainDelivery("Telegram returned invalid album confirmation.")
        confirmed: list[int] = []
        for item in result:
            message_id = _positive_message_id(item)
            if message_id is None or message_id in confirmed:
                raise UncertainDelivery("Telegram returned invalid album confirmation.")
            confirmed.append(message_id)
        return tuple(confirmed)

    def delete_messages(
        self, destination: int, message_ids: tuple[int, ...], /
    ) -> None:
        result = self._request(
            "deleteMessages", {"chat_id": destination, "message_ids": message_ids}
        )
        if result is not True:
            raise UncertainDelivery("Telegram did not confirm deletion.")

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
                raise BotAuthenticationError(
                    "Telegram rejected the bot credentials. Check GLEANERD_TELEGRAM_BOT_TOKEN."
                )
            if status in {400, 403}:
                raise RejectDelivery(f"Telegram rejected the message (HTTP {status}).")
    raise UncertainDelivery("Telegram returned no reliable delivery confirmation.")
