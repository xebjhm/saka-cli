"""What ``-g`` and ``-m`` accept, and how a value that cannot be used ends."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from pysaka.blog import BlogEntry

from saka_cli.cli import main, parse_int_list
from saka_cli.strings import set_language


@pytest.fixture(autouse=True)
def english_afterwards():
    """``--lang`` sets a module-wide language; put it back."""
    yield
    set_language("en")


def _run_ids(*options: str, blog: bool = False) -> dict:
    """Run ``main`` in batch mode and return what it passed to ``run``."""
    argv = ["saka-cli", "--lang", "en", "-s", "hinatazaka46", *options]
    if blog:
        argv.append("--blog")
    with patch("sys.argv", argv), patch("saka_cli.cli.SakaCLI") as cli_class:
        cli_class.return_value.run = AsyncMock(return_value=True)
        main()
        return cli_class.return_value.run.call_args.kwargs


@pytest.mark.parametrize("value", ["12 34", "12,34", "12, 34", " 12  34, "])
def test_commas_and_spaces_separate_ids(value):
    passed = _run_ids("-g", value, "-m", value)

    assert passed["group_ids"] == [12, 34]
    assert passed["member_ids"] == [12, 34]


def test_repeated_options_add_up():
    passed = _run_ids("-g", "1", "-g", "2,1", "-m", "3", "4", "-m", "5 3")

    assert passed["group_ids"] == [1, 2]
    assert passed["member_ids"] == [3, 4, 5]


def test_blog_ids_are_passed_as_typed():
    passed = _run_ids("-m", "01 002", "01", blog=True)

    assert passed["member_ids"] == ["01", "002"]


def test_a_blog_id_with_a_leading_zero_backs_up_that_member(tmp_path):
    """``/s/s46/artist/01`` is the form in the SDK's Sakurazaka46 samples."""
    asked = []

    class Scraper:
        async def get_members(self):
            return {"01": "山下瞳月"}

        async def get_blogs(self, member_id, skipped=None):
            asked.append(member_id)
            yield BlogEntry(
                id="100",
                title="ブログ 🌸",
                content="<p>本文</p>",
                published_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
                url="https://sakurazaka46.com/s/s46/diary/detail/100",
            )

    argv = ["saka-cli", "--lang", "en", "-s", "sakurazaka46", "--blog"]
    argv += ["-m", "01", "-o", str(tmp_path)]
    with (
        patch("sys.argv", argv),
        patch("saka_cli.cli.SakaCLI.check_tos", return_value=True),
        patch("pysaka.blog.get_scraper", return_value=Scraper()),
    ):
        assert main() is None

    assert asked == ["01"]
    assert [p.name for p in tmp_path.glob("*/blogs/*")] == ["山下瞳月"]


@pytest.mark.parametrize(
    ("option", "name", "value", "blog"),
    [
        ("-m", "-m/--members", "member_code1,member_code2", True),
        ("-m", "-m/--members", "abc", False),
        ("-m", "-m/--members", "1,abc", False),
        ("-m", "-m/--members", "", True),
        ("-m", "-m/--members", "１２", True),
        ("-g", "-g/--group", "abc", False),
        ("-g", "-g/--group", ",", False),
        ("-g", "-g/--group", "1.5", False),
    ],
)
def test_bad_id_is_a_usage_error(capsys, option, name, value, blog):
    with pytest.raises(SystemExit) as ended:
        _run_ids(option, value, blog=blog)

    assert ended.value.code == 2
    error = capsys.readouterr().err
    assert f"argument {name}: {value!r} cannot be used as an ID" in error
    assert "Traceback" not in error


@pytest.mark.parametrize("value", ["-5", "1_000", "+3"])
def test_signed_or_grouped_numbers_are_not_ids(value):
    with pytest.raises(ValueError):
        parse_int_list(value)
