"""A saved blog page shows its pictures from the post's own ``images`` folder.

The posts are built by the SDK's parsers from the address forms of their sites.
"""

from unittest.mock import MagicMock, patch

import pytest
from pysaka import Group
from pysaka.blog import get_scraper

from saka_cli.cli import SakaCLI

NOGI = "https://www.nogizaka46.com"


class Answer:
    def __init__(self, status):
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def read(self):
        return b"picture"


class Site:
    """Hands over every picture except the refused ones."""

    def __init__(self, refused=()):
        self.refused = set(refused)

    def get(self, url):
        return Answer(403 if url in self.refused else 200)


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
    folder = await cli._save_blog_html(site, entry, "1", "テスト", "g", scraper)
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
