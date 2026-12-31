"""Commit hook: keep the committer's own identity out of the repository.

Everything here is public, so nothing may name the person at the keyboard:
not in a file, a commit message or a commit's author line. The words to look
for are never written down in the repository. They are taken from the machine
the hook runs on:

- the operating-system user name and the name of the home folder (also the
  Windows profile folder, when ``USERPROFILE`` is set);
- every line of ``<git dir>/info/private-words``, a file that git never
  commits. Put any other name, handle or address there, one per line.

    uv run python scripts/check_personal_info.py files <path>...
    uv run python scripts/check_personal_info.py push

``files`` checks the given files (the staged ones, from pre-commit). ``push``
checks the commits about to be pushed: their messages, and that author and
committer use a GitHub ``noreply`` address.

Exit code 0 when nothing was found, 1 with one ``ERROR:`` line per problem.
The lines give the place, never the word.
"""

from __future__ import annotations

import getpass
import os
import re
import subprocess
import sys
from pathlib import Path

# Account names many machines share (containers, CI runners, examples): no identity in them.
GENERIC_NAMES = frozenset(
    {
        "root",
        "user",
        "users",
        "runner",
        "ubuntu",
        "admin",
        "administrator",
        "vscode",
        "codespace",
        "docker",
        "home",
    }
)
MIN_WORD_LENGTH = 4
MAX_FILE_BYTES = 2_000_000
ALLOWED_EMAIL = re.compile(
    r"@users\.noreply\.github\.com$|^noreply@github\.com$", re.IGNORECASE
)
WORDS_FILE = Path("info") / "private-words"


def _git(*args: str) -> str:
    done = subprocess.run(
        ["git", *args], capture_output=True, text=True, encoding="utf-8", check=False
    )
    return done.stdout.strip() if done.returncode == 0 else ""


def machine_words() -> list[str]:
    """The names this machine gives its user: account name and home folder names."""
    found: list[str] = []
    try:
        found.append(getpass.getuser())
    except (KeyError, OSError):
        pass
    found.append(Path.home().name)
    profile = os.environ.get("USERPROFILE", "")
    if profile:
        found.append(Path(profile.replace("\\", "/")).name)
    return found


def listed_words(git_dir: Path) -> list[str]:
    """The lines of ``<git dir>/info/private-words``; blank lines and ``#`` comments are skipped."""
    path = git_dir / WORDS_FILE
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [
        line.strip()
        for line in lines
        if line.strip() and not line.lstrip().startswith("#")
    ]


def private_words(machine: list[str], listed: list[str]) -> list[str]:
    """The words to search for, lower-cased, without generic or very short machine names."""
    kept = {
        word.lower()
        for word in machine
        if len(word) >= MIN_WORD_LENGTH and word.lower() not in GENERIC_NAMES
    }
    kept.update(word.lower() for word in listed)
    return sorted(kept)


def matcher(words: list[str]) -> re.Pattern[str] | None:
    """A pattern for any of ``words`` standing alone (not inside a longer run of letters or digits)."""
    if not words:
        return None
    return re.compile(
        r"(?<![A-Za-z0-9])(?:"
        + "|".join(re.escape(word) for word in words)
        + r")(?![A-Za-z0-9])",
        re.I,
    )


def lines_with_hits(text: str, pattern: re.Pattern[str]) -> list[int]:
    """The 1-based numbers of the lines of ``text`` that hold a private word."""
    return [
        number
        for number, line in enumerate(text.splitlines(), start=1)
        if pattern.search(line)
    ]


def check_files(paths: list[str], pattern: re.Pattern[str]) -> list[str]:
    problems: list[str] = []
    for name in paths:
        path = Path(name)
        if pattern.search(name):
            problems.append(f"{name}: the path holds a private word")
        if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            continue
        text = path.read_bytes().decode("utf-8", errors="ignore")
        problems.extend(
            f"{name}:{number}: holds a private word"
            for number in lines_with_hits(text, pattern)
        )
    return problems


def check_commits(log: str, pattern: re.Pattern[str] | None) -> list[str]:
    """Problems in ``git log --format=%H%x00%ae%x00%ce%x00%B%x01`` output."""
    problems: list[str] = []
    for record in log.split("\x01"):
        if not record.strip():
            continue
        commit, author, committer, message = (
            record.strip("\n").split("\x00") + ["", "", ""]
        )[:4]
        short = commit[:9]
        for role, email in (("author", author), ("committer", committer)):
            if not ALLOWED_EMAIL.search(email):
                problems.append(
                    f"commit {short}: the {role} address is not a GitHub noreply address"
                )
        if pattern and pattern.search(message):
            problems.append(f"commit {short}: the message holds a private word")
    return problems


def pushed_commits() -> str:
    """The log of the commits pre-commit says are being pushed (none when it names no range)."""
    first, last = (
        os.environ.get("PRE_COMMIT_FROM_REF", ""),
        os.environ.get("PRE_COMMIT_TO_REF", ""),
    )
    if not last:
        return ""
    span = f"{first}..{last}" if first else last
    return _git("log", "--format=%H%x00%ae%x00%ce%x00%B%x01", span)


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in ("files", "push"):
        sys.stderr.write("usage: check_personal_info.py files <path>... | push\n")
        return 2
    git_dir = Path(_git("rev-parse", "--git-common-dir") or ".git")
    pattern = matcher(private_words(machine_words(), listed_words(git_dir)))
    if argv[1] == "push":
        problems = check_commits(pushed_commits(), pattern)
    else:
        problems = check_files(argv[2:], pattern) if pattern else []
    for problem in problems:
        sys.stderr.write(f"ERROR: {problem}\n")
    if problems:
        sys.stderr.write(
            "Nothing public may name you. Use ~, %LOCALAPPDATA% or a repo-relative path.\n"
        )
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
