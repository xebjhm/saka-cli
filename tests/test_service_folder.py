"""Where a backup lands on disk: one folder per service.

The real ``SyncManager`` writes to ``tmp_path``; only the network client is a
fake, and conftest.py isolates the home folder and the keyring.
"""

import asyncio
import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from pysaka import Group
from pysaka.blog import BlogEntry
from structlog.testing import capture_logs

from saka_cli.cli import SakaCLI
from saka_cli.strings import get_string

pytestmark = pytest.mark.asyncio

SESSION = {"access_token": "at", "refresh_token": "rt", "cookies": {}}
HINATA = "日向坂46"
SAKURA = "櫻坂46"
ROOM = {"id": 79, "name": "部屋 🌸"}
MEMBER = {"id": 7, "name": "テスト"}


def picture(message_id: int, day: int = 1, member_id: int = MEMBER["id"]) -> dict:
    return {
        "id": message_id,
        "member_id": member_id,
        "type": "picture",
        "state": "published",
        "text": f"写真 {message_id} 🌸",
        "file": f"https://media.invalid/{message_id}.jpg",
        "published_at": f"2026-01-{day:02d}T00:00:00Z",
    }


class FakeClient:
    """One room with one listed member; nothing is sent.

    Downloads write ``body``, fail for the file names in ``unavailable``, and
    are cut off (as by Ctrl+C) while ``interrupted`` is set.
    """

    def __init__(self, messages, room=ROOM, member=MEMBER, body=b"picture"):
        self.access_token = "at"
        self.timeline_min_interval = 0.0
        self.room = room
        self.member = member
        self.messages = messages
        self.body = body
        self.timeline_reads: list = []
        self.downloaded: list = []  # names of the files asked for
        self.unavailable: set = set()
        self.interrupted = False

    async def refresh_access_token(self, session):
        return True

    async def get_groups(self, session, include_inactive=False):
        return [dict(self.room)]

    async def get_members(self, session, group_id):
        return [dict(self.member)]

    async def get_messages(self, session, group_id, **kwargs):
        self.timeline_reads.append(kwargs)
        rows = [dict(m) for m in self.messages]
        if kwargs.get("since_ts") is not None:
            rows = [m for m in rows if m["published_at"] >= kwargs["since_ts"]]
        elif kwargs.get("since_id") is not None:
            rows = [m for m in rows if m["id"] >= kwargs["since_id"]]
        return rows

    async def get_member(self, session, member_id):
        return {"id": member_id, "name": f"元メンバー{member_id}"}

    async def download_file(self, session, url, path, timestamp=None):
        self.downloaded.append(path.name)
        if self.interrupted:
            raise asyncio.CancelledError
        if path.name in self.unavailable:
            return False
        path.write_bytes(self.body)
        return True

    def take_unavailable_reason(self, path):
        return None  # a failure that may pass, never one that counts as gone


async def back_up(out: Path, group: Group, client: FakeClient, **asked):
    cli = SakaCLI(output_dir=str(out), group=group)
    with (
        patch("pysaka.credentials.TokenManager") as tokens,
        patch("saka_cli.cli.Client", return_value=client),
        patch("aiohttp.ClientSession"),
        capture_logs() as logs,
    ):
        tokens.return_value.load_session.return_value = SESSION
        result = await cli.run(**asked)
    return result, [entry["event"] for entry in logs]


def files_in(folder: Path) -> dict:
    """Every file below ``folder``: relative path -> content."""
    return {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in folder.rglob("*")
        if p.is_file()
    }


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


async def test_messages_media_and_state_are_in_the_service_folder(tmp_path):
    out = tmp_path / "out"

    result, _ = await back_up(out, Group.HINATAZAKA46, FakeClient([picture(1)]))

    assert result is True
    member_dir = f"{HINATA}/messages/79 部屋 🌸/7 テスト"
    assert set(files_in(out)) == {
        f"{HINATA}/sync_state.json",
        f"{member_dir}/messages.json",
        f"{member_dir}/picture/1.jpg",
    }
    [message] = read_json(out / member_dir / "messages.json")["messages"]
    assert (out / HINATA / message["media_file"]).is_file()


