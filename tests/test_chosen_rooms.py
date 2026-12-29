"""``-g`` and ``-m``: what a run limited to some rooms or members does.

The real ``SyncManager`` writes to ``tmp_path`` (see test_service_folder.py for
the fake client).
"""

import asyncio
from unittest.mock import MagicMock

import pysaka.manager
import pytest
from pysaka import ApiError, Group, SessionExpiredError, SyncManager

from saka_cli.cli import SakaCLI
from saka_cli.strings import get_string
from test_service_folder import HINATA, FakeClient, back_up, files_in, read_json
from test_sync_cursor import refuse_writes

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("january")]

ANNA = {"id": 7, "name": "アンナ"}
BEA = {"id": 8, "name": "ベア"}
CHIE = {"id": 30, "name": "チエ"}
OFFICIAL = 50  # writes in the room, but is not in its member list


def message(message_id: int, member_id: int, day: int) -> dict:
    return {
        "id": message_id,
        "member_id": member_id,
        "type": "text",
        "state": "published",
        "text": f"本文 {message_id} 🌸",
        "published_at": f"2026-01-{day:02d}T00:00:00Z",
    }


class Rooms(FakeClient):
    """Room 1 with two listed members, a closed room 2 and a silent open room 3."""

    def __init__(self):
        super().__init__(
            [message(1, 7, 1), message(2, 8, 2), message(3, OFFICIAL, 3)],
        )
        self.rooms = [
            {"id": 1, "name": "部屋いち", "state": "open"},
            {"id": 2, "name": "閉じた部屋", "state": "closed"},
            {"id": 3, "name": "部屋さん", "state": "open"},
        ]
        self.members: dict = {1: [ANNA, BEA], 3: [CHIE]}
        self.refused: set = set()
        self.asked_rooms: set = set()

    async def get_groups(self, session, include_inactive=False):
        return [dict(r) for r in self.rooms]

    async def get_members(self, session, group_id):
        self.asked_rooms.add(group_id)
        if group_id == 2 or group_id in self.refused:
            raise ApiError("Request refused: status 403", 403)
        return [dict(m) for m in self.members.get(group_id, [])]

    async def get_messages(self, session, group_id, **kwargs):
        self.asked_rooms.add(group_id)
        rows = await super().get_messages(session, group_id, **kwargs)
        return rows if group_id == 1 else []


async def run(tmp_path, client, **asked):
    return await back_up(tmp_path / "out", Group.HINATAZAKA46, client, **asked)


def saved(tmp_path) -> dict:
    """Member id -> ids of the saved messages, over all rooms."""
    files = (tmp_path / "out" / HINATA).glob("messages/*/*/messages.json")
    return {
        int(f.parent.name.split(" ")[0]): [m["id"] for m in read_json(f)["messages"]]
        for f in files
    }


def state(tmp_path) -> dict:
    return read_json(tmp_path / "out" / HINATA / "sync_state.json")


def is_scanned(tmp_path) -> bool:
    return "history_scanned_at" in state(tmp_path).get("room_1", {})


def is_done(events) -> bool:
    return get_string("run_done").strip() in events


# --- -m ----------------------------------------------------------------------


async def test_only_the_named_member_is_saved_and_the_room_is_scanned_later(tmp_path):
    client = Rooms()

    result, events = await run(tmp_path, client, group_ids=[1], member_ids=[7])

    assert result is True
    assert is_done(events)
    assert saved(tmp_path) == {7: [1]}
    assert not is_scanned(tmp_path)

    result, _ = await run(tmp_path, client, group_ids=[1])

    assert result is True
    assert saved(tmp_path) == {7: [1], 8: [2], OFFICIAL: [3]}
    assert client.timeline_reads[-1] == {"since_ts": None, "page_delay": 0}
    assert is_scanned(tmp_path)


async def test_window_comes_from_the_named_members_only(tmp_path):
    client = Rooms()
    await run(tmp_path, client, group_ids=[1])  # Anna's cursor: day 1, Bea's: day 2

    await run(tmp_path, client, group_ids=[1], member_ids=[8])
    assert client.timeline_reads[-1] == {"since_ts": "2026-01-01T23:55:00Z"}

    client.members[1].append({"id": 9, "name": "新人"})  # no cursor yet
    await run(tmp_path, client, group_ids=[1], member_ids=[8, 9])
    assert client.timeline_reads[-1] == {"since_ts": None, "page_delay": 0}


