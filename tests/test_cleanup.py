"""What ``--cleanup`` removes, what it says, and how it ends.

The keyrings are the in-memory ones of conftest.py and the home folder is
temporary; ``TokenManager`` is the SDK's real one, so its strict delete runs.
"""

import os
import re
import shutil
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from keyring.backends import fail
from keyring.errors import KeyringLocked, NoKeyringError, PasswordDeleteError
from pysaka import Group, get_user_data_dir
from pysaka.credentials import TokenManager as RealTokenManager

from saka_cli.cli import SakaCLI, main
from saka_cli.strings import STRINGS, get_string, set_language


@pytest.fixture(autouse=True)
def real_token_manager(monkeypatch):
    monkeypatch.setattr("pysaka.credentials.TokenManager", RealTokenManager)
    set_language("en")


def _old_folder():
    return get_user_data_dir().parent / "pyhako"


def _make_old_folder():
    profile = _old_folder() / "auth_data"
    profile.mkdir(parents=True)
    (profile / "Cookies").write_text("x", encoding="utf-8")
    for name in (
        "config_hinatazaka46.json",
        "config_nogizaka46.json",
        "config_sakurazaka46.json",
        "cli_preferences.json",
    ):
        (_old_folder() / name).write_text("{}", encoding="utf-8")


def _link(link, target):
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("this system does not allow symbolic links")


def _no_keyring(monkeypatch, store):
    """Make ``store`` answer as ``keyring`` does on a computer without one."""

    def refuse(*args):
        raise NoKeyringError("none")

    for name in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(store, name, refuse)


async def _cleanup(output_dir="output", log=None):
    """Run the cleanup, answering yes; return its result, the question and lines."""
    cli = SakaCLI(output_dir=str(output_dir), group=Group.HINATAZAKA46)
    log = log or MagicMock()
    with (
        patch("builtins.input", return_value="y") as asked,
        patch("builtins.print"),
        patch("saka_cli.cli.logger", log),
    ):
        result = await cli.cleanup_wizard()
    lines = [c.args[0] for c in log.info.call_args_list + log.warning.call_args_list]
    return result, asked.call_args.args[0], lines


@pytest.mark.asyncio
async def test_cleanup_removes_both_versions_and_nothing_else(fake_keyrings, tmp_path):
    system, plaintext = fake_keyrings
    tokens = RealTokenManager()
    tokens.save_session("nogizaka46", "access")
    tokens.save_session("hinatazaka46", "access")
    system.set_password("pyhako", "sakurazaka46", "old")
    plaintext.set_password("pyhako", "nogizaka46", "old")
    system.set_password("pyhako", "something-else", "keep")
    plaintext.set_password("other-app", "nogizaka46", "keep")
    _make_old_folder()
    neighbour = get_user_data_dir().parent / "pyhako-notes"
    neighbour.mkdir()
    saved = tmp_path / "output" / "message.json"
    saved.parent.mkdir()
    saved.write_text("{}", encoding="utf-8")

    result, question, lines = await _cleanup(saved.parent)

    assert result is True
    assert "SakaDesk will be signed out" in question
    assert system.entries == {("pyhako", "something-else"): "keep"}
    assert plaintext.entries == {("other-app", "nogizaka46"): "keep"}
    assert not _old_folder().exists()
    assert neighbour.is_dir()
    assert saved.exists()
    assert get_string("cleanup_removed_signins").format(4) in lines
    assert get_string("cleanup_done") in lines


@pytest.mark.asyncio
async def test_nothing_stored_reports_nothing_removed(fake_keyrings):
    result, _, lines = await _cleanup()

    assert result is True
    signins = get_string("cleanup_removed_signins").split("{}")[0]
    assert not any(line.startswith(signins) for line in lines)
    assert get_string("cleanup_done") in lines


@pytest.mark.asyncio
async def test_without_a_working_keyring_no_store_is_opened(monkeypatch):
    """``keyring`` then has one in use that refuses everything."""
    monkeypatch.setattr("keyring.core._keyring_backend", fail.Keyring())
    tokens = MagicMock()
    monkeypatch.setattr("pysaka.credentials.TokenManager", tokens)
    log = MagicMock()

    result, _, lines = await _cleanup(log=log)

    assert result is True
    tokens.assert_not_called()  # the SDK logs errors when it opens this one
    log.warning.assert_not_called()
    signins = get_string("cleanup_removed_signins").split("{}")[0]
    assert not any(line.startswith(signins) for line in lines)
    assert get_string("cleanup_done") in lines
    (finished,) = [
        c for c in log.debug.call_args_list if c.args[0] == "cleanup_finished"
    ]
    assert (finished.kwargs["signins"], finished.kwargs["old_signins"]) == (0, 0)


