# saka-cli Developer Guide

This guide is for contributors and developers who want to build, test, or modify saka-cli from source.

## Prerequisites
- Python 3.11 or later for developing and building (`build.spec` and the build scripts read `pyproject.toml`
  with `tomllib`; CI tests on 3.11 and 3.12). The package itself declares `requires-python >=3.9`.
- `uv` (Python package manager)

## Installation (Source)

`pyproject.toml` points `pysaka` at a checkout next to this one (`../pysaka`, editable), so that both can be
changed together.

```bash
# Clone both repositories side by side
git clone https://github.com/xebjhm/pysaka.git
git clone https://github.com/xebjhm/saka-cli.git
cd saka-cli

# Install dependencies and sync the environment
uv sync

# Verify the installation
uv run saka-cli --help
```

Without a `pysaka` checkout, take the published SDK from PyPI instead, as CI does:

```bash
uv sync --no-sources
uv run --no-sources saka-cli --help
```

## Development Cycle

### 1. Running Locally
Use `uv run` to execute the CLI within the managed environment:
```bash
uv run saka-cli --interactive
```
There is no `__main__` module, so `python -m saka_cli` does not work; use the `saka-cli` command.

### 2. Running Tests
We use `pytest` for unit and integration testing:
```bash
uv run pytest
```
The tests run in a temporary home folder with an in-memory keyring. A test that reaches for the real data
folders fails.

### 3. Local Build Testing (Shift-Left)
Test PyInstaller builds locally before pushing to CI:

**Build the executable**:
```bash
uv run python scripts/build_local.py
```
The file is written to `dist/saka-cli-<version>-<platform>` (for example `dist/saka-cli-0.2.0-linux`, or
`dist/saka-cli-0.2.0-windows.exe`), the name `build.spec` produces.

**Smoke test**:
```bash
uv run python scripts/verify_build.py --skip-build
# Or test directly:
./dist/saka-cli-0.2.0-linux --help
```

**Windows Helper**:
Run `scripts/build_windows.bat` (works from Explorer, CMD, or WSL path).

### 4. Linting & Formatting
We enforce code style using `ruff`, and type-check with `mypy`:
```bash
uv run ruff check .
uv run ruff format .
uv run mypy src/
```

## Environment variables

- `PYSAKA_ALLOW_PLAINTEXT_KEYRING=1`: lets the SDK keep the sign-in in a plain file when the computer has no
  keyring. Without it the tool stops and says so.
- `PYSAKA_BROWSER_CHANNEL`: the browser the SDK uses for the silent renewal of a sign-in. The tool sets it to
  `chrome` unless it is already set. It does not change the browser of the sign-in window, which is always Chrome.

## Releases

Pushing a tag `v*` runs `.github/workflows/build_cli.yml`: it builds the Linux and Windows files with the
published `pysaka` (`uv sync --no-sources`), runs `--help` on each, and attaches them to the GitHub release.
Running the workflow by hand builds without publishing.

## Contributing
See [CONTRIBUTING.md](../CONTRIBUTING.md).
- **Versioning**: Semantic Versioning.
- **Code Style**: Ruff.
- **Commits**: Conventional Commits.