async def test_missing_file_of_an_unnamed_author_does_not_widen_the_window(tmp_path):
    client = Rooms()
    client.messages[0] = {
        **message(1, OFFICIAL, 1),
        "type": "picture",
        "file": "https://media.invalid/1.jpg",
    }
    client.unavailable = {"1.jpg"}
    assert (await run(tmp_path, client, group_ids=[1]))[0] is False

    result, _ = await run(tmp_path, client, group_ids=[1], member_ids=[8])

    assert result is True
    assert client.timeline_reads[-1] == {"since_ts": "2026-01-01T23:55:00Z"}


async def test_messages_passed_over_by_a_named_run_are_saved_by_the_next_full_run(
    tmp_path,
):
    """The room lists no cursor for the official account, so the named member's
    newer cursor would otherwise hide what it wrote in between."""
    client = Rooms()
    client.members[1] = [ANNA]
    client.messages = [message(1, 7, 1), message(3, OFFICIAL, 3)]
    await run(tmp_path, client, group_ids=[1])
    assert is_scanned(tmp_path)

    # Nothing new from others: the scan mark stays.
    await run(tmp_path, client, group_ids=[1], member_ids=[7])
    assert is_scanned(tmp_path)

    client.messages += [message(4, OFFICIAL, 4), message(5, 7, 9)]
    result, events = await run(tmp_path, client, group_ids=[1], member_ids=[7])
    assert result is True
    assert "room_scan_needed_again" in events
    assert saved(tmp_path) == {7: [1, 5], OFFICIAL: [3]}

    result, _ = await run(tmp_path, client, group_ids=[1])
    assert result is True
    assert saved(tmp_path) == {7: [1, 5], OFFICIAL: [3, 4]}
    assert is_scanned(tmp_path)


async def test_messages_of_a_listed_member_who_leaves_after_a_named_run_are_saved(
    tmp_path,
):
    client = Rooms()
    await run(tmp_path, client, group_ids=[1])

    client.messages += [message(4, 8, 4), message(5, 7, 9)]
    result, _ = await run(tmp_path, client, group_ids=[1], member_ids=[7])
    assert result is True
    client.members[1] = [ANNA]  # Bea leaves the room

    result, _ = await run(tmp_path, client, group_ids=[1])
    assert result is True
    assert saved(tmp_path) == {7: [1, 5], 8: [2, 4], OFFICIAL: [3]}
    assert client.timeline_reads[-1] == {"since_ts": None, "page_delay": 0}
    assert is_scanned(tmp_path)


async def test_named_run_without_new_messages_of_others_keeps_the_scan_mark(tmp_path):
    client = Rooms()
    await run(tmp_path, client, group_ids=[1])

    client.messages.append(message(5, 7, 9))
    result, events = await run(tmp_path, client, group_ids=[1], member_ids=[7])

    assert result is True
    assert "room_scan_needed_again" not in events
    assert is_scanned(tmp_path)


async def test_message_of_a_named_member_that_could_not_be_stored_is_reported(
    tmp_path, monkeypatch
):
    client = Rooms()
    await run(tmp_path, client, group_ids=[1])
    client.messages += [message(4, 7, 4), message(5, 7, 9), message(6, 8, 9)]
    normalize = pysaka.manager.normalize_message

    def failing_for_4(row):
        if row["id"] == 4:
            raise ValueError("unexpected row")
        return normalize(row)

    with monkeypatch.context() as patched:
        patched.setattr(pysaka.manager, "normalize_message", failing_for_4)
        result, events = await run(tmp_path, client, group_ids=[1], member_ids=[7])
    assert result is False  # main() turns this into exit code 1
    assert get_string("run_left_rooms").format("部屋いち") in events
    assert "room_archive_incomplete" in events

    # Message 6 is of a member who was not named: it does not count.
    result, events = await run(tmp_path, client, group_ids=[1], member_ids=[7])
    assert result is True
    assert "room_archive_incomplete" not in events
    assert saved(tmp_path) == {7: [1, 4, 5], 8: [2], OFFICIAL: [3]}


# --- a listed member whose messages could not be saved ------------------------


def is_beas_file(target) -> bool:
    return target.name == "messages.json" and target.parent.name.startswith("8 ")


async def test_unsaved_messages_of_a_listed_member_who_then_leaves_are_saved(
    tmp_path, monkeypatch
):
    client = Rooms()
    await run(tmp_path, client, group_ids=[1])
    client.messages += [message(4, 8, 4), message(5, 7, 9)]

    with monkeypatch.context() as patched:
        refuse_writes(patched, is_beas_file)
        result, _ = await run(tmp_path, client, group_ids=[1])
    assert result is False
    client.members[1] = [ANNA]  # Bea leaves the room

    result, _ = await run(tmp_path, client, group_ids=[1])
    assert result is True
    assert saved(tmp_path) == {7: [1, 5], 8: [2, 4], OFFICIAL: [3]}
    assert client.timeline_reads[-1] == {"since_ts": None, "page_delay": 0}
    assert is_scanned(tmp_path)


