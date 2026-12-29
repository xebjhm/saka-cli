import asyncio
import html
import argparse
import contextlib
import errno
import os
import signal
import time
import json
import re
import traceback
import sys
import structlog
from collections import defaultdict
from pathlib import Path, PurePosixPath
from typing import Any, Callable, NamedTuple, Optional
from urllib.parse import urlsplit
from tqdm import tqdm
from datetime import datetime, timedelta, timezone
import locale
from pysaka import (
    Client,
    BrowserAuth,
    SyncManager,
    Group,
    get_auth_dir,
    get_user_data_dir,
    SessionExpiredError,
    AuthError,
    ApiError,
    RateLimitedError,
)
from pysaka.blog import BlogListError, SkippedPost
from pysaka.credentials import CredentialStoreError, NoSecureKeyringError
from pysaka.net_policy import as_int_id
from pysaka.roster import author_id
from pysaka.utils import CANCELED_STATES, media_file_is_present, normalize_message

from saka_cli.logging_setup import setup_logging
from saka_cli.strings import get_string, set_language, get_language

# Logger created at import as a lazy structlog proxy (safe before configuration);
# main() rebinds it after setup_logging() so it picks up the final config.
logger = structlog.get_logger()

# Minimum seconds between two timeline request starts while a run contains a
# paced room (20/min, the level the live app has run at without any 429).
SCAN_TIMELINE_INTERVAL = 3.0

# A room is read from this many seconds before its oldest cursor, for messages that
# become visible a little after a newer one was already saved. Every row read is
# merged into its author's file, also one older than her own cursor.
SYNC_OVERLAP_SECONDS = 300

# A window that starts longer ago than this may take as many requests as a whole
# history (the service answers 429 after about 170 in five minutes), so it is paced,
# but only when many rows are expected in it: the old cursor of a member who has been
# silent since is at rest, and reading from it returns almost nothing.
PACED_WINDOW_DAYS = 30


class RoomRead(NamedTuple):
    """How a room's timeline is read."""

    since_ts: Optional[str]  # where the window starts; None: from the beginning
    paced: bool  # one such room at a time, requests SCAN_TIMELINE_INTERVAL apart


def detect_system_language():
    """Detect system language in a cross-platform way."""
    lang_code = "en"
    try:
        # Priority 1: Environment Variables (Standard override)
        lang_sys = (
            os.environ.get("LANG")
            or os.environ.get("LANGUAGE")
            or os.environ.get("LC_ALL")
        )

        # Priority 2: locale module (OS Default) - use getlocale() instead of deprecated getdefaultlocale()
        if not lang_sys:
            try:
                locale.setlocale(locale.LC_ALL, "")  # Initialize from environment
                lang_sys = locale.getlocale()[0]
            except Exception:
                pass

        if lang_sys:
            if "ja" in lang_sys.lower():
                lang_code = "ja"
            elif "zh" in lang_sys.lower():
                if "TW" in lang_sys or "HK" in lang_sys or "Hant" in lang_sys:
                    lang_code = "zh-TW"
                else:
                    lang_code = "zh-CN"
            # Cantonese check (rarely explicit in standard locales, usually zh-HK)
            elif "yue" in lang_sys.lower():
                lang_code = "yue"

    except Exception as e:
        if logger:
            logger.debug(f"Language detection failed: {e}")

    return lang_code


# CLI Config
DEFAULT_OUTPUT = "output"
DEFAULT_CONFIG = "config.json"
# Date part of the folder of a post without a date. Real ones are eight digits,
# so it cannot collide with them and sorts after them.
UNDATED_BLOG_DATE = "undated"
CLI_PREFS_FILE = "cli_preferences.json"
# A src or href attribute in the HTML of a blog post: start, quote, address.
_ADDRESS_ATTRIBUTE = re.compile(
    r"""(\b(?:src|href)\s*=\s*)(["'])([^"']+)\2""", re.IGNORECASE
)

# What version 0.1.1 wrote, and all that --cleanup removes of it: keyring entries
# under this service name, one per service, and in the settings folder of the same
# name the browser profile (auth_data) and these files. The desktop app of that
# time shared the folder, so anything else in it stays.
OLD_STORE_NAME = "pyhako"
OLD_SERVICES = ("hinatazaka46", "nogizaka46", "sakurazaka46")
OLD_SETTINGS_FILES = (
    "config_hinatazaka46.json",
    "config_nogizaka46.json",
    "config_sakurazaka46.json",
    "cli_preferences.json",
)


def get_cli_prefs_file() -> Path:
    """Get path to the global CLI preferences file.

    Stores settings that apply across all groups: language, output directory, etc.
    Location: {user_data_dir}/cli_preferences.json
    """
    return _settings_folder() / CLI_PREFS_FILE


def _shown_path(path: Path) -> str:
    """``path`` as it is shown: from ``~/`` on, or only its name outside the home."""
    try:
        return "~/" + path.relative_to(Path.home()).as_posix()
    except ValueError:
        return path.name


def _describe_error(error: BaseException) -> tuple[str, dict[str, Any]]:
    """An error without its text, which can hold a path, an address or an answer.

    Returns:
        What to show, ``Type`` or ``Type (code)``, and the fields to log:
        ``error_type`` and, where the error has one, ``status`` (HTTP) and ``reason``
        (a code of the SDK or the name of a system error, such as ``ENOSPC``).
    """
    fields: dict[str, Any] = {"error_type": type(error).__name__}
    status = getattr(error, "status_code", None)
    if isinstance(status, int):
        fields["status"] = status
    reason = None
    if isinstance(error, (BlogListError, CredentialStoreError)):
        reason = error.reason
    elif type(error).__module__ == "builtins" and isinstance(error, OSError):
        # Only these: a TLS error, for one, is an OSError with a number of its own.
        reason = errno.errorcode.get(error.errno or 0)
    if reason:
        fields["reason"] = reason
    code = fields.get("status", fields.get("reason"))
    shown = fields["error_type"] + (f" ({code})" if code is not None else "")
    return shown, fields


def _error_places(error: BaseException) -> list[str]:
    """Where an error was raised, outermost call first: ``file:line function``."""
    return [
        f"{Path(frame.filename).name}:{frame.lineno} {frame.name}"
        for frame in traceback.extract_tb(error.__traceback__)
    ]


class SettingsError(Exception):
    """The settings cannot be used. The text is the line to show the person.

    Attributes:
        reason: ``"damaged"`` (a file does not hold settings) or ``"no_access"``
            (a file or the folder cannot be read, made or written).
    """

    def __init__(self, reason: str, path: Path):
        super().__init__(get_string(f"settings_{reason}").format(_shown_path(path)))
        self.reason = reason


def _settings_folder() -> Path:
    """The folder of all settings files, made when it is missing.

    Raises:
        SettingsError: The folder cannot be made.
    """
    try:
        return get_user_data_dir()
    except OSError as e:
        raise SettingsError("no_access", Path(e.filename or "pysaka")) from e


def _read_settings(path: Path) -> dict:
    """The content of a settings file, ``{}`` when there is none.

    Raises:
        SettingsError: The file is damaged or cannot be read.
    """
    try:
        if not path.exists():
            return {}
        with open(path, "r", encoding="utf-8") as f:
            settings = json.load(f)
    except OSError as e:
        raise SettingsError("no_access", path) from e
    except ValueError as e:  # not JSON, or not UTF-8
        raise SettingsError("damaged", path) from e
    if not isinstance(settings, dict):
        raise SettingsError("damaged", path)
    return settings


def _write_settings(path: Path, settings: dict) -> None:
    """Write a settings file.

    Raises:
        SettingsError: The file cannot be written.
    """
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
    except OSError as e:
        raise SettingsError("no_access", path) from e


