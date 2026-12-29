"""A refused room, member or blog page is left out, reported, and the run goes on.

Nothing here reaches the network: ``Client``, ``SyncManager`` and the blog
scraper are fakes, and conftest.py isolates the home folder and the keyring.
"""

import asyncio
import errno
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pysaka import (
    ApiError,
    Group,
    RateLimitedError,
    RefreshFailedError,
    SessionExpiredError,
)
from pysaka.blog import BlogEntry, BlogListError, SkippedPost
from structlog.testing import capture_logs

from saka_cli.cli import SakaCLI, SettingsError, main
from saka_cli.strings import get_language, get_string, set_language

ROOMS = [{"id": 1, "name": "部屋いち 🌸"}, {"id": 2, "name": "部屋に"}]
REFUSED = ApiError("Request refused: status 403", 403)
SESSION = {"access_token": "at", "refresh_token": "rt", "cookies": {}}


@pytest.fixture(autouse=True)
def english():
    previous = get_language()
    set_language("en")
    yield
    set_language(previous)


def done() -> str:
    return get_string("run_done").strip()


def events(logs) -> list:
    return [entry["event"] for entry in logs]


def make_client(refused_members=(), refused_timelines=()):
    client = MagicMock()
    client.access_token = "at"
    client.refresh_access_token = AsyncMock(return_value=True)
    client.get_groups = AsyncMock(return_value=ROOMS)

    async def get_members(session, gid):
        if gid in refused_members:
            raise REFUSED
        return [{"id": gid * 10, "name": f"テスト{gid}"}]

    async def get_messages(session, gid, **kwargs):
        if gid in refused_timelines:
            raise REFUSED
        return []

    client.get_members = get_members
    client.get_messages = get_messages
    return client


def make_manager(client, *, scanned=True, media=0, failed=0, gone=0):
    manager = MagicMock()
    manager.client = client
    manager.history_scanned.return_value = scanned
    manager.get_last_ts.return_value = "2026-01-02T00:00:00Z"
    manager.extra_room_members = AsyncMock(return_value=[])
    manager.room_archive_complete = AsyncMock(return_value=True)
    manager.given_up_media.return_value = [{"message_id": i} for i in range(gone)]

    async def sync_member(session, group, member, media_queue, **kwargs):
        media_queue.extend({"message_id": i} for i in range(media))

    async def process_media_queue(session, chunk, item_callback=None, **kwargs):
        for index, _ in enumerate(chunk):
            item_callback(index >= failed)

    manager.sync_member = AsyncMock(side_effect=sync_member)
    manager.process_media_queue = process_media_queue
    return manager


async def run_messages(tmp_path, client, manager):
    cli = SakaCLI(output_dir=str(tmp_path / "out"), group=Group.HINATAZAKA46)
    with (
        patch("pysaka.credentials.TokenManager") as tokens,
        patch("saka_cli.cli.Client", return_value=client),
        patch("saka_cli.cli.SyncManager", return_value=manager),
        patch("aiohttp.ClientSession"),
        capture_logs() as logs,
    ):
        tokens.return_value.load_session.return_value = SESSION
        result = await cli.run()
    return result, logs


def synced_rooms(manager) -> list:
    return [c.args[1]["id"] for c in manager.sync_member.await_args_list]


@pytest.mark.asyncio
async def test_nothing_left_out_says_done(tmp_path):
    client = make_client()

    result, logs = await run_messages(tmp_path, client, make_manager(client))

    assert result is True
    assert done() in events(logs)
    assert get_string("run_done_partial") not in events(logs)


@pytest.mark.parametrize("refusal", ["refused_members", "refused_timelines"])
@pytest.mark.asyncio
async def test_refused_room_is_named_and_the_others_are_synced(tmp_path, refusal):
    client = make_client(**{refusal: (1,)})
    manager = make_manager(client)

    result, logs = await run_messages(tmp_path, client, manager)

    assert result is False
    assert synced_rooms(manager) == [2]
    assert get_string("run_left_rooms").format("部屋いち 🌸") in events(logs)
    assert done() not in events(logs)


@pytest.mark.asyncio
async def test_every_room_refused_fails_the_run_in_one_line(tmp_path):
    client = make_client(refused_members=(1, 2))
    manager = make_manager(client)

    result, logs = await run_messages(tmp_path, client, manager)

    assert result is False
    assert get_string("run_error").format("ApiError (403)") in events(logs)
    assert done() not in events(logs)
    manager.sync_member.assert_not_awaited()


