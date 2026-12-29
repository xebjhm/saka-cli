"""Keep the suite away from the developer's own files and keyring.

Two layers, both active for every test:

1. ``isolated_home`` points the home folder, and so pysaka's per-user data
   folder, at a fresh temporary folder, replaces ``TokenManager`` and puts
   in-memory stores in place of the OS keyring and the plaintext one.
2. An audit hook refuses every open, listing or change under the real data
   folders before it happens. ``guard_real_user_data`` then fails the test, even
   if the code under test swallowed the refusal.
"""

import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import time_machine
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError


class FakeKeyring(KeyringBackend):
    """A credential store in memory."""

    priority = 1

    def __init__(self):
        super().__init__()
        self.entries: dict = {}  # (service, username) -> password

    def get_password(self, service, username):
        return self.entries.get((service, username))

    def set_password(self, service, username, password):
        self.entries[(service, username)] = password

    def delete_password(self, service, username):
        if self.entries.pop((service, username), None) is None:
            raise PasswordDeleteError("no such entry")


class FakePlaintextKeyring(FakeKeyring):
    """The store of ``keyrings.alt``: every instance reads the same file.

    The entries are in memory; the file is only made, as the real one is, by the
    first entry written. ``fake_keyrings`` sets both for each test.
    """

    __module__ = "keyrings.alt.file"  # as the real one

    entries: dict = {}
    file_path = ""

    def __init__(self):
        KeyringBackend.__init__(self)  # not FakeKeyring's: the entries are shared

    def set_password(self, service, username, password):
        path = Path(self.file_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        super().set_password(service, username, password)


def _norm(path) -> str:
    return os.path.normcase(os.path.abspath(os.fsdecode(path)))


def _real_data_dirs() -> tuple:
    """The developer's data folders, read before any test changes the home."""
    home = Path.home()
    candidates = [
        base / name
        for base in (
            home / ".local" / "share",
            home / "Library" / "Application Support",
            home / "AppData" / "Roaming",
        )
        # pysaka's folder, and the one of saka-cli 0.1.1
        for name in ("pysaka", "pyhako")
    ]
    # The plaintext keyring fallback (keyrings.alt).
    candidates.append(home / ".local" / "share" / "python_keyring")
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        candidates.append(Path(xdg) / "python_keyring")
    # Both the path as written and its symlink target.
    return tuple({_norm(p) for c in candidates for p in (c, c.resolve())})


REAL_DATA_DIRS = _real_data_dirs()

# Audit events whose leading arguments are paths, with how many of them.
_PATH_EVENTS = {
    "open": 1,
    "os.chmod": 1,
    "os.chown": 1,
    "os.link": 2,
    "os.listdir": 1,
    "os.mkdir": 1,
    "os.remove": 1,
    "os.rename": 2,
    "os.rmdir": 1,
    "os.scandir": 1,
    "os.symlink": 2,
    "os.truncate": 1,
    "os.utime": 1,
    "shutil.rmtree": 1,
}

_violations: list = []


class RealUserDataAccess(BaseException):
    """Not an ``Exception``, so ``except Exception`` cannot swallow it."""


def _refuse_real_user_data(event: str, args: tuple) -> None:
    count = _PATH_EVENTS.get(event)
    if count is None:
        return
    for arg in args[:count]:
        if not isinstance(arg, (str, bytes, os.PathLike)):
            continue  # a file descriptor, or no path
        path = _norm(arg)
        for root in REAL_DATA_DIRS:
            if path == root or path.startswith(root + os.sep):
                _violations.append(f"{event}: {path}")
                raise RealUserDataAccess(f"{event} on the real user data: {path}")


# An audit hook cannot be removed, so it is installed once, at collection.
sys.addaudithook(_refuse_real_user_data)


@pytest.fixture(autouse=True)
def guard_real_user_data():
    """Fail a test that tried to touch a real data folder.

    Yields the list of refused operations.
    """
    _violations.clear()
    yield _violations
    if _violations:
        pytest.fail(
            "test touched the real user data folder:\n" + "\n".join(_violations)
        )


@pytest.fixture(autouse=True)
def isolated_home(tmp_path_factory, monkeypatch):
    """A temporary home folder, an empty, fake credential store and no settings of
    pysaka in the environment."""
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))  # Path.home() on POSIX
    monkeypatch.setenv("USERPROFILE", str(home))  # Path.home() on Windows
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData" / "Local"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    monkeypatch.delenv("PYSAKA_ALLOW_PLAINTEXT_KEYRING", raising=False)
    # The tool itself sets this one, for the whole process. Set first, so that it is
    # put back after the test also when the test ran without it.
    monkeypatch.setenv("PYSAKA_BROWSER_CHANNEL", "")
    monkeypatch.delenv("PYSAKA_BROWSER_CHANNEL")

    token_manager = MagicMock(name="TokenManager")
    token_manager.return_value.load_session.return_value = None
    monkeypatch.setattr("pysaka.credentials.TokenManager", token_manager)
    return home


@pytest.fixture(autouse=True)
def fake_keyrings(monkeypatch, isolated_home):
    """In-memory stores for code that reaches the keyring directly.

    Returns:
        The system store and the plaintext store of ``keyrings.alt``.
    """
    file = isolated_home / ".local" / "share" / "python_keyring" / "keyring_pass.cfg"
    monkeypatch.setattr(FakePlaintextKeyring, "entries", {})
    monkeypatch.setattr(FakePlaintextKeyring, "file_path", str(file))
    system, plaintext = FakeKeyring(), FakePlaintextKeyring()
    monkeypatch.setattr("keyring.core._keyring_backend", system)
    monkeypatch.setattr("keyrings.alt.file.PlaintextKeyring", FakePlaintextKeyring)
    return system, plaintext


@pytest.fixture
def january():
    """The clock starts at 2026-01-20 UTC: rows of that month are recent, not paced."""
    with time_machine.travel(datetime(2026, 1, 20, tzinfo=timezone.utc)):
        yield
