# smartpm command reference

Every smartpm command, what it does, its options and examples. Written for smartpm 0.1.17.

- New to smartpm? Start with [First steps](#first-steps), then look up commands as you need them.
- Every command also explains itself: `smartpm <command> --help`.
- Step-by-step guides inside smartpm: `smartpm help` (topics are listed in [Help](#help)).

## Contents

1. [First steps](#first-steps)
2. [How to name a package](#how-to-name-a-package)
3. [Global options](#global-options)
4. [Find packages and learn about them](#find-packages-and-learn-about-them)
5. [Install, upgrade, uninstall](#install-upgrade-uninstall)
6. [See what is installed](#see-what-is-installed)
7. [History and undo](#history-and-undo)
8. [Keep a version (pins)](#keep-a-version-pins)
9. [Security](#security)
10. [Set up a machine or a project](#set-up-a-machine-or-a-project)
11. [This computer](#this-computer)
12. [Central dashboard: on each machine](#central-dashboard-on-each-machine)
13. [Central dashboard: on the server (admin)](#central-dashboard-on-the-server-admin)
14. [Other commands](#other-commands)
15. [Help](#help)
16. [Exit codes](#exit-codes)
17. [All commands at a glance](#all-commands-at-a-glance)

---

## First steps

### 1. Install smartpm

Pick one way:

| Way | Needs Python? | Install | Update later |
|---|---|---|---|
| pip | Yes, 3.10 or newer | `python -m pip install -U smartpm` | `smartpm self-update` |
| pipx (keeps smartpm apart from your other Python packages) | Yes, 3.10 or newer, plus pipx | `pipx install smartpm` | `smartpm self-update` |
| Standalone exe | **No** | Download `smartpm-<version>-windows-x64.exe` from the [releases page](https://github.com/harshal3019/CMD_CONSOLE/releases), rename it to `smartpm.exe` and put it in a folder on your PATH | Download the new one (`smartpm self-update --check` tells you when) |

- No Python on the computer? Use the exe.
- `python -m pip` works even when the plain `pip` command is "not recognized". On Windows,
  `py -m pip install -U smartpm` works too.
- Check it worked: `smartpm --version`.
- winget (`winget install harshal3019.smartpm`) is coming; smartpm is not in winget yet.

### 2. Use it

```cmd
:: which package managers are ready
smartpm doctor

:: find the package and its exact name
smartpm find 7zip

:: see the plan; nothing changes
smartpm install winget:7zip.7zip --dry-run

:: install it
smartpm install winget:7zip.7zip

:: changed your mind? undo the last change
smartpm rollback
```

If Windows says `'smartpm' is not recognized` after a pip install, run
`python -m smartpm doctor --fix-path` and open a new terminal.

---

## How to name a package

A package is written as:

```
[manager:]name[@version]
```

| Prefix | Installs | Example |
|---|---|---|
| `winget:` | Windows apps | `winget:Git.Git` |
| `scoop:` | portable Windows apps, no admin | `scoop:ripgrep` |
| `choco:` | Windows apps through Chocolatey (needs an admin terminal) | `choco:notepadplusplus` |
| `msstore:` | Microsoft Store apps | `msstore:9NBLGGH4NNS1` |
| `pip:` | Python libraries and tools | `pip:requests@2.31.0` |
| `npm:` | Node.js tools (global) | `npm:typescript` |
| `cargo:` | Rust tools | `cargo:ripgrep` |
| `go:` | Go tools | `go:golang.org/x/tools/gopls` |
| `gem:` | Ruby gems | `gem:rake` |
| `composer:` | PHP packages | `composer:laravel/installer` |
| `dotnet:` | .NET tools | `dotnet:dotnet-ef` |
| `psgallery:` | PowerShell modules | `psgallery:PSReadLine` |
| `conda:` | conda packages | `conda:numpy` |
| `gh:` | a GitHub project's release | `gh:junegunn/fzf@0.74.5` |
| `url:` | one file from an https link | `url:https://example.com/tool.zip` |
| `apt:` `dnf:` `pacman:` `brew:` | Linux and macOS packages | `brew:wget` |

- `@version` installs an exact version: `pip:requests@2.31.0`.
- Without a prefix (`smartpm install git`), smartpm tries winget, then Scoop, then Chocolatey
  (on Linux: apt, dnf, pacman, Homebrew; on macOS: Homebrew) and uses the first match.
- Not sure of the name? `smartpm find <word>` prints the exact reference to copy.

---

## Global options

These go **before** the command: `smartpm --yes install git`, not `smartpm install git --yes`.

| Option | What it does |
|---|---|
| `--yes`, `-y` | Answer yes to every question (for unattended runs) |
| `--json` | Machine-readable JSON output (every command) |
| `--silent`, `-s` | Print only errors (and `--json` output); for scripts and scheduled tasks |
| `--no-color` | Plain text without colours (also: `NO_COLOR=1`) |
| `--version` | Show the smartpm version |
| `--install-completion` | Turn on Tab completion for your shell |
| `--help` | Help for smartpm or for one command |

Options that many commands share:

| Option | Meaning |
|---|---|
| `--dry-run` | Show the plan only; change nothing |
| `--eco`, `-e <manager>` | Only these package managers, e.g. `-e pip` or `-e winget -e npm` |
| `--project`, `-p` | Act on the project in the current folder (Composer, .NET tool manifest) instead of the whole machine |
| `--cooldown <days>` | Skip releases younger than this many days (default 7; `0` turns it off) |
| `--allow-scripts` | Let npm run install scripts (off by default for safety) |

---

## Find packages and learn about them

### `smartpm find <words>`
Finds a package by name across every ready package manager, best matches first, and prints the
exact command to install each one. In a terminal you can type a result's number to install it.

| Option | Meaning |
|---|---|
| `-e, --eco` | Only these managers |
| `--limit N` | Results per manager (default 5) |

```cmd
smartpm find 7zip
smartpm find visual studio code
smartpm find requests -e pip
```

### `smartpm search <word>`
Raw search results from every manager, not ranked.

| Option | Meaning |
|---|---|
| `-e, --eco` | Only these managers |
| `--limit N` | Results per manager (default 10) |

```cmd
smartpm search zoom
smartpm search zoom -e winget --limit 3
```

### `smartpm recommend "<task>"`
Suggests checked packages for a job, ranked for this machine.

| Option | Meaning |
|---|---|
| `--limit N` | How many suggestions (default 5) |
| `--explain-score` | Show how each score is made up |
| `--ai` | Also ask Claude (needs an Anthropic sign-in or `ANTHROPIC_API_KEY`) |
| `--refresh` | Ask Claude again instead of using the saved answer |

```cmd
smartpm recommend "pdf editor"
smartpm recommend "edit json in terminal" --explain-score
smartpm recommend "screen recorder" --ai
```

### `smartpm info <package>`
Details from the registry: latest version, publisher, homepage, available versions.

```cmd
smartpm info winget:7zip.7zip
smartpm info pip:requests
```

### `smartpm check <package>`
Safety verdict without installing: **ALLOW** (fine), **CAUTION** (look closer), **BLOCK** (fake,
malicious, or critically vulnerable). It also lists known vulnerabilities, their impact on this
machine and the version that fixes them.

```cmd
smartpm check pip:requests
smartpm check pip:requests@2.25.0
```

### `smartpm why <package>`
Shows what depends on a package, per manager, and says whether it is SAFE or NOT SAFE to remove.

```cmd
smartpm why pip:idna
```

---

## Install, upgrade, uninstall

### `smartpm install <package> [<package> ...]`
Installs one or more packages. Each one is safety-checked first and recorded so it can be undone.
If a needed tool is missing (Node.js for `npm:`, Python for `pip:`), smartpm offers to install it.

| Option | Meaning |
|---|---|
| `--dry-run` | Show the safety verdict and plan only |
| `--force` | Install even if the safety check says BLOCK (never overrides company policy; not recommended) |
| `--cooldown N` | Skip releases younger than N days (default 7) |
| `--allow-scripts` | Let npm run install scripts |
| `-p, --project` | Install into the project in the current folder |

```cmd
smartpm install winget:7zip.7zip --dry-run
smartpm install winget:7zip.7zip
smartpm install winget:Git.Git pip:requests npm:typescript
smartpm install pip:requests@2.31.0
smartpm --yes install git
```

ALLOW installs right away, CAUTION asks first, BLOCK stops and explains why.

### `smartpm uninstall <package> [<package> ...]`
Removes packages. The removal is recorded; `smartpm rollback` brings a package back.

```cmd
smartpm uninstall winget:7zip.7zip
```

### `smartpm upgrade [<package> ...]`
Updates packages to their newest version. Pinned packages are skipped. After each upgrade smartpm
checks that the package still works and **puts the old version back** if it broke.

| Option | Meaning |
|---|---|
| `--all` | Upgrade everything that is out of date |
| `-e, --eco` | With `--all`: only these managers |
| `--dry-run` | Show what would be upgraded |
| `--explain` | First summarise release notes, breaking changes and which of your project files use it |
| `--test "<command>"` | Also run your own tests before and after; a failure afterwards undoes the upgrade |
| `--no-verify` | Skip the "does it still work" check |
| `--no-rollback` | When a check fails, keep the new version anyway (report only) |
| `--cooldown N` | Skip releases younger than N days |
| `--allow-scripts` | Let npm run install scripts |
| `-p, --project` | Upgrade inside the project in the current folder |

```cmd
smartpm upgrade winget:Git.Git
smartpm upgrade --all --dry-run
smartpm upgrade --all
smartpm upgrade --all -e pip
smartpm upgrade pip:django --test "pytest -q"
smartpm upgrade pip:requests --explain
```

### `smartpm outdated`
Asks every package manager now which packages have a newer version.

| Option | Meaning |
|---|---|
| `-e, --eco` | Only these managers |
| `-p, --project` | The project in the current folder |

```cmd
smartpm outdated
smartpm outdated -e winget
```

### `smartpm updates`
Updates found by the daily background check, and which of them **would not run on this
machine** (wrong Python or Node.js version, other OS) with the fix. Also says when a newer smartpm
is out.

| Option | Meaning |
|---|---|
| `--refresh` | Check now instead of showing the last daily check |

```cmd
smartpm updates
smartpm updates --refresh
```

### `smartpm self-update`
Updates smartpm itself, the same way it was installed (winget, pipx or pip).

| Option | Meaning |
|---|---|
| `--check` | Only say whether a newer smartpm exists |

```cmd
smartpm self-update --check
smartpm self-update
```

### `smartpm use <package@version>`
Switches between versions installed side by side (for `gh:` and `url:` apps).

```cmd
smartpm use gh:junegunn/fzf@0.74.5
```

---

## See what is installed

### `smartpm list`
Every installed package, across all package managers.

| Option | Meaning |
|---|---|
| `-e, --eco` | Only these managers |
| `-p, --project` | The project in the current folder |

```cmd
smartpm list
smartpm list -e pip
```

### `smartpm duplicates`
Finds software installed through more than one manager (for example Git via winget **and** Scoop).

```cmd
smartpm duplicates
```

### `smartpm footprint [<package>]`
What an app install changed on this computer (startup items, services, scheduled tasks, ports,
folders, PATH) and what an uninstall left behind. Without a package: every recorded app.

| Option | Meaning |
|---|---|
| `--clean` | After an uninstall, remove what it left behind (asks first) |
| `--dry-run` | With `--clean`: show what would be removed |

```cmd
smartpm footprint
smartpm footprint winget:Zoom.Zoom
smartpm footprint winget:Zoom.Zoom --clean --dry-run
smartpm footprint winget:Zoom.Zoom --clean
```

### `smartpm clean`
Shows and frees disk space: package-manager download caches, unused dependencies and duplicate
software.

| Option | Meaning |
|---|---|
| `--dry-run` | Show what would be cleaned only |
| `--caches` | Only download caches |
| `--orphans` | Only unused dependencies (apt, dnf, pacman, Homebrew) |
| `--duplicates` | Only software installed through two managers |
| `--keep <manager>` | With duplicates: the copy that stays |
| `-e, --eco` | Only these managers (`smartpm` = smartpm's own downloads) |

```cmd
smartpm clean --dry-run
smartpm clean --caches
smartpm clean --caches -e pip
smartpm clean --duplicates --keep winget
```

---

## History and undo

### `smartpm history`
Every change smartpm made, newest first. Each line has a number you can undo.

| Option | Meaning |
|---|---|
| `--limit N` | Number of entries (default 30) |

```cmd
smartpm history
smartpm history --limit 100
```

### `smartpm rollback [<number>]`
Undoes a change: an install is removed, an upgrade goes back to the old version, an uninstall is
installed again. Without a number: the last change.

```cmd
smartpm rollback
smartpm rollback 42
```

### `smartpm snapshot save | list | diff`
Saves everything installed under a name and compares later.

```cmd
smartpm snapshot save before-update
smartpm snapshot list
smartpm snapshot diff before-update
```

---

## Keep a version (pins)

| Command | What it does |
|---|---|
| `smartpm pin <package>` | Keep the installed version; `upgrade --all` skips it |
| `smartpm pin <package@version>` | Keep this exact version |
| `smartpm pins` | List pins |
| `smartpm unpin <package>` | Remove a pin |

```cmd
smartpm pin pip:requests
smartpm pin pip:requests@2.31.0
smartpm pins
smartpm unpin pip:requests
```

---

## Security

### `smartpm scan`
Known vulnerabilities in the packages **already installed** here (Python, npm, Rust, Ruby, PHP, Go,
.NET), how much each can affect this machine, and the fix.

| Option | Meaning |
|---|---|
| `-e, --eco` | Only these managers |
| `--fail-on <level>` | Exit with code 2 if anything is this severe or worse: `critical`, `high`, `medium`, `low` (for scripts) |
| `--fix` | Upgrade every vulnerable package to its fixed version (shows the plan, asks first, undoes a fix that breaks) |
| `--level <level>` | With `--fix`: only this severe or worse |
| `--dry-run` | With `--fix`: the plan only |
| `--test "<command>"`, `--no-verify`, `--no-rollback` | As for `upgrade` |
| `--maintainers` | Instead: who publishes the installed npm and Python packages (new publisher, archived repository) |

```cmd
smartpm scan
smartpm scan --fail-on high
smartpm scan --fix --dry-run
smartpm scan --fix --level high
smartpm scan --maintainers
```

### `smartpm audit`
The audit log: who changed what, on which machine, with which command.

| Option | Meaning |
|---|---|
| `--limit N` | Number of events (default 30) |

```cmd
smartpm audit
```

### `smartpm sbom [<file>]`
Everything installed, across all managers, as a CycloneDX 1.6 JSON SBOM. Without a file it prints.

| Option | Meaning |
|---|---|
| `-e, --eco` | Only these managers |
| `--licenses` | Look up each package's license (slower) |

```cmd
smartpm sbom inventory.json
smartpm sbom inventory.json --licenses
```

### `smartpm policy show`
The company policy smartpm enforces (allowed managers, blocked packages, cooldown...) and where it
comes from. Policies are set by your admin; `--force` never overrides them.

```cmd
smartpm policy show
```

---

## Set up a machine or a project

### `smartpm export [<file>]`
Writes this machine's packages as a setup file (`.yaml`, `.yml` or `.json`). Without a file it
prints.

| Option | Meaning |
|---|---|
| `-e, --eco` | Only these managers |
| `--no-versions` | Only names, no exact versions |

```cmd
smartpm export my-pc.yaml
smartpm export dev-tools.yaml -e pip -e npm
```

### `smartpm apply <file>`
Brings this machine to the state a setup file describes: installs what is missing, leaves what
already matches. Safe to run again.

| Option | Meaning |
|---|---|
| `--dry-run` | Show the plan only |
| `--cooldown N` | Skip releases younger than N days |
| `--allow-scripts` | Let npm run install scripts |

```cmd
smartpm apply my-pc.yaml --dry-run
smartpm apply my-pc.yaml
```

### `smartpm setup [<folder>]`
Gets a cloned project ready: installs the right Python / Node.js versions just for that project
(no admin), then its dependencies with the project's own tool and lock file. Default: the current
folder. Safe to run again.

| Option | Meaning |
|---|---|
| `--dry-run` | Show the plan only |
| `--allow-scripts` | Let npm run install scripts |

```cmd
cd my-project
smartpm setup --dry-run
smartpm setup
```

### `smartpm bundle create <file> <folder>` and `smartpm bundle install <folder>`
For a machine **without internet**: download everything a setup file needs on a machine with
internet, carry the folder over, install from it. Works for `pip:`, `npm:`, `gh:` and `url:`.

| Command | Option | Meaning |
|---|---|---|
| `bundle create` | `--force` | Include packages the safety check BLOCKs (never policy refusals) |
| `bundle create` | `--cooldown N` | Skip releases younger than N days |
| `bundle install` | `--any-platform` | Install even if the bundle was made for another OS or CPU |
| `bundle install` | `--allow-scripts` | Let npm run install scripts |

```cmd
:: on a machine with internet
smartpm bundle create setup.yaml E:\bundle
:: on the offline machine
smartpm bundle install E:\bundle
```

---

## This computer

### `smartpm doctor`
Which package managers are ready, and the one command that installs a missing one.

| Option | Meaning |
|---|---|
| `--fix-path` | Add the folder of the `smartpm` command to your user PATH (no admin needed) |

```cmd
smartpm doctor
python -m smartpm doctor --fix-path
```

### `smartpm usage`
What is using this machine: CPU, memory, disks, and the load of each installed package.

| Option | Meaning |
|---|---|
| `--top N` | How many packages to list (default 15) |

```cmd
smartpm usage
smartpm usage --top 30
```

### `smartpm hardware`
GPUs, driver, CUDA / ROCm / Vulkan support, and which PyTorch, TensorFlow and Ollama build smartpm
will pick.

| Option | Meaning |
|---|---|
| `--no-advice` | Hardware only, without the build advice |

```cmd
smartpm hardware
```

### `smartpm activity`
The smartpm commands run on this machine and how each ended (ok, failed, blocked, crash, wrong
command), with the error and the fix that was shown. Passwords, codes and tokens are masked.

| Option | Meaning |
|---|---|
| `--problems` | Only commands that failed, were blocked or crashed |
| `--limit N` | Number of commands (default 30) |

```cmd
smartpm activity
smartpm activity --problems
```

### `smartpm license`
This machine's smartpm license (`smartpm.licp`, key like `SPM-ABCD-EFGH-JKLM-NPQR`), every change
smartpm made here and the current load. Keep the license file private.

| Option | Meaning |
|---|---|
| `--top N` | How many busy packages to show (`0` = skip the load sample) |

```cmd
smartpm license
smartpm license --top 0
```

---

## Central dashboard: on each machine

One computer runs the dashboard (see the next section). Every other computer joins it once. The
admin then sees all machines; each person signs in and sees only their own.

### `smartpm join <server address>`
Connects this machine to the dashboard. By default it joins with its **smartpm license**, so no
code is needed. It prints your dashboard link, username and password. **Save the password: it is
shown only once.**

| Option | Meaning |
|---|---|
| `--code <join code>` | Only if the admin started the server with `--require-join-code` |
| `--cafile <file>` | CA certificate to trust, for a server with its own HTTPS certificate |

```cmd
smartpm join http://<server-ip>:8800
smartpm join http://<server-ip>:8800 --code ABCD-EFGH-JKLM
```

**No join command at all:** if your admin sets the environment variable
`SMARTPM_SERVER=http://<server-ip>:8800`, or puts this in the smartpm policy file,

```yaml
dashboard:
  server: http://<server-ip>:8800
```

the first smartpm command on each machine (any command, e.g. `smartpm doctor`) joins by itself and
prints the sign-in once.

### `smartpm link`
Shows your dashboard link and username again.

| Option | Meaning |
|---|---|
| `--new-password` | Forgot the password: get a new one (the old one stops working) |
| `--leave` | Disconnect this machine; its page and sign-in are removed. It does not join again by itself |

```cmd
smartpm link
smartpm link --new-password
smartpm link --leave
```

### `smartpm report`
Sends a fresh report (system, load, packages, recent commands) to the dashboard now. Normally not
needed: smartpm reports by itself after every install, upgrade or uninstall, right after an error,
and at most once an hour while smartpm is used.

| Option | Meaning |
|---|---|
| `--every N` | Keep sending every N minutes |

```cmd
smartpm report
smartpm report --every 15
```

---

## Central dashboard: on the server (admin)

### `smartpm server start`
Runs the central dashboard. Keep the window open (Ctrl+C stops it). It prints the addresses to
open, the join code and, **the very first time only**, the admin password.

| Option | Meaning |
|---|---|
| `--port N` | Port (default 8800) |
| `--host <address>` | Address to listen on (default `0.0.0.0` = every network adapter) |
| `--require-join-code` | Refuse machines that come with only their license; a join code is needed |
| `--tls-cert <file>`, `--tls-key <file>` | Serve HTTPS (recommended on shared networks) |
| `--public-host <name>` | A DNS name people use to open the server (repeatable) |

```cmd
smartpm server start
smartpm server start --port 8801
smartpm server start --tls-cert cert.pem --tls-key key.pem
```

- Sign in at `http://<server-ip>:8800` as `admin`.
- Other computers need port 8800 open in the server's firewall (allow it on "Private networks").
- Give people the address of the **office network** adapter, not a VPN one; check it first in a
  browser on another computer.

### `smartpm server reset-password <username>`
Gives a user a new password, shown once; their open sessions end. Works while the server is
running (use a second terminal).

```cmd
smartpm server reset-password admin
smartpm server reset-password alex
```

### `smartpm server users`
Every sign-in, its role (`admin` or `user`) and the machine it sees.

```cmd
smartpm server users
```

### `smartpm server join-code`
Shows the join code (only needed with `--require-join-code`).

| Option | Meaning |
|---|---|
| `--new` | Make a new code; the old one stops working |

```cmd
smartpm server join-code
smartpm server join-code --new
```

### `smartpm server remove <machine>`
Removes a machine and its sign-in from the dashboard, e.g. after smartpm was uninstalled there.
`<machine>` can be its name, user, IP address or id.

```cmd
smartpm server remove PC-23
```

**What the dashboard shows:** every machine's system, CPU and memory over time, load per package,
installed packages, waiting updates, vulnerabilities, recent changes, the smartpm commands run and
the **problems users hit** (with the fix; the admin marks them resolved). **Downloads and usage**
shows, for 7, 30 or 90 days or a year: how many packages were installed, upgraded, uninstalled,
failed or blocked, a chart per day, the most installed, most used and most looked-up packages,
totals per user, every change and command counts. The admin sees every machine; a user sees only
their own. The dashboard only shows; it cannot install anything.

---

## Other commands

### `smartpm dashboard`
A dashboard for **this computer only**, in your browser: package managers, installed packages,
updates, history, with Install / Update / Undo buttons (each shows a plan and asks to confirm).
Keep the terminal open; Ctrl+C stops it.

| Option | Meaning |
|---|---|
| `--port N` | Fixed port on 127.0.0.1 (default: any free port) |
| `--no-browser` | Only print the link |

```cmd
smartpm dashboard
```

### `smartpm serve`
A local HTTP/JSON API for voice assistants (recommend, check, plan, confirm). Only this computer
can reach it, with a token.

| Option | Meaning |
|---|---|
| `--port N` | Port on 127.0.0.1 (default 8765) |
| `--show-token` | Print the API token and exit |
| `--new-token` | Replace the token (old clients stop working) |

```cmd
smartpm serve --show-token
smartpm serve
```

### `smartpm completion <shell>`
Prints the Tab-completion script for `powershell`, `pwsh`, `bash`, `zsh` or `fish`.

```powershell
smartpm completion powershell | Out-String | Invoke-Expression
```

Add that line to your PowerShell `$PROFILE` to keep it.

---

## Help

`smartpm help` lists the guides; `smartpm help <topic>` opens one.

| Topic | About |
|---|---|
| `start` | First steps |
| `find` | Finding the right package name |
| `install` | Installing step by step |
| `names` | Package references and prefixes |
| `update` | Keeping things up to date |
| `remove` | Removing software and freeing space |
| `undo` | History and undo |
| `dashboard` | The local dashboard |
| `project` | Setting up a cloned project |
| `machine` | Setting up a whole machine, or one without internet |
| `safety` | How smartpm keeps you safe |
| `ai` | Claude suggestions (optional) |
| `jarvis` | Voice assistant API |
| `team` | Central dashboard for many machines |
| `license` | This machine's smartpm license |
| `scripts` | Scripts, scheduled tasks and exit codes |
| `problems` | Common messages and their fixes |

```cmd
smartpm help
smartpm help install
smartpm help problems
```

---

## Exit codes

For scripts: read the exit code after a command (`%ERRORLEVEL%` in cmd, `$LASTEXITCODE` in
PowerShell).

| Code | Meaning |
|---|---|
| 0 | Everything worked |
| 1 | Something failed |
| 2 | Blocked (policy or safety), or the command line was wrong |
| 3 | Partly worked |

```cmd
smartpm --silent --yes upgrade --all
```

Without a terminal and without `--yes`, smartpm never waits for input: it refuses the change.

---

## All commands at a glance

| Command | What it does |
|---|---|
| `activity` | Commands run on this machine and their errors |
| `apply <file>` | Make this machine match a setup file |
| `audit` | Who changed what, where, with which command |
| `bundle create <file> <folder>` | Download a setup file's packages for offline install |
| `bundle install <folder>` | Install a bundle without internet |
| `check <package>` | Safety verdict without installing |
| `clean` | Free disk space: caches, unused dependencies, duplicates |
| `completion <shell>` | Tab-completion script |
| `dashboard` | Local dashboard for this computer |
| `doctor` | Which package managers are ready |
| `duplicates` | Software installed through two managers |
| `export [<file>]` | This machine's packages as a setup file |
| `find <words>` | Find a package and its install command |
| `footprint [<package>]` | What an install changed, what an uninstall left |
| `hardware` | GPU, driver, CUDA, and the builds smartpm picks |
| `help [<topic>]` | Step-by-step guides |
| `history` | Every change smartpm made |
| `info <package>` | Registry details |
| `install <package> ...` | Install packages |
| `join <server>` | Connect this machine to the central dashboard |
| `license` | This machine's license and what was tracked |
| `link` | Your dashboard link; `--new-password`, `--leave` |
| `list` | Installed packages |
| `outdated` | Packages with newer versions |
| `pin <package>` | Keep a version |
| `pins` | List pins |
| `policy show` | The company policy in force |
| `recommend "<task>"` | Packages for a job |
| `report` | Send a dashboard report now |
| `rollback [<number>]` | Undo a change |
| `sbom [<file>]` | Inventory as a CycloneDX SBOM |
| `scan` | Vulnerabilities in installed packages, and the fix |
| `search <word>` | Raw search in every manager |
| `self-update` | Update smartpm itself |
| `serve` | Local API for voice assistants |
| `server start` | Run the central dashboard |
| `server join-code` | Show or renew the join code |
| `server users` | Sign-ins and roles |
| `server reset-password <user>` | New password for a user |
| `server remove <machine>` | Remove a machine from the dashboard |
| `setup [<folder>]` | Get a cloned project ready |
| `snapshot save / list / diff` | Save and compare machine snapshots |
| `uninstall <package> ...` | Remove packages |
| `unpin <package>` | Remove a pin |
| `updates` | Waiting updates and which won't run here |
| `upgrade [<package> ...]` | Update packages (`--all` for everything) |
| `usage` | What is using this machine |
| `use <package@version>` | Switch between installed versions |
| `why <package>` | What depends on a package; safe to remove? |
