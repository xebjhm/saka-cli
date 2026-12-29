"""The set-up wizard, and questions that are interrupted or cannot be asked.

Nothing here reaches the network, a browser or the keyring: the service client and
the sign-in step are fakes, and conftest.py isolates the home folder.
"""

import asyncio
import json
import signal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pysaka import ApiError, Group, SessionExpiredError, get_user_data_dir
from pysaka.credentials import NoSecureKeyringError
from structlog.testing import capture_logs

from saka_cli.cli import SakaCLI, SettingsError, main
from saka_cli.strings import STRINGS, get_language, get_string, set_language

SESSION = {"access_token": "at", "refresh_token": None, "cookies": {"session": "c1"}}
ROOM = {
    "id": 7,
    "name": "部屋なな 🌸",
    "state": "open",
    "subscription": {"state": "active"},
}
BATCH = ["saka-cli", "-s", "nogizaka46"]
WIZARD = ["saka-cli", "--interactive", "--lang", "en"]


@pytest.fixture(autouse=True)
def english(monkeypatch):
    previous = get_language()
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    set_language("en")
    yield
    set_language(previous)


def events(logs) -> list:
    return [entry["event"] for entry in logs]


def errors(logs) -> list:
    return [entry["event"] for entry in logs if entry["log_level"] == "error"]


def make_client(groups=(ROOM,)):
    client = MagicMock()
    client.get_groups = AsyncMock(return_value=list(groups))
    return client


def press_ctrl_c(prompt=""):
    """``input`` when Ctrl+C is pressed at the question and Enter after it."""
    signal.raise_signal(signal.SIGINT)
    return ""


def run_main(argv, answers, client=None):
    """Run ``main`` with a fake backup.

    Args:
        argv: The command line.
        answers: What each question returns or raises, or one function for all.
        client: The service client.

    Returns:
        The exit code, the log, the fake backup and the prompts and printed text.
    """
    shown: list = []
    pending = None if callable(answers) else iter(answers)

    def ask(prompt=""):
        shown.append(prompt)
        if pending is None:
            return answers(prompt)
        answer = next(pending)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    with (
        patch("sys.argv", argv),
        patch("saka_cli.cli.setup_logging"),
        patch("saka_cli.cli.Client", return_value=client or make_client()),
        patch("pysaka.credentials.TokenManager") as tokens,
        patch.object(SakaCLI, "run", autospec=True, return_value=True) as run,
        patch("builtins.input", side_effect=ask),
        patch("builtins.print", side_effect=lambda *a, **k: shown.extend(a)),
        capture_logs() as logs,
    ):
        tokens.return_value.load_session.return_value = SESSION
        code = main()
    return code, logs, run, shown


# --- the member list -----------------------------------------------------------


def run_wizard(client=None, sessions=(SESSION,), sign_in=True, member_ids=""):
    """Run the wizard in message mode; returns its result, log and sign-in step."""
    # service, terms, output folder, mode, past subscriptions, members
    answers = ["1", "y", "", "1", "n", member_ids]
    with (
        patch("builtins.input", side_effect=answers),
        patch("builtins.print"),
        patch("saka_cli.cli.Client", return_value=client or make_client()),
        patch("pysaka.credentials.TokenManager") as tokens,
        patch.object(
            SakaCLI, "setup_wizard", new_callable=AsyncMock, return_value=sign_in
        ) as setup,
        capture_logs() as logs,
    ):
        if isinstance(sessions, Exception):
            tokens.side_effect = sessions
        else:
            tokens.return_value.load_session.side_effect = sessions
        config = SakaCLI().run_interactive_wizard(force_lang=True)
    return config, logs, setup


def test_first_run_signs_in_and_then_offers_the_members():
    config, logs, setup = run_wizard(sessions=[None, SESSION], member_ids="7")

    setup.assert_awaited_once()
    assert config["members"] == [7]
    assert "_failed" not in config
    assert get_string("msg_sign_in_first") in events(logs)
    assert get_string("msg_no_members") not in events(logs)


def test_first_run_whose_sign_in_fails_ends_with_the_failure_line():
    client = make_client()

    config, logs, _ = run_wizard(client, sessions=[None], sign_in=False)

    assert config["_failed"] is True
    assert errors(logs) == [get_string("run_sign_in_failed")]
    assert get_string("msg_no_members") not in events(logs)
    client.get_groups.assert_not_awaited()


def test_missing_keyring_is_reported_as_that():
    config, logs, setup = run_wizard(sessions=RuntimeError("no keyring"))

    assert config["_failed"] is True
    assert get_string("error_keyring_required") in errors(logs)
    assert get_string("msg_no_members") not in events(logs)
    setup.assert_not_awaited()