async def test_later_listed_members_wait_when_the_scan_mark_cannot_be_dropped(
    tmp_path, monkeypatch
):
    client = Rooms()
    client.members[1] = [BEA, ANNA]
    await run(tmp_path, client, group_ids=[1])
    client.messages += [message(4, 8, 4), message(5, 7, 9)]

    with monkeypatch.context() as patched:
        refuse_writes(patched, lambda t: is_beas_file(t) or t.name == "sync_state.json")
        result, events = await run(tmp_path, client, group_ids=[1])
    assert result is False
    assert "room_listed_members_not_synced" in events
    assert saved(tmp_path) == {7: [1], 8: [2], OFFICIAL: [3]}

    result, _ = await run(tmp_path, client, group_ids=[1])
    assert result is True
    assert saved(tmp_path) == {7: [1, 5], 8: [2, 4], OFFICIAL: [3]}


# --- a run stopped between two listed members ---------------------------------


class Stopped(BaseException):
    """Like KeyboardInterrupt, which asyncio would not hand to the test."""


def stop_at(patched, member_id: int, error: BaseException, after=False) -> None:
    """Raise ``error`` in place of syncing a member, or right after it."""
    sync_member = SyncManager.sync_member

    async def stopping(self, session, group, member, *args, **kwargs):
        if member["id"] != member_id:
            return await sync_member(self, session, group, member, *args, **kwargs)
        if after:  # as in the step of her profile pictures
            await sync_member(self, session, group, member, *args, **kwargs)
        raise error

    patched.setattr(SyncManager, "sync_member", stopping)


@pytest.mark.parametrize(
    "member_id, after", [(8, False), (7, True)], ids=["at-the-second", "in-the-first"]
)
async def test_messages_of_a_member_the_stopped_run_did_not_reach_are_saved(
    tmp_path, monkeypatch, member_id, after
):
    client = Rooms()
    await run(tmp_path, client, group_ids=[1])
    client.messages += [message(4, 8, 4), message(5, 7, 9)]

    with monkeypatch.context() as patched:
        stop_at(patched, member_id, asyncio.CancelledError(), after)
        with pytest.raises(asyncio.CancelledError):
            await run(tmp_path, client, group_ids=[1])
    assert saved(tmp_path) == {7: [1, 5], 8: [2], OFFICIAL: [3]}
    assert not is_scanned(tmp_path)
    client.members[1] = [ANNA]  # Bea leaves the room

    result, _ = await run(tmp_path, client, group_ids=[1])
    assert result is True
    assert saved(tmp_path) == {7: [1, 5], 8: [2, 4], OFFICIAL: [3]}
    assert is_scanned(tmp_path)


