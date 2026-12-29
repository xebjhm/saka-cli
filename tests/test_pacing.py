"""Which rooms are read slowly, one at a time, and which are read in parallel.

The real ``SyncManager`` writes to ``tmp_path`` (see test_service_folder.py for
the fake client).
"""

import asyncio
from datetime import datetime, timezone

import pytest
import time_machine
from pysaka import Group

from saka_cli.cli import SCAN_TIMELINE_INTERVAL, SakaCLI
from saka_cli.strings import get_string
from test_chosen_rooms import message
from test_service_folder import FakeClient, back_up

pytestmark = pytest.mark.asyncio


class TwoRooms(FakeClient):
    """The rooms of ``messages``; rooms 1 and 2 list one member each, 10 and 20.

    ``reads`` holds, for each timeline read of the last run, the room, the
    pacing interval and the arguments; ``most_at_once`` how many overlapped.
    """

    def __init__(self, messages: dict):
        super().__init__([])
        self.by_room = messages  # room id -> rows
        self.members = {1: [10], 2: [20]}
        self.new_run()

    def new_run(self):
        self.reads: list = []
        self.active = self.most_at_once = 0

    async def get_groups(self, session, include_inactive=False):
        return [{"id": gid, "name": f"部屋 {gid}"} for gid in self.by_room]

    async def get_members(self, session, group_id):
        return [{"id": mid, "name": f"テスト {mid}"} for mid in self.members[group_id]]

    async def get_messages(self, session, group_id, **kwargs):
        self.reads.append((group_id, self.timeline_min_interval, kwargs))
        self.active += 1
        self.most_at_once = max(self.most_at_once, self.active)
        await asyncio.sleep(0.02)
        self.active -= 1
        since = kwargs.get("since_ts") or ""
        return [dict(m) for m in self.by_room[group_id] if m["published_at"] >= since]


def with_picture(row: dict) -> dict:
    return {**row, "type": "picture", "file": f"https://media.invalid/{row['id']}.jpg"}


async def second_run(tmp_path, client, between=None, **asked):
    """Back up twice, with ``between()`` in between; returns the second run's events.

    ``asked`` goes to the second run only.
    """
    out = tmp_path / "out"
    assert (await back_up(out, Group.HINATAZAKA46, client))[0] is True
    if between:
        between()
    client.new_run()
    result, events = await back_up(out, Group.HINATAZAKA46, client, **asked)
    assert result is True
    assert client.timeline_min_interval == 0.0  # reset after the run
    return events


def by_room(client) -> list:
    return sorted(client.reads, key=lambda read: read[0])


SINCE_DAY_2 = "2026-01-01T23:55:00Z"  # the window of a cursor on 2 January
SINCE_DAY_3 = "2026-01-02T23:55:00Z"


@time_machine.travel(datetime(2026, 3, 10, tzinfo=timezone.utc))
async def test_old_cursors_held_behind_a_file_are_paced_one_room_at_a_time(tmp_path):
    """After a first run a cursor stays at the oldest file, however much follows."""
    client = TwoRooms(
        {
            1: [with_picture(message(1, 10, 2)), message(2, 10, 9)],
            2: [with_picture(message(3, 20, 3)), message(4, 20, 9)],
        }
    )

    events = await second_run(tmp_path, client)

    # The same windows as in a fast read.
    assert by_room(client) == [
        (1, SCAN_TIMELINE_INTERVAL, {"since_ts": SINCE_DAY_2, "page_delay": 0}),
        (2, SCAN_TIMELINE_INTERVAL, {"since_ts": SINCE_DAY_3, "page_delay": 0}),
    ]
    assert client.most_at_once == 1
    assert get_string("run_paced_read") in events


@time_machine.travel(datetime(2026, 3, 10, tzinfo=timezone.utc))
async def test_old_cursors_at_rest_are_read_in_parallel(tmp_path):
    """Members who have been silent for long: nothing is known to follow."""
    client = TwoRooms({1: [message(1, 10, 2)], 2: [message(2, 20, 3)]})

    events = await second_run(tmp_path, client)

    assert by_room(client) == [
        (1, 0.0, {"since_ts": SINCE_DAY_2}),
        (2, 0.0, {"since_ts": SINCE_DAY_3}),
    ]
    assert client.most_at_once == 2
    assert get_string("run_paced_read") not in events


@pytest.mark.parametrize("listed", [[10, 12], [10]], ids=["listed", "unlisted"])
@time_machine.travel(datetime(2026, 3, 10, tzinfo=timezone.utc))
async def test_old_cursor_next_to_a_much_newer_one_is_paced(tmp_path, listed):
    yesterday = {**message(2, 12, 1), "published_at": "2026-03-09T00:00:00Z"}
    client = TwoRooms({1: [message(1, 10, 2), yesterday]})
    client.members[1] = listed

    events = await second_run(tmp_path, client)

    assert client.reads == [
        (1, SCAN_TIMELINE_INTERVAL, {"since_ts": SINCE_DAY_2, "page_delay": 0})
    ]
    assert get_string("run_paced_read") in events


