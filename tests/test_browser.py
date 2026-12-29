"""Opening the browser: Chrome is missing, cannot start, or is needed silently.

No browser and no installer is ever started: ``BrowserAuth.login``, the process
start and Playwright are fakes. The error texts are those of Playwright 1.57.
"""

import asyncio
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from playwright._impl._driver import compute_driver_executable
from playwright.async_api import Error as PlaywrightError
from pysaka import BrowserAuth, Group
from structlog.testing import capture_logs

from saka_cli.cli import SakaCLI
from saka_cli.strings import STRINGS, get_language, get_string, set_language

SIGNED_IN = {
    "access_token": "at",
    "refresh_token": None,
    "cookies": {"session": "c1"},
    "app_id": "",
    "user_agent": "",
}

MISSING = PlaywrightError(
    "BrowserType.launch_persistent_context: Chromium distribution 'chrome' is not "
    'found at /opt/google/chrome/chrome\nRun "playwright install chrome"'
)
CALL_LOG = (
    "\nCall log:\n  - <launching> /opt/google/chrome/chrome "
    "--user-data-dir=/home/名前/.local/share/pysaka/auth_data"
)
NO_DISPLAY = PlaywrightError(
    "BrowserType.launch_persistent_context: Target page, context or browser has "
    "been closed\nLooks like you launched a headed browser without having a "
    "XServer running." + CALL_LOG
)
PROFILE_IN_USE = PlaywrightError(
    "BrowserType.launch_persistent_context: Failed to create a ProcessSingleton "
    "for your profile directory. This usually means that the profile is already "
    "in use by another instance of Chromium." + CALL_LOG
)
OTHER = PlaywrightError(
    "BrowserType.launch_persistent_context: Failed to launch chrome" + CALL_LOG
)


@pytest.fixture(autouse=True)
def english():
    previous = get_language()
    set_language("en")
    yield
    set_language(previous)


def installer(exit_code=0):
    """A started installer process that ends with ``exit_code``."""
    process = MagicMock()
    process.returncode = exit_code
    process.wait = AsyncMock(return_value=exit_code)
    return process


async def sign_in(login, start=None, system="Linux"):
    """Run the sign-in step.

    Args:
        login: What each opening of the browser returns or raises.
        start: The fake that starts the installer.
        system: The operating system.

    Returns:
        The result of the step, its log and the fake that starts the installer.
    """
    start = start or AsyncMock(return_value=installer())
    cli = SakaCLI(group=Group.HINATAZAKA46)
    with (
        patch("saka_cli.cli.BrowserAuth.login", new=AsyncMock(side_effect=login)),
        patch("asyncio.create_subprocess_exec", new=start),
        patch("platform.system", return_value=system),
        patch("builtins.print"),
        capture_logs() as logs,
    ):
        result = await cli.setup_wizard()
    return result, logs, start


def errors(logs) -> list:
    return [entry for entry in logs if entry["log_level"] == "error"]


# --- installing Chrome -------------------------------------------------------


@pytest.mark.parametrize("frozen", [True, False], ids=["binary", "source"])
@pytest.mark.asyncio
async def test_chrome_is_installed_by_the_playwright_driver(monkeypatch, frozen):
    if frozen:
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "executable", "/opt/saka-cli")

    result, logs, start = await sign_in([MISSING, SIGNED_IN])

    assert result is True
    start.assert_awaited_once()
    command = start.await_args.args
    assert command == (*compute_driver_executable(), "install", "chrome")
    assert sys.executable not in command
    # The installer can ask for a password, so it keeps the terminal.
    assert not {"stdin", "stdout", "stderr"} & set(start.await_args.kwargs)
    assert errors(logs) == []


@pytest.mark.parametrize(
    "start, details",
    [
        (
            AsyncMock(return_value=installer(1)),
            {"reason": "exit_code", "exit_code": 1},
        ),
        (
            AsyncMock(side_effect=FileNotFoundError("/home/名前/node")),
            {"reason": "not_started", "error_type": "FileNotFoundError"},
        ),
    ],
    ids=["failed", "not-started"],
)
@pytest.mark.asyncio
async def test_failed_install_gives_the_manual_way(start, details):
    result, logs, _ = await sign_in([MISSING], start)

    assert result is False
    failed, advice = errors(logs)
    assert failed == {
        "event": get_string("setup_chrome_fail"),
        "log_level": "error",
        **details,
    }
    assert advice["event"] == get_string("setup_manual_linux")


