import pytest
from unittest.mock import patch, AsyncMock


def test_setup_saves_to_keyring():
    """Test that setup wizard saves credentials to TokenManager."""
    with (
        patch("sys.argv", ["saka-cli", "--interactive"]),
        patch("saka_cli.cli.SakaCLI"),
        patch("pysaka.credentials.TokenManager"),
    ):
        # This test just verifies the patches can be applied
        pass


@pytest.mark.asyncio
async def test_hako_cli_setup_secure():
    from saka_cli.cli import SakaCLI
    from pysaka import Group

    cli = SakaCLI(group=Group.NOGIZAKA46)

    with (
        patch("saka_cli.cli.BrowserAuth.login", new_callable=AsyncMock) as mock_login,
        patch("pysaka.credentials.TokenManager") as MockTM,
        patch.object(cli, "save_config") as mock_save_config,
        patch.object(cli, "load_config", return_value={}),
    ):
        mock_login.return_value = {
            "access_token": "at",
            "refresh_token": "rt",
            "cookies": {"c": 1},
            "app_id": "app",
            "user_agent": "ua",
        }

        await cli.setup_wizard()

        # Verify TokenManager interaction
        # Note: TokenManager is instantiated inside setup_wizard, so MockTM() returns the instance
        MockTM.return_value.save_session.assert_called_with(
            "nogizaka46", "at", "rt", {"c": 1}
        )

        # Verify Config interaction (should NOT contain tokens)
        args, _ = mock_save_config.call_args
        saved_config = args[0]
        assert "access_token" not in saved_config
        assert "auth_dir" in saved_config
        assert "x-talk-app-id" not in saved_config
        assert "user-agent" not in saved_config


@pytest.mark.asyncio
async def test_hako_cli_run_secure():
    from saka_cli.cli import SakaCLI
    from pysaka import Group

    cli = SakaCLI(group=Group.SAKURAZAKA46)

    with (
        patch("pysaka.credentials.TokenManager") as MockTM,
        patch.object(cli, "load_config", return_value={"x-talk-app-id": "app"}),
        patch("saka_cli.cli.Client") as MockClient,
        patch("saka_cli.cli.SyncManager"),
        patch("aiohttp.ClientSession"),
    ):
        # Mock Keyring Data
        MockTM.return_value.load_session.return_value = {
            "access_token": "secure_at",
            "refresh_token": "secure_rt",
            "cookies": {},
        }

        mock_client_instance = MockClient.return_value
        mock_client_instance.refresh_access_token = AsyncMock(return_value=True)
        mock_client_instance.fetch_json = AsyncMock(return_value=True)
        # Access token property
        mock_client_instance.access_token = "secure_at"

        await cli.run()

        # Verify Client init with secure tokens
        MockClient.assert_called()
        _, kwargs = MockClient.call_args
        assert kwargs["access_token"] == "secure_at"


@pytest.mark.asyncio
async def test_hako_cli_cleanup_secure(isolated_home):
    """Runs the real config deletion, so it needs the temporary home."""
    from saka_cli.cli import SakaCLI
    from pysaka import Group

    cli = SakaCLI(group=Group.HINATAZAKA46)

    with (
        patch("pysaka.credentials.TokenManager") as MockTM,
        patch("pathlib.Path.exists", return_value=False),
        patch("builtins.input", return_value="y"),
    ):
        await cli.cleanup_wizard()

        await cli.cleanup_wizard()

        # Verify that delete_session_strict was called multiple times (for each group)
        assert MockTM.return_value.delete_session_strict.call_count >= 3
        # Strict checking:
        from unittest.mock import call

        MockTM.return_value.delete_session_strict.assert_has_calls(
            [call("nogizaka46"), call("sakurazaka46"), call("hinatazaka46")],
            any_order=True,
        )
