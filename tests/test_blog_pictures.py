"""A saved blog page shows its pictures from the post's own ``images`` folder.

The posts are built by the SDK's parsers from the address forms of their sites.
"""

import errno
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pysaka import Group
from pysaka.blog import get_scraper
from structlog.testing import capture_logs

from saka_cli.cli import SakaCLI
from saka_cli.strings import get_string

NOGI = "https://www.nogizaka46.com"


class Answer:
    def __init__(self, status, body):
        self.status = status
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def read(self):
        return self.body


class Site:
    """An HTTP session that hands over every picture.

    Except the ``refused`` ones (403) and those in ``gone``, a status for each.
    """

    def __init__(self, refused=(), body=b"picture", gone=None):
        self.answers = {**dict.fromkeys(refused, 403), **(gone or {})}
        self.body = body

    def get(self, url):
        return Answer(self.answers.get(url, 200), self.body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _nogizaka_post(text):
    return get_scraper(Group.NOGIZAKA46, MagicMock())._parse_blog_from_api(
        {
            "code": "100",
            "title": "ブログ 🌸",
            "text": text,
            "date": "2026/01/08 20:17:04",
            "link": f"{NOGI}/s/n46/diary/detail/100",
            "name": "テスト",
            "arti_code": "55401",
        }
    )


async def _page(tmp_path, group, entry, site):
    cli = SakaCLI(output_dir=str(tmp_path), group=group)
    scraper = get_scraper(group, site)
    folder = await cli._save_blog_html(site, entry, "1", "テスト", scraper, [], [])
    return folder, (folder / "index.html").read_text(encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "written",
    [
        "/files/46/diary/a.jpg",
        "files/46/diary/a.jpg",
        "//www.nogizaka46.com/files/46/diary/a.jpg",
        f"{NOGI}/files/46/diary/a.jpg",
    ],
)
async def test_nogizaka_page_uses_the_saved_picture(tmp_path, written):
    entry = _nogizaka_post(f'<p>本文<img src="{written}"/></p>')

    folder, page = await _page(tmp_path, Group.NOGIZAKA46, entry, Site())

    assert '<img src="./images/img_0.jpg"/>' in page
    assert written not in page
    assert (folder / "images" / "img_0.jpg").read_bytes() == b"picture"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("address", "name"),
    [
        ("/files/46/diary/picture", "img_0"),
        ("/files/a.jpg?v=1.2", "img_0.jpg"),
        ("/files/picture?name=a/b.png", "img_0"),
        ("/files/a.JPEG", "img_0.JPEG"),
        ("/files/a.jpeg_large", "img_0"),
        ("/files/a.abcdef", "img_0"),
    ],
)
async def test_picture_name_takes_only_a_short_extension_of_the_path(
    tmp_path, address, name
):
    entry = _nogizaka_post(f'<img src="{address}">')

    folder, page = await _page(tmp_path, Group.NOGIZAKA46, entry, Site())

    assert f'<img src="./images/{name}">' in page
    pictures = {p.name: p.read_bytes() for p in (folder / "images").iterdir()}
    assert pictures == {name: b"picture"}


def test_picture_address_that_cannot_be_taken_apart_gets_no_extension():
    assert SakaCLI._picture_name(3, "https://[broken/a.jpg") == "img_3"


@pytest.mark.asyncio
async def test_an_escaped_address_is_recognised(tmp_path):
    entry = _nogizaka_post('<img src="/files/a.jpg?w=1&amp;h=2">')

    _, page = await _page(tmp_path, Group.NOGIZAKA46, entry, Site())

    assert '<img src="./images/img_0.jpg">' in page


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("group", "element"),
    [
        (Group.HINATAZAKA46, "c-blog-article__text"),
        (Group.SAKURAZAKA46, "box-article"),
    ],
)
async def test_other_services_use_the_saved_picture(tmp_path, group, element):
    entry = get_scraper(group, MagicMock())._parse_blog_detail(
        f'<div class="{element}"><img src="/files/14/diary/a.jpg"/></div>',
        "100",
        "https://example.invalid/100",
    )

    _, page = await _page(tmp_path, group, entry, Site())

    assert 'src="./images/img_0.jpg"' in page


@pytest.mark.asyncio
async def test_a_refused_picture_keeps_its_address_and_is_logged(tmp_path):
    entry = _nogizaka_post(
        '<img src="/files/a.jpg"><img src="/files/b.jpg"><a href="/s/n46/x">リンク</a>'
    )

    with patch("saka_cli.cli.logger") as log:
        _, page = await _page(
            tmp_path, Group.NOGIZAKA46, entry, Site(refused=[f"{NOGI}/files/a.jpg"])
        )

    assert '<img src="/files/a.jpg">' in page
    assert '<img src="./images/img_1.jpg">' in page
    assert '<a href="/s/n46/x">' in page
    log.warning.assert_called_once_with(
        "blog_picture_not_saved", post_id="100", status=403
    )