@contextlib.contextmanager
def _ctrl_c_stops_at_once():
    """Make Ctrl+C raise ``KeyboardInterrupt`` where the program is.

    ``asyncio.run`` turns the first Ctrl+C into a cancellation, which a question
    asked with ``input`` would not notice until it is answered. Main thread only.
    """

    def stop(signum, frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGINT, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


def load_cli_prefs() -> dict:
    """Load global CLI preferences. Raises ``SettingsError``."""
    return _read_settings(get_cli_prefs_file())


def save_cli_prefs(prefs: dict) -> None:
    """Save global CLI preferences. Raises ``SettingsError``."""
    _write_settings(get_cli_prefs_file(), prefs)


def _split_ids(value: str) -> list[str]:
    """Split IDs separated by commas, spaces or both, keeping each as typed.

    Raises:
        ValueError: if the value holds no ID, or a part is not an unsigned
            whole number.
    """
    parts = [part for part in re.split(r"[,\s]+", value) if part]
    if not parts or not all(part.isdecimal() for part in parts):
        raise ValueError(f"not a list of IDs: {value!r}")
    return parts


def parse_int_list(value: str) -> list[int]:
    """``_split_ids`` with the IDs as integers."""
    return [int(part) for part in _split_ids(value)]


def _id_list_argument(value: str) -> list[str]:
    """``_split_ids`` for argparse: a bad value is a usage error.

    argparse names the option in front of the message and exits with code 2.
    """
    try:
        return _split_ids(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            get_string("arg_bad_ids").format(repr(value))
        ) from None


def _ask_ids(prompt: str, ascii_only: bool = False) -> list[str]:
    """Ask for IDs until the answer is a list of them.

    Args:
        prompt: The question.
        ascii_only: Take ASCII digits only, as in the blog member IDs.

    Returns:
        The IDs as typed; empty when only Enter was pressed, which means all.
    """
    while True:
        answer = input(prompt).strip()
        if not answer:
            return []
        if answer.isascii() or not ascii_only:
            with contextlib.suppress(ValueError):
                return _split_ids(answer)
        logger.warning(get_string("wizard_ids_not_understood"))


def _old_data_dir() -> Path:
    """The settings folder of version 0.1.1. Looking it up does not create it."""
    import platform

    system = platform.system()
    if system == "Windows":
        return Path.home() / "AppData" / "Roaming" / OLD_STORE_NAME
    if system == "Darwin":
        return Path.home() / "Library" / "Application Support" / OLD_STORE_NAME
    return Path.home() / ".local" / "share" / OLD_STORE_NAME


def _refuse_unasked_file_keyring() -> None:
    """Keep ``keyring`` from choosing a store of ``keyrings.alt`` by itself.

    ``keyring`` does so where no system keyring works, and the sign-in would then be
    in a file that nobody agreed to. A keyring that refuses everything takes its
    place: the SDK then says that there is none, or uses the plaintext store itself
    when ``PYSAKA_ALLOW_PLAINTEXT_KEYRING`` allows it.

    Has to run once, before anything opens a store: later it would undo the SDK's
    choice.
    """
    import keyring

    try:
        from keyring.backends import fail

        in_use: Any = keyring.get_keyring()
        # A chain writes to its first keyring.
        chain = getattr(in_use, "backends", None)
        module = type(chain[0] if chain else in_use).__module__
        replaced = f"{module}.".startswith("keyrings.alt.")
        if replaced:
            keyring.set_keyring(fail.Keyring())
    except Exception as e:
        logger.debug("keyring_choice_failed", error_type=type(e).__name__)
    else:
        logger.debug("keyring_choice", module=module, replaced=replaced)


def _signin_stores() -> tuple[list, bool]:
    """The keyrings a sign-in can be in, the plaintext one of ``keyrings.alt`` first.

    The plaintext one is listed only when its file exists: the SDK's test of a
    keyring would create the file. The keyring that refuses everything (what is in
    use where none works) is never listed: nothing can be in it.

    Returns:
        The keyrings, and whether the system keyring could not be opened.
    """
    import keyring
    from keyring.backends import fail

    stores: list = []
    system: Any = None
    failed = False
    try:
        system = keyring.get_keyring()
    except Exception as e:
        failed = True
        logger.warning(
            "cleanup_item_failed", kind="keyring", error_type=type(e).__name__
        )
    try:
        from keyrings.alt.file import PlaintextKeyring
    except ImportError:
        logger.debug("cleanup_no_plaintext_store")
    else:
        plaintext = PlaintextKeyring()
        if Path(plaintext.file_path).is_file():
            stores.append(plaintext)
        else:
            logger.debug("cleanup_plaintext_store_empty")
        if isinstance(system, PlaintextKeyring):  # what keyring uses without another
            system = None
    if isinstance(system, fail.Keyring):
        logger.debug("cleanup_no_system_keyring")
        system = None
    if system is not None:
        stores.append(system)
    return stores, failed


def _remove_old_signins(stores: list) -> tuple[int, bool]:
    """Delete the sign-ins version 0.1.1 stored, one entry per service.

    Args:
        stores: The keyrings to look in (``_signin_stores``).

    Returns:
        How many entries were removed, and whether one may still be stored.
    """
    from keyring.errors import NoKeyringError

    removed, left = 0, False
    for store in stores:
        for service in OLD_SERVICES:
            try:
                if store.get_password(OLD_STORE_NAME, service) is None:
                    continue
                try:
                    store.delete_password(OLD_STORE_NAME, service)
                except Exception as e:  # reading it back decides
                    logger.debug(
                        "cleanup_delete_refused",
                        group=service,
                        error_type=type(e).__name__,
                    )
                if store.get_password(OLD_STORE_NAME, service) is None:
                    removed += 1
                    continue
                left = True
                logger.warning("cleanup_item_failed", kind="old_signin", group=service)
            except NoKeyringError:  # no system keyring: nothing is in it
                logger.debug("cleanup_no_system_keyring")
                break
            except Exception as e:
                left = True
                logger.warning(
                    "cleanup_item_failed",
                    kind="old_signin",
                    group=service,
                    error_type=type(e).__name__,
                )
    return removed, left


def _remove_signins(stores: list) -> tuple[int, bool]:
    """Delete the stored sign-in of every service (SakaDesk uses the same ones).

    The SDK checks and counts what it deletes only in the keyring in use, so each
    store is put in use in turn; the last one stays in use.

    Args:
        stores: The keyrings to clear (``_signin_stores``). The plaintext one has to
            come first: with another keyring in use the SDK empties it unchecked.

    Returns:
        How many were removed, and whether one may still be stored.
    """
    import keyring
    from keyring.errors import NoKeyringError
    from pysaka.credentials import PLAINTEXT_FALLBACK_ENV, TokenManager

    removed, left = 0, False
    # With this variable the SDK uses the plaintext store, and creates it, in place
    # of a keyring that does not work.
    fallback = os.environ.pop(PLAINTEXT_FALLBACK_ENV, None)
    try:
        for store in stores:
            try:
                keyring.set_keyring(store)
                tokens = TokenManager()
            except Exception as e:
                if isinstance(e.__cause__, NoKeyringError):  # nothing is in it
                    logger.debug("cleanup_no_system_keyring")
                    continue
                left = True
                logger.warning(
                    "cleanup_item_failed", kind="signin", error_type=type(e).__name__
                )
                continue
            for group in Group:
                try:
                    if tokens.delete_session_strict(group.value):
                        removed += 1
                except Exception as e:
                    left = True
                    logger.warning(
                        "cleanup_item_failed",
                        kind="signin",
                        group=group.value,
                        error_type=type(e).__name__,
                    )
    finally:
        if fallback is not None:
            os.environ[PLAINTEXT_FALLBACK_ENV] = fallback
    return removed, left


def _remove_folder(path: Path, kind: str, left: list[str]) -> None:
    """Delete one folder and say so; on failure add ``kind`` to ``left``."""
    import shutil

    try:
        shutil.rmtree(path)
    except OSError as e:
        logger.warning("cleanup_item_failed", kind=kind, error_type=type(e).__name__)
        left.append(kind)
    else:
        logger.info(get_string("cleanup_removed").format(get_string(kind)))


def _clear_old_profile(old_dir: Path, left: list[str]) -> list[Path]:
    """Delete version 0.1.1's browser profile and list its settings files.

    A link in place of the folder or of the profile is not followed: it stays,
    and its kind is added to ``left``.

    Returns:
        The settings files of 0.1.1 that are there, for the caller to delete.
    """
    if old_dir.is_symlink():
        logger.warning(
            "cleanup_item_failed", kind="cleanup_kind_old_folder", reason="link"
        )
        left.append("cleanup_kind_old_folder")
        return []
    if not old_dir.is_dir():
        return []
    profile = old_dir / "auth_data"
    if profile.is_symlink():
        logger.warning(
            "cleanup_item_failed", kind="cleanup_kind_browser", reason="link"
        )
        left.append("cleanup_kind_browser")
    elif profile.exists():
        _remove_folder(profile, "cleanup_kind_browser", left)
    files = [old_dir / name for name in OLD_SETTINGS_FILES]
    return [path for path in files if path.is_symlink() or path.exists()]


def _remove_if_empty(old_dir: Path, left: list[str]) -> None:
    """Delete version 0.1.1's settings folder when nothing is left in it."""
    if old_dir.is_symlink() or not old_dir.is_dir():
        return
    try:
        staying = sum(1 for _ in old_dir.iterdir())
        if staying:  # not ours, or already reported
            logger.debug("cleanup_old_folder_kept", entries=staying)
            return
        old_dir.rmdir()
    except OSError as e:
        logger.warning(
            "cleanup_item_failed",
            kind="cleanup_kind_old_folder",
            error_type=type(e).__name__,
        )
        left.append("cleanup_kind_old_folder")
    else:
        logger.info(
            get_string("cleanup_removed").format(get_string("cleanup_kind_old_folder"))
        )


def _use_saved_pictures(
    content: str, saved: dict[str, str], absolute: Callable[[str], str]
) -> str:
    """Point every ``src`` and ``href`` of a saved picture at its local copy.

    A post writes an address as the site sent it (Nogizaka46: often relative to
    the site) or as the scraper rewrote it; ``absolute`` turns either into the
    URL the picture was fetched from, which is what ``saved`` is keyed by. Other
    addresses stay.
    """

    def swap(match: re.Match) -> str:
        local = saved.get(absolute(html.unescape(match.group(3))))
        if local is None:
            return match.group(0)
        return f"{match.group(1)}{match.group(2)}{local}{match.group(2)}"

    return _ADDRESS_ATTRIBUTE.sub(swap, content)


class SakaCLI:
    def __init__(
        self, output_dir: str = DEFAULT_OUTPUT, group: Group = Group.HINATAZAKA46
    ):
        self.output_dir = Path(output_dir)
        self.group = group
        # Store config in user data directory for consistent location across platforms
        # Windows: %APPDATA%/pysaka, macOS: ~/Library/Application Support/pysaka, Linux: ~/.local/share/pysaka
        self.config_file = _settings_folder() / f"config_{group.value}.json"
        self.client: Optional[Client] = None
        self.manager = None
        self.met_rate_limit = False  # whether this run was answered with a 429

    def load_config(self) -> dict:
        """The settings of this service. Raises ``SettingsError``."""
        return _read_settings(self.config_file)

    def save_config(self, config: dict):
        """Save the settings of this service. Raises ``SettingsError``."""
        _write_settings(self.config_file, config)

    def show_session_expired(self):
        """
        Display a user-friendly session expired message.
        Similar to the official app: clean, clear, and actionable.
        Uses a simple format that works reliably across all terminals.

        Raises:
            EOFError: Nobody can press Enter, because the input is closed.
        """
        line = "─" * 62

        print()
        print(f"  {line}")
        print()
        print(f"    {get_string('session_expired_title')}")
        print()

        # Handle multi-line message
        message = get_string("session_expired_message").replace("\\n", "\n")
        for msg_line in message.split("\n"):
            if msg_line:
                print(f"    {msg_line}")

        print()
        print(f"  {line}")
        print()
        with _ctrl_c_stops_at_once():
            input(get_string("session_expired_prompt"))

    def check_tos(self) -> bool:
        """
        Check if user agreed to ToS. If not, prompt and block.
        Returns True if agreed, False if declined.

        Raises:
            EOFError: The question cannot be asked, because the input is closed.
        """
        config = self.load_config()
        if config.get("tos_agreed"):
            return True

        # Get link based on group value
        group_val = self.group.value
        if group_val == "sakurazaka46":
            link = "https://sakurazaka46.com/s/s46app/page/app_terms"
        elif group_val == "hinatazaka46":
            link = "https://www.hinatazaka46.com/s/h46app/page/app_terms"
        else:  # nogizaka46 (default)
            link = "https://contact.nogizaka46.com/s/n46app/page/app_terms"

        # Display ToS
        print(get_string("tos_title"))
        print(get_string("tos_warn").format(link))

        # Block
        choice = input(get_string("tos_prompt")).strip().lower()

        if choice == "y":
            config["tos_agreed"] = True
            self.save_config(config)
            return True
        else:
            print(get_string("tos_declined"))
            return False

    def run_interactive_wizard(
        self, force_lang=False, service=None, output_dir=None, include_offline=False
    ):
        """
        Interactive wizard to gather configuration from the user.

        Args:
            force_lang: The language was given on the command line; do not ask.
            service, output_dir, include_offline: What the command line gave.
                Pressing Enter at their questions keeps them.

        Returns:
            A dictionary with configuration keys. ``_failed`` is set when a member
            list could not be read, which has been reported.

        Raises:
            EOFError: A question cannot be asked, because the input is closed.
            SettingsError: The settings cannot be read or saved.
        """
        # USE PRINT FOR UI ELEMENTS
        print(get_string("interactive_title"))

        config = {}

        # -1. Language Selection (Skip if already strict via --lang, or auto-detected non-English)
        current_lang = get_language()
        if force_lang:
            # Explicitly forced by CLI arg, skip prompt
            selected_lang = current_lang
        elif current_lang != "en":
            # Language was already detected from config/system - use it silently
            selected_lang = current_lang
        else:
            # First-time or English default - show prompt
            print(get_string("interactive_lang"), end="")
            lang_choice = input().strip()
            selected_lang = "en"  # Default
            if lang_choice:
                if lang_choice == "2":
                    selected_lang = "ja"
                elif lang_choice == "3":
                    selected_lang = "zh-TW"
                elif lang_choice == "4":
                    selected_lang = "zh-CN"
                elif lang_choice == "5":
                    selected_lang = "yue"
            set_language(selected_lang)
            # Save language to global CLI preferences
            prefs = load_cli_prefs()
            prefs["lang"] = selected_lang
            save_cli_prefs(prefs)

        # 0. Service Selection
        services = ["nogizaka46", "sakurazaka46", "hinatazaka46"]
        default_service = service if service in services else services[0]
        default_choice = services.index(default_service) + 1
        print(get_string("interactive_service").format(default_choice), end="")
        service_choice = input().strip()
        if service_choice in ("1", "2", "3"):
            config["service"] = services[int(service_choice) - 1]
        else:
            config["service"] = default_service

        # [Fix] Check ToS immediately after service selection (before proceeding)
        # We need to check the config for the SELECTED service, not the default one.
        temp_group = Group(config["service"])
        temp_cli = SakaCLI(group=temp_group)
        if not temp_cli.check_tos():
            sys.exit(1)  # Declined: nothing is backed up

        # 1. Output Directory
        default_out = output_dir or DEFAULT_OUTPUT
        user_out = input(get_string("interactive_out").format(default_out)).strip()
        config["output_dir"] = user_out if user_out else default_out

        # Mode Selection (all groups support blog backup)
        mode = "message"
        print(get_string("mode_selection"), end="")
        m_choice = input().strip()
        if m_choice == "2":
            mode = "blog"

        config["mode"] = mode

        if mode == "blog":
            # Blog Flow
            print(get_string("blog_fetching_members"))
            blog_cli = SakaCLI(group=Group(config["service"]))
            try:
                members = asyncio.run(blog_cli.fetch_blog_members())
            except BlogListError as e:
                logger.error(
                    get_string("blog_members_unavailable"),
                    reason=e.reason,
                    status=e.status_code,
                )
                config["_failed"] = True
                print(get_string("interactive_end"))
                return config

            print(get_string("blog_select_members"))
            for m_id, m_name in members.items():
                print(f"[{m_id}] {m_name}")

            # Kept as typed: a blog member id can start with a zero.
            config["members"] = _ask_ids(get_string("blog_id_prompt"), ascii_only=True)

            # Cache members to avoid duplicate fetch in run_blog_backup
            config["_blog_members_cache"] = members

            print(get_string("interactive_end"))
            return config

        # 2. Offline Members
        offline_prompt = get_string("interactive_offline")
        if include_offline:
            offline_prompt = offline_prompt.replace("[y/N]", "[Y/n]")
        user_off = input(offline_prompt).strip().lower()
        config["include_offline"] = user_off == "y" if user_off else include_offline

        # 3. Fetch and display subscribed members
        print(get_string("msg_fetching_members"))
        msg_cli = SakaCLI(group=Group(config["service"]))
        members = asyncio.run(msg_cli.list_msg_members(config["include_offline"]))
        if members is None:
            config["_failed"] = True
            print(get_string("interactive_end"))
            return config

        if not members:
            logger.warning(get_string("msg_no_members"))
            print(get_string("interactive_end"))
            return config

        # Split online and offline members for clearer display
        online_members = [m for m in members if m.get("state") == "active"]
        offline_members = [m for m in members if m.get("state") != "active"]

        if online_members:
            print(get_string("msg_select_members"))
            for m in online_members:
                print(f"[{m['id']}] {m['name']}")

        if offline_members:
            print(get_string("msg_offline_members"))
            for m in offline_members:
                print(f"[{m['id']}] {m['name']}")

        config["members"] = [
            int(m_id) for m_id in _ask_ids(get_string("msg_id_prompt"))
        ]

        print(get_string("interactive_end"))
        return config

    async def cleanup_wizard(self):
        """Ask, then remove the sign-ins and settings of this and the 0.1.1 tool.

        The output folder is not touched.

        Returns:
            None when the person declined, False when something could not be
            removed (and was named) or the question could not be asked, because
            the input is closed, True otherwise.
        """
        import platform

        is_linux = platform.system() == "Linux"

        # UI Header (Print is fine/required for Wizard interactions)
        print(get_string("cleanup_title"))
        print(get_string("cleanup_warn"))
        if is_linux:
            print(get_string("cleanup_linux_chrome"))

        try:
            confirm = input(get_string("cleanup_confirm"))
        except EOFError:
            logger.error(get_string("cleanup_input_closed"))
            return False
        if confirm.lower() != "y":
            logger.info(get_string("cleanup_aborted"))
            return None

        logger.info(get_string("cleanup_removing"))
        left: list[str] = []  # String keys of the kinds that may still be there

        # Sign-ins, of version 0.1.1 and of today
        stores, store_failed = _signin_stores()
        old_signins, old_signin_left = _remove_old_signins(stores)
        signins, signin_left = _remove_signins(stores)
        if old_signins + signins:
            logger.info(
                get_string("cleanup_removed_signins").format(old_signins + signins)
            )
        if store_failed or old_signin_left or signin_left:
            left.append("cleanup_kind_signin")

        # Browser session (not get_auth_dir(): that creates the folder)
        auth_path = get_user_data_dir() / "auth_data"
        if auth_path.exists():
            _remove_folder(auth_path, "cleanup_kind_browser", left)

        # Version 0.1.1's browser profile; its settings files go with ours below
        old_dir = _old_data_dir()
        old_settings = _clear_old_profile(old_dir, left)

        # Settings files of each service, and the preferences of this tool
        settings = list(self.config_file.parent.glob("config_*.json"))
        prefs_file = get_cli_prefs_file()
        if prefs_file.exists():
            settings.append(prefs_file)
        settings += old_settings
        removed_settings = 0
        for settings_file in settings:
            try:
                settings_file.unlink()
                removed_settings += 1
            except OSError as e:
                logger.warning(
                    "cleanup_item_failed",
                    kind="cleanup_kind_settings",
                    error_type=type(e).__name__,
                )
        if removed_settings:
            logger.info(get_string("cleanup_removed_settings").format(removed_settings))
        if removed_settings < len(settings):
            left.append("cleanup_kind_settings")

        _remove_if_empty(old_dir, left)

        left = list(dict.fromkeys(left))
        logger.debug(
            "cleanup_finished",
            signins=signins,
            old_signins=old_signins,
            settings=removed_settings,
            left=left,
        )
        if left:
            kinds = ", ".join(get_string(kind) for kind in left)
            logger.warning(get_string("cleanup_incomplete").format(kinds))
        else:
            logger.info(get_string("cleanup_done"))
        logger.info(get_string("cleanup_safe_note").format(self.output_dir))

        # Linux-only: Chrome stays; show how to remove it
        if is_linux:
            logger.info(get_string("cleanup_linux_chrome_cmd"))
        return not left

    async def setup_wizard(self) -> bool:
        """Open the browser for a sign-in and store the result.

        Returns:
            True when a new sign-in was stored. False, after saying why, when
            Chrome is missing, the browser could not be opened, the sign-in did
            not finish or the credential store refused it.

        Raises:
            SettingsError: The settings cannot be read or saved.
        """
        import platform

        is_linux = platform.system() == "Linux"

        # Format title with capitalized group name (e.g., "Hinatazaka46")
        title_str = get_string("setup_title").format(self.group.value.capitalize())
        print(title_str)  # UI Header
        logger.info(get_string("setup_browser"))

        # Use platform-specific user data directory for browser session
        try:
            auth_dir = get_auth_dir()
        except OSError as e:
            raise SettingsError("no_access", Path(e.filename or "auth_data")) from e
        logger.info(get_string("setup_auth_dir").format(_shown_path(auth_dir)))

        async def open_sign_in():
            return await BrowserAuth.login(
                self.group,
                headless=False,
                user_data_dir=str(auth_dir),
                channel="chrome",
            )

        try:
            creds = await open_sign_in()
        except Exception as e:
            if not self._is_chrome_missing(e):
                self._report_browser_error(e)
                return False
            logger.warning(get_string("setup_chrome_not_found"))
            if not is_linux:
                logger.error(get_string("setup_manual_other"))
                return False
            logger.info(get_string("setup_install_chrome"))
            if not await self._install_chrome():
                logger.error(get_string("setup_manual_linux"))
                return False
            logger.info(get_string("setup_chrome_success"))
            try:
                creds = await open_sign_in()
            except Exception as retry_error:
                self._report_browser_error(retry_error)
                return False

        if creds:
            # SAVE TO KEYRING / TOKEN MANAGER
            try:
                from pysaka.credentials import TokenManager

                tm = TokenManager()
                tm.save_session(
                    self.group.value,
                    creds["access_token"],
                    creds.get("refresh_token"),
                    creds.get("cookies"),
                )
            except Exception as e:
                self._report_keyring_error(e)
                return False

            # SAVE NON-SENSITIVE CONFIG (per-group settings)
            config = self.load_config()
            config["auth_dir"] = str(auth_dir)
            config["updated_at"] = datetime.now(timezone.utc).isoformat()
            self.save_config(config)

            logger.info(get_string("setup_login_success"))
            return True

        logger.error(get_string("setup_login_fail"))
        return False

    def _report_keyring_error(self, error: Exception) -> None:
        """Say that the sign-in cannot be read or stored, and what helps."""
        shown, fields = _describe_error(error)
        logger.error(
            get_string("error_secure_storage").format(shown),
            service=self.group.value,
            **fields,
        )
        logger.error(get_string("error_keyring_required"))
        if isinstance(error, NoSecureKeyringError):
            logger.error(get_string("error_keyring_plaintext"))

    @staticmethod
    def _is_chrome_missing(error: Exception) -> bool:
        """Whether ``error`` is Playwright's "Chromium distribution 'chrome' is not
        found". Playwright has no error type of its own for it, and the text of any
        other launch error can hold the path of Chrome.
        """
        text = str(error)
        return "distribution 'chrome'" in text and "is not found" in text

    @staticmethod
    def _report_browser_error(error: Exception) -> None:
        """Say in one line why the sign-in window did not open.

        Only a reason and the error type are logged: Playwright's text carries the
        start command, with the profile path in it.
        """
        text = str(error)
        if "XServer" in text or "Missing X server" in text:
            reason = "no_display"
        elif (
            "ProcessSingleton" in text
            or "profile appears to be in use" in text
            or "existing browser session" in text
        ):
            reason = "profile_in_use"
        else:
            reason = "fail"
        logger.error(
            get_string(f"setup_browser_{reason}"),
            reason=reason,
            error_type=type(error).__name__,
        )

    @staticmethod
    async def _install_chrome() -> bool:
        """Install Google Chrome with Playwright's installer; True when it did.

        Starts the Playwright driver itself, as pysaka does for its own browser:
        in the packaged binary ``sys.executable`` is this tool, not Python. The
        installer shares this terminal, because it can ask for a password.
        """
        try:
            from playwright._impl._driver import (
                compute_driver_executable,
                get_driver_env,
            )

            # One path in older Playwright versions, (node, cli.js) in newer ones.
            driver: Any = compute_driver_executable()
            parts = driver if isinstance(driver, tuple) else (driver,)
            process = await asyncio.create_subprocess_exec(
                *[str(part) for part in parts],
                "install",
                "chrome",
                env=get_driver_env(),
            )
        except Exception as e:
            logger.error(
                get_string("setup_chrome_fail"),
                reason="not_started",
                error_type=type(e).__name__,
            )
            return False
        try:
            exit_code = await process.wait()
        finally:
            if process.returncode is None:  # interrupted
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
        if exit_code != 0:
            logger.error(
                get_string("setup_chrome_fail"),
                reason="exit_code",
                exit_code=exit_code,
            )
            return False
        return True

    async def process_member(self, session, task, media_queue, pbar):
        # Wrapper to call manager.sync_member
        async def on_progress(date_str, count):
            pbar.set_postfix_str(f"Latest: {task['member']['name']} ({count})")

        await self.manager.sync_member(
            session,
            task["group"],
            task["member"],
            media_queue,
            progress_callback=on_progress,
        )

    async def fetch_blog_members(self) -> dict[str, str]:
        """Fetch available blog members from the official site."""
        import aiohttp
        from pysaka.blog import get_scraper

        async with aiohttp.ClientSession() as session:
            scraper = get_scraper(self.group, session)
            return await scraper.get_members()

    async def fetch_msg_members(
        self, include_offline: bool = False
    ) -> Optional[list[dict]]:
        """
        Fetch subscribed message members from the API.

        The caller has checked that the terms were accepted.

        Returns:
            List of group dicts with 'id', 'name' (member info) and 'state' (of the
            subscription, None when the service gave none). Closed rooms are left
            out: nothing can be read from them. None when no sign-in is stored.

        Raises:
            ApiError: The service refused or failed the group list.
            AuthError: The stored sign-in no longer works.
            CredentialStoreError: The keyring cannot be used.
        """
        import aiohttp
        from pysaka.credentials import TokenManager

        config = self.load_config()
        try:
            tokens = TokenManager()
            token_data = tokens.load_session(self.group.value)
        except Exception as e:
            raise CredentialStoreError("unavailable", type(e).__name__) from e
        if not token_data or not token_data.get("access_token"):
            return None

        client = self._make_client(config, token_data, tokens)
        self.client = client
        async with aiohttp.ClientSession() as session:
            groups = await client.get_groups(session, include_inactive=include_offline)

        open_groups = [g for g in groups if g.get("state") != "closed"]
        logger.debug(
            "member_list_read",
            service=self.group.value,
            rooms=len(open_groups),
            closed=len(groups) - len(open_groups),
        )
        return [
            {
                "id": g.get("id"),
                "name": g.get("name", f"Member_{g.get('id')}"),
                "state": (g.get("subscription") or {}).get("state"),
            }
            for g in open_groups
        ]

    async def list_msg_members(self, include_offline: bool) -> Optional[list[dict]]:
        """``fetch_msg_members``, with the sign-in step first when it is needed.

        Returns:
            The members, or None, after saying why, when the list could not be read.
        """
        service = self.group.value
        failure: Optional[Exception] = None
        try:
            try:
                members = await self.fetch_msg_members(include_offline)
                if members is not None:
                    return members
                logger.info(get_string("msg_sign_in_first"), service=service)
            except AuthError as e:
                logger.warning(
                    get_string("run_auth_expired"),
                    service=service,
                    error_type=type(e).__name__,
                )

            try:
                signed_in = await self.setup_wizard()
            except SettingsError:
                raise
            except Exception as e:
                signed_in, failure = False, e
            if signed_in:
                members = await self.fetch_msg_members(include_offline)
                if members is not None:
                    return members
            key = "run_sign_in_failed"
        except AuthError as e:  # the new sign-in is refused too
            key, failure = "run_sign_in_failed", e
        except ApiError as e:
            key, failure = "run_groups_unavailable", e
        except CredentialStoreError as e:
            logger.error(get_string("error_secure_storage").format(e.error_type))
            key, failure = "error_keyring_required", e
        logger.error(
            get_string(key),
            service=service,
            error_type=type(failure).__name__ if failure else None,
            status=getattr(failure, "status_code", None),
        )
        if failure and isinstance(failure.__cause__, NoSecureKeyringError):
            logger.error(get_string("error_keyring_plaintext"))
        return None

    async def run_blog_backup(self, member_ids=None, members_cache=None):
        """Run blog backup for selected members with parallel downloads.

        Args:
            member_ids: List of member IDs to backup. If None, backup all members.
            members_cache: Pre-fetched member dict from interactive wizard to avoid duplicate fetch.

        Returns:
            False when something was left out (the member list, part of a
            member's blog or a post could not be read, a post could not be saved,
            no blog belongs to an ID of ``member_ids``,
            or a picture of a saved post has no file), True otherwise. A post or a
            picture removed from the site is reported but does not count.
        """
        import aiohttp
        from pysaka.blog import get_scraper

        # Higher connection limit for parallel scanning
        connector = aiohttp.TCPConnector(limit=30)
        async with aiohttp.ClientSession(connector=connector) as session:
            scraper = get_scraper(self.group, session)

            # Use cached members if available, otherwise fetch
            if members_cache:
                members = members_cache
            else:
                logger.info(get_string("blog_fetching_members"))
                try:
                    members = await scraper.get_members()
                except BlogListError as e:
                    logger.error(
                        get_string("blog_members_unavailable"),
                        reason=e.reason,
                        status=e.status_code,
                    )
                    return False

            target_ids = member_ids if member_ids else list(members.keys())

            # Phase 1: Parallel scan - collect all blog entries from all members concurrently
            # Use same policy as message mode: initial 20 concurrent, can scale up to 5 more
            logger.info(get_string("blog_scanning"))
            all_tasks = []  # List of (entry, member_id, member_name)
            member_counts = {}  # Track post count per member for progress display
            incomplete: list[str] = []  # Members whose list stopped early
            unread_posts: list[int] = []  # Per member: posts that could not be read
            gone_posts: list[int] = []  # Per member: listed but no longer there
            unknown_ids: set[str] = set()  # In no member list and without any post

            scan_sem = asyncio.Semaphore(20)  # 20 concurrent member scans

            async def scan_member(m_id: str, m_name: str, pbar):
                """Scan a single member's blogs and collect entries."""
                async with scan_sem:
                    member_entries = []
                    post_count = 0
                    cut_short = False
                    skipped: list[SkippedPost] = []
                    try:
                        async for entry in scraper.get_blogs(m_id, skipped=skipped):
                            member_entries.append((entry, m_id, m_name))
                            post_count += 1
                    except BlogListError as e:
                        # Keep what was read; the other members go on.
                        cut_short = True
                        incomplete.append(m_name)
                        logger.warning(
                            get_string("blog_member_incomplete").format(m_name),
                            member_id=m_id,
                            reason=e.reason,
                            status=e.status_code,
                            found=post_count,
                        )
                    gone = sum(1 for post in skipped if post.reason == "gone")
                    unread = len(skipped) - gone
                    if unread:
                        unread_posts.append(unread)
                        logger.warning(
                            get_string("blog_posts_unread").format(unread, m_name),
                            member_id=m_id,
                        )
                    if gone:  # removed from the site: not a failure of this run
                        gone_posts.append(gone)
                        logger.info(
                            get_string("blog_posts_gone").format(gone, m_name),
                            member_id=m_id,
                        )
                    if not (m_id in members or post_count or skipped or cut_short):
                        unknown_ids.add(m_id)
                    member_counts[m_id] = post_count
                    pbar.update(1)
                    return member_entries

            with tqdm(
                total=len(target_ids),
                desc=get_string("blog_tqdm_scanning"),
                unit="member",
            ) as scan_pbar:
                # Prepare scan tasks for all members
                scan_tasks = []
                for m_id in target_ids:
                    m_id = str(m_id)
                    m_name = members.get(m_id, f"Member_{m_id}")
                    scan_tasks.append(scan_member(m_id, m_name, scan_pbar))

                # Run all scans in parallel
                results = await asyncio.gather(*scan_tasks)

                # Flatten results
                for member_entries in results:
                    all_tasks.extend(member_entries)

            not_found = sorted(unknown_ids, key=lambda m_id: (len(m_id), m_id))
            if not_found:
                logger.warning("requested_blogs_not_found", member_ids=not_found)

            if not all_tasks:
                if self._log_left_out(
                    blogs=incomplete,
                    posts=sum(unread_posts),
                    blog_ids_not_found=not_found,
                ):
                    return False
                if not gone_posts:  # otherwise there were posts, reported above
                    logger.warning(get_string("blog_no_blogs"))
                return True

            logger.info(get_string("blog_downloading"))
            logger.info(get_string("blog_found_posts").format(len(all_tasks)))

            # Phase 2: Parallel download with Semaphore
            dl_sem = asyncio.Semaphore(20)  # 20 concurrent downloads

            unsaved: list[str] = []  # Ids of the posts that could not be saved
            missing_pictures = 0  # Pictures of saved posts without a file
            gone_pictures = 0  # The same, no longer on the site

            async def download_task(task_data, pbar):
                nonlocal missing_pictures, gone_pictures
                entry, m_id, m_name = task_data
                async with dl_sem:
                    missing: list[str] = []
                    gone: list[str] = []
                    try:
                        await self._save_blog_html(
                            session, entry, m_id, m_name, scraper, missing, gone
                        )
                    except Exception as e:  # cancellation is not an Exception
                        # One bad post must not end the others' download.
                        unsaved.append(entry.id)
                        logger.warning(
                            "blog_post_save_failed",
                            post_id=entry.id,
                            error_type=type(e).__name__,
                        )
                    else:
                        missing_pictures += len(missing)
                        gone_pictures += len(gone)
                    pbar.update(1)

            with tqdm(
                total=len(all_tasks),
                desc=get_string("blog_tqdm_downloading"),
                unit="post",
            ) as dl_pbar:
                await asyncio.gather(*[download_task(t, dl_pbar) for t in all_tasks])

            complete = not self._log_left_out(
                blogs=incomplete,
                posts=sum(unread_posts),
                unsaved=len(unsaved),
                pictures=missing_pictures,
                blog_ids_not_found=not_found,
            )
            if gone_pictures:  # as with a post removed from the site
                logger.info(
                    get_string("run_note_blog_pictures_gone").format(gone_pictures)
                )
            return complete

    @staticmethod
    def _log_left_out(
        rooms=(),
        blogs=(),
        posts=0,
        failed_files=0,
        unsaved=0,
        unread_state=None,
        closed=(),
        not_found=(),
        members_not_found=(),
        no_members=(),
        pictures=0,
        blog_ids_not_found=(),
        rate_limited=False,
    ) -> bool:
        """Print the closing summary of what this run left out.

        Args:
            rooms: Names of the rooms not fully backed up.
            blogs: Names of the members whose blog was not read in full.
            posts: Number of blog posts that could not be read.
            failed_files: Number of files not downloaded.
            unsaved: Number of blog posts that could not be saved.
            unread_state: Path of a sync state file that could not be read.
            closed: Names of the rooms asked for that the service has closed.
            not_found: Ids of the rooms asked for that the account does not have.
            members_not_found: Ids of the members asked for that no room lists.
            no_members: Names of the open rooms whose member list came back empty.
            pictures: Number of blog pictures that have no saved file.
            blog_ids_not_found: Ids asked for that no blog on the site belongs to.
            rate_limited: Whether the service answered 429 in this run.

        Returns:
            True when something was left out (and printed), False otherwise.
        """
        if not (
            rooms
            or blogs
            or posts
            or failed_files
            or unsaved
            or unread_state
            or closed
            or not_found
            or members_not_found
            or no_members
            or pictures
            or blog_ids_not_found
            or rate_limited
        ):
            return False
        logger.warning(get_string("run_done_partial"))
        if unread_state:
            logger.warning(get_string("run_left_state_unread").format(unread_state))
        if rooms:
            logger.warning(get_string("run_left_rooms").format(", ".join(rooms)))
        if no_members:
            logger.warning(
                get_string("run_left_rooms_no_members").format(", ".join(no_members))
            )
        if closed:
            logger.warning(
                get_string("run_left_rooms_closed").format(", ".join(closed))
            )
        if not_found:
            logger.warning(
                get_string("run_left_rooms_not_found").format(", ".join(not_found))
            )
        if members_not_found:
            logger.warning(
                get_string("run_left_members_not_found").format(
                    ", ".join(members_not_found)
                )
            )
        if blog_ids_not_found:
            logger.warning(
                get_string("run_left_blog_ids_not_found").format(
                    ", ".join(blog_ids_not_found)
                )
            )
        if blogs:
            logger.warning(get_string("run_left_blogs").format(", ".join(blogs)))
        if posts:
            logger.warning(get_string("run_left_posts").format(posts))
        if unsaved:
            logger.warning(get_string("run_left_unsaved").format(unsaved))
        if pictures:
            logger.warning(get_string("run_left_blog_pictures").format(pictures))
        if failed_files:
            logger.warning(get_string("run_left_files_failed").format(failed_files))
        if rate_limited:
            logger.warning(get_string("run_rate_limited"))
        return True

    @staticmethod
    async def _save_picture(session, url: str, path: Path) -> Optional[dict[str, Any]]:
        """Download one blog picture to ``path``.

        It is written next to ``path`` first, so a failure leaves a picture that an
        earlier run saved there as it was.

        Returns:
            None when it was saved, otherwise the fields to log about the failure.
        """
        import aiofiles  # type: ignore[import-untyped]

        part = path.with_name(f"{path.name}.part")
        try:
            async with session.get(url) as resp:
                if resp.status != 200:
                    return {"status": resp.status}
                data = await resp.read()
            if not data:
                return {"reason": "empty"}
            try:
                async with aiofiles.open(part, "wb") as f:
                    await f.write(data)
                part.replace(path)
            finally:
                part.unlink(missing_ok=True)
        except Exception as e:  # the type only: the text can hold a path
            return {"error_type": type(e).__name__}
        return None

    @staticmethod
    def _picture_name(index: int, url: str) -> str:
        """File name of a post's picture: ``img_<index>`` and the address's extension.

        Without an extension when the path of the address does not end in a short
        alphanumeric one.
        """
        try:
            extension = PurePosixPath(urlsplit(url).path).suffix
        except ValueError:  # an address that cannot be taken apart
            extension = ""
        if not re.fullmatch(r"\.[A-Za-z0-9]{1,5}", extension):
            extension = ""
        return f"img_{index}{extension}"

    async def _save_blog_html(
        self,
        session,
        entry,
        member_id: str,
        member_name: str,
        scraper,
        missing_pictures: list[str],
        gone_pictures: list[str],
    ) -> Path:
        """
        Save a blog entry as HTML with downloaded images.
        For CLI users who want human-readable offline viewing.

        Args:
            scraper: The SDK scraper the post was read with; it makes the addresses in
                the post absolute.
            missing_pictures: Gets the address of every picture that has no file
                afterwards, neither from this run nor from an earlier one. The page
                keeps the address of such a picture on the site.
            gone_pictures: The same for the pictures among them that the site no longer
                has (404 or 410); these are not in ``missing_pictures``.

        Returns:
            Path to the saved directory.
        """
        import aiofiles  # type: ignore[import-untyped]

        # Folder: output/{DisplayName}/blogs/{MemberName}/{Date}_{ID}/
        safe_name = "".join(
            c
            for c in member_name
            if c.isalnum() or c in (" ", "_", "-", "ぁ-んァ-ン一-龯")
        ).strip()
        if not safe_name:
            safe_name = f"member_{member_id}"
        date_str = (
            entry.published_at.strftime("%Y%m%d")
            if entry.published_at
            else UNDATED_BLOG_DATE
        )
        dir_name = f"{date_str}_{entry.id}"

        base_dir = self._service_dir() / "blogs" / safe_name / dir_name
        base_dir.mkdir(parents=True, exist_ok=True)

        # Download Images & rewrite URLs
        img_dir = base_dir / "images"
        saved: dict[str, str] = {}  # Picture URL -> path inside the post folder

        if entry.images:
            img_dir.mkdir(exist_ok=True)

            for idx, img_url in enumerate(entry.images):
                img_name = self._picture_name(idx, img_url)
                img_path = img_dir / img_name

                problem = await self._save_picture(session, img_url, img_path)
                if problem is None:
                    saved[img_url] = f"./images/{img_name}"
                    continue
                has_earlier_copy = False
                with contextlib.suppress(OSError):  # a name no file can have
                    has_earlier_copy = img_path.is_file() and bool(
                        img_path.stat().st_size
                    )
                if has_earlier_copy:
                    saved[img_url] = f"./images/{img_name}"
                    logger.debug(
                        "blog_picture_of_earlier_run_kept", post_id=entry.id, **problem
                    )
                elif problem.get("status") in (404, 410):
                    gone_pictures.append(img_url)
                    logger.info("blog_picture_gone", post_id=entry.id, **problem)
                else:
                    missing_pictures.append(img_url)
                    logger.warning(
                        "blog_picture_not_saved", post_id=entry.id, **problem
                    )

        content = entry.content
        if saved:
            content = _use_saved_pictures(content, saved, scraper.normalize_url)

        # A post without a date gets no date line at all.
        date_line = (
            f'<div class="date">{entry.published_at.strftime("%Y-%m-%d %H:%M")}</div>\n'
            if entry.published_at
            else ""
        )

        # Generate HTML for viewing
        full_html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="UTF-8">
<title>{entry.title}</title>
<style>
body {{ font-family: sans-serif; max-width: 800px; margin: 20px auto; padding: 0 20px; line-height: 1.6; }}
img {{ max-width: 100%; height: auto; }}
.date {{ color: #666; font-size: 0.9em; }}
h1 {{ margin-bottom: 0.5em; }}
</style>
</head>
<body>
<h1>{entry.title}</h1>
{date_line}<hr>
{content}
</body>
</html>"""

        async with aiofiles.open(base_dir / "index.html", "w", encoding="utf-8") as f:
            await f.write(full_html)

        return base_dir

    def _service_dir(self) -> Path:
        """Folder of this service's messages, media and sync state.

        ``<output>/<service display name>``, next to the service's ``blogs``.
        Room, member and message ids are unique only within one service, so two
        services never share a folder.
        """
        from pysaka.client import GROUP_CONFIG

        # Typed as ``object`` in the SDK: the services' settings differ in type.
        config = GROUP_CONFIG[self.group]
        name = config.get("display_name") if isinstance(config, dict) else None
        return self.output_dir / (name if isinstance(name, str) else self.group.value)

    @staticmethod
    def _is_held_back(manager, gid: int, mid: int, cursor: str) -> bool:
        """Whether an author's cursor is behind what is saved, or waits for a file.

        True when the cursor is older than her newest saved message, or when a
        file from it onwards is missing and was not given up: the SDK keeps a
        cursor at or before a message whose file was missing when it was
        written. An unreadable ``messages.json`` counts as held back; without
        that file the answer is False.

        Blocking (reads the author's ``messages.json``).
        """

        def is_held(file: Path) -> bool:
            with open(file, encoding="utf-8") as f:
                rows = json.load(f)["messages"]
            if any((r.get("timestamp") or "") > cursor for r in rows):
                return True
            missing = {
                r["id"]
                for r in rows
                if (r.get("timestamp") or "") >= cursor
                and r.get("media_file")
                and r.get("state") not in CANCELED_STATES  # withdrawn: no file
                and not media_file_is_present(manager.output_dir / r["media_file"])
            }
            if missing:
                missing -= {
                    g["message_id"]
                    for g in manager.given_up_media()
                    if g["group_id"] == gid and g["member_id"] == mid
                }
            return bool(missing)

        for folder in (manager.output_dir / "messages").glob(f"{gid} */{mid} *"):
            try:
                if is_held(folder / "messages.json"):
                    return True
            except FileNotFoundError:
                continue
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
                logger.warning(
                    "room_author_file_unreadable",
                    group_id=gid,
                    member_id=mid,
                    error_type=type(e).__name__,
                )
                return True
        return False

    @staticmethod
    def _room_cursors(manager, gid: int) -> dict[int, str]:
        """Member id to cursor, for every author of the room that has one."""
        prefix = f"{gid}_"
        cursors: dict[int, str] = {}
        for key in list(manager.sync_state):
            mid = as_int_id(key[len(prefix) :]) if key.startswith(prefix) else None
            cursor = None if mid is None else manager.get_last_ts(gid, mid)
            if mid is not None and cursor is not None:
                cursors[mid] = cursor
        return cursors

    def _held_back_cursors(self, manager, gid: int, listed: set) -> dict[int, str]:
        """Cursors held back for this room's authors outside its member list.

        For an author the room no longer lists, the listed members' cursors do
        not cover a message her own cursor waits for, so hers has to widen the
        window when it is held back (``_is_held_back``). Any other cursor is
        left out, or the room would always be read from the last day of its
        longest-gone author. An unreadable ``messages.json`` counts as held
        back because reading her newest message again makes the SDK rebuild the
        file.

        A cursor also stays behind messages that could not be saved, but those
        leave no trace on disk, so this method does not find them. For them
        ``_sync_room_body`` drops the room's scan mark when an author's messages
        were not saved, and syncs the unlisted authors before the listed members.

        Blocking (reads one ``messages.json`` per such author).

        Args:
            manager: The ``SyncManager`` that holds the sync state.
            gid: Room (group) id.
            listed: Ids of the members whose cursors are used anyway.

        Returns:
            Member id to cursor.
        """
        return {
            mid: cursor
            for mid, cursor in self._room_cursors(manager, gid).items()
            if mid not in listed and self._is_held_back(manager, gid, mid, cursor)
        }

    @staticmethod
    def _window_start(cursors: list) -> Optional[str]:
        """``since_ts`` for a room: its oldest cursor minus ``SYNC_OVERLAP_SECONDS``.

        None (read in full) when a member has no cursor, or when the oldest
        cursor is not an ISO time (the SDK stores ``""`` when a message that
        failed had no time).
        """
        if any(c is None for c in cursors):
            return None
        try:
            oldest = datetime.fromisoformat(min(cursors).replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return None
        start = oldest - timedelta(seconds=SYNC_OVERLAP_SECONDS)
        return start.isoformat().replace("+00:00", "Z")

    @staticmethod
    def _has_rows_to_save(messages: list, member_id: int) -> bool:
        """Whether ``sync_member`` should have stored a row of ``member_id``.

        Tells its two meanings of 0 apart: no row of hers in this window, and
        rows that could not be saved (a failed write or folder rename does not
        raise). Counts what the SDK stores: her rows with a usable id, except
        empty system entries.
        """
        return any(
            author_id(m) == member_id
            and as_int_id(m.get("id")) is not None
            and bool(
                m.get("text")
                or m.get("file")
                or m.get("thumbnail")
                or m.get("state") in CANCELED_STATES
                or normalize_message(m)["type"] != "text"
            )
            for m in messages
        )

    @staticmethod
    def _utc_time(text: str) -> Optional[datetime]:
        """The time an ISO text gives, or None. Without a zone it is taken as UTC."""
        try:
            time_read = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if time_read.tzinfo is None:
            time_read = time_read.replace(tzinfo=timezone.utc)
        return time_read

    def _is_long_ago(self, timestamp: str) -> bool:
        """Whether a time is more than ``PACED_WINDOW_DAYS`` days before now.

        False for a text that is no ISO time.
        """
        at = self._utc_time(timestamp)
        limit = datetime.now(timezone.utc) - timedelta(days=PACED_WINDOW_DAYS)
        return at is not None and at < limit

    def _expects_many_rows(
        self, manager, gid: int, since_ts: str, listed: Optional[set], held: dict
    ) -> bool:
        """Whether a window that starts long ago is likely to hold many rows.

        True when an author's cursor is more than ``PACED_WINDOW_DAYS`` days
        newer than the start of the window (the stretch in between holds her
        rows), or when an author's cursor is long ago and held back
        (``_is_held_back``: the rows after it are read again). Otherwise the
        old cursors are at rest: as far as is known, nobody wrote after them.

        Blocking (reads the ``messages.json`` of an author only when her cursor
        is long ago and ``held`` does not answer for her).

        Args:
            manager: The ``SyncManager`` that holds the sync state.
            gid: Room (group) id.
            since_ts: Start of the window, an ISO time.
            listed: Ids of the authors whose files are checked; None: all.
            held: The room's ``_held_back_cursors``, checked already.
        """
        cursors = self._room_cursors(manager, gid)
        start = self._utc_time(since_ts)
        for cursor in cursors.values():
            at = self._utc_time(cursor)
            if start and at and at - start > timedelta(days=PACED_WINDOW_DAYS):
                return True
        return any(
            mid in held
            or (
                (listed is None or mid in listed)
                and self._is_held_back(manager, gid, mid, cursor)
            )
            for mid, cursor in cursors.items()
            if self._is_long_ago(cursor)
        )

    async def _plan_room_read(
        self, gid: int, group_tasks: list, named_only: bool
    ) -> RoomRead:
        """Decide where a room's window starts and whether its read is paced.

        A room whose history has not been scanned yet (``history_scanned``) is
        read from the beginning. Any other room, and with ``named_only`` every
        room, is read from ``_window_start`` of the ``get_last_ts`` of the
        members in ``group_tasks`` and, without ``named_only``, of
        ``_held_back_cursors``: from the oldest one, or in full when one of these
        members has none.

        A read from the beginning is paced. A window that starts long ago
        (``_is_long_ago``) is paced only when ``_expects_many_rows``; the answer
        is logged as ``room_window_long_ago``. Any other read is not paced.

        Args:
            gid: Room (group) id.
            group_tasks: ``{"group", "member"}`` tasks for this room.
            named_only: See ``_sync_room_body``.
        """
        manager = self.manager
        if manager is None:
            raise RuntimeError("SyncManager is not initialised")
        if not named_only and not manager.history_scanned(gid):
            return RoomRead(since_ts=None, paced=True)
        members = {t["member"]["id"] for t in group_tasks}
        cursors = [manager.get_last_ts(gid, t["member"]["id"]) for t in group_tasks]
        held: dict[int, str] = {}
        if None not in cursors and not named_only:
            held = await asyncio.to_thread(
                self._held_back_cursors, manager, gid, members
            )
            if held:
                logger.info(
                    "room_unlisted_cursors_held",
                    group_id=gid,
                    member_ids=sorted(held),
                )
            cursors.extend(held.values())
        since_ts = self._window_start(cursors)
        if since_ts is None:
            logger.info(
                "room_read_in_full",
                group_id=gid,
                members=len(group_tasks),
                without_cursor=cursors.count(None),
            )
            return RoomRead(since_ts=None, paced=True)
        if not self._is_long_ago(since_ts):
            return RoomRead(since_ts, paced=False)
        # With named_only no author was checked yet, and the window holds the rows
        # of all of them.
        paced = await asyncio.to_thread(
            self._expects_many_rows,
            manager,
            gid,
            since_ts,
            None if named_only else members,
            held,
        )
        logger.info(
            "room_window_long_ago", group_id=gid, since_ts=since_ts, paced=paced
        )
        return RoomRead(since_ts, paced)

    def _drop_scan_mark(self, gid: int, member_ids: list) -> bool:
        """Have the next run without ``-m`` read the whole room again.

        Removes ``history_scanned_at`` from the room's sync state and saves the
        state, logged as ``room_scan_needed_again``. A room that is not marked
        as scanned is left as it is.

        Args:
            gid: Room (group) id.
            member_ids: Authors whose messages are the reason, for the log.

        Returns:
            True when the room had no mark, or its mark was removed and the
            state was saved. False otherwise.
        """
        manager = self.manager
        if manager is None:
            raise RuntimeError("SyncManager is not initialised")
        if not manager.history_scanned(gid):
            return True
        key = f"room_{gid}"  # where the SDK keeps history_scanned_at
        entry = dict(manager.sync_state.get(key) or {})
        entry.pop("history_scanned_at", None)
        manager.sync_state[key] = entry
        saved = manager.save_sync_state() and not manager.history_scanned(gid)
        logger.info(
            "room_scan_needed_again",
            group_id=gid,
            member_ids=sorted(member_ids),
            saved=saved,
        )
        return saved

    def _note_unnamed_rows(self, gid: int, named: set, messages: list) -> None:
        """Drop a room's scan mark when an author not named with ``-m`` wrote something new.

        Syncing only the named members moves their cursors past messages of the
        other authors. For an author the room does not list, or no longer lists
        at the next run without ``-m``, no cursor would stand for those
        messages. New is a row after the author's own cursor, or any row of an
        author without one. Call it before any cursor moves.

        Args:
            gid: Room (group) id.
            named: Ids of the members this run syncs.
            messages: The timeline read in this run.
        """
        manager = self.manager
        if manager is None or not manager.history_scanned(gid):
            return
        authors = []
        for aid in {author_id(m) for m in messages} - named:
            cursor = manager.get_last_ts(gid, aid)
            newer = [
                m
                for m in messages
                if cursor is None or (m.get("published_at") or "") > cursor
            ]
            if self._has_rows_to_save(newer, aid):
                authors.append(aid)
        if authors:
            # An unsaved drop loses nothing: it stays in the state in memory, and
            # the named members' new cursors reach the disk only with that state.
            self._drop_scan_mark(gid, authors)

    async def _sync_room(
        self,
        session,
        gid: int,
        group_tasks: list,
        media_queue: list,
        name_hints: dict,
        scan_sem: asyncio.Semaphore,
        pbar,
        rate_limited: Optional[asyncio.Event] = None,
        partial: Optional[list] = None,
        named_only: bool = False,
        read: Optional[RoomRead] = None,
    ) -> bool:
        """Phase 2 for one room, with the run's 429 circuit breaker.

        Runs ``_sync_room_body``. When any call in it raises
        ``RateLimitedError``, ``rate_limited`` is set (``sync_rate_limited``
        is logged once per run) and the error is re-raised.

        Args:
            rate_limited: Per-run flag shared by all rooms; a private one when
                omitted. Once set, rooms that have not started their timeline
                fetch are deferred.
            partial: Receives ``gid`` (possibly more than once) when the room is
                synced but not complete: an author's messages could not be saved,
                ``room_archive_complete`` was false for the rows read (with
                ``named_only``: those of the named members), or a scan ran without
                its extra authors (``extra_room_members`` failed) or could not be
                marked as done.
            named_only: See ``_sync_room_body``.
            read: See ``_sync_room_body``.

        Returns:
            True when the room was deferred (nothing fetched or synced, no
            cursor moved, not marked scanned), False when it was synced, in full
            or in part (see ``partial``).
        """
        if rate_limited is None:
            rate_limited = asyncio.Event()
        try:
            return await self._sync_room_body(
                session,
                gid,
                group_tasks,
                media_queue,
                name_hints,
                scan_sem,
                pbar,
                rate_limited,
                partial,
                named_only,
                read,
            )
        except RateLimitedError as e:
            self._trip_rate_limit(rate_limited, gid, e)
            raise

    def _trip_rate_limit(
        self, rate_limited: asyncio.Event, gid: int, error: RateLimitedError
    ) -> None:
        """Set the per-run 429 flag, and ``met_rate_limit`` for the closing lines.

        Logs ``sync_rate_limited`` the first time.
        """
        self.met_rate_limit = True
        if not rate_limited.is_set():
            rate_limited.set()
            logger.warning(
                "sync_rate_limited", group_id=gid, retry_after=error.retry_after
            )

    async def _sync_room_body(
        self,
        session,
        gid: int,
        group_tasks: list,
        media_queue: list,
        name_hints: dict,
        scan_sem: asyncio.Semaphore,
        pbar,
        rate_limited: asyncio.Event,
        partial: Optional[list] = None,
        named_only: bool = False,
        read: Optional[RoomRead] = None,
    ) -> bool:
        """Phase 2 for one room: fetch its timeline once, then sync every author.

        The window is the one of ``_plan_room_read``. A paced read runs under
        ``scan_sem`` with ``page_delay=0``: the pacing comes from
        ``Client.timeline_min_interval``, set by ``_sync_rooms``. Any other read
        starts at once. Every author is synced with ``ignore_cursor=True``: all her
        rows in the window are merged, also those older than her cursor (one that
        became visible late), and her cursor never moves back.

        If ``rate_limited`` is set before the timeline fetch starts (checked
        again after acquiring ``scan_sem``), the room is deferred: it logs
        ``room_sync_deferred`` and returns True without fetching or syncing.
        Rooms past their fetch finish normally.

        Authors missing from the room's member list (earlier lineups, official
        rooms, member 0 for posts without ``member_id``) come from
        ``extra_room_members`` and are synced before the listed members, whose
        cursors decide where the next window starts. When any author's rows could
        not be saved (``member_messages_not_saved``), the room's scan mark is
        dropped before the next author is synced, so the next run without ``-m``
        reads the whole room, and the other authors go on. If that drop could not
        be saved, the listed members not synced yet are left out
        (``room_listed_members_not_synced``) and their cursors stay. The mark is
        dropped too when anything stops the listed members' turn after a cursor
        moved and before all of them were reached; the exception goes on unchanged.

        ``room_archive_complete`` then tells whether every row read (with
        ``named_only``: every row of the named members) is in the archive. A room
        being scanned is marked scanned only when it is; any other one logs
        ``room_archive_incomplete`` when it is not.

        Args:
            session: The shared aiohttp session.
            gid: Room (group) id.
            group_tasks: ``{"group", "member"}`` tasks for this room.
            media_queue: Collects media downloads for Phase 3.
            name_hints: Member id to member dict, for naming extra authors.
            scan_sem: Limits paced reads to one room at a time.
            pbar: Progress bar; its total grows by the number of extra authors.
            rate_limited: Per-run 429 flag, see ``_sync_room``.
            partial: See ``_sync_room``.
            named_only: Sync only the members in ``group_tasks`` (``-m``): no other
                author is added, the room is never marked scanned, and only these
                members' cursors decide the window. New rows of other authors drop
                its scan mark (``_note_unnamed_rows``).
            read: The room's ``_plan_room_read``; made here when omitted.

        Returns:
            True when the room was deferred, False when it was synced, in full or
            in part (see ``partial``).

        Raises:
            RateLimitedError: The API answered 429; the room is not synced.
            AuthError: Session expired or refresh failed; never swallowed here.
            ApiError: ``extra_room_members`` failed for an already-scanned room.
                Nothing is synced for the room, so cursors do not skip the
                extra authors' messages. For a room being scanned the error is
                logged and only the listed members are synced.
        """
        manager = self.manager
        if manager is None:
            raise RuntimeError("SyncManager is not initialised")

        scan = not named_only and not manager.history_scanned(gid)
        queued_at = time.monotonic()
        waited_s = 0.0
        started = queued_at

        def deferred() -> bool:
            logger.info(
                "room_sync_deferred",
                group_id=gid,
                reason="rate_limited",
                scan=scan,
            )
            return True

        if rate_limited.is_set():
            return deferred()
        if read is None:
            read = await self._plan_room_read(gid, group_tasks, named_only)
        since_ts = read.since_ts
        if read.paced:
            logger.info(
                "room_scan_started" if scan else "room_paced_read_started",
                group_id=gid,
                since_ts=since_ts,
            )
            async with scan_sem:
                if rate_limited.is_set():  # tripped while queued behind a paced read
                    return deferred()
                # Time queued behind other rooms' reads is not scan time.
                started = time.monotonic()
                waited_s = started - queued_at
                all_messages = await manager.client.get_messages(
                    session, gid, since_ts=since_ts, page_delay=0
                )
        else:
            all_messages = await manager.client.get_messages(
                session, gid, since_ts=since_ts
            )

        group = group_tasks[0]["group"]
        api_members = [t["member"] for t in group_tasks]
        try:
            # Without named_only, everyone who wrote in the room is synced.
            extra = (
                []
                if named_only
                else await manager.extra_room_members(
                    session, group, api_members, all_messages, name_hints
                )
            )
        except AuthError:
            raise
        except ApiError as e:
            if isinstance(e, RateLimitedError):
                self._trip_rate_limit(rate_limited, gid, e)
            action = "continue" if scan else "fail_room"
            logger.warning(
                "extra_room_members_failed",
                group_id=gid,
                error_type=type(e).__name__,
                scanned=not scan,
                action=action,
            )
            if not scan:
                # Syncing only the listed members would advance their cursors
                # past the extra authors' messages, which are never re-fetched.
                # Fail the room; the next run retries the same window.
                raise
            # Scanning: keep syncing the listed members. The scan flag stays
            # unset because the archive is incomplete without the other authors.
            extra = []
            if partial is not None:
                partial.append(gid)
        if extra:
            logger.info(
                "room_extra_members_found",
                group_id=gid,
                member_ids=[m["id"] for m in extra],
                count=len(extra),
            )
            pbar.total += len(extra)
            pbar.refresh()

        if named_only:
            self._note_unnamed_rows(gid, {m["id"] for m in api_members}, all_messages)

        async def sync_author(member: dict) -> bool:
            """Sync one author from the rows read; False when hers were not saved."""

            async def on_progress(date_str, count):
                pbar.set_postfix_str(f"Latest: {member['name']} ({count})")

            count = await manager.sync_member(
                session,
                group,
                member,
                media_queue,
                progress_callback=on_progress,
                prefetched_messages=all_messages,
                ignore_cursor=True,
            )
            pbar.update(1)
            if count != 0 or not self._has_rows_to_save(all_messages, member["id"]):
                return True
            logger.warning(
                "member_messages_not_saved", group_id=gid, member_id=member["id"]
            )
            if partial is not None:
                partial.append(gid)
            return False

        # The extra authors first: the listed members' cursors decide where the next
        # window starts, so they must not move past rows of an extra author that are
        # neither saved nor due to be read again.
        read_again = True
        for member in extra:
            if not await sync_author(member):
                read_again = self._drop_scan_mark(gid, [member["id"]]) and read_again
        # A listed member's unsaved rows need the same: her own cursor stays, but it
        # counts for nothing once she leaves the member list.
        left = list(api_members)
        cursors = {m["id"]: manager.get_last_ts(gid, m["id"]) for m in left}
        try:
            while left and read_again:
                member = left[0]
                saved = await sync_author(member)
                del left[0]
                if not saved:
                    read_again = self._drop_scan_mark(gid, [member["id"]])
        except BaseException:
            # Stopped on the way (Ctrl+C, a refused sign-in): the same goes for a
            # member who was not reached, as soon as another one's cursor has moved.
            moved = {i for i in cursors if manager.get_last_ts(gid, i) != cursors[i]}
            waiting = [m["id"] for m in left if m["id"] not in moved]
            if moved and waiting:
                self._drop_scan_mark(gid, waiting)
            raise
        if left:
            logger.warning(
                "room_listed_members_not_synced",
                group_id=gid,
                members=len(left),
                reason="scan_mark_not_dropped",
            )
            pbar.update(len(left))
            return False

        if not scan:
            expected = all_messages
            if named_only:  # the other authors' rows were left out on purpose
                named = {m["id"] for m in api_members}
                expected = [m for m in all_messages if author_id(m) in named]
            if not await manager.room_archive_complete(group, expected):
                logger.warning("room_archive_incomplete", group_id=gid)
                if partial is not None:
                    partial.append(gid)
            logger.info(
                "room_sync_finished",
                group_id=gid,
                since_ts=since_ts,
                fetched=len(all_messages),
                members=len(api_members) + len(extra),
                extras=len(extra),
            )
            return False
        marked = await manager.room_archive_complete(group, all_messages)
        if marked:
            saved = manager.mark_history_scanned(gid)
            if saved is False:
                logger.warning("room_scan_mark_failed", group_id=gid)
                marked = False
                if partial is not None:
                    partial.append(gid)
        else:
            logger.warning("room_scan_incomplete", group_id=gid)
            if partial is not None:
                partial.append(gid)
        logger.info(
            "room_scan_finished",
            group_id=gid,
            fetched=len(all_messages),
            extras=len(extra),
            elapsed_s=round(time.monotonic() - started, 1),
            waited_s=round(waited_s, 1),
            marked=bool(marked),
        )
        return False

    async def _sync_rooms(
        self, session, tasks: list, media_queue: list, named_only: bool = False
    ) -> list:
        """Phase 2 for every room, at most 5 rooms at a time.

        Every room runs to the end even when another fails, so no writer is
        left running while the session closes. Each failed room is logged
        (``room_sync_failed``: group id and error type only) and skipped; the
        other rooms' results are kept for Phase 3.

        How each room is read (``_plan_room_read``) is decided before the first
        request. When any read is paced, or could not be decided yet, the paced
        rooms are read one at a time, the person is told that it takes a while
        (``run_paced_read``), and the client spaces the timeline requests of all
        rooms (``timeline_min_interval = SCAN_TIMELINE_INTERVAL``, logged as
        ``sync_timeline_pacing``) until it is reset to 0.0, however the run ends.
        A ``RateLimitedError`` (HTTP 429) in any room trips a per-run circuit
        breaker: rooms that have not started their timeline fetch are deferred
        (``room_sync_deferred``), keep their cursors and scan state, and are
        retried by the next run. ``sync_rate_limit_summary`` lists them at the end.

        Args:
            session: The shared aiohttp session.
            tasks: ``{"group", "member"}`` tasks, one per member to sync.
            media_queue: Collects media downloads for Phase 3.
            named_only: Sync only the members in ``tasks``, see ``_sync_room_body``.

        Returns:
            Sorted ids of the rooms not fully synced: failed, deferred, or synced
            but incomplete (see ``partial`` of ``_sync_room``).

        Raises:
            AuthError: A room hit an auth error (raised after all rooms end).
            Exception: The first room error, when every room failed.
        """
        tasks_by_group: dict[int, list] = defaultdict(list)
        for t in tasks:
            tasks_by_group[t["group"]["id"]].append(t)

        manager = self.manager
        if manager is None:
            raise RuntimeError("SyncManager is not initialised")
        rate_limited = asyncio.Event()
        deferred_gids: list[int] = []
        partial_gids: list[int] = []

        sem = asyncio.Semaphore(5)
        # Paced reads are slow and rate-limited: one room at a time.
        scan_sem = asyncio.Semaphore(1)
        # Names for authors that are not in their room's current lineup.
        name_hints = {t["member"]["id"]: t["member"] for t in tasks}

        plans = await asyncio.gather(
            *[
                self._plan_room_read(gid, gt, named_only)
                for gid, gt in tasks_by_group.items()
            ],
            return_exceptions=True,
        )
        # A room whose plan failed is planned again in its own turn, where an error
        # fails that room only. That read may be a paced one, so it counts as such.
        reads = {
            gid: plan
            for gid, plan in zip(tasks_by_group, plans)
            if isinstance(plan, RoomRead)
        }
        paced_rooms = sum(
            1 for plan in plans if not isinstance(plan, RoomRead) or plan.paced
        )
        if paced_rooms:
            logger.info(get_string("run_paced_read"))

        pbar = tqdm(
            total=len(tasks),
            desc=get_string("run_tqdm_fetching"),
            unit="member",
        )

        async def sync_group(gid, group_tasks):
            async with sem:
                if await self._sync_room(
                    session,
                    gid,
                    group_tasks,
                    media_queue,
                    name_hints,
                    scan_sem,
                    pbar,
                    rate_limited,
                    partial_gids,
                    named_only,
                    reads.get(gid),
                ):
                    deferred_gids.append(gid)

        try:
            if paced_rooms:
                manager.client.timeline_min_interval = SCAN_TIMELINE_INTERVAL
                logger.info(
                    "sync_timeline_pacing",
                    paced_rooms=paced_rooms,
                    interval=SCAN_TIMELINE_INTERVAL,
                )
            results = await asyncio.gather(
                *[sync_group(gid, gt) for gid, gt in tasks_by_group.items()],
                return_exceptions=True,
            )
        finally:
            pbar.close()
            if paced_rooms:
                manager.client.timeline_min_interval = 0.0
        if deferred_gids:
            logger.warning(
                "sync_rate_limit_summary",
                deferred=len(deferred_gids),
                group_ids=sorted(deferred_gids),
            )

        errors = []
        failed_gids = []
        for gid, result in zip(tasks_by_group, results):
            if isinstance(result, BaseException):
                if not isinstance(result, Exception):
                    raise result  # e.g. CancelledError: never swallow
                logger.warning(
                    "room_sync_failed",
                    group_id=gid,
                    error_type=type(result).__name__,
                )
                errors.append(result)
                failed_gids.append(gid)
        for error in errors:
            if isinstance(error, AuthError):
                raise error
        if errors and len(errors) == len(results):
            raise errors[0]
        if errors:
            logger.warning(
                "rooms_sync_partial_failure",
                failed=len(errors),
                group_ids=failed_gids,
                total=len(results),
            )
        return sorted({*failed_gids, *deferred_gids, *partial_gids})

    def _make_client(self, config: dict, token_data: dict, tokens) -> Client:
        """Build the client for a stored sign-in.

        The app id and the user agent are always the SDK's own, not those the
        browser showed at sign-in.

        Args:
            config: The per-service settings (``load_config``); only ``auth_dir``
                is read.
            token_data: The stored session, as ``load_session`` returns it.
            tokens: The ``TokenManager`` holding that session. The client writes
                every renewed token to it, with the current cookies, at once.
        """
        # The silent renewal through the browser uses the installed Chrome, which
        # the sign-in needs too (the SDK then tries Edge). Without this the SDK
        # downloads a browser into its own folder: in the one-file binary, a folder
        # that is deleted at exit. A value the person has set is kept.
        os.environ.setdefault("PYSAKA_BROWSER_CHANNEL", "chrome")
        client = Client(
            group=self.group,
            access_token=token_data.get("access_token"),
            refresh_token=token_data.get("refresh_token"),
            cookies=token_data.get("cookies"),
            auth_dir=config.get("auth_dir"),
        )
        # Not use_token_storage=True: that opens the store again and, when this
        # fails, goes on without saving.
        client.token_manager = tokens
        return client

    async def _sign_in(self, tokens) -> Optional[dict]:
        """Run the sign-in step and return the session it stored.

        Returns None, after saying so, when the sign-in did not finish. A session
        stored earlier is never returned in its place.
        """
        if await self.setup_wizard():
            token_data = tokens.load_session(self.group.value)
            if token_data and token_data.get("access_token"):
                return token_data
        logger.error(get_string("run_setup_fail"), service=self.group.value)
        return None

    async def _connect(self, session, tokens, config: dict, token_data: dict) -> bool:
        """Set ``self.client`` to a client whose sign-in the service accepts.

        Renews the stored sign-in. When the service refuses it, opens the sign-in
        step and checks the new one. When the service cannot be asked, or nobody can
        answer the question before the sign-in step, that step stays closed.

        Returns:
            False, after saying why, when the backup cannot go on.
        """
        service = self.group.value
        self.client = self._make_client(config, token_data, tokens)
        try:
            try:
                await self.client.refresh_access_token(session)
                return True
            except AuthError as e:
                logger.info(
                    "stored_sign_in_refused",
                    service=service,
                    error_type=type(e).__name__,
                )
                if isinstance(e, SessionExpiredError):
                    self.show_session_expired()
                else:
                    logger.warning(get_string("run_auth_expired"))

            new_token_data = await self._sign_in(tokens)
            if new_token_data is None:
                return False
            self.client = self._make_client(self.load_config(), new_token_data, tokens)
            try:
                await self.client.get_groups(session)
            except AuthError as e:
                logger.error(
                    get_string("run_auth_fail_post_setup"),
                    service=service,
                    error_type=type(e).__name__,
                )
                return False
            logger.info(get_string("run_auth_verified"))
            return True
        except EOFError:  # nobody can answer the question about the ended session
            logger.error(get_string("input_closed"), service=service)
            return False
        except ApiError as e:
            logger.error(
                get_string("run_service_unavailable"),
                service=service,
                error_type=type(e).__name__,
                status=e.status_code,
            )
            return False

    async def run(
        self,
        group_ids=None,
        member_ids=None,
        include_offline=False,
        mode="message",
        blog_members_cache=None,
    ):
        """Back up messages or blogs.

        Returns:
            False when the backup could not start, failed or left something
            out, or when no room or member matches ``group_ids`` and
            ``member_ids``; True when it is complete; None when neither was given
            and there are no rooms to back up.

        Raises:
            SettingsError: The settings cannot be read or saved.
        """
        if mode == "blog":
            return await self.run_blog_backup(
                member_ids, members_cache=blog_members_cache
            )

        from pysaka.credentials import TokenManager

        # 1. LOAD CONFIG & TOKENS
        self.met_rate_limit = False
        config = self.load_config()

        try:
            tm = TokenManager()
            token_data = tm.load_session(self.group.value)
        except Exception as e:
            self._report_keyring_error(e)
            return False

        if not token_data or not token_data.get("access_token"):
            logger.info(get_string("run_no_config"))
            token_data = await self._sign_in(tm)
            if token_data is None:
                return False
            config = self.load_config()

        logger.info(get_string("run_init"))
        try:
            import aiohttp

            # Increased limit for parallel fetching
            connector = aiohttp.TCPConnector(limit=30)
            async with aiohttp.ClientSession(connector=connector) as session:
                if not await self._connect(session, tm, config, token_data):
                    return False

                # Initialize SyncManager
                service_dir = self._service_dir()
                self.manager = SyncManager(self.client, service_dir)
                state_file = service_dir.absolute() / "sync_state.json"
                state_problem = self.manager.sync_state_problem
                if state_problem in ("unreadable", "corrupt"):
                    logger.warning("sync_state_not_loaded", problem=state_problem)

                # 2. Discovery
                target_groups = []
                # Always fetch groups to get proper names for folder creation
                all_groups = await self.client.get_groups(
                    session, include_inactive=True
                )
                asked = bool(group_ids or member_ids)
                unknown_ids: list[int] = []  # asked for, but not in the account
                if group_ids:
                    # Find specified groups from fetched list to get proper names
                    target_groups = [g for g in all_groups if g["id"] in group_ids]
                    # Without a name, a room folder could be renamed to its id.
                    found_ids = {g["id"] for g in target_groups}
                    unknown_ids = sorted(set(group_ids) - found_ids)
                    if unknown_ids:
                        logger.warning(
                            "requested_rooms_not_found", group_ids=unknown_ids
                        )
                else:
                    # Use normal filtering for "scan all" mode
                    target_groups = await self.client.get_groups(
                        session, include_inactive=include_offline
                    )

                # The service answers 404 for a closed room's members and timeline.
                closed = [g for g in target_groups if g.get("state") == "closed"]
                if closed:
                    logger.info(
                        "closed_rooms_skipped",
                        group_ids=sorted(g["id"] for g in closed),
                        asked_for=bool(group_ids),
                    )
                    target_groups = [g for g in target_groups if g not in closed]
                # Left out of the backup only when they were asked for by id.
                closed_rooms = closed if group_ids else []

                if not target_groups and not asked:
                    logger.warning(get_string("run_no_groups"))
                    return

                logger.info(get_string("run_phase_1").strip())
                tasks = []

                # Fetch members for all groups in parallel
                # A refused room is left out; the others go on.
                refused_rooms = {}  # room id -> error

                async def fetch_group_members(group):
                    try:
                        members = await self.client.get_members(session, group["id"])
                    except ApiError as e:
                        if isinstance(e, RateLimitedError):
                            self.met_rate_limit = True
                        logger.warning(
                            "group_members_failed",
                            group_id=group["id"],
                            error_type=type(e).__name__,
                            status=e.status_code,
                        )
                        refused_rooms[group["id"]] = e
                        members = []
                    return group, members

                group_results = await asyncio.gather(
                    *[fetch_group_members(g) for g in target_groups]
                )
                if (
                    refused_rooms
                    and len(refused_rooms) == len(target_groups)
                    and not (closed_rooms or unknown_ids)
                ):
                    raise next(iter(refused_rooms.values()))  # nothing to back up

                target_str_ids = (
                    set(str(mid) for mid in member_ids) if member_ids else None
                )
                # Rooms whose member list came back empty (the SDK returns an empty
                # list for a 404 too), so nothing of them is read.
                rooms_no_members: list[int] = []
                for group, members in group_results:
                    if not members and group["id"] not in refused_rooms:
                        logger.warning("room_without_members", group_id=group["id"])
                        rooms_no_members.append(group["id"])
                    if target_str_ids:
                        members = [m for m in members if str(m["id"]) in target_str_ids]
                    for m in members:
                        tasks.append({"group": group, "member": m})
                # The closing lines name these rooms, whatever was asked for.
                unread_rooms = bool(closed_rooms or refused_rooms or rooms_no_members)

                unknown_members: list[str] = []  # asked for, but in no room read
                if target_str_ids:
                    unmatched = target_str_ids - {str(t["member"]["id"]) for t in tasks}
                    if unmatched:
                        logger.warning(
                            "requested_members_not_found", member_ids=sorted(unmatched)
                        )
                        # She may be in one of the unread rooms, which the closing
                        # lines name instead.
                        if not unread_rooms:
                            unknown_members = sorted(unmatched, key=int)
                # With an unread room the closing lines say why.
                if asked and not tasks and not unread_rooms:
                    logger.error(get_string("run_nothing_matched"))
                    return False

                logger.info(
                    get_string("run_found_timelines").format(len(tasks)).strip()
                )

                # Setup Output
                service_dir.mkdir(parents=True, exist_ok=True)

                # Phase 2: Metadata (Group-Level Timeline Fetch)
                # Fetch timeline once per group, distribute to all members
                logger.info(get_string("run_phase_2"))
                media_queue = []

                left_gids = await self._sync_rooms(
                    session, tasks, media_queue, named_only=bool(member_ids)
                )

                # Phase 3: Media
                failed_files = 0

                def count_failed(ok):
                    nonlocal failed_files
                    if not ok:
                        failed_files += 1

                if media_queue:
                    logger.info(
                        get_string("run_phase_3").format(len(media_queue)).strip()
                    )
                    chunk_size = 50
                    with tqdm(total=len(media_queue), unit="file") as pbar:
                        for i in range(0, len(media_queue), chunk_size):
                            chunk = media_queue[i : i + chunk_size]

                            await self.manager.process_media_queue(
                                session,
                                chunk,
                                item_callback=count_failed,
                            )
                            pbar.update(len(chunk))

                # Files the SDK stopped asking for, mostly in earlier runs. A lasting
                # state, not a failure: a file given up in this run is already counted
                # in failed_files.
                gone = await asyncio.to_thread(self.manager.given_up_media)

                names = {g["id"]: g.get("name", str(g["id"])) for g in target_groups}
                left = {*refused_rooms, *left_gids}
                complete = not self._log_left_out(
                    rooms=[names[gid] for gid in sorted(left)],
                    no_members=[names[gid] for gid in sorted(rooms_no_members)],
                    closed=[g.get("name") or str(g["id"]) for g in closed_rooms],
                    not_found=[str(gid) for gid in unknown_ids],
                    members_not_found=unknown_members,
                    failed_files=failed_files,
                    unread_state=state_file if state_problem == "unreadable" else None,
                    rate_limited=self.met_rate_limit,
                )
                if complete:
                    logger.info(get_string("run_done").strip())
                if gone:
                    logger.info(
                        get_string("run_files_given_up").format(len(gone), state_file)
                    )
                if state_problem == "corrupt":
                    logger.info(get_string("run_state_restarted").format(state_file))
                logger.info(get_string("run_output").format(self.output_dir.absolute()))
                return complete

        except SettingsError:  # its text is the line to show
            raise
        except Exception as e:
            shown, fields = _describe_error(e)
            if isinstance(e, RateLimitedError):
                self.met_rate_limit = True
                logger.debug("run_ended_by_rate_limit", **fields)
            else:
                logger.error(get_string("run_error").format(shown), **fields)
            if self.met_rate_limit:
                logger.warning(get_string("run_rate_limited"))
            logger.debug("run_error_places", places=_error_places(e))
            return False


def get_parser():
    parser = argparse.ArgumentParser(
        prog="saka-cli", description=get_string("help_desc")
    )
    # Updated order: nogizaka, sakurazaka, hinatazaka
    parser.add_argument(
        "-s",
        "--service",
        type=str,
        choices=["nogizaka46", "sakurazaka46", "hinatazaka46"],
        help=get_string("help_service"),
    )
    parser.add_argument("-o", "--output", type=str, help=get_string("help_output"))
    parser.add_argument(
        "-i", "--interactive", action="store_true", help=get_string("help_interactive")
    )
    parser.add_argument(
        "--include-offline", action="store_true", help=get_string("help_offline")
    )
    # "extend": a repeated option adds to the IDs given before it.
    parser.add_argument(
        "-g",
        "--group",
        type=_id_list_argument,
        action="extend",
        help=get_string("help_group"),
    )
    parser.add_argument(
        "-m",
        "--members",
        type=_id_list_argument,
        action="extend",
        nargs="*",
        help=get_string("help_members"),
    )
    parser.add_argument(
        "--cleanup", action="store_true", help=get_string("help_cleanup")
    )
    parser.add_argument(
        "--lang",
        type=str,
        choices=["en", "ja", "zh-TW", "zh-CN", "yue"],
        help=get_string("help_lang"),
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help=get_string("help_verbose")
    )
    parser.add_argument("--blog", action="store_true", help=get_string("help_blog"))
    return parser


def peek_language_from_argv() -> Optional[str]:
    """Manual peek at argv to set language before argparse runs."""
    try:
        if "--lang" in sys.argv:
            idx = sys.argv.index("--lang")
            if idx + 1 < len(sys.argv):
                return sys.argv[idx + 1]
    except Exception:
        pass
    return None


def main():
    # 0. EARLY LANGUAGE DETECTION

    # A. Flag Peek
    lang = peek_language_from_argv()

    # B. Global CLI Preferences
    if not lang:
        try:
            prefs = load_cli_prefs()
            lang = prefs.get("lang")
        except Exception:
            pass

    # C. System Detect
    if not lang:
        lang = detect_system_language()

    # Apply Language
    set_language(lang)
    # logger is None here, so we skip debug log or use print if strictly needed,
    # but detection details are minor.

    # 1. Parse Args (Now with localized help)
    parser = get_parser()

    # Auto-enable interactive mode if no arguments provided (Double-Click behavior)
    if len(sys.argv) == 1:
        sys.argv.append("--interactive")

    args = parser.parse_args()

    # Re-apply strict args.lang if it was parsed
    if args.lang:
        set_language(args.lang)

    # Setup Logging
    setup_logging(verbose=args.verbose)

    # Refresh logger after setup to ensure it picks up the new configuration (including timestamp format)
    global logger
    logger = structlog.get_logger()

    logger.debug(f"Language pre-initialized to: {lang}")

    # Initialize Defaults
    service_str = args.service
    output_dir = args.output
    include_offline = args.include_offline
    mode = "blog" if args.blog else "message"

    # The parser has checked the IDs and left them as typed; each -m value is a
    # list of its own.
    group_ids = list(dict.fromkeys(int(g_id) for g_id in args.group or []))
    member_ids = [m_id for value in args.members or [] for m_id in value]
    # A blog member ID is ASCII digits, as the official sites write it.
    if args.blog:
        for m_id in member_ids:
            if not m_id.isascii():
                parser.error(
                    "argument -m/--members: "
                    + get_string("arg_bad_ids").format(repr(m_id))
                )

    try:
        exit_code = _start(
            args,
            service_str=service_str,
            output_dir=output_dir,
            include_offline=include_offline,
            mode=mode,
            group_ids=group_ids,
            member_ids=member_ids,
        )
    except KeyboardInterrupt:
        logger.warning(get_string("run_interrupted"))
        exit_code = None
    except EOFError:  # from input()
        logger.error(get_string("input_closed"))
        exit_code = 1
    except SettingsError as e:
        logger.error(str(e), reason=e.reason, error_type=type(e.__cause__).__name__)
        exit_code = 1
    except Exception as e:
        shown, fields = _describe_error(e)
        logger.critical(get_string("run_fatal").format(shown), **fields)
        logger.debug("run_fatal_places", places=_error_places(e))
        exit_code = 1

    if args.interactive and sys.platform == "win32":
        # Keeps the window open to read. Everything is done, so the exit code stays.
        try:
            input(get_string("interactive_exit"))
        except (EOFError, KeyboardInterrupt) as e:
            logger.debug("exit_pause_ended", error_type=type(e).__name__)
    return exit_code


def _start(
    args, *, service_str, output_dir, include_offline, mode, group_ids, member_ids
) -> Optional[int]:
    """Run the wizard where it is needed, then the backup or the cleanup.

    Returns:
        The exit code: 1 when something failed or was left out, else None.

    Raises:
        KeyboardInterrupt: Ctrl+C, at a question or anywhere else.
        EOFError: A question cannot be asked, because the input is closed.
        SettingsError: The settings cannot be read or saved.
    """
    blog_members_cache = None
    _refuse_unasked_file_keyring()

    # Interactive Mode overrides
    # Enable if explicitly requested OR implicitly if no service specified (and not cleanup)
    if args.interactive or (not args.service and not args.cleanup):
        # The wizard's answer decides, also when it is "all".
        if group_ids or member_ids:
            logger.warning(get_string("wizard_ignores_ids"))
            group_ids, member_ids = [], []

        cli_dummy = SakaCLI()  # Temp instance to run wizard
        wizard_config = cli_dummy.run_interactive_wizard(
            force_lang=bool(args.lang),
            service=service_str,
            output_dir=output_dir,
            include_offline=include_offline,
        )

        if wizard_config.get("_failed"):  # already reported; nothing to run
            return 1

        service_str = wizard_config.get("service", service_str)
        output_dir = wizard_config.get("output_dir", output_dir)
        include_offline = wizard_config.get("include_offline", include_offline)
        mode = wizard_config.get("mode", mode)

        # Interactive wizard returns single group_id, convert to list
        wizard_group = wizard_config.get("group_id")
        if wizard_group:
            group_ids = [wizard_group]

        # Members from wizard
        # For 'blog', these are Member IDs.
        # For 'message', these are Group/Subscription IDs.
        w_members = wizard_config.get("members")
        if w_members:
            if mode == "blog":
                member_ids = w_members
            else:
                group_ids = w_members

        # Blog members cache from wizard (avoids duplicate fetch)
        blog_members_cache = wizard_config.get("_blog_members_cache")

    # Message member IDs are numbers. A blog member ID stays as typed: it goes
    # into the request and selects the folder, and may start with a zero.
    if mode != "blog":
        member_ids = [int(m_id) for m_id in member_ids]
    member_ids = list(dict.fromkeys(member_ids))

    # Defaults
    if not output_dir:
        output_dir = DEFAULT_OUTPUT
    if not service_str:
        service_str = "nogizaka46"  # Default is now Nogizaka46

    cli = SakaCLI(output_dir=output_dir, group=Group(service_str))

    if args.cleanup:
        with _ctrl_c_stops_at_once():
            cleaned = asyncio.run(cli.cleanup_wizard())
        return 1 if cleaned is False else None  # False: something stayed

    # Check ToS before proceeding to ANY operation that accesses the service
    if not cli.check_tos():
        return 1  # nothing was backed up

    complete = asyncio.run(
        cli.run(
            group_ids=group_ids if group_ids else None,
            member_ids=member_ids if member_ids else None,
            include_offline=include_offline,
            mode=mode,
            blog_members_cache=blog_members_cache,
        )
    )
    return 1 if complete is False else None


if __name__ == "__main__":
    sys.exit(main())
