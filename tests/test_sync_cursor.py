"""What a later run reads again, and what makes a run incomplete.

The real ``SyncManager`` writes to ``tmp_path`` (see test_service_folder.py for
the fake client).
"""

import asyncio
import json

import pysaka.manager
import pytest
from pysaka import Group, SyncManager

from saka_cli.cli import SakaCLI
from saka_cli.strings import get_string
from test_service_folder import (
    HINATA,
    MEMBER,
    ROOM,
    FakeClient,
    back_up,
    picture,
    read_json,
    write_json,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("january")]

GRADUATE = 22  # writes in the room, but is not in its member list


def done() -> str:
    return get_string("run_done").strip()


def text(message_id: int, day: int, member_id: int = MEMBER["id"]) -> dict:
    row = picture(message_id, day, member_id)
    del row["file"]
    return {**row, "type": "text"}


def saved_ids(tmp_path, member_id: int) -> list:
    """Ids of the saved messages of one author; empty without a file."""
    files = (tmp_path / "out" / HINATA).glob(f"messages/*/{member_id} */messages.json")
    return [m["id"] for f in files for m in read_json(f)["messages"]]


def stored_state(tmp_path) -> dict:
    return read_json(tmp_path / "out" / HINATA / "sync_state.json")


def listed_cursor(tmp_path) -> str:
    return stored_state(tmp_path)[f"{ROOM['id']}_{MEMBER['id']}"]["last_sync_ts"]


def is_scanned(tmp_path) -> bool:
    return "history_scanned_at" in stored_state(tmp_path).get(f"room_{ROOM['id']}", {})


async def scanned_room(tmp_path) -> FakeClient:
    """A scanned room in which the graduate wrote next, and the listed member last."""
    client = FakeClient([text(1, day=1)])
    assert (await run(tmp_path, client))[0] is True
    assert is_scanned(tmp_path)
    client.messages += [text(2, 2, GRADUATE), text(3, day=3)]
    return client


def refuse_writes(patched, refused) -> None:
    """Make the SDK's writes fail for the paths ``refused`` returns True for."""
    write = SyncManager._atomic_write_json

    def refusing(target, data, **kwargs):
        return not refused(target) and write(target, data, **kwargs)

    patched.setattr(SyncManager, "_atomic_write_json", staticmethod(refusing))


def is_graduates_file(target) -> bool:
    return target.name == "messages.json" and target.parent.name.startswith(
        f"{GRADUATE} "
    )


async def run(tmp_path, client):
    """One run; also returns the files it asked for and its last timeline window."""
    client.downloaded.clear()
    result, events = await back_up(tmp_path / "out", Group.HINATAZAKA46, client)
    return result, events, sorted(client.downloaded), client.timeline_reads[-1]


def room_left_out(events) -> bool:
    return get_string("run_left_rooms").format(ROOM["name"]) in events


async def test_failed_file_is_asked_for_again_until_it_is_saved(tmp_path):
    client = FakeClient([picture(1), picture(2, day=2), picture(3, day=3)])
    client.unavailable = {"1.jpg"}

    result, _, asked, _ = await run(tmp_path, client)
    assert result is False
    assert asked == ["1.jpg", "2.jpg", "3.jpg"]

    for _ in range(2):  # still missing: asked for again, and not complete
        result, events, asked, window = await run(tmp_path, client)
        assert result is False
        assert asked == ["1.jpg"]
        assert done() not in events
        assert window == {"since_ts": "2025-12-31T23:55:00Z"}

    client.unavailable = set()
    result, events, asked, _ = await run(tmp_path, client)
    assert result is True
    assert asked == ["1.jpg"]
    assert done() in events

    await run(tmp_path, client)  # nothing is missing: the cursor moves on
    result, _, asked, window = await run(tmp_path, client)
    assert result is True
    assert asked == []
    assert window == {"since_ts": "2026-01-02T23:55:00Z"}


async def test_files_of_an_interrupted_run_are_fetched_by_the_next(tmp_path):
    client = FakeClient([picture(1), picture(2, day=2)])
    client.interrupted = True
    with pytest.raises(asyncio.CancelledError):
        await run(tmp_path, client)

    client.interrupted = False
    result, _, asked, _ = await run(tmp_path, client)

    assert result is True
    assert asked == ["1.jpg", "2.jpg"]


@pytest.mark.parametrize("newer_of_hers", [[], [picture(2, 2, GRADUATE)]])
async def test_failed_file_of_an_unlisted_author_is_asked_for_again(
    tmp_path, newer_of_hers
):
    client = FakeClient([picture(1, 1, GRADUATE), *newer_of_hers, picture(9, day=9)])
    client.unavailable = {"1.jpg"}
    assert (await run(tmp_path, client))[0] is False

    result, _, asked, _ = await run(tmp_path, client)
    assert result is False
    assert asked == ["1.jpg"]

    client.unavailable = set()
    result, _, asked, _ = await run(tmp_path, client)
    assert result is True
    assert asked == ["1.jpg"]

    # Once nothing of hers is missing, her old cursor does not widen the window.
    await run(tmp_path, client)
    result, _, _, window = await run(tmp_path, client)
    assert result is True
    assert window == {"since_ts": "2026-01-08T23:55:00Z"}