@pytest.mark.asyncio
async def test_unexpected_error_is_shown_without_its_text(tmp_path):
    client = make_client()
    client.get_groups.side_effect = OSError(errno.ENOSPC, "秘密の詳細")

    result, logs = await run_messages(tmp_path, client, make_manager(client))

    assert result is False
    line = get_string("run_error").format("OSError (ENOSPC)")
    (entry,) = [e for e in logs if e["event"] == line]
    assert (entry["error_type"], entry["reason"]) == ("OSError", "ENOSPC")
    assert "秘密" not in str(logs)


@pytest.mark.asyncio
async def test_settings_error_in_the_middle_of_a_run_keeps_its_line(tmp_path):
    """``main`` shows its text, which names the file and what to do."""
    client = make_client()
    damaged = SettingsError("damaged", tmp_path / "config_hinatazaka46.json")

    with (
        patch.object(SakaCLI, "_connect", side_effect=damaged),
        pytest.raises(SettingsError),
    ):
        await run_messages(tmp_path, client, make_manager(client))


@pytest.mark.asyncio
async def test_room_scanned_without_its_extra_authors_is_left_out(tmp_path):
    client = make_client()
    manager = make_manager(client, scanned=False)
    manager.extra_room_members.side_effect = [ApiError("no", 401), []]

    result, logs = await run_messages(tmp_path, client, manager)

    assert result is False
    assert any(
        e.startswith(get_string("run_left_rooms").format("")) for e in events(logs)
    )


@pytest.mark.asyncio
async def test_failed_downloads_are_counted(tmp_path):
    client = make_client()

    result, logs = await run_messages(
        tmp_path, client, make_manager(client, media=3, failed=2)
    )

    assert result is False
    assert get_string("run_left_files_failed").format(2) in events(logs)
    assert done() not in events(logs)


@pytest.mark.asyncio
async def test_files_given_up_earlier_are_information_and_the_run_is_done(tmp_path):
    client = make_client()

    result, logs = await run_messages(tmp_path, client, make_manager(client, gone=4))

    listed_in = (tmp_path / "out" / "日向坂46").absolute() / "sync_state.json"
    assert result is True
    assert done() in events(logs)
    assert get_string("run_done_partial") not in events(logs)
    line = get_string("run_files_given_up").format(4, listed_in)
    assert [e["log_level"] for e in logs if e["event"] == line] == ["info"]


@pytest.mark.asyncio
async def test_incomplete_scan_is_left_out(tmp_path):
    client = make_client()
    manager = make_manager(client, scanned=False)
    manager.room_archive_complete.side_effect = lambda group, messages: group["id"] != 1

    result, logs = await run_messages(tmp_path, client, manager)

    assert result is False
    assert get_string("run_left_rooms").format("部屋いち 🌸") in events(logs)
    assert done() not in events(logs)


@pytest.mark.asyncio
async def test_room_whose_scan_mark_was_not_saved_is_left_out(tmp_path):
    client = make_client()
    manager = make_manager(client, scanned=False)
    manager.mark_history_scanned.side_effect = lambda gid: gid != 1

    result, logs = await run_messages(tmp_path, client, manager)

    assert result is False
    assert get_string("run_left_rooms").format("部屋いち 🌸") in events(logs)
    assert done() not in events(logs)


@pytest.mark.asyncio
async def test_rooms_deferred_by_rate_limit_are_named(tmp_path):
    client = make_client()
    client.get_messages = AsyncMock(side_effect=RateLimitedError("slow down"))

    result, logs = await run_messages(
        tmp_path, client, make_manager(client, scanned=False)
    )

    client.get_messages.assert_awaited_once()  # the second room never fetched
    assert result is False
    assert get_string("run_left_rooms").format("部屋いち 🌸, 部屋に") in events(logs)
    assert events(logs).count(get_string("run_rate_limited")) == 1


@pytest.mark.asyncio
async def test_rate_limit_in_the_only_room_is_said_instead_of_an_error(tmp_path):
    client = make_client()
    client.get_groups = AsyncMock(return_value=ROOMS[:1])
    client.get_messages = AsyncMock(side_effect=RateLimitedError("slow down"))

    result, logs = await run_messages(tmp_path, client, make_manager(client))

    assert result is False
    assert events(logs).count(get_string("run_rate_limited")) == 1
    error = get_string("run_error").format("")
    assert not any(e.startswith(error) for e in events(logs))
    assert done() not in events(logs)


