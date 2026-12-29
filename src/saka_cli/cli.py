import asyncio
import html
import argparse
import time
import json
import re
import traceback
import sys
import structlog
from collections import defaultdict
from pathlib import Path
from typing import Callable, Optional
from tqdm import tqdm
from datetime import datetime, timezone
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

from saka_cli.logging_setup import setup_logging
from saka_cli.strings import get_string, set_language, get_language

# Logger created at import as a lazy structlog proxy (safe before configuration);
# main() rebinds it after setup_logging() so it picks up the final config.
logger = structlog.get_logger()

# Minimum seconds between two timeline request starts while a run contains a
# history scan (20/min, the level the live app has run at without any 429).
SCAN_TIMELINE_INTERVAL = 3.0


def detect_system_language():
    """Detect system language in a cross-platform way."""
    lang_code = "en"
    try:
        # Priority 1: Environment Variables (Standard override)
        import os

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
    return get_user_data_dir() / CLI_PREFS_FILE


def load_cli_prefs() -> dict:
    """Load global CLI preferences."""
    prefs_file = get_cli_prefs_file()
    if prefs_file.exists():
        with open(prefs_file, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_cli_prefs(prefs: dict) -> None:
    """Save global CLI preferences."""
    prefs_file = get_cli_prefs_file()
    with open(prefs_file, "w", encoding="utf-8") as f:
        json.dump(prefs, f, indent=2)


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


def _old_data_dir() -> Path:
    """The settings folder of version 0.1.1. Looking it up does not create it."""
    import platform

    system = platform.system()
    if system == "Windows":
        return Path.home() / "AppData" / "Roaming" / OLD_STORE_NAME
    if system == "Darwin":
        return Path.home() / "Library" / "Application Support" / OLD_STORE_NAME
    return Path.home() / ".local" / "share" / OLD_STORE_NAME


def _remove_old_signins() -> tuple[int, bool]:
    """Delete the sign-ins version 0.1.1 stored, one entry per service.

    They are in the system keyring or, where that did not work, in the plaintext
    store of ``keyrings.alt``; both are looked at.

    Returns:
        How many entries were removed, and whether one may still be stored.
    """
    import keyring
    from keyring.errors import NoKeyringError

    stores = [keyring.get_keyring]
    try:
        from keyrings.alt.file import PlaintextKeyring

        stores.append(PlaintextKeyring)
    except ImportError:
        logger.debug("cleanup_no_plaintext_store")

    removed, left = 0, False
    for open_store in stores:
        for service in OLD_SERVICES:
            try:
                store = open_store()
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


def _remove_signins() -> tuple[int, bool]:
    """Delete the stored sign-in of every service (SakaDesk uses the same ones).

    Returns:
        How many were removed, and whether one may still be stored.
    """
    from keyring.errors import NoKeyringError
    from pysaka.credentials import NoSecureKeyringError, TokenManager

    try:
        try:
            tokens = TokenManager()
        except NoSecureKeyringError as e:
            if not isinstance(e.__cause__, NoKeyringError):
                raise  # there is a keyring, and it cannot be asked
            # No system keyring: a sign-in can only be in the plaintext store.
            tokens = TokenManager(allow_plaintext_fallback=True)
    except Exception as e:
        logger.warning(
            "cleanup_item_failed", kind="signin", error_type=type(e).__name__
        )
        return 0, True

    removed, left = 0, False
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
        self.config_file = get_user_data_dir() / f"config_{group.value}.json"
        self.client: Optional[Client] = None
        self.manager = None

    def load_config(self) -> dict:
        if self.config_file.exists():
            with open(self.config_file, "r", encoding="utf-8") as f:
                return json.load(f)
        return {}

    def save_config(self, config: dict):
        with open(self.config_file, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)

    def show_session_expired(self):
        """
        Display a user-friendly session expired message.
        Similar to the official app: clean, clear, and actionable.
        Uses a simple format that works reliably across all terminals.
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
        input(get_string("session_expired_prompt"))

    def check_tos(self) -> bool:
        """
        Check if user agreed to ToS. If not, prompt and block.
        Returns True if agreed, False if declined.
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
        try:
            choice = input(get_string("tos_prompt")).strip().lower()
        except EOFError:
            # Handle non-interactive environments that didn't pre-agree
            choice = "n"

        if choice == "y":
            config["tos_agreed"] = True
            self.save_config(config)
            return True
        else:
            print(get_string("tos_declined"))
            return False

    def run_interactive_wizard(self, force_lang=False):
        """
        Interactive wizard to gather configuration from the user.
        Returns a dictionary with configuration keys.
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
        print(get_string("interactive_service"), end="")
        service_choice = input().strip()
        if service_choice == "2":
            config["service"] = "sakurazaka46"
        elif service_choice == "3":
            config["service"] = "hinatazaka46"
        else:
            config["service"] = "nogizaka46"

        # [Fix] Check ToS immediately after service selection (before proceeding)
        # We need to check the config for the SELECTED service, not the default one.
        temp_group = Group(config["service"])
        temp_cli = SakaCLI(group=temp_group)
        if not temp_cli.check_tos():
            sys.exit(1)  # Declined: nothing is backed up

        # 1. Output Directory
        user_out = input(get_string("interactive_out").format(DEFAULT_OUTPUT)).strip()
        config["output_dir"] = user_out if user_out else DEFAULT_OUTPUT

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

            sel = input(get_string("blog_id_prompt")).strip()
            if sel:
                try:
                    config["members"] = [int(x) for x in sel.replace(",", " ").split()]
                except ValueError:
                    logger.warning("Invalid IDs, selecting all.")
                    config["members"] = []
            else:
                config["members"] = []

            # Cache members to avoid duplicate fetch in run_blog_backup
            config["_blog_members_cache"] = members

            print(get_string("interactive_end"))
            return config

        # 2. Offline Members
        user_off = input(get_string("interactive_offline")).strip().lower()
        config["include_offline"] = user_off == "y"

        # 3. Fetch and display subscribed members
        print(get_string("msg_fetching_members"))
        msg_cli = SakaCLI(group=Group(config["service"]))
        try:
            try:
                members = asyncio.run(
                    msg_cli.fetch_msg_members(config["include_offline"])
                )
            except AuthError:  # a new sign-in overwrites the stored one
                print(get_string("session_expired_prompt"))
                try:
                    # Reuse the robust setup wizard for login (handles Chrome install, config, etc.)
                    asyncio.run(msg_cli.setup_wizard())

                    # Re-initialize client to pick up the newly saved credentials from storage
                    # This ensures we have a clean state with the fresh token/cookies
                    msg_cli = SakaCLI(group=Group(config["service"]))
                except Exception as e:
                    logger.error(
                        get_string("run_sign_in_failed"), error_type=type(e).__name__
                    )
                    config["_failed"] = True
                    print(get_string("interactive_end"))
                    return config

                # Retry fetching members
                members = asyncio.run(
                    msg_cli.fetch_msg_members(config["include_offline"])
                )
        except (ApiError, AuthError) as e:
            # A sign-in problem does not go away by waiting.
            key = (
                "run_sign_in_failed"
                if isinstance(e, AuthError)
                else "run_groups_unavailable"
            )
            logger.error(get_string(key), error_type=type(e).__name__)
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

        sel = input(get_string("msg_id_prompt")).strip()
        if sel:
            try:
                config["members"] = [int(x) for x in sel.replace(",", " ").split()]
            except ValueError:
                logger.warning("Invalid member IDs, selecting all.")
                config["members"] = []
        else:
            config["members"] = []

        print(get_string("interactive_end"))
        return config

    async def cleanup_wizard(self):
        """Ask, then remove the sign-ins and settings of this and the 0.1.1 tool.

        The output folder is not touched.

        Returns:
            None when the person declined, False when something could not be
            removed (and was named), True otherwise.
        """
        import platform

        is_linux = platform.system() == "Linux"

        # UI Header (Print is fine/required for Wizard interactions)
        print(get_string("cleanup_title"))
        print(get_string("cleanup_warn"))
        if is_linux:
            print(get_string("cleanup_linux_chrome"))

        confirm = input(get_string("cleanup_confirm"))
        if confirm.lower() != "y":
            logger.info(get_string("cleanup_aborted"))
            return None

        logger.info(get_string("cleanup_removing"))
        left: list[str] = []  # String keys of the kinds that may still be there

        # Sign-ins. Version 0.1.1's first: opening pysaka's store can switch the
        # keyring in use to the plaintext one.
        old_signins, old_signin_left = _remove_old_signins()
        signins, signin_left = _remove_signins()
        if old_signins + signins:
            logger.info(
                get_string("cleanup_removed_signins").format(old_signins + signins)
            )
        if old_signin_left or signin_left:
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

        # Linux-only: Offer to remove Chrome
        if is_linux:
            logger.info(get_string("cleanup_linux_chrome_cmd"))
        return not left

    async def setup_wizard(self):
        import platform

        is_linux = platform.system() == "Linux"

        # Format title with capitalized group name (e.g., "Hinatazaka46")
        title_str = get_string("setup_title").format(self.group.value.capitalize())
        print(title_str)  # UI Header
        logger.info(get_string("setup_browser"))

        # Use platform-specific user data directory for browser session
        auth_dir = get_auth_dir()
        logger.info(get_string("setup_auth_dir").format(auth_dir))

        # Use Chrome (requires Chrome to be installed)
        try:
            creds = await BrowserAuth.login(
                self.group,
                headless=False,
                user_data_dir=str(auth_dir),
                channel="chrome",
            )
        except Exception as e:
            if "Executable doesn't exist" in str(e) or "chrome" in str(e).lower():
                # Linux: Auto-install Chrome
                if is_linux:
                    logger.warning(get_string("setup_chrome_not_found"))
                    logger.info(get_string("setup_install_chrome"))
                    try:
                        import subprocess
                        import sys

                        result = subprocess.run(
                            [sys.executable, "-m", "playwright", "install", "chrome"],
                            capture_output=False,
                        )
                        if result.returncode != 0:
                            raise Exception(
                                f"playwright install failed with code {result.returncode}"
                            )
                        logger.info(get_string("setup_chrome_success"))
                        creds = await BrowserAuth.login(
                            self.group,
                            headless=False,
                            user_data_dir=str(auth_dir),
                            channel="chrome",
                        )
                    except Exception as install_error:
                        logger.error(
                            get_string("setup_chrome_fail").format(install_error)
                        )
                        logger.error(get_string("setup_manual_linux"))
                        return
                else:
                    # Windows: Prompt user to install manually
                    logger.warning(get_string("setup_chrome_not_found"))
                    logger.error(get_string("setup_manual_other"))
                    return
            else:
                raise e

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
                logger.error(get_string("error_secure_storage").format(e))
                logger.error(get_string("error_keyring_required"))
                return

            # SAVE NON-SENSITIVE CONFIG (per-group settings)
            config = self.load_config()
            config["auth_dir"] = str(auth_dir)
            config["x-talk-app-id"] = creds.get("x-talk-app-id")
            config["user-agent"] = creds.get("user-agent")
            config["updated_at"] = datetime.now(timezone.utc).isoformat()
            self.save_config(config)

            logger.info(get_string("setup_login_success"))
        else:
            logger.error(get_string("setup_login_fail"))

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

    async def fetch_msg_members(self, include_offline: bool = False) -> list[dict]:
        """
        Fetch subscribed message members from the API.
        Requires valid authentication.

        Returns:
            List of group dicts with 'id' and 'name' (member info).

        Raises:
            ApiError: The service refused or failed the group list.
            AuthError: The stored sign-in no longer works.
        """
        import aiohttp
        from pysaka.credentials import TokenManager

        config = self.load_config()
        if not config.get("tos_agreed"):
            return []

        try:
            token_data = TokenManager().load_session(self.group.value)
            if not token_data:
                return []

            self.client = Client(
                self.group,
                access_token=token_data.get("access_token"),
                refresh_token=token_data.get("refresh_token"),
                cookies=token_data.get("cookies"),
            )

            async with aiohttp.ClientSession() as session:
                if self.client is None:
                    logger.error("Client not initialized. Please run setup first.")
                    return []
                groups = await self.client.get_groups(
                    session, include_inactive=include_offline
                )
                # Extract member info: id, name, and subscription state
                members = []
                for g in groups:
                    members.append(
                        {
                            "id": g.get("id"),
                            "name": g.get("name", f"Member_{g.get('id')}"),
                            "state": g.get("subscription", {}).get("state"),
                        }
                    )
                return members
        except (ApiError, AuthError):
            raise  # not "no members": the caller says what happened
        except Exception as e:
            if logger:
                logger.warning(f"Failed to fetch members: {e}")
            return []

    async def run_blog_backup(self, member_ids=None, members_cache=None):
        """Run blog backup for selected members with parallel downloads.

        Args:
            member_ids: List of member IDs to backup. If None, backup all members.
            members_cache: Pre-fetched member dict from interactive wizard to avoid duplicate fetch.

        Returns:
            False when something was left out (the member list, part of a
            member's blog or a post could not be read, or a post could not be
            saved), True otherwise. A post removed from the site is reported but
            does not count.
        """
        import aiohttp
        from pysaka.blog import get_scraper
        from pysaka.client import GROUP_CONFIG

        display_name = GROUP_CONFIG[self.group].get("display_name", self.group.value)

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

            scan_sem = asyncio.Semaphore(20)  # 20 concurrent member scans

            async def scan_member(m_id: str, m_name: str, pbar):
                """Scan a single member's blogs and collect entries."""
                async with scan_sem:
                    member_entries = []
                    post_count = 0
                    skipped: list[SkippedPost] = []
                    try:
                        async for entry in scraper.get_blogs(m_id, skipped=skipped):
                            member_entries.append((entry, m_id, m_name))
                            post_count += 1
                    except BlogListError as e:
                        # Keep what was read; the other members go on.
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

            if not all_tasks:
                if self._log_left_out(blogs=incomplete, posts=sum(unread_posts)):
                    return False
                if not gone_posts:  # otherwise there were posts, reported above
                    logger.warning(get_string("blog_no_blogs"))
                return True

            logger.info(get_string("blog_downloading"))
            logger.info(get_string("blog_found_posts").format(len(all_tasks)))

            # Phase 2: Parallel download with Semaphore
            dl_sem = asyncio.Semaphore(20)  # 20 concurrent downloads

            unsaved: list[str] = []  # Ids of the posts that could not be saved

            async def download_task(task_data, pbar):
                entry, m_id, m_name = task_data
                async with dl_sem:
                    try:
                        await self._save_blog_html(
                            session, entry, m_id, m_name, display_name, scraper
                        )
                    except Exception as e:  # cancellation is not an Exception
                        # One bad post must not end the others' download.
                        unsaved.append(entry.id)
                        logger.warning(
                            "blog_post_save_failed",
                            post_id=entry.id,
                            error_type=type(e).__name__,
                        )
                    pbar.update(1)

            with tqdm(
                total=len(all_tasks),
                desc=get_string("blog_tqdm_downloading"),
                unit="post",
            ) as dl_pbar:
                await asyncio.gather(*[download_task(t, dl_pbar) for t in all_tasks])

            return not self._log_left_out(
                blogs=incomplete, posts=sum(unread_posts), unsaved=len(unsaved)
            )

    @staticmethod
    def _log_left_out(rooms=(), blogs=(), posts=0, failed_files=0, unsaved=0) -> bool:
        """Print the closing summary of what this run left out.

        Returns:
            True when something was left out (and printed), False otherwise.
        """
        if not (rooms or blogs or posts or failed_files or unsaved):
            return False
        logger.warning(get_string("run_done_partial"))
        if rooms:
            logger.warning(get_string("run_left_rooms").format(", ".join(rooms)))
        if blogs:
            logger.warning(get_string("run_left_blogs").format(", ".join(blogs)))
        if posts:
            logger.warning(get_string("run_left_posts").format(posts))
        if unsaved:
            logger.warning(get_string("run_left_unsaved").format(unsaved))
        if failed_files:
            logger.warning(get_string("run_left_files_failed").format(failed_files))
        return True

    async def _save_blog_html(
        self,
        session,
        entry,
        member_id: str,
        member_name: str,
        display_name: str,
        scraper,
    ) -> Path:
        """
        Save a blog entry as HTML with downloaded images.
        For CLI users who want human-readable offline viewing.

        ``scraper`` is the SDK scraper the post was read with; it makes the
        addresses in the post absolute.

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

        base_dir = self.output_dir / display_name / "blogs" / safe_name / dir_name
        base_dir.mkdir(parents=True, exist_ok=True)

        # Download Images & rewrite URLs
        img_dir = base_dir / "images"
        saved: dict[str, str] = {}  # Picture URL -> path inside the post folder

        if entry.images:
            img_dir.mkdir(exist_ok=True)

            for idx, img_url in enumerate(entry.images):
                ext = img_url.split(".")[-1]
                if "?" in ext:
                    ext = ext.split("?")[0]
                img_name = f"img_{idx}.{ext}"
                img_path = img_dir / img_name

                try:
                    async with session.get(img_url) as resp:
                        if resp.status == 200:
                            data = await resp.read()
                            async with aiofiles.open(img_path, "wb") as f:
                                await f.write(data)
                            saved[img_url] = f"./images/{img_name}"
                        else:
                            logger.warning(
                                "blog_picture_not_saved",
                                post_id=entry.id,
                                status=resp.status,
                            )
                except Exception as e:  # the type only: the text can hold a path
                    logger.warning(
                        "blog_picture_not_saved",
                        post_id=entry.id,
                        error_type=type(e).__name__,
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

    async def _save_blog_json(
        self, session, entry, member_id: str, member_name: str, display_name: str
    ) -> Path:
        """
        Save a blog entry as structured JSON for GUI app (SakaDesk).
        Optimized for programmatic access, search indexing, and vector DB.

        Returns:
            Path to the saved directory.
        """
        import aiofiles
        from bs4 import BeautifulSoup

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

        base_dir = self.output_dir / display_name / "blogs" / safe_name / dir_name
        base_dir.mkdir(parents=True, exist_ok=True)

        # Download Images & build resources list
        content = entry.content
        images_data = []
        img_dir = base_dir / "images"

        if entry.images:
            img_dir.mkdir(exist_ok=True)

            for idx, img_url in enumerate(entry.images):
                ext = img_url.split(".")[-1]
                if "?" in ext:
                    ext = ext.split("?")[0]
                img_name = f"img_{idx}.{ext}"
                img_path = img_dir / img_name
                local_path = f"./images/{img_name}"

                try:
                    async with session.get(img_url) as resp:
                        if resp.status == 200:
                            data = await resp.read()
                            async with aiofiles.open(img_path, "wb") as f:
                                await f.write(data)
                            content = content.replace(img_url, local_path)
                            images_data.append(
                                {
                                    "original_url": img_url,
                                    "local_path": local_path,
                                    "caption": "",
                                }
                            )
                except Exception as e:
                    if logger:
                        logger.warning(f"Failed to download image {img_url}: {e}")

        # Extract plain text for search/vector DB
        soup = BeautifulSoup(content, "html.parser")
        plain_text = soup.get_text(separator="\n").strip()

        # Structured JSON Schema
        blog_data = {
            "meta": {
                "id": entry.id,
                "member_id": member_id,
                "member_name": member_name,
                "title": entry.title,
                "published_at": (
                    entry.published_at.isoformat() if entry.published_at else None
                ),
                "url": entry.url,
                "tags": [],
            },
            "content": {"html_raw": content, "plain_text": plain_text},
            "resources": {"images": images_data},
        }

        async with aiofiles.open(base_dir / "blog.json", "w", encoding="utf-8") as f:
            await f.write(json.dumps(blog_data, ensure_ascii=False, indent=2))

        return base_dir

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
    ) -> bool:
        """Phase 2 for one room, with the run's 429 circuit breaker.

        Runs ``_sync_room_body``. When any call in it raises
        ``RateLimitedError``, ``rate_limited`` is set (``sync_rate_limited``
        is logged once per run) and the error is re-raised.

        Args:
            rate_limited: Per-run flag shared by all rooms; a private one when
                omitted. Once set, rooms that have not started their timeline
                fetch are deferred.
            partial: Receives ``gid`` when a scanned room is synced but not
                complete: without its extra authors (``extra_room_members``
                failed), or ``room_archive_complete`` is false.

        Returns:
            True when the room was deferred (nothing fetched or synced, no
            cursor moved, not marked scanned), False when it was synced.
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
            )
        except RateLimitedError as e:
            self._trip_rate_limit(rate_limited, gid, e)
            raise

    @staticmethod
    def _trip_rate_limit(
        rate_limited: asyncio.Event, gid: int, error: RateLimitedError
    ) -> None:
        """Set the per-run 429 flag; log ``sync_rate_limited`` the first time."""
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
    ) -> bool:
        """Phase 2 for one room: fetch its timeline once, then sync every author.

        A room whose history has not been scanned yet (``history_scanned``) is
        read from the start (``since_id=None``, ``page_delay=0``: pacing comes
        from ``Client.timeline_min_interval``, set by ``_sync_rooms``) under
        ``scan_sem``, and each member is synced with ``ignore_cursor=True``.
        Other rooms are read incrementally from the oldest member cursor.

        If ``rate_limited`` is set before the timeline fetch starts (checked
        again after acquiring ``scan_sem``), the room is deferred: it logs
        ``room_sync_deferred`` and returns True without fetching or syncing.
        Rooms past their fetch finish normally.

        Authors missing from the room's member list (earlier lineups, official
        rooms, member 0 for posts without ``member_id``) come from
        ``extra_room_members`` and are synced after the listed members. The
        room is marked scanned only once ``room_archive_complete`` is true.

        Args:
            session: The shared aiohttp session.
            gid: Room (group) id.
            group_tasks: ``{"group", "member"}`` tasks for this room.
            media_queue: Collects media downloads for Phase 3.
            name_hints: Member id to member dict, for naming extra authors.
            scan_sem: Limits full-history scans to one room at a time.
            pbar: Progress bar; its total grows by the number of extra authors.
            rate_limited: Per-run 429 flag, see ``_sync_room``.
            partial: See ``_sync_room``.

        Returns:
            True when the room was deferred, False when it was synced.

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

        scan = not manager.history_scanned(gid)
        queued_at = time.monotonic()
        min_since_id = None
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
        if scan:
            logger.info("room_scan_started", group_id=gid)
            async with scan_sem:
                if rate_limited.is_set():  # tripped while queued behind a scan
                    return deferred()
                # Time queued behind other rooms' scans is not scan time.
                started = time.monotonic()
                waited_s = started - queued_at
                all_messages = await manager.client.get_messages(
                    session, gid, since_id=None, page_delay=0
                )
        else:
            # Find minimum last_id across all members in this group
            since_ids = [
                manager.get_last_id(gid, t["member"]["id"]) for t in group_tasks
            ]
            min_since_id = None if any(s is None for s in since_ids) else min(since_ids)
            all_messages = await manager.client.get_messages(
                session, gid, since_id=min_since_id
            )

        group = group_tasks[0]["group"]
        api_members = [t["member"] for t in group_tasks]
        try:
            extra = await manager.extra_room_members(
                session, group, api_members, all_messages, name_hints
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

        # Process each member using pre-fetched data
        for member in api_members + extra:

            async def on_progress(date_str, count, name=member["name"]):
                pbar.set_postfix_str(f"Latest: {name} ({count})")

            await manager.sync_member(
                session,
                group,
                member,
                media_queue,
                progress_callback=on_progress,
                prefetched_messages=all_messages,
                ignore_cursor=scan,
            )
            pbar.update(1)

        if not scan:
            logger.info(
                "room_sync_finished",
                group_id=gid,
                since_id=min_since_id,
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

    async def _sync_rooms(self, session, tasks: list, media_queue: list) -> list:
        """Phase 2 for every room, at most 5 rooms at a time.

        Every room runs to the end even when another fails, so no writer is
        left running while the session closes. Each failed room is logged
        (``room_sync_failed``: group id and error type only) and skipped; the
        other rooms' results are kept for Phase 3.

        While any room still needs its history scanned, the client paces
        timeline requests (``timeline_min_interval = SCAN_TIMELINE_INTERVAL``,
        logged as ``sync_timeline_pacing``) and resets it to 0.0 however the
        run ends. A ``RateLimitedError`` (HTTP 429) in any room trips a
        per-run circuit breaker: rooms that have not started their timeline
        fetch are deferred (``room_sync_deferred``), keep their cursors and
        scan state, and are retried by the next run. ``sync_rate_limit_summary``
        lists them at the end.

        Args:
            session: The shared aiohttp session.
            tasks: ``{"group", "member"}`` tasks, one per listed member.
            media_queue: Collects media downloads for Phase 3.

        Returns:
            Sorted ids of the rooms not fully synced: failed, deferred, or
            scanned but incomplete.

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
        # Full-history scans are slow and rate-limited: one room at a time.
        scan_sem = asyncio.Semaphore(1)
        # Names for authors that are not in their room's current lineup.
        name_hints = {t["member"]["id"]: t["member"] for t in tasks}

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
                ):
                    deferred_gids.append(gid)

        scan_rooms = sum(
            1 for gid in tasks_by_group if not manager.history_scanned(gid)
        )
        paced = scan_rooms > 0
        try:
            if paced:
                manager.client.timeline_min_interval = SCAN_TIMELINE_INTERVAL
                logger.info(
                    "sync_timeline_pacing",
                    scan_rooms=scan_rooms,
                    interval=SCAN_TIMELINE_INTERVAL,
                )
            results = await asyncio.gather(
                *[sync_group(gid, gt) for gid, gt in tasks_by_group.items()],
                return_exceptions=True,
            )
        finally:
            pbar.close()
            if paced:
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
            out; True when it is complete; None when there were no groups.
        """
        if mode == "blog":
            return await self.run_blog_backup(
                member_ids, members_cache=blog_members_cache
            )

        from pysaka.credentials import TokenManager

        # 1. LOAD CONFIG & TOKENS
        config = self.load_config()

        try:
            tm = TokenManager()
            token_data = tm.load_session(self.group.value)
        except Exception as e:
            logger.error(get_string("error_secure_storage").format(e))
            logger.error(get_string("error_keyring_required"))
            return False

        if not token_data or not token_data.get("access_token"):
            logger.info(get_string("run_no_config"))
            await self.setup_wizard()
            # Reload
            config = self.load_config()
            token_data = tm.load_session(self.group.value)
            if not token_data or not token_data.get("access_token"):
                logger.error(get_string("run_setup_fail"))
                return False

        logger.info(get_string("run_init"))
        try:
            import aiohttp

            # Increased limit for parallel fetching
            connector = aiohttp.TCPConnector(limit=30)
            async with aiohttp.ClientSession(connector=connector) as session:
                self.client = Client(
                    group=self.group,
                    access_token=token_data.get("access_token"),
                    refresh_token=token_data.get("refresh_token"),
                    cookies=token_data.get("cookies"),
                    app_id=config.get("x-talk-app-id"),
                    user_agent=config.get("user-agent"),
                    auth_dir=config.get("auth_dir"),
                )

                # Check auth (may raise SessionExpiredError)
                try:
                    auth_ok = await self.client.refresh_access_token(session)
                except SessionExpiredError:
                    # Session invalidated - show clean message and prompt re-login
                    self.show_session_expired()
                    await self.setup_wizard()
                    # Reload config and re-init client
                    config = self.load_config()
                    token_data = tm.load_session(self.group.value)

                    if not token_data or not token_data.get("access_token"):
                        logger.error(get_string("run_setup_fail"))
                        return False

                    self.client = Client(
                        group=self.group,
                        access_token=token_data.get("access_token"),
                        refresh_token=token_data.get("refresh_token"),
                        cookies=token_data.get("cookies"),
                        app_id=config.get("x-talk-app-id"),
                        user_agent=config.get("user-agent"),
                        auth_dir=config.get("auth_dir"),
                    )
                    auth_ok = True  # Fresh login, should be valid

                if not auth_ok:
                    if not await self.client.fetch_json(
                        session, "/groups", {"organization_id": 1}
                    ):
                        logger.warning(get_string("run_auth_expired"))
                        await self.setup_wizard()
                        # Reload config and re-init client
                        config = self.load_config()
                        token_data = tm.load_session(self.group.value)

                        if not token_data or not token_data.get("access_token"):
                            logger.error(get_string("run_setup_fail"))
                            return False

                        self.client = Client(
                            group=self.group,
                            access_token=token_data.get("access_token"),
                            refresh_token=token_data.get("refresh_token"),
                            cookies=token_data.get("cookies"),
                            app_id=config.get("x-talk-app-id"),
                            user_agent=config.get("user-agent"),
                            auth_dir=config.get("auth_dir"),
                        )

                        # Just verify connectivity, don't force refresh immediately
                        if not await self.client.fetch_json(
                            session, "/groups", {"organization_id": 1}
                        ):
                            logger.error(get_string("run_auth_fail_post_setup"))
                            return False
                        else:
                            logger.info(get_string("run_auth_verified"))

                # Check if token changed during refresh and save it
                if self.client.access_token != token_data.get("access_token"):
                    tm.save_session(
                        self.group.value,
                        self.client.access_token,
                        self.client.refresh_token,
                        self.client.cookies,
                    )
                    logger.debug("Tokens refreshed and saved to secure storage.")

                # Initialize SyncManager
                self.manager = SyncManager(self.client, self.output_dir)

                # 2. Discovery
                target_groups = []
                # Always fetch groups to get proper names for folder creation
                all_groups = await self.client.get_groups(
                    session, include_inactive=True
                )
                if group_ids:
                    # Find specified groups from fetched list to get proper names
                    target_groups = [g for g in all_groups if g["id"] in group_ids]
                    # Fallback for groups not in subscription list
                    found_ids = {g["id"] for g in target_groups}
                    for gid in group_ids:
                        if gid not in found_ids:
                            target_groups.append({"id": gid, "name": str(gid)})
                else:
                    # Use normal filtering for "scan all" mode
                    target_groups = await self.client.get_groups(
                        session, include_inactive=include_offline
                    )

                if not target_groups:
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
                if len(refused_rooms) == len(target_groups):
                    raise next(iter(refused_rooms.values()))  # nothing to back up

                target_str_ids = (
                    set(str(mid) for mid in member_ids) if member_ids else None
                )
                for group, members in group_results:
                    if not members:
                        continue
                    if target_str_ids:
                        members = [m for m in members if str(m["id"]) in target_str_ids]
                    for m in members:
                        tasks.append({"group": group, "member": m})

                logger.info(
                    get_string("run_found_timelines").format(len(tasks)).strip()
                )

                # Setup Output
                self.output_dir.mkdir(parents=True, exist_ok=True)

                # Phase 2: Metadata (Group-Level Timeline Fetch)
                # Fetch timeline once per group, distribute to all members
                logger.info(get_string("run_phase_2"))
                media_queue = []

                left_gids = await self._sync_rooms(session, tasks, media_queue)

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
                                concurrency=5,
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
                    failed_files=failed_files,
                )
                if complete:
                    logger.info(get_string("run_done").strip())
                if gone:
                    logger.info(
                        get_string("run_files_given_up").format(
                            len(gone), self.output_dir.absolute() / "sync_state.json"
                        )
                    )
                logger.info(get_string("run_output").format(self.output_dir.absolute()))
                return complete

        except Exception as e:
            logger.error(get_string("run_error").format(e))
            logger.debug(traceback.format_exc())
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

    exit_code = None

    # Interactive Mode overrides
    # Enable if explicitly requested OR implicitly if no service specified (and not cleanup)
    if args.interactive or (not args.service and not args.cleanup):
        cli_dummy = SakaCLI()  # Temp instance to run wizard
        wizard_config = cli_dummy.run_interactive_wizard(force_lang=bool(args.lang))

        if wizard_config.get("_failed"):  # already reported; nothing to run
            if args.interactive and sys.platform == "win32":
                input(get_string("interactive_exit"))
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
    else:
        blog_members_cache = None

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

    target_group = Group(service_str)

    cli = SakaCLI(output_dir=output_dir, group=target_group)

    if args.cleanup:
        if asyncio.run(cli.cleanup_wizard()) is False:
            return 1  # something could not be removed
        return

    # Check ToS before proceeding to ANY operation that accesses the service
    if not cli.check_tos():
        return 1  # nothing was backed up

    try:
        complete = asyncio.run(
            cli.run(
                group_ids=group_ids if group_ids else None,
                member_ids=member_ids if member_ids else None,
                include_offline=include_offline,
                mode=mode,
                blog_members_cache=blog_members_cache,
            )
        )
        if complete is False:
            exit_code = 1
    except KeyboardInterrupt:
        logger.warning(get_string("run_interrupted"))
    except Exception as e:
        logger.critical(get_string("run_fatal").format(e))
        logger.debug(traceback.format_exc())
        exit_code = 1

    if args.interactive and sys.platform == "win32":
        input(get_string("interactive_exit"))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
