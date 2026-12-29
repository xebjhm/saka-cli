"""The suite must reach neither the developer's own files nor the network.

See conftest.py.

Every test here asks for a conftest fixture, so without the isolation it errors
before it runs any code.
"""

import os
import socket
from unittest.mock import patch

import pytest
from pysaka import Group, get_user_data_dir

from saka_cli.cli import SakaCLI, get_cli_prefs_file


def test_data_folder_is_inside_the_temporary_home(isolated_home):
    cli = SakaCLI(group=Group.NOGIZAKA46)

    assert get_user_data_dir().is_relative_to(isolated_home)
    assert cli.config_file.is_relative_to(isolated_home)
    assert get_cli_prefs_file().is_relative_to(isolated_home)


@pytest.mark.asyncio
async def test_cleanup_removes_only_the_temporary_config(isolated_home):
    cli = SakaCLI(group=Group.HINATAZAKA46)
    assert cli.config_file.is_relative_to(isolated_home)
    cli.save_config({"tos_agreed": True, "note": "テスト 🌸"})

    with patch("builtins.input", return_value="y"), patch("builtins.print"):
        await cli.cleanup_wizard()

    assert not cli.config_file.exists()


def test_guard_refuses_and_records_access_to_the_real_folder(guard_real_user_data):
    from conftest import REAL_DATA_DIRS, RealUserDataAccess

    # Read-only and absent: harmless even if the guard were broken.
    missing = os.path.join(REAL_DATA_DIRS[0], "存在しない-guard-probe.json")

    with pytest.raises(RealUserDataAccess):
        open(missing, encoding="utf-8")

    assert len(guard_real_user_data) == 1
    guard_real_user_data.clear()  # expected here, so do not fail this test


@pytest.mark.parametrize("run", [1, 2])
def test_browser_channel_of_one_test_does_not_reach_the_next(run):
    assert "PYSAKA_BROWSER_CHANNEL" not in os.environ

    SakaCLI(group=Group.NOGIZAKA46)._make_client({}, {}, None)

    assert os.environ["PYSAKA_BROWSER_CHANNEL"] == "chrome"


@pytest.mark.parametrize("host", ["192.0.2.1", "2001:db8::1", "service.invalid"])
def test_guard_refuses_and_records_a_connection_to_another_computer(
    guard_network, host
):
    from conftest import NetworkAccess

    # Reserved addresses and a reserved name: harmless even if the guard were broken.
    with pytest.raises(NetworkAccess):
        socket.create_connection((host, 443), timeout=0.1)

    assert len(guard_network) == 1
    guard_network.clear()  # expected here, so do not fail this test


def test_guard_refuses_a_connection_without_a_name_lookup(guard_network):
    from conftest import NetworkAccess

    with socket.socket() as probe, pytest.raises(NetworkAccess):
        probe.settimeout(0.1)
        probe.connect(("192.0.2.1", 443))

    assert guard_network == ["socket.connect: 192.0.2.1"]
    guard_network.clear()  # expected here, so do not fail this test


def test_guard_allows_this_computer(guard_network):
    with socket.create_server(("127.0.0.1", 0)) as server:
        socket.create_connection(server.getsockname(), timeout=5).close()

    assert guard_network == []
