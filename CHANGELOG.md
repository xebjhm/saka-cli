# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed
- **The exit code now tells you when a backup is not complete.** It is 1 when
  something was refused or failed in this run, or when the backup could not
  start (no keyring, a sign-in that did not finish, terms not accepted), and
  the closing lines say what was left out. A blog picture that could not be
  downloaded is not counted, and a run stopped with Ctrl+C still exits 0.
- **A run that left something out no longer ends with "Done!".** It ends with
  "Finished, but some things were left out:" and a list: rooms, files, blogs
  and posts. Files that earlier runs gave up on are shown for information and
  do not change the exit code.
- Needs the `pysaka` release after 0.4.10 (`pysaka.blog.BlogListError`,
  `SkippedPost`, `get_blogs(..., skipped=)` and
  `SyncManager.given_up_media()`); the lower bound in `pyproject.toml` rises
  with that release.

### Added
- Rate-limit protection for the first full-history read: while any room still
  needs its scan, `SakaCLI._sync_rooms` sets `Client.timeline_min_interval` to
  3.0 s (reset afterwards) and scans use `page_delay=0`. An HTTP 429
  (`RateLimitedError`) now stops the run from starting more timeline fetches:
  the remaining rooms are deferred (`room_sync_deferred`), keep their cursors
  and scan state, and are retried by the next run. Needs a `pysaka` release
  with `timeline_min_interval` (0.4.6).

### Fixed
- **One refused room, one failed blog page or a lost connection no longer ends
  the whole run.** The run goes on with the next room or member and lists what
  it could not read. Before, the first such failure stopped everything, or a
  member's blog was cut short without a word.
- **A blog post without a date no longer stops the blog backup.** It is saved
  in a folder named `undated_<id>`, and its page has no date line. A post that
  cannot be saved is counted as left out, and the other posts are still saved.
- **The set-up wizard ends with one clear line when it is offline or
  refused.** When the stored sign-in does not work, it offers the sign-in
  window; if that fails too, it says so and stops instead of reporting that
  no members were found.
- **Running the test suite no longer touches your real settings.** The tests
  used to delete the settings files in the home folder; they now run in a
  temporary home, and a test that reaches for the real data folders or the
  keyring fails.
- Phase 2 (`SakaCLI._sync_room`) now syncs authors outside a room's current
  `get_members` list and posts without a `member_id` (member 0, the room
  author) via `SyncManager.extra_room_members`. Before, their messages were
  never saved. The first run after updating re-reads each room's full history
  once (`get_messages(since_id=None, page_delay=0)` with pacing from
  `Client.timeline_min_interval`, one room at a time,
  `sync_member(ignore_cursor=True)`) and marks it with `mark_history_scanned`
  once `room_archive_complete`; later runs use the normal cursor.
- One failing chat no longer aborts the whole sync: `SakaCLI._sync_rooms` lets
  the other rooms finish (and their media download), logs `room_sync_failed`
  for the failed one, and retries it on the next run. Auth errors are still
  raised, after all rooms have ended.

## [0.1.1] - 2026-01-11

### Added
- Blog backup support (`--blog` flag)
- Improved error messages for authentication failures
- Git Flow workflow documentation (CONTRIBUTING.md, PR template)

### Changed
- Updated to use pysaka TokenManager for credential storage
- CI now uses PyPI pysaka instead of local checkout
- Requires pysaka >=0.1.1

### Fixed
- Session expiration handling with proper re-login prompt

## [0.1.0] - 2026-01-11

### Added
- Initial pysaka CLI release
- Interactive group selection (Hinatazaka46, Nogizaka46, Sakurazaka46)
- Browser-based OAuth authentication
- Full message synchronization with progress display
- Incremental sync support
- Rich terminal output with progress bars
- PyInstaller packaging for standalone executable
- Cross-platform support (Windows, Linux, macOS)

### Security
- Secure token storage via system keyring
- No plaintext credential storage

[Unreleased]: https://github.com/xebjhm/saka-cli/compare/v0.1.1...HEAD
[0.1.1]: https://github.com/xebjhm/saka-cli/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/xebjhm/saka-cli/releases/tag/v0.1.0
