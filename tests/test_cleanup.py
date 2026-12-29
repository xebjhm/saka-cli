"""What ``--cleanup`` removes, what it says, and how it ends.

The keyrings are the in-memory ones of conftest.py and the home folder is
temporary; ``TokenManager`` is the SDK's real one, so its strict delete runs.
"""

import shutil
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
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

    def no_keyring(*args):
        raise NoKeyringError("none")

    for name in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(system, name, no_keyring)
    plaintext.set_password("pysaka:nogizaka46", "credential", "stored")
    plaintext.set_password("pyhako", "hinatazaka46", "old")

    result, _, lines = await _cleanup()

    assert result is True
    assert plaintext.entries == {}
    assert get_string("cleanup_removed_signins").format(2) in lines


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


@pytest.mark.parametrize("language", list(STRINGS))
def test_every_question_names_sakadesk(language):
    assert "SakaDesk" in STRINGS[language]["cleanup_confirm"]


@pytest.mark.parametrize(("finished", "code"), [(False, 1), (True, None)])
def test_exit_code(finished, code):
    with (
        patch("sys.argv", ["saka-cli", "--cleanup"]),
        patch("saka_cli.cli.SakaCLI") as cli_class,
    ):
        cli_class.return_value.cleanup_wizard = AsyncMock(return_value=finished)

        assert main() == code