@pytest.mark.asyncio
async def test_interrupted_install_does_not_keep_running():
    process = installer()
    process.returncode = None
    process.wait.side_effect = asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await sign_in([MISSING], AsyncMock(return_value=process))

    process.kill.assert_called_once()


@pytest.mark.asyncio
async def test_missing_chrome_is_not_installed_outside_linux():
    result, logs, start = await sign_in([MISSING], system="Windows")

    assert result is False
    start.assert_not_awaited()
    assert [e["event"] for e in errors(logs)] == [get_string("setup_manual_other")]


@pytest.mark.parametrize("lang", sorted(STRINGS))
def test_manual_way_works_without_the_google_package_source(lang):
    advice = STRINGS[lang]["setup_manual_linux"]

    assert "https://www.google.com/chrome/" in advice
    # A downloaded file, not a package name that a plain system does not know.
    assert "apt install ./google-chrome-stable_current_amd64.deb" in advice
    assert "apt install google-chrome-stable" not in advice


# --- Chrome is there and does not start ----------------------------------------


@pytest.mark.parametrize(
    "error, key",
    [
        (NO_DISPLAY, "setup_browser_no_display"),
        (PROFILE_IN_USE, "setup_browser_profile_in_use"),
        (OTHER, "setup_browser_fail"),
    ],
    ids=["no-display", "profile-in-use", "other"],
)
@pytest.mark.asyncio
async def test_browser_that_does_not_start_is_reported_in_one_line(error, key):
    result, logs, start = await sign_in([error])

    assert result is False
    start.assert_not_awaited()  # Chrome is installed
    (line,) = errors(logs)
    assert line["event"] == get_string(key)
    assert line["error_type"] == "Error"
    assert "auth_data" not in str(line)  # the profile path is in the error text


@pytest.mark.asyncio
async def test_browser_that_does_not_start_after_the_install_is_no_install_error():
    result, logs, start = await sign_in([MISSING, NO_DISPLAY])

    assert result is False
    start.assert_awaited_once()
    assert [e["event"] for e in errors(logs)] == [
        get_string("setup_browser_no_display")
    ]


# --- the silent renewal ----------------------------------------------------------


@pytest.fixture
def no_channel_set(monkeypatch):
    # Set first, so that the variable is removed again after the test.
    monkeypatch.setenv("PYSAKA_BROWSER_CHANNEL", "")
    monkeypatch.delenv("PYSAKA_BROWSER_CHANNEL")


@pytest.mark.asyncio
async def test_silent_renewal_never_downloads_a_browser(tmp_path, no_channel_set):
    SakaCLI(group=Group.HINATAZAKA46)._make_client({}, {}, None)
    launch = AsyncMock(side_effect=PlaywrightError("Executable doesn't exist at x"))

    with (
        patch("pysaka.auth.async_playwright") as playwright,
        patch.object(
            BrowserAuth, "_install_bundled_chromium", new=AsyncMock()
        ) as download,
    ):
        chromium = playwright.return_value.__aenter__.return_value.chromium
        chromium.launch_persistent_context = launch
        renewed = await BrowserAuth.refresh_token_headless(Group.HINATAZAKA46, tmp_path)

    assert renewed is None
    assert [c.kwargs["channel"] for c in launch.await_args_list] == ["chrome", "msedge"]
    download.assert_not_awaited()


@pytest.mark.parametrize("chosen", ["msedge", ""])
def test_browser_channel_the_person_has_set_is_kept(monkeypatch, chosen):
    monkeypatch.setenv("PYSAKA_BROWSER_CHANNEL", chosen)

    SakaCLI(group=Group.HINATAZAKA46)._make_client({}, {}, None)

    assert os.environ["PYSAKA_BROWSER_CHANNEL"] == chosen
