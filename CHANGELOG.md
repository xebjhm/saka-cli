# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.2.0] - 2026-12-29

The first release since 0.1.1, and the first under the name saka-cli. If you
are coming from 0.1.1 (`pyhako-cli`), read the first five entries below, or
"Coming from 0.1.1" in the README.

### Changed
- **The program is now called saka-cli.** Version 0.1.1 was `pyhako-cli`. The
  file name carries the version and the system, for example
  `saka-cli-0.2.0-linux`, so scripts and scheduled jobs need the new name.
- **You are asked to accept the terms, choose the language and sign in once
  more.** The settings and the stored sign-in moved to a new place, and the old
  ones are not read. Until you have done this once in a terminal, a scheduled
  job ends with exit code 1.
- **Saved messages, media and blogs are kept and continued.** Use the same
  output folder as before: the first run reads each room once from the
  beginning, merges what it finds into the saved files and fetches only the
  files that are missing. This first run, and usually the one after it, are
  paced to stay within the service's rate limit, so they take a while.
- **Each service keeps its own record of what was backed up,** inside its own
  folder. The old `sync_state.json` at the top of the output folder is no
  longer used and may be deleted.
- **A computer without a keyring no longer keeps the sign-in in a plain file
  by itself.** The tool stops and names the way out. Setting
  `PYSAKA_ALLOW_PLAINTEXT_KEYRING=1` allows the plain file again; the README
  says when that is reasonable.
- **The exit code tells you when a backup is not complete.** It is 1 when
  something was refused, failed or left out, or when the run could not start,
  and 2 when the command line was not understood. The README lists the cases;
  a run stopped with Ctrl+C still exits 0.
- **A run that left something out no longer ends with "Done!".** It ends with
  "Finished, but some things were left out:" and a list of rooms, files, blogs
  and posts. Files that earlier runs gave up on are shown for information and
  do not change the exit code.
- **`-m` backs up only the members you name.** When somebody else wrote in
  such a room in the meantime, a later run without `-m` reads that room in
  full once, to save it.
- **A repeated `-g` or `-m` adds to the list** instead of replacing the one
  before it. IDs can be separated by commas, spaces or both.
- **A blog member ID is used exactly as typed.** An ID that starts with 0 now
  saves into the member's own folder. A `Member_<number>` folder made earlier
  stays as it is and is no longer updated.
- **`--cleanup` says that SakaDesk is signed out too,** because both programs
  use the same stored sign-in. It also removes what 0.1.1 left behind (its
  sign-ins, browser session and settings files), counts what it really
  removed, and ends with exit code 1 when something could not be removed.
- **With `--interactive`, the values of `-s`, `-o` and `--include-offline` are
  the wizard's defaults.** Before, pressing Enter chose Nogizaka46 whatever
  `-s` said. `-g` and `-m` are not used when the wizard runs, because it
  asks which members to back up.

### Added
- **Everyone who wrote in a room is saved,** not only the members the room
  lists today: members who have left it, and the room's own announcements.
  The first run reads each room's whole history once for this.
- **A read that goes far back is paced for the service's rate limit.** That
  is the first run of a service, usually the one after it, and later any
  room in which a member has not written for a long time. If the service
  still asks for a pause, the run says so, starts no further rooms and
  keeps what it has; the next run goes on from there.

### Fixed
- **A picture, video or voice file that could not be downloaded is asked for
  again by the next run.** Before, a file that failed once, or a run stopped
  before its downloads, could leave a gap for good while later runs reported a
  complete backup.
- **Messages that could not be written to disk are reported.** The room is
  named in the closing lines and the exit code is 1. So is a record of earlier
  backups that cannot be read.
- **One refused room, one failed blog page or a lost connection no longer ends
  the whole run.** The run goes on with the next room or member and lists what
  it could not read. Before, the first such failure stopped everything, or a
  member's blog was cut short without a word.
- **Rooms the service has closed no longer end in an error.** They are skipped,
  and a closed room asked for with `-g` is named as not backed up.
- **A room whose member list could not be read is named in the closing
  lines,** instead of being passed over without a word.
- **Messages of someone who has left a room are no longer lost when their
  save fails or the run is stopped half-way.** The next run goes back far
  enough to save them. The same holds for a member passed over by `-m` who
  leaves the room before the next full run.
- **A message that appears a few minutes late, after a newer one of the
  same member, is saved.** Before, later runs passed over it for good.
- **An ID that matches nothing is said on screen.** A value of `-g` or `-m`
  that is not a number gives a short usage message instead of an error trace,
  and an ID that matches no room, member or blog is named in the closing
  lines.
- **A sign-in the service no longer accepts opens the sign-in window again,**
  also in a run without questions. When the service or the network cannot be
  reached, the window stays closed and the run ends with one line.
- **A sign-in renewed during a run is saved at once,** so the next run does
  not ask for a new one.
- **Installing Chrome from the Linux file works.** The tool also no longer
  downloads a browser of its own for the silent renewal, and a browser that
  cannot start is no longer reported as "Chrome not found".
- **The wizard signs in first and then lists your members.** Before, a first
  run said "No subscribed members found." and backed up everything. A missing
  keyring and a lost connection each get their own line.
- **Ctrl+C or a closed input at a question ends with one line** instead of an
  error trace. A damaged settings file is reported and left as it is.
- **A slip while typing member numbers in the wizard is asked again.**
  Before, it started a backup of everybody.
- **Error lines no longer print raw error text,** which could contain a
  folder path or an address. They show the kind of error and a code.
- **Saved blog pages show their pictures from the local folder,** including
  Nogizaka46 posts that refer to them with an address relative to the site.
- **A blog picture that could not be saved is counted.** The closing lines
  give the number and the exit code is 1. A picture saved by an earlier run
  is kept when it cannot be downloaded again, and a picture the site has
  removed is only reported.
- **A blog post without a date no longer stops the blog backup.** It is saved
  in a folder named `undated_<id>`, and its page has no date line. A post that
  cannot be saved is counted as left out, and the other posts are still saved.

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

[Unreleased]: https://github.com/xebjhm/saka-cli/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/xebjhm/saka-cli/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/xebjhm/saka-cli/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/xebjhm/saka-cli/releases/tag/v0.1.0