async def test_given_up_file_of_an_unlisted_author_does_not_widen_the_window(tmp_path):
    client = FakeClient([picture(1, 1, GRADUATE), picture(9, day=9)])
    client.unavailable = {"1.jpg"}
    await run(tmp_path, client)
    state_file = tmp_path / "out" / HINATA / "sync_state.json"
    state = read_json(state_file)
    state[f"{ROOM['id']}_{GRADUATE}"]["unavailable_media"] = {
        "1": {
            "reason": "http_404",
            "tries": 5,
            "last_try_at": "2026-01-10T00:00:00+00:00",
            "given_up_at": "2026-01-10T00:00:00+00:00",
            "media_type": "picture",
            "timestamp": "2026-01-01T00:00:00Z",
            "file": "picture/1.jpg",
        }
    }
    write_json(state_file, state)

    result, _, asked, window = await run(tmp_path, client)

    assert result is True
    assert asked == []
    assert window == {"since_ts": "2026-01-08T23:55:00Z"}


async def test_messages_that_could_not_be_saved_leave_the_room_out(
    tmp_path, monkeypatch
):
    client = FakeClient([text(1, day=1)])
    assert (await run(tmp_path, client))[0] is True
    client.messages.append(text(2, day=2))

    with monkeypatch.context() as patched:
        refuse_writes(patched, lambda target: target.name == "messages.json")
        result, events, _, _ = await run(tmp_path, client)
    assert result is False
    assert room_left_out(events)
    assert "member_messages_not_saved" in events
    assert done() not in events

    result, events, _, _ = await run(tmp_path, client)  # the next run saves them
    assert result is True
    assert not room_left_out(events)
    assert saved_ids(tmp_path, MEMBER["id"]) == [1, 2]


async def test_unsaved_messages_of_an_unlisted_author_have_the_room_read_again(
    tmp_path, monkeypatch
):
    client = await scanned_room(tmp_path)

    with monkeypatch.context() as patched:
        refuse_writes(patched, is_graduates_file)
        result, events, _, _ = await run(tmp_path, client)
    assert result is False
    assert room_left_out(events)
    assert saved_ids(tmp_path, MEMBER["id"]) == [1, 3]
    assert listed_cursor(tmp_path) == "2026-01-03T00:00:00Z"  # past her message
    assert not is_scanned(tmp_path)

    result, _, _, window = await run(tmp_path, client)
    assert result is True
    assert window == {"since_ts": None, "page_delay": 0}
    assert saved_ids(tmp_path, GRADUATE) == [2]
    assert is_scanned(tmp_path)


async def test_no_listed_cursor_moves_when_the_scan_mark_cannot_be_dropped(
    tmp_path, monkeypatch
):
    client = await scanned_room(tmp_path)

    with monkeypatch.context() as patched:
        refuse_writes(
            patched, lambda t: is_graduates_file(t) or t.name == "sync_state.json"
        )
        result, events, _, _ = await run(tmp_path, client)
    assert result is False
    assert room_left_out(events)
    assert "room_listed_members_not_synced" in events
    assert saved_ids(tmp_path, MEMBER["id"]) == [1]
    assert listed_cursor(tmp_path) == "2026-01-01T00:00:00Z"

    result, _, _, _ = await run(tmp_path, client)
    assert result is True
    assert saved_ids(tmp_path, GRADUATE) == [2]
    assert saved_ids(tmp_path, MEMBER["id"]) == [1, 3]