async def test_run_stopped_before_any_listed_cursor_moved_keeps_the_scan_mark(
    tmp_path, monkeypatch
):
    client = Rooms()
    await run(tmp_path, client, group_ids=[1])
    client.messages += [message(4, 8, 4), message(5, 7, 9)]

    with monkeypatch.context() as patched:
        stop_at(patched, 7, asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await run(tmp_path, client, group_ids=[1])

    assert is_scanned(tmp_path)


@pytest.mark.parametrize(
    "error",
    [asyncio.CancelledError(), Stopped(), SessionExpiredError("expired")],
    ids=["cancelled", "interrupted", "sign-in"],
)
async def test_what_stops_a_room_leaves_it_unchanged(tmp_path, monkeypatch, error):
    client = Rooms()
    await run(tmp_path, client, group_ids=[1])
    client.messages += [message(4, 8, 4), message(5, 7, 9)]
    cli = SakaCLI(output_dir=str(tmp_path / "out"), group=Group.HINATAZAKA46)
    cli.manager = SyncManager(client, tmp_path / "out" / HINATA)
    group = client.rooms[0]
    stop_at(monkeypatch, 8, error)

    with pytest.raises(type(error)) as caught:
        await cli._sync_room_body(
            MagicMock(),
            1,
            [{"group": group, "member": member} for member in (ANNA, BEA)],
            [],
            {},
            asyncio.Semaphore(1),
            MagicMock(total=2),
            asyncio.Event(),
        )

    assert caught.value is error
    assert not is_scanned(tmp_path)


# --- rooms without a member list ---------------------------------------------


@pytest.mark.parametrize(
    "asked",
    [{}, {"group_ids": [3]}, {"group_ids": [3], "member_ids": [99]}],
    ids=["all-rooms", "this-room", "with-a-member"],
)
async def test_open_room_without_a_member_list_is_named_as_not_backed_up(
    tmp_path, asked
):
    client = Rooms()
    client.members[3] = []

    result, events = await run(tmp_path, client, **asked)

    assert result is False
    assert "room_without_members" in events
    assert get_string("run_left_rooms_no_members").format("部屋さん") in events
    assert get_string("run_nothing_matched") not in events
    not_found = get_string("run_left_members_not_found").format("")
    assert not any(e.startswith(not_found) for e in events)
    assert not is_done(events)
    assert set(saved(tmp_path)) == (set() if asked else {7, 8, OFFICIAL})


async def test_refused_room_is_not_also_named_as_without_a_member_list(tmp_path):
    client = Rooms()
    client.refused = {3}

    result, events = await run(tmp_path, client)

    assert result is False
    assert get_string("run_left_rooms").format("部屋さん") in events
    assert "room_without_members" not in events


# --- closed rooms ------------------------------------------------------------


async def test_closed_room_is_skipped_without_being_left_out(tmp_path):
    client = Rooms()

    result, events = await run(tmp_path, client)

    assert result is True
    assert is_done(events)
    assert "closed_rooms_skipped" in events
    assert client.asked_rooms == {1, 3}


@pytest.mark.parametrize("group_ids, asked_rooms", [([1, 2], {1}), ([2], set())])
async def test_closed_room_asked_for_is_listed_as_not_backed_up(
    tmp_path, group_ids, asked_rooms
):
    client = Rooms()

    result, events = await run(tmp_path, client, group_ids=group_ids)

    assert result is False
    assert get_string("run_left_rooms_closed").format("閉じた部屋") in events
    assert not is_done(events)
    assert client.asked_rooms == asked_rooms


async def test_account_with_only_closed_rooms_has_no_rooms(tmp_path):
    client = Rooms()
    client.rooms = [client.rooms[1]]

    result, events = await run(tmp_path, client)

    assert result is None
    assert get_string("run_no_groups") in events


# --- nothing matched, unknown rooms ------------------------------------------


@pytest.mark.parametrize(
    "asked",
    [
        {"group_ids": [99]},
        {"member_ids": [99]},
        {"group_ids": [1], "member_ids": [99]},
    ],
)
async def test_nothing_matched_is_said_in_one_line(tmp_path, asked):
    result, events = await run(tmp_path, Rooms(), **asked)

    assert result is False
    assert events.count(get_string("run_nothing_matched")) == 1
    assert get_string("run_done_partial") not in events
    assert not is_done(events)


async def test_no_member_matched_where_a_room_was_refused_names_the_room(tmp_path):
    client = Rooms()
    client.refused = {3}

    result, events = await run(tmp_path, client, member_ids=[99])

    assert result is False
    assert get_string("run_left_rooms").format("部屋さん") in events
    assert get_string("run_nothing_matched") not in events


async def test_unknown_member_is_named_and_the_others_are_saved(tmp_path):
    result, events = await run(tmp_path, Rooms(), member_ids=[7, 100, 99])

    assert result is False  # main() turns this into exit code 1
    assert get_string("run_left_members_not_found").format("99, 100") in events
    assert "requested_members_not_found" in events
    assert not is_done(events)
    assert saved(tmp_path) == {7: [1]}


@pytest.mark.parametrize(
    "refused, group_ids, line, room",
    [
        ({3}, None, "run_left_rooms", "部屋さん"),
        (set(), [1, 2], "run_left_rooms_closed", "閉じた部屋"),
    ],
    ids=["refused", "closed"],
)
async def test_member_who_may_be_in_an_unread_room_is_not_called_not_found(
    tmp_path, refused, group_ids, line, room
):
    client = Rooms()
    client.refused = refused

    result, events = await run(
        tmp_path, client, group_ids=group_ids, member_ids=[7, 99]
    )

    assert result is False
    assert get_string(line).format(room) in events
    not_found = get_string("run_left_members_not_found").format("")
    assert not any(e.startswith(not_found) for e in events)
    assert "requested_members_not_found" in events
    assert saved(tmp_path) == {7: [1]}


async def test_unknown_room_is_reported_and_its_folder_is_not_renamed(tmp_path):
    out = tmp_path / "out"
    folder = out / HINATA / "messages" / "99 前の部屋" / "7 アンナ"
    folder.mkdir(parents=True)
    (folder / "messages.json").write_text('{"messages": []}', encoding="utf-8")
    before = files_in(out)
    client = Rooms()

    result, events = await run(tmp_path, client, group_ids=[99, 1])

    assert result is False
    assert get_string("run_left_rooms_not_found").format("99") in events
    assert not is_done(events)
    assert client.asked_rooms == {1}
    assert before.items() <= files_in(out).items()
    assert saved(tmp_path)[8] == [2]  # the room that exists is backed up
