# saka-cli

> Back up your Sakamichi Series messages and the official member blogs from a terminal.

[![Python 3.9+](https://img.shields.io/badge/python-3.9+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

## Disclaimer & Warnings

> [!CAUTION]
> **Use at your own risk.**
> By using this software, you acknowledge and agree to the Terms of Service below.
> The tool asks you to accept them once for each service, in a terminal. A scheduled job cannot answer that
> question: it ends with exit code `1` until you have accepted them in a terminal.

### 規約 / Terms of Service Ref.

The following are excerpts from the official Terms of Service. Please refer to the full text here:
- [Nogizaka46](https://contact.nogizaka46.com/s/n46app/page/app_terms)
- [Sakurazaka46](https://sakurazaka46.com/s/s46app/page/app_terms)
- [Hinatazaka46](https://www.hinatazaka46.com/s/h46app/page/app_terms)

**第3条（知的財産権）/ Article 3 (Intellectual Property)**
> 3. 当社が別に定める場合を除き、お客様が本コンテンツを複製、翻案、頒布、公衆送信等することは禁止します。

**第8条（禁止事項）/ Article 8 (Prohibited Acts)**
> (16) 当社が指定するアクセス方法以外の手段で本サービスにアクセスし、またはアクセスを試みる行為

> (17) 自動化された手段（クローラおよび類似の技術を含む）を用いて本サービスにアクセスし、またはアクセスを試みる行為


## Features
- **Three services**: Nogizaka46, Sakurazaka46 and Hinatazaka46.
- **Message backup**: messages, pictures, videos and voice clips of the members you subscribe to.
- **Blog backup**: the official member blogs (HTML and pictures) of all three groups.
- **Picks up where it stopped**: a later message backup does not start over, and asks again for a file that
  could not be saved before.
- **Tells you what is missing**: the closing lines list what a run left out, and the exit code says the same.
- **Sign-in kept in the system keyring**, shared with SakaDesk on the same computer.
- **Five languages**: English, Japanese, Traditional Chinese, Simplified Chinese and Cantonese.

## Installation

### 1. Download the binary
Download the file for your system from the **[Releases Page](../../releases)**.

The file is named `saka-cli-{version}-{platform}`:
- **Windows**: `saka-cli-0.2.0-windows.exe`
- **Linux**: `saka-cli-0.2.0-linux`

Version 0.1.1 was named `pyhako-cli`. If you are coming from it, read
[Coming from 0.1.1](#coming-from-011) first.

### 2. Run
Nothing to install. Double-click the file, or run it from a terminal. On Linux, make it executable once:
`chmod +x saka-cli-0.2.0-linux`.

Google Chrome is needed for the sign-in. On Linux the tool installs it when it is missing: this works on Ubuntu
and Debian and asks for your administrator password. On Windows and macOS, install Chrome yourself. The sign-in
window needs a desktop session.

## Quick Start
Run the file without arguments to start the **wizard**:

```bash
# Windows
.\saka-cli-0.2.0-windows.exe

# Linux
./saka-cli-0.2.0-linux
```

The wizard asks for, in this order:
1.  The language. Skipped when `--lang` is given, and when your system or an earlier answer already chose a
    language other than English.
2.  The service, for example Nogizaka46.
3.  Your agreement to the Terms of Service (once for each service).
4.  The output folder.
5.  Messages or official blogs.
6.  For messages: whether past subscriptions are included. If you are not signed in yet, the sign-in window
    opens here. Then you choose the members, or press Enter for all of them.

After the last question the backup starts.

> In the examples below `./saka-cli` stands for the file you downloaded, for example `./saka-cli-0.2.0-linux` or
> `.\saka-cli-0.2.0-windows.exe`.

## Advanced Usage (without questions)
For scripts and scheduled jobs. With `-s` and without `--interactive` the wizard does not start, and after the
first run in a terminal such a run normally asks nothing. Without `-s` the wizard starts.

### 1. First run in a terminal
Run the tool once in a terminal for each service, to accept the terms and sign in. A scheduled job cannot do
either.
```bash
./saka-cli -s nogizaka46
./saka-cli -s hinatazaka46
```

With `--interactive`, the values of `-s`, `-o` and `--include-offline` become the wizard's defaults. `-g` and `-m`
are not used when the wizard runs: it asks which members to back up.
```bash
./saka-cli -s hinatazaka46 --interactive
```

### 2. Message backup
**All members you subscribe to:**
```bash
./saka-cli -s nogizaka46
```

**Past subscriptions too:**
```bash
./saka-cli -s nogizaka46 --include-offline
```

**Another output folder** (the default is `output` in the folder you run the tool from):
```bash
./saka-cli -s nogizaka46 -o /path/to/backup
```

**Only some rooms or members:**
```bash
# Room (group) 12, members 34 and 56 only
./saka-cli -s nogizaka46 -g 12 -m 34,56
```
- IDs are numbers, separated by commas or spaces. A repeated `-g` or `-m` adds to the list.
- With `-m`, only the named members are saved. When somebody else wrote in such a room in the meantime, the next
  run without `-m` reads that room in full once, to save what the others wrote.
- An ID that matches nothing is named in the closing lines, and the exit code is `1`.
- Where the numbers come from: the wizard shows each room's number in brackets, and that is the number for
  `-g`. In the output folder a room's folder starts with the same number, and each member's folder inside it
  starts with the number for `-m`.

**How long a run takes.** The first run of a service reads every room from the beginning, one room at a time and
with a pause between requests, to stay within the service's rate limit. The run after it usually reads the same
stretch once more, to check that the files of the first run arrived, and is paced the same way. After that most
runs are short. A room in which one member has not written for a long time, or has never written, is read from
further back on every run, so it stays slower. The tool says so when a paced read starts. If the service still
answers "too many requests", the run keeps what it has, starts no further rooms, says that the service asked
for a pause and ends with exit code `1`; the next run goes on from there.

If a stored sign-in is no longer accepted, the sign-in window opens again, also in a run without questions. When the
service has ended the sign-in itself, for example after a sign-in on another device, the tool first waits for
Enter; a scheduled job, where nobody can press it, ends there with exit code `1`. When the service or the network
cannot be reached, the window stays closed and the run ends with one line.

### 3. Official blog backup
Backs up member blogs (HTML and pictures) from the official websites. No sign-in is needed; the terms are still
asked once.

**In the wizard:** choose your group, then `Official Blog Backup`.

**Without questions:**
```bash
# All members of a group
./saka-cli -s hinatazaka46 --blog

# Some members: the numeric IDs the official site uses, exactly as it writes them
./saka-cli -s nogizaka46 --blog -m 55387,55390
```

Every run reads all posts again and overwrites the saved ones. A picture that cannot be downloaded this time is
kept from the earlier run. A picture or a post that the site has removed is reported for information and does
not change the exit code.

### 4. Cleanup
```bash
./saka-cli --cleanup
```
After one question, this removes:
- the stored sign-ins of all services. **SakaDesk on the same computer uses the same sign-ins and is signed out
  too;**
- the browser session used for the sign-in;
- the settings files of this tool;
- what version 0.1.1 left behind: its stored sign-ins, its browser session and its settings files. Other files in
  its folder stay.

The output folder is never touched. If something could not be removed, the closing line names it and the exit code
is `1`.

### Exit code
| Code | Meaning |
|---|---|
| `0` | The backup is complete. Also: the account has no rooms to back up, the run was stopped with Ctrl+C, or a cleanup was not confirmed. |
| `1` | Something was refused, failed or left out in this run, or the run could not start. The closing lines say what. |
| `2` | The command line was not understood, for example a value of `-g` or `-m` that is not a number. |

`1` covers, among others:
- a room or a file that could not be read or saved, or a room whose member list could not be read;
- an ID given with `-g` or `-m` that matches nothing, or a room given with `-g` that is closed;
- a pause the service asked for ("too many requests");
- no keyring, a sign-in that did not finish, or terms that were not accepted;
- a question that cannot be asked because nobody can answer it (a scheduled job);
- settings that cannot be read or saved;
- a blog picture that could not be saved and is not there from an earlier run;
- a cleanup that left something behind.

Limits: a damaged record of earlier backups is reported and replaced by a new one, without changing the exit
code. A message in a form the tool cannot store is reported by the run that meets it; when its author is no
longer in the room's member list, later runs do not report it again.

## Where things are kept

### Output folder
```
<output>/
  <service name>/                 for example 日向坂46
    messages/<number> <room>/<number> <member>/   messages.json and the media of each member
    blogs/<member>/<date>_<id>/                   one folder per blog post
    sync_state.json                               the record of what was already backed up
```
Each service has its own folder and its own record. SakaDesk keeps its data in the same layout: do not point `-o`
at SakaDesk's data folder while SakaDesk is running, because both programs would write the same files.

A picture, video or voice file you delete from the output folder can be downloaded again by a later run.

### Settings and sign-in
The settings are in your user data folder, not next to the program:

| System | Folder |
|---|---|
| Windows | `%APPDATA%\pysaka` |
| macOS | `~/Library/Application Support/pysaka` |
| Linux | `~/.local/share/pysaka` |

- `config_<service>.json`: whether you accepted the terms, and where the browser session is.
- `cli_preferences.json`: the language you chose.
- `auth_data/`: the browser session of the sign-in.

The sign-in itself is in the system keyring, not in these files.

## Coming from 0.1.1
Version 0.1.1 was published as `pyhako-cli`. Version 0.2.0 has a new name and keeps its settings in a new place.

- **The program has a new name.** Scripts and scheduled jobs that call `pyhako-cli` need the new file name. The
  name now contains the version, so it changes with every release.
- **You are asked to accept the terms, choose the language and sign in again.** The old settings and the old
  sign-in are not read. Until you have done this once in a terminal, a scheduled job ends with exit code `1`.
- **Your saved messages, media and blogs are kept and continued.** Use the same output folder as before. The
  first run reads every room once from the beginning and merges what it finds into the saved files; only files
  that are missing are fetched. This first run, and usually the one after it, are slow on purpose: see
  "How long a run takes" above.
- **The old record `sync_state.json` at the top of the output folder is no longer used.** Each service now has its
  own, inside its folder. You may delete the old one.
- **A computer without a keyring no longer falls back to a plain file by itself.** See
  [Linux and keyrings](#linux-and-keyrings).
- **`--cleanup` removes what 0.1.1 stored** (sign-ins, browser session, settings files). Until you run it, they
  stay on disk.

## Linux and keyrings

saka-cli keeps the sign-in in the system keyring.

### 1. Desktop (GNOME/KDE)
Make sure `gnome-keyring` is installed and unlocked:
```bash
sudo apt-get install gnome-keyring
```

### 2. Server, WSL, or no keyring
Without a keyring the tool stops and says so. You can allow it to keep the sign-in in a plain, unencrypted file
in your home folder instead. Only do this on a computer that nobody else can read:
```bash
PYSAKA_ALLOW_PLAINTEXT_KEYRING=1 ./saka-cli -s nogizaka46
```
The variable has to be set for every run, also in a scheduled job. A file store is used only with this variable,
also when the `keyring` library is configured for one. Remember that the sign-in window still needs a desktop
session.

## License
MIT

---
**For Developers:** check [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) for build instructions.
