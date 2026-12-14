"""Offline key rotation against a temporary installation and mock Ozon transport."""

import os
import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from backend import rotate_ozon_key as cli
from backend.config import Settings
from backend.services.ozon_client import STUDIO_METHODS, OzonClient
from backend.tests.test_auth import settings


@pytest.mark.parametrize("outcome", [
    "saved", "cancelled", "rejected", "insufficient", "broad_roles", "offline", "write_error", "edited",
])
def test_rotate_key_preserves_env_and_keeps_keys_out_of_output(
    settings, tmp_path, monkeypatch, capsys, outcome,
):
    env = tmp_path / ".env"
    old_key, new_key = secrets.token_hex(16), secrets.token_hex(16)
    original = (
        f'DATABASE_URL="{settings.database_url}"\r\n'
        f'OTHER="первый\r\nOZON_TEST_API_KEY=это часть строки\r\nтретий"\r\n'
        'OZON_TEST_CLIENT_ID=12345\r\n\r\n'
        f'export OZON_TEST_API_KEY = "{old_key}" # old\r\n'
        'KEEP=значение без перевода строки'
    ).encode()
    env.write_bytes(original)
    if os.name != "nt":
        env.chmod(0o600)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("OZON_TEST_CLIENT_ID", raising=False)
    monkeypatch.delenv("OZON_TEST_API_KEY", raising=False)
    monkeypatch.setattr(cli, "ENV_PATH", env)
    monkeypatch.setattr("sys.argv", ["rotate_ozon_key", "--test-only"])
    answers = iter(("1", "" if outcome == "cancelled" else "да"))
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: new_key)

    @asynccontextmanager
    async def for_account(account, candidate):
        assert account.code == "TS" and account.is_test
        assert candidate.ozon_test_client_id == "12345" and candidate.ozon_test_api_key == new_key

        def transport(request):
            assert request.url.path == "/v1/roles"
            if outcome == "rejected":
                return httpx.Response(401, text=new_key)
            if outcome == "offline":
                raise httpx.ConnectError(new_key)
            return httpx.Response(200, json={
                "expires_at": (datetime.now(UTC) + timedelta(days=60)).isoformat(),
                "roles": [
                    {"name": "Admin" if outcome == "broad_roles" else "Product",
                     "methods": [] if outcome == "insufficient" else sorted(STUDIO_METHODS)},
                    {"name": "Description Category", "methods": []},
                ],
            })

        async with httpx.AsyncClient(base_url="https://ozon.invalid", transport=httpx.MockTransport(transport)) as http:
            yield OzonClient(http)

    monkeypatch.setattr(OzonClient, "for_account", for_account)
    if outcome == "write_error":
        def fail_write(self, target):
            raise OSError(new_key)

        monkeypatch.setattr(Path, "replace", fail_write)
    if outcome == "edited":
        def edit(_prompt):
            answer = next(answers)
            if answer == "да":
                env.write_bytes(original + b"\r\n# concurrent edit")
            return answer

        monkeypatch.setattr("builtins.input", edit)

    assert cli.main() == (0 if outcome in {"saved", "cancelled"} else 1)
    if outcome == "saved":
        expected = original.replace(
            f'export OZON_TEST_API_KEY = "{old_key}" # old'.encode(),
            f"OZON_TEST_API_KEY='{new_key}'".encode(),
        )
        assert env.read_bytes() == expected
        assert Settings(_env_file=env).ozon_test_api_key == new_key
        if os.name != "nt":
            assert env.stat().st_mode & 0o777 == 0o600
    elif outcome == "edited":
        assert env.read_bytes() == original + b"\r\n# concurrent edit"
    else:
        assert env.read_bytes() == original
    assert list(tmp_path.glob(".env*")) == [env]
    output = capsys.readouterr()
    assert all(key not in output.out + output.err for key in (old_key, new_key))


def test_replace_refuses_ambiguous_assignment():
    with pytest.raises(cli.RotationError):
        cli.updated_env("OZON_TEST_API_KEY=\nOZON_TEST_API_KEY=\n", "OZON_TEST_API_KEY", secrets.token_hex(16))