@time_machine.travel(datetime(2026, 3, 10, tzinfo=timezone.utc))
async def test_unreadable_file_of_a_member_with_an_old_cursor_is_paced(tmp_path):
    client = TwoRooms({1: [message(1, 10, 2)]})

    def damage():
        [file] = (tmp_path / "out").glob("*/messages/*/10 */messages.json")
        file.write_text("{damaged", encoding="utf-8")

    events = await second_run(tmp_path, client, between=damage)

    assert client.reads[0] == (
        1,
        SCAN_TIMELINE_INTERVAL,
        {"since_ts": SINCE_DAY_2, "page_delay": 0},
    )
    # The SDK then reads the whole history to rebuild the file.
    assert {interval for _, interval, _ in client.reads} == {SCAN_TIMELINE_INTERVAL}
    assert "room_author_file_unreadable" in events
    assert get_string("run_paced_read") in events


@time_machine.travel(datetime(2026, 3, 10, tzinfo=timezone.utc))
async def test_named_member_at_rest_next_to_an_unnamed_held_one_is_paced(tmp_path):
    """The window of ``-m`` also returns the rows of everyone else."""
    client = TwoRooms(
        {
            1: [
                message(1, 10, 2),
                with_picture(message(2, 12, 3)),
                message(3, 12, 9),
            ]
        }
    )
    client.members[1] = [10, 12]

    events = await second_run(tmp_path, client, member_ids=[10])

    assert client.reads == [
        (1, SCAN_TIMELINE_INTERVAL, {"since_ts": SINCE_DAY_2, "page_delay": 0})
    ]
    assert get_string("run_paced_read") in events


@time_machine.travel(datetime(2026, 1, 5, tzinfo=timezone.utc))
async def test_recent_windows_are_read_in_parallel(tmp_path):
    client = TwoRooms({1: [message(1, 10, 5)], 2: [message(2, 20, 5)]})

    events = await second_run(tmp_path, client)

    window = {"since_ts": "2026-01-04T23:55:00Z"}  # five minutes ago
    assert by_room(client) == [(1, 0.0, window), (2, 0.0, window)]
    assert client.most_at_once == 2
    assert get_string("run_paced_read") not in events


@time_machine.travel(datetime(2026, 1, 5, tzinfo=timezone.utc))
async def test_rooms_with_a_member_who_never_wrote_are_paced(tmp_path):
    client = TwoRooms({1: [message(1, 10, 5)], 2: [message(2, 20, 5)]})
    client.members = {1: [10, 11], 2: [20, 21]}  # 11 and 21 have no cursor

    events = await second_run(tmp_path, client)

    in_full = {"since_ts": None, "page_delay": 0}
    assert by_room(client) == [
        (1, SCAN_TIMELINE_INTERVAL, in_full),
        (2, SCAN_TIMELINE_INTERVAL, in_full),
    ]
    assert client.most_at_once == 1
    assert get_string("run_paced_read") in events


@time_machine.travel(datetime(2026, 1, 5, tzinfo=timezone.utc))
async def test_paced_read_planned_at_the_second_try_is_paced(tmp_path, monkeypatch):
    client = TwoRooms({1: [message(1, 10, 5)]})  # not scanned yet: read in full
    plan = SakaCLI._plan_room_read
    tries = []

    async def failing_once(self, *args):
        tries.append(args)
        if len(tries) == 1:
            raise OSError("busy")
        return await plan(self, *args)

    monkeypatch.setattr(SakaCLI, "_plan_room_read", failing_once)
    result, events = await back_up(tmp_path / "out", Group.HINATAZAKA46, client)

    assert result is True
    assert len(tries) == 2
    in_full = {"since_ts": None, "page_delay": 0}
    assert client.reads == [(1, SCAN_TIMELINE_INTERVAL, in_full)]
    assert client.timeline_min_interval == 0.0  # reset after the run
    assert get_string("run_paced_read") in events


@pytest.mark.parametrize(
    "timestamp, expected",
    [
        ("2026-01-29T23:59:59Z", True),
        ("2026-01-30T00:00:00Z", False),  # exactly 30 days
        ("2026-01-30T08:59:59+09:00", True),
        ("2026-01-29T23:59:59", True),  # without a zone: UTC
        ("2026-02-28T00:00:00", False),
        ("", False),  # the cursor of a failed message without a time
    ],
)
@time_machine.travel(datetime(2026, 3, 1, tzinfo=timezone.utc), tick=False)
async def test_long_ago_is_more_than_thirty_days(timestamp, expected):
    assert SakaCLI()._is_long_ago(timestamp) is expected