@pytest.mark.asyncio
async def test_rate_limit_at_a_member_list_is_said_in_the_closing_lines(tmp_path):
    client = make_client()
    get_members = client.get_members

    async def limited_for_1(session, gid):
        if gid == 1:
            raise RateLimitedError("slow down")
        return await get_members(session, gid)

    client.get_members = limited_for_1

    result, logs = await run_messages(tmp_path, client, make_manager(client))

    assert result is False
    assert get_string("run_left_rooms").format("部屋いち 🌸") in events(logs)
    assert events(logs).count(get_string("run_rate_limited")) == 1


@pytest.mark.asyncio
async def test_other_refusals_are_not_called_a_pause(tmp_path):
    client = make_client(refused_timelines=(1,))

    result, logs = await run_messages(tmp_path, client, make_manager(client))

    assert result is False
    assert get_string("run_rate_limited") not in events(logs)


# --- blogs -------------------------------------------------------------------


class FakeScraper:
    """Member "1" loses its second list page; ``broken`` members lose the first.

    ``skipped`` maps a member id to the reasons of the posts left out.
    """

    def __init__(self, broken=(), skipped=None, unreadable_members=("1",)):
        self.broken = broken
        self.skipped = skipped or {}
        self.cut_short = unreadable_members

    async def get_members(self):
        raise BlogListError("Member list failed: HTTP 503", 503)

    async def get_blogs(self, member_id, skipped=None):
        reasons = self.skipped.get(member_id, ())
        skipped.extend(SkippedPost(str(i), r) for i, r in enumerate(reasons))
        if member_id not in self.broken and member_id not in self.skipped:
            yield f"post-{member_id}"
        if member_id in self.cut_short or member_id in self.broken:
            raise BlogListError("Blog list page 1 failed: HTTP 503", 503)


async def run_blogs(tmp_path, scraper, members_cache, member_ids=None):
    cli = SakaCLI(output_dir=str(tmp_path), group=Group.HINATAZAKA46)
    cli._save_blog_html = AsyncMock()
    with (
        patch("pysaka.blog.get_scraper", return_value=scraper),
        capture_logs() as logs,
    ):
        result = await cli.run(
            mode="blog", member_ids=member_ids, blog_members_cache=members_cache
        )
    saved = sorted(c.args[1] for c in cli._save_blog_html.await_args_list)
    return result, saved, logs


@pytest.mark.asyncio
async def test_failed_blog_page_keeps_posts_read_and_other_members(tmp_path):
    result, saved, logs = await run_blogs(
        tmp_path, FakeScraper(), {"1": "名前いち", "2": "名前に"}
    )

    assert result is False
    assert saved == ["post-1", "post-2"]
    assert get_string("blog_member_incomplete").format("名前いち") in events(logs)
    assert get_string("run_left_blogs").format("名前いち") in events(logs)


@pytest.mark.asyncio
async def test_no_post_read_is_not_reported_as_no_blogs(tmp_path):
    result, saved, logs = await run_blogs(
        tmp_path, FakeScraper(broken=("3",)), {"3": "名前さん"}
    )

    assert result is False
    assert saved == []
    assert get_string("blog_no_blogs") not in events(logs)
    assert get_string("run_left_blogs").format("名前さん") in events(logs)


@pytest.mark.asyncio
async def test_refused_blog_member_list_is_one_line(tmp_path):
    result, saved, logs = await run_blogs(tmp_path, FakeScraper(), None)

    assert result is False
    assert saved == []
    assert get_string("blog_members_unavailable") in events(logs)


@pytest.mark.asyncio
async def test_skipped_posts_are_counted_per_member(tmp_path):
    scraper = FakeScraper(
        skipped={"4": ["refused", "unreadable"]}, unreadable_members=()
    )

    result, saved, logs = await run_blogs(
        tmp_path, scraper, {"4": "名前よん", "2": "名前に"}
    )

    assert result is False
    assert saved == ["post-2"]
    assert get_string("blog_posts_unread").format(2, "名前よん") in events(logs)
    assert get_string("run_left_posts").format(2) in events(logs)


@pytest.mark.asyncio
async def test_every_post_skipped_is_not_no_blogs(tmp_path):
    scraper = FakeScraper(skipped={"4": ["refused"]}, unreadable_members=())

    result, _, logs = await run_blogs(tmp_path, scraper, {"4": "名前よん"})

    assert result is False
    assert get_string("blog_no_blogs") not in events(logs)
    assert get_string("run_left_posts").format(1) in events(logs)