async def test_second_service_with_the_same_ids_leaves_the_first_alone(tmp_path):
    out = tmp_path / "out"
    await back_up(out, Group.HINATAZAKA46, FakeClient([picture(1)], body=b"first"))
    first = files_in(out / HINATA)
    assert first

    other = FakeClient(
        [picture(1), picture(2, day=2)],
        room={"id": ROOM["id"], "name": "別の部屋"},
        member={"id": MEMBER["id"], "name": "別の人"},
        body=b"second",
    )
    result, _ = await back_up(out, Group.SAKURAZAKA46, other)

    assert result is True
    assert files_in(out / HINATA) == first
    # The second service has its own history scan, messages and pictures.
    assert other.timeline_reads == [{"since_ts": None, "page_delay": 0}]
    assert other.downloaded == ["1.jpg", "2.jpg"]
    member_dir = "messages/79 別の部屋/7 別の人"
    second = files_in(out / SAKURA)
    assert set(second) == {
        "sync_state.json",
        f"{member_dir}/messages.json",
        f"{member_dir}/picture/1.jpg",
        f"{member_dir}/picture/2.jpg",
    }
    assert second[f"{member_dir}/picture/1.jpg"] == b"second"
    assert {p.name for p in out.iterdir()} == {HINATA, SAKURA}


async def test_backup_made_by_0_1_1_is_kept_and_completed(tmp_path):
    """0.1.1 kept its state in the root and its messages in the service folder."""
    out = tmp_path / "out"
    member_dir = out / HINATA / "messages" / "79 部屋 🌸" / "7 テスト"

    def old_record(message_id: int) -> dict:
        return {
            "id": message_id,
            "timestamp": "2026-01-01T00:00:00Z",
            "type": "picture",
            "is_favorite": False,
            "content": f"写真 {message_id} 🌸",
            "media_file": f"{HINATA}/messages/79 部屋 🌸/7 テスト/picture/{message_id}.jpg",
        }

    # Message 5 is no longer offered by the service.
    write_json(
        member_dir / "messages.json",
        {"total_messages": 2, "messages": [old_record(1), old_record(5)]},
    )
    for message_id in (1, 5):
        (member_dir / "picture").mkdir(exist_ok=True)
        (member_dir / "picture" / f"{message_id}.jpg").write_bytes(b"saved by 0.1.1")
    write_json(
        out / "sync_state.json", {"79_7": {"last_message_id": 5, "total_messages": 2}}
    )
    # Unreleased builds wrote a messages folder in the root.
    write_json(out / "messages" / "79 部屋 🌸" / "7 テスト" / "messages.json", {})
    unused = {k: v for k, v in files_in(out).items() if not k.startswith(HINATA)}
    client = FakeClient([picture(1), picture(2, day=2)])

    result, _ = await back_up(out, Group.HINATAZAKA46, client)

    assert result is True
    assert client.timeline_reads == [{"since_ts": None, "page_delay": 0}]  # once
    assert client.downloaded == ["2.jpg"]
    messages = read_json(member_dir / "messages.json")["messages"]
    assert sorted(m["id"] for m in messages) == [1, 2, 5]
    for message_id in (1, 5):
        saved = member_dir / "picture" / f"{message_id}.jpg"
        assert saved.read_bytes() == b"saved by 0.1.1"
    left = {k: v for k, v in files_in(out).items() if not k.startswith(HINATA)}
    assert left == unused


async def test_closing_line_names_the_state_file_in_use(tmp_path):
    out = tmp_path / "out"
    client = FakeClient([picture(1)])
    await back_up(out, Group.HINATAZAKA46, client)
    state_file = out / HINATA / "sync_state.json"
    state = read_json(state_file)
    state["79_7"]["unavailable_media"] = {
        "1": {
            "reason": "http_404",
            "tries": 5,
            "last_try_at": "2026-01-02T00:00:00+00:00",
            "given_up_at": "2026-01-02T00:00:00+00:00",
            "media_type": "picture",
            "timestamp": "2026-01-01T00:00:00Z",
            "file": "picture/1.jpg",
        }
    }
    write_json(state_file, state)
    (out / HINATA / "messages/79 部屋 🌸/7 テスト/picture/1.jpg").unlink()

    result, events = await back_up(out, Group.HINATAZAKA46, client)

    assert result is True
    line = get_string("run_files_given_up").format(1, state_file.absolute())
    assert line in events


async def test_blogs_and_messages_share_the_service_folder(tmp_path):
    class OnePost:
        async def get_blogs(self, member_id, skipped=None):
            yield BlogEntry(
                id="1",
                title="題名 🌸",
                content="<p>本文</p>",
                published_at=datetime(2024, 3, 5, 12, 30),
                url="https://example.invalid/1",
            )

    cli = SakaCLI(output_dir=str(tmp_path), group=Group.SAKURAZAKA46)
    with patch("pysaka.blog.get_scraper", return_value=OnePost()):
        await cli.run(mode="blog", blog_members_cache={"1": "名前"})

    assert cli._service_dir() == tmp_path / SAKURA
    post = tmp_path / SAKURA / "blogs" / "名前" / "20240305_1"
    assert (post / "index.html").is_file()
