"""Initialize the local Telethon user session for gleanerd."""

import asyncio
import os
import subprocess
from pathlib import Path

from telethon import TelegramClient
from telethon.errors import RPCError

_LOCAL = Path(__file__).resolve().parents[1] / ".local"
_ENV_FILE = _LOCAL / "pilot.env"
_MISSING_CREDENTIALS = (
    "Set TELEGRAM_API_ID and TELEGRAM_API_HASH in .local/pilot.env, then retry. "
    "Remove the leading # if the assignments are commented out."
)


def _credentials() -> tuple[int, str]:
    if _ENV_FILE.is_file():
        try:
            result = subprocess.run(
                [
                    "/bin/sh",
                    "-ec",
                    r'set -a; . "$1" >/dev/null; printf "%s\000%s\000" "${TELEGRAM_API_ID-}" "${TELEGRAM_API_HASH-}"',
                    "sh",
                    str(_ENV_FILE),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                text=True,
            )
        except OSError, subprocess.CalledProcessError:
            raise SystemExit(
                "Cannot load .local/pilot.env. Check that it is readable and contains valid shell assignments."
            ) from None
        api_id, _, remaining = result.stdout.partition("\0")
        api_hash, _, _ = remaining.partition("\0")
    else:
        api_id = os.environ.get("TELEGRAM_API_ID", "")
        api_hash = os.environ.get("TELEGRAM_API_HASH", "")

    try:
        number = int(api_id)
    except ValueError:
        raise SystemExit(_MISSING_CREDENTIALS) from None
    if number <= 0 or not api_hash.strip():
        raise SystemExit(_MISSING_CREDENTIALS)
    return number, api_hash


async def _sign_in(session: Path, api_id: int, api_hash: str) -> None:
    async with TelegramClient(str(session), api_id, api_hash) as client:
        if await client.is_bot():
            raise SystemExit("Use your Telegram user account for this session.")
        await client.get_dialogs()


def main() -> None:
    api_id, api_hash = _credentials()
    os.umask(0o077)
    session = _LOCAL / "telegram.session"
    try:
        asyncio.run(_sign_in(session, api_id, api_hash))
    except (OSError, RPCError) as error:
        raise SystemExit(
            f"Telegram sign-in failed ({type(error).__name__}). Check the API credentials and network."
        ) from None
    session.chmod(0o600)
    print("Telegram user session saved to .local/telegram.session.")


if __name__ == "__main__":
    main()
