"""The tool never lets ``keyring`` store a sign-in in a file nobody agreed to.

The stores are the in-memory ones of conftest.py, chained by the real
``ChainerBackend``; the SDK's real ``TokenManager`` tests and opens them.
"""

from unittest.mock import AsyncMock, patch

import keyring
import pytest
from conftest import FakeKeyring, FakePlaintextKeyring
from keyring.backends import fail
from keyring.backends.chainer import ChainerBackend
from pysaka.credentials import TokenManager as RealTokenManager
from structlog.testing import capture_logs

from saka_cli.cli import SakaCLI, _refuse_unasked_file_keyring, main
from saka_cli.strings import get_language, get_string, set_language


class FakeEncryptedKeyring(FakeKeyring):
    __module__ = "keyrings.alt.file"
    priority = 1.6  # above the plaintext store, as the real one is


class FakeSystemKeyring(FakeKeyring):
    priority = 5


@pytest.fixture(autouse=True)
def real_token_manager(monkeypatch):
    previous = get_language()
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.setattr("pysaka.credentials.TokenManager", RealTokenManager)
    set_language("en")
    yield
    set_language(previous)


def use(monkeypatch, *stores):
    """Put one store in use, or the chain ``keyring`` builds from several."""
    monkeypatch.setattr("keyring.backend.get_all_keyring", lambda: list(stores))
    in_use = stores[0] if len(stores) == 1 else ChainerBackend()
    monkeypatch.setattr("keyring.core._keyring_backend", in_use)
    return in_use


def choice(logs) -> list:
    return [
        (entry["module"], entry["replaced"])
        for entry in logs
        if entry["event"] == "keyring_choice"
    ]


@pytest.mark.parametrize(
    "kinds",
    [[FakePlaintextKeyring], [FakePlaintextKeyring, FakeEncryptedKeyring]],
    ids=["alone", "chain"],
)
def test_a_file_store_chosen_by_keyring_is_replaced(monkeypatch, kinds):
    use(monkeypatch, *[kind() for kind in kinds])

    with capture_logs() as logs:
        _refuse_unasked_file_keyring()

    assert isinstance(keyring.get_keyring(), fail.Keyring)
    assert choice(logs) == [("keyrings.alt.file", True)]


@pytest.mark.parametrize(
    "kinds",
    [
        [FakeSystemKeyring],
        [FakePlaintextKeyring, FakeEncryptedKeyring, FakeSystemKeyring],
    ],
    ids=["alone", "chain"],
)
def test_a_system_keyring_stays_in_use(monkeypatch, kinds):
    in_use = use(monkeypatch, *[kind() for kind in kinds])

    with capture_logs() as logs:
        _refuse_unasked_file_keyring()

    assert keyring.get_keyring() is in_use
    assert choice(logs) == [(FakeSystemKeyring.__module__, False)]


def test_a_failing_lookup_changes_nothing(monkeypatch):
    with (
        patch("keyring.get_keyring", side_effect=RuntimeError("秘密の詳細")),
        patch("keyring.set_keyring") as replace,
        capture_logs() as logs,
    ):
        _refuse_unasked_file_keyring()

    replace.assert_not_called()
    (entry,) = logs
    assert entry["event"] == "keyring_choice_failed"
    assert entry["error_type"] == "RuntimeError"
    assert "秘密" not in str(logs)


def run_main(*options, answer=""):
    """Run ``main``; a sign-in works, and the service is never asked."""
    SakaCLI().save_config({"tos_agreed": True})  # the Hinatazaka46 one
    signed_in = AsyncMock(return_value={"access_token": "at"})
    with (
        patch("sys.argv", ["saka-cli", *options]),
        patch("saka_cli.cli.setup_logging"),
        patch("saka_cli.cli.BrowserAuth.login", new=signed_in),
        patch.object(SakaCLI, "_connect", new=AsyncMock(return_value=False)),
        patch("aiohttp.ClientSession"),
        patch("builtins.input", return_value=answer),
        patch("builtins.print"),
        capture_logs() as logs,
    ):
        code = main()
    return code, [entry["event"] for entry in logs], signed_in


def test_without_the_opt_in_a_run_ends_and_makes_no_file(
    monkeypatch, fake_keyrings, isolated_home
):
    _, plaintext = fake_keyrings
    use(monkeypatch, plaintext, FakeEncryptedKeyring())

    code, lines, signed_in = run_main("-s", "hinatazaka46")

    assert code == 1
    assert get_string("error_keyring_required") in lines
    assert get_string("error_keyring_plaintext") in lines
    signed_in.assert_not_awaited()
    assert not (isolated_home / ".local" / "share" / "python_keyring").exists()


def test_with_the_opt_in_the_sdk_uses_the_plaintext_store(monkeypatch, fake_keyrings):
    _, plaintext = fake_keyrings
    encrypted = FakeEncryptedKeyring()
    use(monkeypatch, plaintext, encrypted)
    monkeypatch.setenv("PYSAKA_ALLOW_PLAINTEXT_KEYRING", "1")

    _, _, signed_in = run_main("-s", "hinatazaka46")

    signed_in.assert_awaited_once()
    assert isinstance(keyring.get_keyring(), FakePlaintextKeyring)
    assert list(plaintext.entries) == [("pysaka:hinatazaka46", "credential")]
    assert encrypted.entries == {}


def test_cleanup_still_counts_the_sign_ins_of_an_existing_file(
    monkeypatch, fake_keyrings
):
    _, plaintext = fake_keyrings
    use(monkeypatch, plaintext)
    plaintext.set_password("pysaka:hinatazaka46", "credential", "stored")
    plaintext.set_password("pyhako", "nogizaka46", "old")

    code, lines, _ = run_main("--cleanup", answer="y")

    assert code is None
    assert plaintext.entries == {}
    assert get_string("cleanup_removed_signins").format(2) in lines
    assert get_string("cleanup_done") in lines