@pytest.mark.parametrize(
    "error, way_out",
    [(NoSecureKeyringError("秘密の詳細"), True), (RuntimeError("秘密の詳細"), False)],
    ids=["no-keyring", "other"],
)
@pytest.mark.parametrize("step", ["wizard", "run", "sign-in"])
def test_unusable_keyring_is_said_the_same_way_everywhere(step, error, way_out):
    cli = SakaCLI()
    start = {
        "wizard": lambda: cli.list_msg_members(False),
        "run": cli.run,
        "sign-in": cli.setup_wizard,
    }[step]
    signed_in = AsyncMock(return_value={"access_token": "at"})
    with (
        patch("pysaka.credentials.TokenManager", side_effect=error),
        patch("saka_cli.cli.BrowserAuth.login", new=signed_in),
        patch("builtins.print"),
        capture_logs() as logs,
    ):
        assert not asyncio.run(start())

    line = get_string("error_secure_storage").format(type(error).__name__)
    assert errors(logs)[:2] == [line, get_string("error_keyring_required")]
    assert (get_string("error_keyring_plaintext") in errors(logs)) is way_out
    assert "秘密" not in str(logs)


@pytest.mark.parametrize("lang", sorted(STRINGS))
def test_way_out_without_a_keyring_names_the_variable(lang):
    text = STRINGS[lang]["error_keyring_plaintext"]

    assert "PYSAKA_ALLOW_PLAINTEXT_KEYRING=1" in text


def test_offline_after_the_sign_in_is_not_a_sign_in_problem():
    client = make_client()
    client.get_groups.side_effect = ApiError("Network error")

    config, logs, _ = run_wizard(client, sessions=[None, SESSION])

    assert config["_failed"] is True
    assert errors(logs) == [get_string("run_groups_unavailable")]


def test_empty_answer_of_the_service_is_no_members():
    config, logs, setup = run_wizard(make_client(groups=()))

    assert "_failed" not in config
    assert get_string("msg_no_members") in events(logs)
    setup.assert_not_awaited()


@pytest.mark.asyncio
async def test_closed_rooms_are_left_out_and_a_null_subscription_is_read():
    closed = {**ROOM, "id": 1, "state": "closed"}
    without = {**ROOM, "id": 2, "subscription": None}
    client = make_client([closed, without, ROOM])

    with (
        patch("saka_cli.cli.Client", return_value=client),
        patch("pysaka.credentials.TokenManager") as tokens,
    ):
        tokens.return_value.load_session.return_value = SESSION
        members = await SakaCLI().fetch_msg_members(True)

    assert [(m["id"], m["state"]) for m in members] == [(2, None), (7, "active")]


def test_blog_member_ids_stay_as_typed():
    # service, terms, output folder, mode, members
    answers = ["2", "y", "", "2", "01, 7"]
    with (
        patch("builtins.input", side_effect=answers),
        patch("builtins.print"),
        patch.object(
            SakaCLI,
            "fetch_blog_members",
            new=AsyncMock(return_value={"01": "名前いち", "7": "名前なな"}),
        ),
    ):
        config = SakaCLI().run_interactive_wizard(force_lang=True)

    assert config["members"] == ["01", "7"]


@pytest.mark.parametrize("slip", ["7番", "7, なな", ","])
def test_a_slip_in_the_member_ids_is_asked_again(slip):
    # service, terms, output folder, mode, past subscriptions, members twice
    code, logs, run, shown = run_main(WIZARD, ["1", "y", "", "1", "n", slip, "7"])

    assert code is None
    assert run.call_args.kwargs["group_ids"] == [7]
    assert shown.count(get_string("msg_id_prompt")) == 2
    assert events(logs).count(get_string("wizard_ids_not_understood")) == 1


@pytest.mark.parametrize("slip", ["01 名前", "０１", ","])
def test_a_slip_in_the_blog_member_ids_is_asked_again(slip):
    members = AsyncMock(return_value={"01": "名前いち"})
    with patch.object(SakaCLI, "fetch_blog_members", new=members):
        # service, terms, output folder, mode, members twice
        code, logs, run, shown = run_main(WIZARD, ["1", "y", "", "2", slip, "01"])

    assert code is None
    assert run.call_args.kwargs["member_ids"] == ["01"]
    assert shown.count(get_string("blog_id_prompt")) == 2
    assert events(logs).count(get_string("wizard_ids_not_understood")) == 1