async def test_run_stopped_at_an_unlisted_author_moves_no_listed_cursor(
    tmp_path, monkeypatch
):
    client = await scanned_room(tmp_path)
    sync_member = SyncManager.sync_member

    async def stopped(self, session, group, member, *args, **kwargs):
        if member["id"] == GRADUATE:
            raise asyncio.CancelledError
        return await sync_member(self, session, group, member, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(SyncManager, "sync_member", stopped)
        with pytest.raises(asyncio.CancelledError):
            await run(tmp_path, client)
    assert listed_cursor(tmp_path) == "2026-01-01T00:00:00Z"

    result, _, _, _ = await run(tmp_path, client)
    assert result is True
    assert saved_ids(tmp_path, GRADUATE) == [2]
    assert saved_ids(tmp_path, MEMBER["id"]) == [1, 3]


async def test_unlisted_authors_are_synced_before_the_listed_members(
    tmp_path, monkeypatch
):
    client = FakeClient([text(1, day=1), text(2, 2, GRADUATE)])
    sync_member = SyncManager.sync_member
    order = []

    async def noted(self, session, group, member, *args, **kwargs):
        order.append(member["id"])
        return await sync_member(self, session, group, member, *args, **kwargs)

    monkeypatch.setattr(SyncManager, "sync_member", noted)

    await run(tmp_path, client)  # the first run scans the room
    assert order == [GRADUATE, MEMBER["id"]]

    order.clear()
    client.messages += [text(3, 3, GRADUATE), text(4, day=4)]
    await run(tmp_path, client)
    assert order == [GRADUATE, MEMBER["id"]]


async def test_one_message_that_could_not_be_stored_leaves_the_room_out(
    tmp_path, monkeypatch
):
    client = FakeClient([text(1, day=1)])
    assert (await run(tmp_path, client))[0] is True
    client.messages += [text(2, day=2), text(3, day=3)]
    normalize = pysaka.manager.normalize_message

    def failing_for_2(message):
        if message["id"] == 2:
            raise ValueError("unexpected row")
        return normalize(message)

    with monkeypatch.context() as patched:
        patched.setattr(pysaka.manager, "normalize_message", failing_for_2)
        result, events, _, _ = await run(tmp_path, client)
    assert saved_ids(tmp_path, MEMBER["id"]) == [1, 3]
    assert result is False
    assert room_left_out(events)
    assert "room_archive_incomplete" in events

    result, events, _, _ = await run(tmp_path, client)
    assert result is True
    assert "room_archive_incomplete" not in events
    assert saved_ids(tmp_path, MEMBER["id"]) == [1, 2, 3]


async def test_message_that_became_visible_late_is_saved(tmp_path):
    """She wrote both; the older one is only returned after the newer one was saved."""
    noon = {**text(1, day=2), "published_at": "2026-01-02T12:00:00Z"}
    late = {**text(2, day=2), "published_at": "2026-01-02T11:58:00Z"}
    client = FakeClient([noon])
    assert (await run(tmp_path, client))[0] is True

    client.messages.append(late)
    result, events, _, window = await run(tmp_path, client)

    assert result is True
    assert "room_archive_incomplete" not in events
    assert window == {"since_ts": "2026-01-02T11:55:00Z"}
    assert saved_ids(tmp_path, MEMBER["id"]) == [2, 1]
    assert listed_cursor(tmp_path) == "2026-01-02T12:00:00Z"

    # Reading both once more leaves the file as it is.
    [file] = (tmp_path / "out" / HINATA).glob("messages/*/7 */messages.json")
    before = file.read_bytes()
    assert (await run(tmp_path, client))[0] is True
    assert file.read_bytes() == before


async def test_member_without_messages_is_not_reported_as_unsaved(tmp_path):
    client = FakeClient([])
    assert (await run(tmp_path, client))[0] is True

    result, events, _, window = await run(tmp_path, client)

    assert result is True
    assert "member_messages_not_saved" not in events
    assert window == {"since_ts": None, "page_delay": 0}  # no cursor: in full


async def test_unreadable_state_file_is_said_and_the_run_is_not_complete(tmp_path):
    state_file = tmp_path / "out" / HINATA / "sync_state.json"
    state_file.mkdir(parents=True)  # opening a folder raises OSError
    client = FakeClient([picture(1)])

    result, events, _, _ = await run(tmp_path, client)

    assert result is False
    line = get_string("run_left_state_unread").format(state_file.absolute())
    assert line in events
    assert room_left_out(events)  # its scan could not be recorded
    assert done() not in events
    assert state_file.is_dir()
    [saved] = (tmp_path / "out" / HINATA).glob("messages/*/7 */messages.json")
    assert [m["id"] for m in read_json(saved)["messages"]] == [1]


async def test_damaged_state_file_is_said_and_the_run_can_complete(tmp_path):
    state_file = tmp_path / "out" / HINATA / "sync_state.json"
    state_file.parent.mkdir(parents=True)
    state_file.write_text("{damaged", encoding="utf-8")

    result, events, _, window = await run(tmp_path, FakeClient([picture(1)]))

    assert result is True
    line = get_string("run_state_restarted").format(state_file.absolute())
    assert line in events
    assert window == {"since_ts": None, "page_delay": 0}
    [kept] = state_file.parent.glob("sync_state.json.corrupt-*")
    assert kept.read_text(encoding="utf-8") == "{damaged"
    assert isinstance(json.loads(state_file.read_text(encoding="utf-8")), dict)


@pytest.mark.parametrize(
    "cursors, expected",
    [
        (["2026-01-02T00:00:00Z", "2026-01-01T00:00:00Z"], "2025-12-31T23:55:00Z"),
        (["2026-01-02T00:00:00Z", None], None),
        (["2026-01-02T00:00:00Z", ""], None),  # a failed message without a time
        (["not a time"], None),
    ],
)
async def test_window_starts_before_the_oldest_cursor(cursors, expected):
    assert SakaCLI._window_start(cursors) == expected


@pytest.mark.parametrize(
    "change, expected",
    [
        ({}, True),
        ({"member_id": 8}, False),
        ({"text": ""}, False),  # an empty system entry
        ({"text": None, "state": "canceled"}, True),
        ({"text": None, "type": "picture"}, True),
        ({"id": "../x"}, False),
    ],
)
async def test_rows_the_sdk_should_have_stored(change, expected):
    row = {**text(5, day=2), **change}

    found = SakaCLI._has_rows_to_save([row], MEMBER["id"])

    assert found is expected