@pytest.mark.asyncio
async def test_a_sign_in_that_stays_is_named_and_not_counted(
    fake_keyrings, monkeypatch
):
    system, _ = fake_keyrings
    tokens = RealTokenManager()
    tokens.save_session("nogizaka46", "access")
    tokens.save_session("hinatazaka46", "access")
    delete = system.delete_password

    def refuse_one(service, username):
        if service == "pysaka:nogizaka46":
            raise PasswordDeleteError("refused")
        delete(service, username)

    monkeypatch.setattr(system, "delete_password", refuse_one)

    result, _, lines = await _cleanup()

    assert result is False
    assert ("pysaka:nogizaka46", "credential") in system.entries
    assert get_string("cleanup_removed_signins").format(1) in lines
    kinds = get_string("cleanup_kind_signin")
    assert get_string("cleanup_incomplete").format(kinds) in lines
    assert get_string("cleanup_done") not in lines


@pytest.mark.asyncio
async def test_a_folder_that_stays_is_named_without_its_path(
    isolated_home, monkeypatch
):
    _make_old_folder()
    remove = shutil.rmtree

    def refuse_old(path, *args, **kwargs):
        if path == _old_folder() / "auth_data":
            raise PermissionError(f"in use: {path}")
        remove(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", refuse_old)

    result, _, lines = await _cleanup()

    assert result is False
    kinds = get_string("cleanup_kind_browser")
    assert get_string("cleanup_incomplete").format(kinds) in lines
    assert get_string("cleanup_done") not in lines
    assert not any(str(isolated_home) in line for line in lines)


@pytest.mark.asyncio
async def test_unknown_files_in_the_old_folder_stay():
    _make_old_folder()
    unknown = _old_folder() / "デスクトップ.db"
    unknown.write_text("keep", encoding="utf-8")
    log = MagicMock()

    result, _, lines = await _cleanup(log=log)

    assert result is True
    assert get_string("cleanup_done") in lines
    assert [p.name for p in _old_folder().iterdir()] == [unknown.name]
    assert get_string("cleanup_removed_settings").format(4) in lines
    log.debug.assert_any_call("cleanup_old_folder_kept", entries=1)


@pytest.mark.asyncio
async def test_the_old_folder_with_only_known_entries_is_removed():
    _make_old_folder()

    result, _, lines = await _cleanup()

    assert result is True
    assert not _old_folder().exists()
    kind = get_string("cleanup_kind_old_folder")
    assert get_string("cleanup_removed").format(kind) in lines


@pytest.mark.asyncio
async def test_a_link_in_place_of_the_old_folder_is_not_followed(tmp_path):
    (tmp_path / "auth_data").mkdir()
    (tmp_path / "config_nogizaka46.json").write_text("{}", encoding="utf-8")
    get_user_data_dir()
    _link(_old_folder(), tmp_path)

    result, _, lines = await _cleanup()

    assert result is False
    assert _old_folder().is_symlink()
    assert (tmp_path / "auth_data").is_dir()
    assert (tmp_path / "config_nogizaka46.json").exists()
    kinds = get_string("cleanup_kind_old_folder")
    assert get_string("cleanup_incomplete").format(kinds) in lines


@pytest.mark.asyncio
async def test_a_link_in_place_of_the_old_profile_is_not_followed(tmp_path):
    (tmp_path / "Cookies").write_text("x", encoding="utf-8")
    get_user_data_dir()
    _old_folder().mkdir()
    _link(_old_folder() / "auth_data", tmp_path)

    result, _, lines = await _cleanup()

    assert result is False
    assert (_old_folder() / "auth_data").is_symlink()
    assert (tmp_path / "Cookies").exists()
    kinds = get_string("cleanup_kind_browser")
    assert get_string("cleanup_incomplete").format(kinds) in lines


@pytest.mark.asyncio
async def test_without_a_system_keyring_the_plaintext_store_is_cleared(
    fake_keyrings, monkeypatch
):
    system, plaintext = fake_keyrings
    _no_keyring(monkeypatch, system)
    plaintext.set_password("pysaka:nogizaka46", "credential", "stored")
    plaintext.set_password("pyhako", "hinatazaka46", "old")

    result, _, lines = await _cleanup()

    assert result is True
    assert plaintext.entries == {}
    assert get_string("cleanup_removed_signins").format(2) in lines


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [None, "1"])
@pytest.mark.parametrize("default", ["none", "plaintext"])
async def test_a_plaintext_store_that_is_not_there_is_not_created(
    fake_keyrings, monkeypatch, allowed, default
):
    system, plaintext = fake_keyrings
    _no_keyring(monkeypatch, system)
    if default == "plaintext":  # keyring picks it itself where nothing else works
        monkeypatch.setattr("keyring.core._keyring_backend", plaintext)
    if allowed:
        monkeypatch.setenv("PYSAKA_ALLOW_PLAINTEXT_KEYRING", allowed)

    result, _, lines = await _cleanup()

    assert result is True
    assert get_string("cleanup_done") in lines
    assert not Path(plaintext.file_path).exists()
    assert os.environ.get("PYSAKA_ALLOW_PLAINTEXT_KEYRING") == allowed