@pytest.mark.parametrize(
    "argv",
    [
        WIZARD + ["-g", "5"],
        WIZARD + ["-m", "6"],
        ["saka-cli", "--lang", "en", "-m", "6"],
    ],
    ids=["-g", "-m", "no-service"],
)
def test_the_wizard_decides_and_not_the_ids_of_the_command_line(argv):
    line = get_string("wizard_ignores_ids")

    # service, terms, output folder, mode, past subscriptions, members: all
    _, logs, run, _ = run_main(argv, ["1", "y", "", "1", "n", ""])

    assert run.call_args.kwargs["group_ids"] is None
    assert run.call_args.kwargs["member_ids"] is None
    assert events(logs).count(line) == 1

    # Said before the first question, and only when there is something to say.
    assert line in events(run_main(argv, [EOFError()])[1])
    assert line not in events(run_main(WIZARD, [EOFError()])[1])


# --- options of the command line are the defaults ----------------------------------

OPTIONS = ["-s", "hinatazaka46", "-o", "バックアップ", "--include-offline"]


@pytest.mark.parametrize("answer, offline", [("", True), ("n", False)])
def test_enter_keeps_what_the_command_line_gave(answer, offline):
    # service, terms, output folder, mode, past subscriptions, members
    answers = ["", "y", "", "", answer, ""]

    code, _, run, shown = run_main(WIZARD + OPTIONS, answers)

    assert code is None
    cli = run.call_args.args[0]
    assert cli.group is Group.HINATAZAKA46
    assert str(cli.output_dir) == "バックアップ"
    assert run.call_args.kwargs["include_offline"] is offline
    assert get_string("interactive_service").format(3) in shown
    assert get_string("interactive_out").format("バックアップ") in shown
    assert any("[Y/n]" in text for text in shown)


@pytest.mark.parametrize("lang", sorted(STRINGS))
def test_service_question_names_the_default(lang):
    assert STRINGS[lang]["interactive_service"].count("{}") == 1
    assert "[y/N]" in STRINGS[lang]["interactive_offline"]


# --- Ctrl+C and closed input ---------------------------------------------------------

STOPS = pytest.mark.parametrize(
    "stop, code, line",
    [(KeyboardInterrupt, None, "run_interrupted"), (EOFError, 1, "input_closed")],
    ids=["ctrl-c", "closed"],
)


@STOPS
@pytest.mark.parametrize("answered", range(6))
def test_every_question_of_the_wizard_can_be_stopped(answered, stop, code, line):
    # service, terms, output folder, mode, past subscriptions; then the members
    answers = ["1", "y", "", "1", "n"][:answered] + [stop()]

    result, logs, run, _ = run_main(WIZARD, answers)

    assert result == code
    assert events(logs).count(get_string(line)) == 1
    run.assert_not_called()


@STOPS
def test_language_question_can_be_stopped(stop, code, line):
    result, logs, _, _ = run_main(["saka-cli", "--interactive"], [stop()])

    assert result == code
    assert get_string(line) in events(logs)


@STOPS
def test_terms_question_can_be_stopped(stop, code, line):
    result, logs, run, _ = run_main(BATCH, [stop()])

    assert result == code
    assert get_string(line) in events(logs)
    run.assert_not_called()


def test_ctrl_c_while_the_member_list_is_read():
    client = make_client()

    async def slow(*args, **kwargs):
        signal.raise_signal(signal.SIGINT)
        await asyncio.sleep(30)

    client.get_groups = slow

    code, logs, _, _ = run_main(WIZARD, ["1", "y", "", "1", "n"], client)

    assert code is None
    assert get_string("run_interrupted") in events(logs)


def test_ctrl_c_at_the_cleanup_question():
    went_on = []

    async def cleanup(self):
        input("?")
        went_on.append(True)

    with patch.object(SakaCLI, "cleanup_wizard", cleanup):
        result, logs, _, _ = run_main(["saka-cli", "--cleanup"], press_ctrl_c)

    assert result is None
    assert get_string("run_interrupted") in events(logs)
    assert went_on == []


def test_cleanup_that_cannot_ask_says_so_and_removes_nothing():
    cli = SakaCLI(group=Group.NOGIZAKA46)
    cli.save_config({"tos_agreed": True})

    code, logs, _, _ = run_main(["saka-cli", "--cleanup"], [EOFError()])

    assert code == 1
    assert errors(logs) == [get_string("cleanup_input_closed")]
    assert cli.config_file.exists()


@pytest.mark.parametrize("cleaned, code", [(True, None), (None, None), (False, 1)])
def test_cleanup_that_left_something_exits_with_1(cleaned, code):
    with patch.object(SakaCLI, "cleanup_wizard", new=AsyncMock(return_value=cleaned)):
        assert run_main(["saka-cli", "--cleanup"], [])[0] == code