@pytest.mark.asyncio
async def test_removed_posts_are_said_but_are_not_a_failure(tmp_path):
    scraper = FakeScraper(skipped={"4": ["gone", "gone"]}, unreadable_members=())

    result, _, logs = await run_blogs(tmp_path, scraper, {"4": "名前よん"})

    assert result is True
    assert get_string("blog_posts_gone").format(2, "名前よん") in events(logs)
    assert get_string("blog_no_blogs") not in events(logs)
    assert get_string("run_done_partial") not in events(logs)


class Blogs:
    """The posts of each member id; no other id has a blog."""

    def __init__(self, posts: dict):
        self.posts = posts

    async def get_blogs(self, member_id, skipped=None):
        for entry in self.posts.get(member_id, []):
            yield entry


def not_found(logs) -> list:
    line = get_string("run_left_blog_ids_not_found").format("")
    return [e.removeprefix(line) for e in events(logs) if e.startswith(line)]


@pytest.mark.parametrize(
    "asked, saved_posts, named",
    [
        ([1, 99], ["post-1"], "99"),
        ([99], [], "99"),
        ([100, 1, 99], ["post-1"], "99, 100"),
    ],
    ids=["next-to-a-valid-one", "alone", "two"],
)
@pytest.mark.asyncio
async def test_id_without_a_blog_is_named(tmp_path, asked, saved_posts, named):
    result, saved, logs = await run_blogs(
        tmp_path, Blogs({"1": ["post-1"]}), {"1": "名前いち"}, asked
    )

    assert result is False  # main() turns this into exit code 1
    assert saved == saved_posts
    assert not_found(logs) == [named]
    assert get_string("blog_no_blogs") not in events(logs)
    assert done() not in events(logs)


@pytest.mark.asyncio
async def test_id_outside_the_list_with_posts_is_backed_up(tmp_path):
    result, saved, logs = await run_blogs(
        tmp_path, Blogs({"50": ["post-50"]}), {"1": "名前いち"}, [50]
    )

    assert result is True
    assert saved == ["post-50"]
    assert not_found(logs) == []


@pytest.mark.asyncio
async def test_listed_member_without_posts_is_not_called_not_found(tmp_path):
    result, _, logs = await run_blogs(tmp_path, Blogs({}), {"1": "名前いち"}, [1])

    assert result is True
    assert not_found(logs) == []
    assert get_string("blog_no_blogs") in events(logs)


@pytest.mark.asyncio
async def test_unlisted_id_whose_blog_could_not_be_read_is_named_once(tmp_path):
    result, _, logs = await run_blogs(
        tmp_path, FakeScraper(broken=("99",)), {"1": "名前いち"}, [99]
    )

    assert result is False
    assert get_string("run_left_blogs").format("Member_99") in events(logs)
    assert not_found(logs) == []


# --- saving posts ------------------------------------------------------------


def post(post_id, published_at=datetime(2024, 3, 5, 12, 30)):
    return BlogEntry(
        id=post_id,
        title=f"題名 {post_id} 🌸",
        content="<p>本文</p>",
        published_at=published_at,
        url=f"https://example.invalid/{post_id}",
    )


class PostScraper:
    def __init__(self, *posts):
        self.posts = posts

    async def get_blogs(self, member_id, skipped=None):
        for entry in self.posts:
            yield entry


async def back_up_posts(cli, *posts):
    with (
        patch("pysaka.blog.get_scraper", return_value=PostScraper(*posts)),
        capture_logs() as logs,
    ):
        result = await cli.run(mode="blog", blog_members_cache={"1": "名前いち"})
    return result, logs


def saved_pages(root) -> dict:
    """Post folder name to page text, for every page saved under ``root``."""
    return {
        page.parent.name: page.read_text(encoding="utf-8")
        for page in root.glob("*/blogs/*/*/index.html")
    }


@pytest.mark.asyncio
async def test_undated_post_is_saved_without_a_date_line(tmp_path):
    cli = SakaCLI(output_dir=str(tmp_path), group=Group.NOGIZAKA46)

    result, _ = await back_up_posts(cli, post("10", None), post("11"))

    pages = saved_pages(tmp_path)
    assert result is True
    assert sorted(pages) == ["20240305_11", "undated_10"]
    assert 'class="date"' not in pages["undated_10"]
    assert "None" not in pages["undated_10"]
    assert '<div class="date">2024-03-05 12:30</div>\n<hr>' in pages["20240305_11"]