@pytest.mark.asyncio
async def test_plaintext_sign_ins_beside_a_working_keyring_are_counted(fake_keyrings):
    system, plaintext = fake_keyrings
    RealTokenManager().save_session("nogizaka46", "access")
    plaintext.set_password("pysaka:nogizaka46", "credential", "stored")
    plaintext.set_password("pysaka:hinatazaka46", "credential", "stored")

    result, _, lines = await _cleanup()

    assert result is True
    assert system.entries == {}
    assert plaintext.entries == {}
    assert get_string("cleanup_removed_signins").format(3) in lines


@pytest.mark.asyncio
async def test_a_plaintext_sign_in_that_stays_is_named(fake_keyrings, monkeypatch):
    _, plaintext = fake_keyrings
    plaintext.set_password("pysaka:nogizaka46", "credential", "stored")
    delete = type(plaintext).delete_password

    def refuse_sign_ins(self, service, username):
        if service.startswith("pysaka:"):
            raise PasswordDeleteError("refused")
        delete(self, service, username)

    monkeypatch.setattr(type(plaintext), "delete_password", refuse_sign_ins)

    result, _, lines = await _cleanup()

    assert result is False
    kinds = get_string("cleanup_kind_signin")
    assert get_string("cleanup_incomplete").format(kinds) in lines
    assert get_string("cleanup_done") not in lines


@pytest.mark.asyncio
async def test_a_locked_keyring_is_not_reported_as_cleared(fake_keyrings, monkeypatch):
    system, _ = fake_keyrings

    def locked(*args):
        raise KeyringLocked("locked")

    for name in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(system, name, locked)

    result, _, lines = await _cleanup()

    assert result is False
    kinds = get_string("cleanup_kind_signin")
    assert get_string("cleanup_incomplete").format(kinds) in lines


# Each says that SakaDesk is signed out; the opposite sentence does not match.
SIGNED_OUT = {
    "en": "SakaDesk will be signed out",
    "ja": "SakaDesk でも.*(サイン|ログ)アウトされます",
    "zh-TW": "SakaDesk 也會一併登出",
    "zh-CN": "SakaDesk 也会一并退出",
    "yue": "SakaDesk 亦會一齊登出",
}


@pytest.mark.parametrize("language", list(STRINGS))
def test_every_question_names_sakadesk(language):
    assert "SakaDesk" in STRINGS[language]["cleanup_confirm"]
    assert re.search(SIGNED_OUT[language], STRINGS[language]["cleanup_confirm"])


@pytest.mark.parametrize("language", list(STRINGS))
def test_chrome_is_not_an_item_of_the_list(language):
    """The list above it is numbered: what is in it is removed."""
    line = STRINGS[language]["cleanup_linux_chrome"]

    assert "Google Chrome" in line
    assert not line[0].isdigit()


@pytest.mark.parametrize(("finished", "code"), [(False, 1), (True, None)])
def test_exit_code(finished, code):
    with (
        patch("sys.argv", ["saka-cli", "--cleanup"]),
        patch("saka_cli.cli.SakaCLI") as cli_class,
    ):
        cli_class.return_value.cleanup_wizard = AsyncMock(return_value=finished)

        assert main() == code