# --- a run over posts that may have been saved before --------------------------------


async def _back_up(tmp_path, entry, site):
    """Back up one member's blog of one post; returns the result, lines and page."""
    scraper = get_scraper(Group.NOGIZAKA46, site)

    async def get_blogs(member_id, skipped=None):
        yield entry

    scraper.get_blogs = get_blogs
    cli = SakaCLI(output_dir=str(tmp_path), group=Group.NOGIZAKA46)
    with (
        patch("pysaka.blog.get_scraper", return_value=scraper),
        patch("aiohttp.ClientSession", return_value=site),
        capture_logs() as logs,
    ):
        result = await cli.run(mode="blog", blog_members_cache={"1": "テスト"})
    (page,) = tmp_path.glob("*/blogs/*/*/index.html")
    return result, [entry["event"] for entry in logs], page


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["refused", "gone", "not-written"])
async def test_a_picture_of_an_earlier_run_is_kept(tmp_path, failure):
    entry = _nogizaka_post('<img src="/files/a.jpg">')
    await _back_up(tmp_path, entry, Site())

    if failure == "refused":
        site = Site(refused=[f"{NOGI}/files/a.jpg"])
        result, lines, page = await _back_up(tmp_path, entry, site)
    elif failure == "gone":
        site = Site(gone={f"{NOGI}/files/a.jpg": 404})
        result, lines, page = await _back_up(tmp_path, entry, site)
    else:
        disk_full = OSError(errno.ENOSPC, "no space")
        with patch.object(Path, "replace", side_effect=disk_full):
            result, lines, page = await _back_up(tmp_path, entry, Site(body=b"new"))

    assert result is True
    assert get_string("run_done_partial") not in lines
    assert get_string("run_note_blog_pictures_gone").format(1) not in lines
    assert '<img src="./images/img_0.jpg">' in page.read_text(encoding="utf-8")
    pictures = {p.name: p.read_bytes() for p in (page.parent / "images").iterdir()}
    assert pictures == {"img_0.jpg": b"picture"}


@pytest.mark.asyncio
async def test_pictures_without_a_file_are_counted(tmp_path):
    entry = _nogizaka_post(
        '<img src="/files/a.jpg"><img src="/files/b.jpg"><img src="/files/c.jpg">'
    )
    site = Site(refused=[f"{NOGI}/files/a.jpg", f"{NOGI}/files/c.jpg"])

    result, lines, page = await _back_up(tmp_path, entry, site)

    assert result is False
    assert get_string("run_left_blog_pictures").format(2) in lines
    assert not any(
        line.startswith(get_string("run_left_unsaved").format("")) for line in lines
    )
    assert '<img src="/files/a.jpg">' in page.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_an_empty_answer_is_not_a_saved_picture(tmp_path):
    entry = _nogizaka_post('<img src="/files/a.jpg">')

    result, lines, page = await _back_up(tmp_path, entry, Site(body=b""))

    assert result is False
    assert get_string("run_left_blog_pictures").format(1) in lines
    assert '<img src="/files/a.jpg">' in page.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_pictures_the_site_has_removed_are_said_but_do_not_count(tmp_path):
    entry = _nogizaka_post('<img src="/files/a.jpg"><img src="/files/b.jpg">')
    site = Site(gone={f"{NOGI}/files/a.jpg": 404, f"{NOGI}/files/b.jpg": 410})

    result, lines, _ = await _back_up(tmp_path, entry, site)

    assert result is True
    assert lines.count("blog_picture_gone") == 2
    assert get_string("run_note_blog_pictures_gone").format(2) in lines
    assert get_string("run_done_partial") not in lines


@pytest.mark.asyncio
async def test_a_removed_and_a_refused_picture_are_counted_apart(tmp_path):
    entry = _nogizaka_post('<img src="/files/a.jpg"><img src="/files/b.jpg">')
    site = Site(refused=[f"{NOGI}/files/a.jpg"], gone={f"{NOGI}/files/b.jpg": 404})

    result, lines, _ = await _back_up(tmp_path, entry, site)

    assert result is False
    assert get_string("run_left_blog_pictures").format(1) in lines
    assert get_string("run_note_blog_pictures_gone").format(1) in lines