@pytest.mark.asyncio
async def test_post_that_cannot_be_saved_is_counted_and_the_rest_are_saved(tmp_path):
    cli = SakaCLI(output_dir=str(tmp_path), group=Group.NOGIZAKA46)
    save = cli._save_blog_html

    async def failing_first(session, entry, *args):
        if entry.id == "10":
            raise OSError("秘密の詳細")
        return await save(session, entry, *args)

    cli._save_blog_html = failing_first

    result, logs = await back_up_posts(cli, post("10"), post("11"))

    assert result is False
    assert sorted(saved_pages(tmp_path)) == ["20240305_11"]
    assert get_string("run_left_unsaved").format(1) in events(logs)
    failed = [e for e in logs if e["event"] == "blog_post_save_failed"]
    assert failed == [
        {
            "event": "blog_post_save_failed",
            "log_level": "warning",
            "post_id": "10",
            "error_type": "OSError",
        }
    ]


@pytest.mark.asyncio
async def test_cancellation_while_saving_passes_through(tmp_path):
    cli = SakaCLI(output_dir=str(tmp_path), group=Group.NOGIZAKA46)
    cli._save_blog_html = AsyncMock(side_effect=asyncio.CancelledError)

    with pytest.raises(asyncio.CancelledError):
        await back_up_posts(cli, post("10"))


# --- no connection (the real SDK scrapers over a session that times out) -----


class EmptyPage:
    status = 200

    async def text(self):
        return "<html></html>"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class TimingOutSession:
    """Every request times out, except blog lists of members not in ``offline``."""

    def __init__(self, offline=None):
        self.offline = offline
        self.asked = []

    def get(self, url, params=None, **kwargs):
        member = (params or {}).get("ct")
        self.asked.append(member)
        if self.offline is None or member in self.offline:
            raise asyncio.TimeoutError
        return EmptyPage()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.mark.asyncio
async def test_timeout_for_one_member_does_not_end_the_blog_backup(tmp_path):
    session = TimingOutSession(offline={"1"})
    cli = SakaCLI(output_dir=str(tmp_path), group=Group.HINATAZAKA46)

    with patch("aiohttp.ClientSession", return_value=session), capture_logs() as logs:
        result = await cli.run(
            mode="blog", blog_members_cache={"1": "名前いち", "2": "名前に"}
        )

    assert result is False
    assert "2" in session.asked
    assert get_string("run_left_blogs").format("名前いち") in events(logs)


def test_wizard_offline_ends_in_one_line():
    with patch("aiohttp.ClientSession", return_value=TimingOutSession()):
        # service, terms, output folder, mode
        with (
            patch("builtins.input", side_effect=["1", "y", "", "2"]),
            patch("builtins.print"),
            capture_logs() as logs,
        ):
            config = SakaCLI().run_interactive_wizard(force_lang=True)

    assert config["_failed"] is True
    assert get_string("blog_members_unavailable") in events(logs)


# --- wizard ------------------------------------------------------------------


def run_wizard(answers, client=None, scraper=None):
    with (
        patch("builtins.input", side_effect=answers),
        patch("builtins.print"),
        patch("pysaka.credentials.TokenManager") as tokens,
        patch("saka_cli.cli.Client", return_value=client),
        patch("pysaka.blog.get_scraper", return_value=scraper),
        capture_logs() as logs,
    ):
        tokens.return_value.load_session.return_value = SESSION
        config = SakaCLI().run_interactive_wizard(force_lang=True)
    return config, logs


def test_wizard_ends_calmly_when_blog_member_list_is_refused():
    # service, terms, output folder, mode
    config, logs = run_wizard(["1", "y", "", "2"], scraper=FakeScraper())

    assert config["_failed"] is True
    assert get_string("blog_members_unavailable") in events(logs)


def test_wizard_does_not_call_a_refusal_no_members():
    client = make_client()
    client.get_groups.side_effect = REFUSED

    # service, terms, output folder, mode, past subscriptions
    config, logs = run_wizard(["1", "y", "", "1", "n"], client=client)

    assert config["_failed"] is True
    assert get_string("run_groups_unavailable") in events(logs)
    assert get_string("msg_no_members") not in events(logs)


def test_wizard_offers_sign_in_before_saying_it_did_not_work():
    client = make_client()
    client.get_groups.side_effect = RefreshFailedError("no")  # before and after

    with patch.object(SakaCLI, "setup_wizard", new_callable=AsyncMock) as sign_in:
        config, logs = run_wizard(["1", "y", "", "1", "n"], client=client)

    sign_in.assert_awaited_once()
    assert config["_failed"] is True
    assert get_string("run_sign_in_failed") in events(logs)
    assert get_string("run_groups_unavailable") not in events(logs)
    assert "--cleanup" not in get_string("run_sign_in_failed")


