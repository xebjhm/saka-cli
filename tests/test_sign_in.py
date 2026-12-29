"""A stored sign-in: renewed and saved, refused, or impossible to check just now.

The SDK's real ``Client`` runs here, over a scripted HTTP session. Nothing reaches
the network, and conftest.py isolates the home folder and the keyring.
"""

import asyncio
from copy import deepcopy
from http.cookies import SimpleCookie
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from pysaka import Client, Group, get_auth_dir
from structlog.testing import capture_logs

from saka_cli.cli import SakaCLI
from saka_cli.strings import get_language, get_string, set_language

GROUP = Group.HINATAZAKA46
STORED = {"access_token": "old", "refresh_token": None, "cookies": {"session": "c1"}}


@pytest.fixture(autouse=True)
def english():
    previous = get_language()
    set_language("en")
    yield
    set_language(previous)


@pytest.fixture(autouse=True)
def fresh_sdk_state(monkeypatch):
    """The SDK remembers a 429 and an unanswered renewal for the whole process."""
    monkeypatch.setattr("pysaka.client._REFRESH_BLOCKS", {})
    monkeypatch.setattr("pysaka.client._UNSETTLED_REFRESHES", {})


class Answer:
    """One HTTP answer, usable as ``async with session.get(...) as resp``."""

    headers: dict = {}

    def __init__(self, status, body=None, cookies=None):
        self.status = status
        self.body = body
        self.cookies = SimpleCookie(cookies or {})

    async def json(self):
        return self.body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def renewed(token, cookie):
    return Answer(200, {"access_token": token}, {"session": cookie})


class Service:
    """An HTTP session: ``renewals`` answer POSTs, ``reads`` answer GETs, in order.

    An exception in a list is raised in place of an answer.
    """

    def __init__(self, renewals=(), reads=()):
        self.renewals = list(renewals)
        self.reads = list(reads)
        self.sent_cookies = []
        self.read_with = []

    def post(self, url, headers=None, json=None, cookies=None):
        self.sent_cookies.append(dict(cookies or {}))
        return self._next(self.renewals)

    def get(self, url, headers=None, params=None):
        self.read_with.append(headers["Authorization"])
        return self._next(self.reads)

    @staticmethod
    def _next(answers):
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class Store:
    """The credential store; every ``TokenManager()`` of a test shares ``session``."""

    def __init__(self, session):
        self.session = deepcopy(session)

    def load_session(self, group):
        assert group == GROUP.value
        return deepcopy(self.session)

    def save_session(self, group, access_token, refresh_token=None, cookies=None):
        assert group == GROUP.value
        self.session = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "cookies": deepcopy(cookies),
        }


@pytest.fixture
def store(monkeypatch):
    store = Store(STORED)
    monkeypatch.setattr("pysaka.credentials.TokenManager", lambda: store)
    return store


def make_cli(tmp_path):
    return SakaCLI(output_dir=str(tmp_path / "out"), group=GROUP)


async def run(cli, service):
    with (
        patch("aiohttp.ClientSession", return_value=service),
        patch("saka_cli.cli.SyncManager") as manager_class,
        patch("builtins.input", return_value=""),
        patch("builtins.print"),
        capture_logs() as logs,
    ):
        result = await cli.run()
    return result, logs, manager_class


def errors(logs) -> list:
    return [e["event"] for e in logs if e["log_level"] == "error"]


def signs_in_as(store, token):
    """A sign-in step that finishes and stores a new session."""

    async def sign_in():
        store.save_session(GROUP.value, token, None, {"session": "fresh-cookie"})
        return True

    return AsyncMock(side_effect=sign_in)


# --- the renewed sign-in is saved --------------------------------------------


@pytest.mark.asyncio
async def test_renewal_in_the_middle_of_a_run_that_fails_later_is_saved(
    tmp_path, store
):
    service = Service(
        renewals=[renewed("t2", "c2"), renewed("t3", "c3")],
        reads=[Answer(401), Answer(500)],  # the room list: renewed, then failing
    )

    result, _, _ = await run(make_cli(tmp_path), service)

    assert result is False
    assert service.sent_cookies == [{"session": "c1"}, {"session": "c2"}]
    assert store.session["access_token"] == "t3"
    assert store.session["cookies"] == {"session": "c3"}


@pytest.mark.asyncio
async def test_renewal_is_saved_when_the_run_is_stopped(tmp_path, store):
    service = Service(
        renewals=[renewed("t2", "c2"), renewed("t3", "c3")],
        reads=[Answer(401), asyncio.CancelledError()],  # Ctrl+C under asyncio.run
    )

    with pytest.raises(asyncio.CancelledError):
        await run(make_cli(tmp_path), service)

    assert store.session["access_token"] == "t3"
    assert store.session["cookies"] == {"session": "c3"}


@pytest.mark.asyncio
async def test_renewal_while_the_wizard_lists_members_is_saved(tmp_path, store):
    cli = make_cli(tmp_path)
    cli.save_config({"tos_agreed": True})
    service = Service(
        renewals=[renewed("t2", "c2")], reads=[Answer(401), Answer(200, [])]
    )

    with patch("aiohttp.ClientSession", return_value=service):
        assert await cli.fetch_msg_members() == []

    assert store.session["access_token"] == "t2"
    assert store.session["cookies"] == {"session": "c2"}


# --- a refused sign-in ---------------------------------------------------------


