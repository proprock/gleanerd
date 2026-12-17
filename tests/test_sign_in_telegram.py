import os
import shutil
import subprocess
import sys
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "sign-in-telegram.py"


def _run_login(tmp_path, pilot_settings):
    local = tmp_path / ".local"
    local.mkdir()
    script = local / _SCRIPT.name
    shutil.copyfile(_SCRIPT, script)
    (local / "pilot.env").write_text(pilot_settings)
    fixtures = tmp_path / "fake"
    fixtures.mkdir()
    package = fixtures / "telethon"
    package.mkdir()
    (package / "errors.py").write_text("class RPCError(Exception): pass\n")
    (package / "__init__.py").write_text("""
from pathlib import Path

class TelegramClient:
    def __init__(self, path, api_id, api_hash):
        assert api_id == 123 and api_hash == "fixture-only"
        self.path = Path(path)

    async def __aenter__(self):
        self.path.touch()
        print("Simulated interactive sign-in.")
        return self

    async def is_bot(self):
        return False

    async def get_dialogs(self):
        return []

    async def __aexit__(self, *exc):
        pass
""")
    sanitized = {
        key: value
        for key, value in os.environ.items()
        if key not in {"TELEGRAM_API_ID", "TELEGRAM_API_HASH"}
    }
    return subprocess.run(
        [sys.executable, str(script)],
        cwd=fixtures,
        env=sanitized | {"PYTHONPATH": str(fixtures)},
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )


def test_direct_sign_in_loads_local_credentials_without_shell_exports(tmp_path):
    result = _run_login(
        tmp_path, 'TELEGRAM_API_ID="123"\nTELEGRAM_API_HASH="fixture-only"\n'
    )

    assert result.returncode == 0, result.stderr
    assert "Simulated interactive sign-in." in result.stdout
    assert "fixture-only" not in result.stdout + result.stderr
    assert (tmp_path / ".local/telegram.session").stat().st_mode & 0o777 == 0o600


def test_missing_credentials_give_actionable_error_before_connecting(tmp_path):
    result = _run_login(tmp_path, '# TELEGRAM_API_ID=""\n# TELEGRAM_API_HASH=""\n')

    assert result.returncode != 0
    assert "TELEGRAM_API_ID" in result.stderr and "TELEGRAM_API_HASH" in result.stderr
    assert ".local/pilot.env" in result.stderr
    assert "Traceback" not in result.stderr
    assert not (tmp_path / ".local/telegram.session").exists()
