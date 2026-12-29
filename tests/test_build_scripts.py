"""The local build scripts look for the file that build.spec produces."""

import importlib.util
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).parent.parent

pytest.importorskip("tomllib")  # Python 3.11, which building needs as well


def _build_local():
    spec = importlib.util.spec_from_file_location(
        "build_local", ROOT / "scripts" / "build_local.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("system", "expected"),
    [("Linux", "saka-cli-9.8.7-linux"), ("Windows", "saka-cli-9.8.7-windows.exe")],
)
def test_the_expected_executable_carries_version_and_platform(
    tmp_path, system, expected
):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nversion = "9.8.7"\n', encoding="utf-8"
    )
    # build.spec names the file this way; PyInstaller adds ".exe" on Windows.
    spec = (ROOT / "build.spec").read_text(encoding="utf-8")
    assert "BINARY_NAME = f'saka-cli-{VERSION}-{PLATFORM}'" in spec

    with patch("platform.system", return_value=system):
        path = _build_local().get_exe_path(tmp_path)

    assert path == tmp_path / "dist" / expected