@pytest.mark.parametrize(
    "cookies, renewals, says_expired",
    [
        ({"session": "c1"}, [Answer(401)], False),
        ({}, [], False),
        ({"session": "c1"}, [Answer(400, {"code": "invalid_parameter"})], True),
    ],
    ids=["cookies-refused", "nothing-to-renew-with", "session-ended"],
)
@pytest.mark.asyncio
async def test_refused_sign_in_opens_the_sign_in_step_and_goes_on(
    tmp_path, store, cookies, renewals, says_expired
):
    store.session["cookies"] = cookies
    service = Service(renewals, reads=[Answer(200, []) for _ in range(3)])
    cli = make_cli(tmp_path)
    cli.setup_wizard = signs_in_as(store, "fresh")

    with patch.object(cli, "show_session_expired") as expired:
        result, logs, manager_class = await run(cli, service)

    cli.setup_wizard.assert_awaited_once()
    assert expired.called is says_expired
    manager_class.assert_called_once()  # the backup went on
    assert result is None  # and found no groups
    assert set(service.read_with) == {"Bearer fresh"}
    assert "stored_sign_in_refused" in [e["event"] for e in logs]


@pytest.mark.asyncio
async def test_sign_in_that_did_not_finish_does_not_go_on_with_the_refused_one(
    tmp_path, store
):
    service = Service(renewals=[Answer(401)])
    cli = make_cli(tmp_path)
    cli.setup_wizard = AsyncMock(return_value=False)

    result, logs, manager_class = await run(cli, service)

    assert result is False
    assert get_string("run_setup_fail") in errors(logs)
    assert service.read_with == []
    manager_class.assert_not_called()


@pytest.mark.asyncio
async def test_new_sign_in_that_is_refused_too_ends_the_run(tmp_path, store):
    service = Service(renewals=[Answer(401), Answer(401)], reads=[Answer(401)])
    cli = make_cli(tmp_path)
    cli.setup_wizard = signs_in_as(store, "fresh")

    result, logs, manager_class = await run(cli, service)

    assert result is False
    cli.setup_wizard.assert_awaited_once()
    assert get_string("run_auth_fail_post_setup") in errors(logs)
    manager_class.assert_not_called()


# --- the service cannot be asked -------------------------------------------------


@pytest.mark.parametrize(
    "answer, status",
    [
        (aiohttp.ClientConnectionError(), None),
        (asyncio.TimeoutError(), None),
        (Answer(503), 503),
        (Answer(429), 429),
    ],
    ids=["offline", "timeout", "5xx", "429"],
)
@pytest.mark.asyncio
async def test_unavailable_service_does_not_open_the_sign_in_step(
    tmp_path, store, answer, status
):
    cli = make_cli(tmp_path)
    cli.setup_wizard = AsyncMock(return_value=True)

    result, logs, manager_class = await run(cli, Service(renewals=[answer]))

    assert result is False  # exit code 1
    cli.setup_wizard.assert_not_awaited()
    assert errors(logs) == [get_string("run_service_unavailable")]
    assert [e["status"] for e in logs if e["log_level"] == "error"] == [status]
    assert store.session == STORED
    manager_class.assert_not_called()


# --- what the sign-in step stores --------------------------------------------------


async def sign_in_with(cli, credentials):
    with (
        patch(
            "saka_cli.cli.BrowserAuth.login",
            new=AsyncMock(return_value=credentials),
        ),
        patch("builtins.print"),
    ):
        return await cli.setup_wizard()


@pytest.mark.parametrize(
    "older_settings",
    [
        {},
        {"x-talk-app-id": None, "user-agent": None},
        {"x-talk-app-id": "older app", "user-agent": "古い-agent"},
    ],
    ids=["none", "null", "values"],
)
@pytest.mark.asyncio
async def test_client_uses_the_app_id_and_user_agent_of_the_sdk(
    tmp_path, store, older_settings
):
    cli = make_cli(tmp_path)
    cli.save_config({"tos_agreed": True, **older_settings})

    # The keys of pysaka's LoginCredentials.
    signed_in = await sign_in_with(
        cli,
        {
            "access_token": "fresh",
            "refresh_token": None,
            "cookies": {"session": "c9"},
            "app_id": "browser app",
            "user_agent": "browser-agent",
        },
    )
    config = cli.load_config()
    client = cli._make_client(config, store.session, store)

    assert signed_in is True
    assert client.access_token == "fresh"
    assert client.app_id == Client(GROUP).app_id
    assert client.user_agent == Client(GROUP).user_agent
    assert config["tos_agreed"] is True
    assert "browser app" not in config.values()
    assert "browser-agent" not in config.values()


@pytest.mark.asyncio
async def test_sign_in_that_was_not_finished_is_reported_and_stores_nothing(
    tmp_path, store
):
    assert await sign_in_with(make_cli(tmp_path), None) is False
    assert store.session == STORED


@pytest.mark.asyncio
async def test_browser_folder_is_shown_without_the_home_folder(
    tmp_path, store, isolated_home
):
    with capture_logs() as logs:
        await sign_in_with(make_cli(tmp_path), None)

    folder = "~/" + get_auth_dir().relative_to(isolated_home).as_posix()
    assert get_string("setup_auth_dir").format(folder) in [e["event"] for e in logs]
    assert str(isolated_home) not in str(logs)