def test_wizard_sign_in_that_raises_does_not_claim_no_members():
    client = make_client()
    client.get_groups.side_effect = SessionExpiredError("expired")

    with patch.object(SakaCLI, "setup_wizard", new_callable=AsyncMock) as sign_in:
        sign_in.side_effect = RuntimeError("browser window closed")
        config, logs = run_wizard(["1", "y", "", "1", "n"], client=client)

    assert config["_failed"] is True
    assert get_string("run_sign_in_failed") in events(logs)
    assert get_string("msg_no_members") not in events(logs)
    client.get_groups.assert_awaited_once()  # no second try without a sign-in


def test_wizard_offers_sign_in_when_the_session_expired():
    client = make_client()
    client.get_groups.side_effect = [SessionExpiredError("expired"), []]

    with patch.object(SakaCLI, "setup_wizard", new_callable=AsyncMock) as sign_in:
        config, logs = run_wizard(["1", "y", "", "1", "n"], client=client)

    sign_in.assert_awaited_once()
    assert "_failed" not in config


# --- a backup that could not start -------------------------------------------


@pytest.mark.parametrize(
    "sessions, refresh, message",
    [
        # no usable keyring
        (RuntimeError("no keyring"), True, "error_keyring_required"),
        # no stored sign-in, and the setup did not finish
        ([None, None], True, "run_setup_fail"),
        # expired session, and signing in again did not finish
        ([SESSION, None], SessionExpiredError("expired"), "run_setup_fail"),
        # refused sign-in, and the setup did not finish
        ([SESSION, None], RefreshFailedError("refused"), "run_setup_fail"),
    ],
)
@pytest.mark.asyncio
async def test_backup_that_could_not_start_is_not_a_success(
    tmp_path, sessions, refresh, message
):
    client = make_client()
    client.refresh_access_token = AsyncMock(side_effect=[refresh])
    cli = SakaCLI(output_dir=str(tmp_path / "out"), group=Group.HINATAZAKA46)
    cli.setup_wizard = AsyncMock()

    with (
        patch("pysaka.credentials.TokenManager") as tokens,
        patch("saka_cli.cli.Client", return_value=client),
        patch("saka_cli.cli.SyncManager") as manager_class,
        patch("aiohttp.ClientSession"),
        patch("builtins.input", return_value=""),
        patch("builtins.print"),
        capture_logs() as logs,
    ):
        tokens.return_value.load_session.side_effect = sessions
        result = await cli.run()

    assert result is False
    assert get_string(message) in events(logs)
    manager_class.assert_not_called()


# --- terms not accepted ------------------------------------------------------


@pytest.mark.parametrize("answer", ["n", EOFError()], ids=["declined", "no-input"])
def test_terms_not_accepted_is_not_a_success(answer):
    with (
        patch("sys.argv", ["saka-cli", "-s", "nogizaka46"]),
        patch("saka_cli.cli.setup_logging"),
        patch.object(SakaCLI, "run", new_callable=AsyncMock) as run,
        patch("builtins.input", side_effect=[answer]),
        patch("builtins.print"),
    ):
        assert main() == 1

    run.assert_not_awaited()


def test_terms_declined_in_the_wizard_exit_with_1():
    with pytest.raises(SystemExit) as stopped:
        run_wizard(["1", "n"])  # service, terms

    assert stopped.value.code == 1


# --- exit code ---------------------------------------------------------------


@pytest.mark.parametrize("complete, code", [(False, 1), (True, None), (None, None)])
def test_exit_code_says_when_something_was_left_out(complete, code):
    with (
        patch("sys.argv", ["saka-cli", "-s", "nogizaka46"]),
        patch("saka_cli.cli.setup_logging"),
        patch("saka_cli.cli.SakaCLI") as cli_class,
    ):
        cli_class.return_value.run = AsyncMock(return_value=complete)

        assert main() == code


def test_exit_code_and_no_run_after_the_wizard_failed():
    with (
        patch("sys.argv", ["saka-cli", "--interactive"]),
        patch("sys.platform", "linux"),
        patch("saka_cli.cli.setup_logging"),
        patch("saka_cli.cli.SakaCLI") as cli_class,
    ):
        cli_class.return_value.run_interactive_wizard.return_value = {"_failed": True}

        assert main() == 1

    cli_class.return_value.run.assert_not_called()