def test_unexpected_error_is_shown_without_its_text():
    with patch.object(SakaCLI, "check_tos", side_effect=RuntimeError("秘密の詳細")):
        code, logs, _, _ = run_main(BATCH, [])

    assert code == 1
    assert get_string("run_fatal").format("RuntimeError") in events(logs)
    assert "秘密" not in str(logs)


def run_with_an_ended_session(answers):
    """``main`` with the real ``run`` and a session the service has ended."""
    SakaCLI(group=Group.NOGIZAKA46).save_config({"tos_agreed": True})
    client = make_client()
    client.refresh_access_token = AsyncMock(side_effect=SessionExpiredError("ended"))
    with (
        patch("sys.argv", BATCH),
        patch("saka_cli.cli.setup_logging"),
        patch("saka_cli.cli.Client", return_value=client),
        patch("pysaka.credentials.TokenManager") as tokens,
        patch("aiohttp.ClientSession"),
        patch.object(SakaCLI, "setup_wizard", new_callable=AsyncMock) as setup,
        patch("builtins.input", side_effect=answers),
        patch("builtins.print"),
        capture_logs() as logs,
    ):
        tokens.return_value.load_session.return_value = SESSION
        code = main()
    setup.assert_not_awaited()
    return code, logs


def test_closed_input_after_an_ended_session_is_one_line():
    code, logs = run_with_an_ended_session([EOFError()])

    assert code == 1
    assert errors(logs) == [get_string("input_closed")]


def test_ctrl_c_at_the_question_after_an_ended_session():
    code, logs = run_with_an_ended_session(press_ctrl_c)

    assert code is None
    assert get_string("run_interrupted") in events(logs)


@pytest.mark.parametrize("stop", [EOFError, KeyboardInterrupt])
def test_last_pause_keeps_the_exit_code(stop):
    with (
        patch("sys.argv", WIZARD),
        patch("sys.platform", "win32"),
        patch("saka_cli.cli.setup_logging"),
        patch("saka_cli.cli.SakaCLI") as cli_class,
        patch("builtins.input", side_effect=stop),
    ):
        cli_class.return_value.run_interactive_wizard.return_value = {"_failed": True}

        assert main() == 1


# --- settings that cannot be used -----

DAMAGED = pytest.mark.parametrize(
    "content",
    [b'{"tos_agreed": tr', b"[]", b"\xff\xfe\x00"],
    ids=["cut-off", "not-settings", "not-text"],
)


@DAMAGED
def test_damaged_settings_end_in_one_line_and_are_not_overwritten(content):
    path = SakaCLI(group=Group.NOGIZAKA46).config_file
    path.write_bytes(content)

    code, logs, run, _ = run_main(BATCH, ["y"])

    assert code == 1
    assert errors(logs) == [
        get_string("settings_damaged").format(
            "~/.local/share/pysaka/config_nogizaka46.json"
        )
    ]
    assert path.read_bytes() == content
    run.assert_not_called()


@DAMAGED
def test_damaged_preferences_are_not_overwritten_by_the_wizard(content):
    path = get_user_data_dir() / "cli_preferences.json"
    path.write_bytes(content)

    code, logs, _, _ = run_main(["saka-cli", "--interactive"], ["1"])

    assert code == 1
    assert len(errors(logs)) == 1
    assert path.read_bytes() == content


def test_settings_folder_that_cannot_be_made_ends_in_one_line(isolated_home):
    folder = isolated_home / ".local" / "share" / "pysaka"
    refused = PermissionError(13, "Permission denied", str(folder))

    with patch("saka_cli.cli.get_user_data_dir", side_effect=refused):
        code, logs, _, _ = run_main(BATCH, ["y"])

    assert code == 1
    assert errors(logs) == [
        get_string("settings_no_access").format("~/.local/share/pysaka")
    ]
    assert str(isolated_home) not in str(logs)


def test_settings_that_cannot_be_written_are_a_settings_error(tmp_path):
    cli = SakaCLI(group=Group.NOGIZAKA46)
    cli.config_file = tmp_path / "missing" / "config_nogizaka46.json"

    with pytest.raises(SettingsError) as refused:
        cli.save_config({"tos_agreed": True})

    assert refused.value.reason == "no_access"
    assert str(tmp_path) not in str(refused.value)


def test_settings_are_saved_and_read_back():
    cli = SakaCLI(group=Group.NOGIZAKA46)

    cli.save_config({"note": "テスト 🌸"})

    assert cli.load_config() == {"note": "テスト 🌸"}
    assert json.loads(cli.config_file.read_text(encoding="utf-8")) == cli.load_config()
