"""``smartpm help``: a built-in, step-by-step guide.

Each topic answers one question a new user has ("how do I find the package name?", "how do I
undo?"). ``smartpm help commands`` lists every command, grouped by job; a test checks that the
groups cover every registered command, so the list never goes stale.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Topic:
    key: str
    title: str
    summary: str
    body: str


TOPICS: list[Topic] = [
    Topic("start", "First steps", "Install smartpm, check this computer, install your first package.", """
smartpm drives the package managers you already have (winget, Scoop, Chocolatey, pip, npm,
cargo, ...) with one set of commands, checks every package before installing it, and records
every change so it can be undone.

**Step 1: check this computer**

    smartpm doctor

Shows which package managers are ready, and the one command that adds a missing one.
If typing `smartpm` says "not recognized", run `python -m smartpm doctor --fix-path`
and open a new terminal.

**Step 2: find the package**

    smartpm find 7zip

Lists the best matches, each with the exact command to install it (see `smartpm help find`).

**Step 3: look before you install**

    smartpm install winget:7zip.7zip --dry-run

Shows the safety verdict and the plan. Nothing is changed.

**Step 4: install**

    smartpm install winget:7zip.7zip

**Step 5: changed your mind?**

    smartpm rollback

Undoes the last change (see `smartpm help undo`).

Prefer buttons? `smartpm dashboard` opens all of this in your browser.
"""),
    Topic("find", "Finding the right package name", "find, search, recommend, info, check.", """
Every package has a **reference**: `manager:name`, for example `winget:7zip.7zip`,
`pip:requests`, `npm:typescript`. smartpm needs it to know what to install.

**You know (part of) the name**

    smartpm find 7zip
    smartpm find visual studio code
    smartpm find requests -e pip        # only one manager

`find` searches every ready manager at once and puts the best match first. Each line shows the
command to install it, for example `smartpm install winget:7zip.7zip`: copy it and run it.
In a terminal you can also type the number of a line to install it straight away.

**You only know what you need it for**

    smartpm recommend "pdf editor"
    smartpm recommend "edit json in terminal" --explain-score

Hand-checked suggestions, ranked for this computer.

**Before installing, learn more about one**

    smartpm info winget:7zip.7zip       # latest version, publisher, homepage, versions
    smartpm check pip:requests          # safety verdict only: ALLOW / CAUTION / BLOCK

**Tips**
- Apps (7-Zip, VS Code, Chrome) are usually in `winget:`; Python libraries in `pip:`;
  JavaScript tools in `npm:`.
- A manager that is not installed is not searched; `find` lists it under "Not searched".
- `smartpm search <word>` shows the raw results of each manager, unranked.
"""),
    Topic("install", "Installing step by step", "install, --dry-run, versions, what the checks mean.", """
**1. Look first (changes nothing)**

    smartpm install winget:7zip.7zip --dry-run

For each package smartpm shows:
- the **safety verdict**: ALLOW (fine), CAUTION (look closer), BLOCK (fake, malicious or
  very suspicious name),
- the **plan**: install / upgrade / downgrade, from which version to which,
- **readiness** notes: WARNING or BLOCKED when it needs a newer Python or Node.js, has no
  build for this OS, needs more disk space, or needs admin rights, each with the fix.

**2. Install**

    smartpm install winget:7zip.7zip
    smartpm install winget:Git.Git pip:requests npm:typescript   # several at once
    smartpm install pip:requests@2.31.0                           # an exact version

- ALLOW installs right away; CAUTION asks first; BLOCK stops and explains.
- Without `manager:`, for example `smartpm install git`, smartpm tries winget, then Scoop,
  then Chocolatey (apt/dnf/pacman or Homebrew on Linux/macOS) and uses the first match.
- `--yes` before the command answers every question with yes: `smartpm --yes install git`.

**3. Missing Node.js, Python, Rust...?**
An `npm:` package needs Node.js, `pip:` needs Python. If it is missing, smartpm offers to install
it first, then continues. If it then says "open a new terminal", do that and run the command again.

**4. Check it worked**

    smartpm list -e winget
    smartpm history

**Good to know**
- New releases (younger than 7 days) are skipped; the newest older one is used.
  `--cooldown 0` turns that off once.
- npm install scripts are off; `--allow-scripts` turns them on.
- `--force` installs despite a safety BLOCK (not recommended; never overrides a policy).
- Chocolatey needs an admin terminal: right-click Start, "Terminal (Admin)".
"""),
    Topic("names", "Package references", "The manager: prefixes and what each one installs.", """
| Prefix | Installs | Example |
|---|---|---|
| `winget:` | Windows apps | `winget:Git.Git` |
| `scoop:` | portable Windows apps | `scoop:ripgrep` |
| `choco:` | Windows apps (Chocolatey, admin) | `choco:notepadplusplus` |
| `msstore:` | Microsoft Store apps | `msstore:9NBLGGH4NNS1` |
| `pip:` | Python libraries and tools | `pip:requests@2.31.0` |
| `npm:` | Node.js tools (global) | `npm:typescript` |
| `cargo:` | Rust tools | `cargo:ripgrep` |
| `go:` | Go tools | `go:golang.org/x/tools/gopls` |
| `gem:` | Ruby gems | `gem:rails` |
| `composer:` | PHP packages | `composer:laravel/installer` |
| `dotnet:` | .NET tools | `dotnet:dotnet-ef` |
| `psgallery:` | PowerShell modules | `psgallery:PSReadLine` |
| `conda:` | conda packages | `conda:numpy` |
| `gh:` | a GitHub project's release | `gh:junegunn/fzf@0.74.5` |
| `url:` | a download link | `url:https://example.com/tool.zip` |
| `apt:` `dnf:` `pacman:` `brew:` | Linux / macOS packages | `brew:wget` |

Add `@version` for an exact version. `smartpm find <name>` prints the reference for you.
"""),
    Topic("update", "Keeping things up to date", "updates, outdated, upgrade, pins, --explain.", """
**You are told automatically.** Once a day smartpm checks for updates in the background. When
updates are waiting, any smartpm command prints one line (at most every 6 hours), for example:

    smartpm: 5 updates available, 1 of them won't run on this machine. Details: smartpm updates

`smartpm updates` lists them and says which new versions would not run on this machine (wrong
Python or Node.js version, other OS) and how to fix that; it also says when a newer smartpm is
out. `smartpm updates --refresh` checks now. The central dashboard shows the same per machine.
Turn the line off with the environment variable `SMARTPM_NO_UPDATE_CHECK=1`.

**1. See what is out of date**

    smartpm updates                      # from the daily check, with "won't run here" warnings
    smartpm outdated                     # ask every package manager now
    smartpm outdated -e winget

**2. Update one, or everything**

    smartpm upgrade winget:Git.Git
    smartpm upgrade --all --dry-run      # look first
    smartpm upgrade --all
    smartpm upgrade --all -e pip         # only one manager

**3. Upgrades that break are undone by themselves**

After each upgrade smartpm checks that the package still works, and puts the old version back if
it does not ("UNDO" in the output):

- Python packages: it imports the package, and `pip check` must not show a new conflict
  (another package needing the old version).
- npm packages: the package's commands must still parse (`node --check`; nothing is run).
- Your own tests, if you give them: they run before and after.

A check that already failed before the upgrade is never blamed on it.

    smartpm upgrade pip:django --test "pytest -q"   # your tests decide
    smartpm upgrade --all --no-verify               # no checks
    smartpm upgrade pip:x --no-rollback             # check, but keep the new version

**4. Know what changes before updating**

    smartpm upgrade pip:requests --explain

Release notes, breaking changes and which of your project files use it (with a Claude
summary when an API key is set; see `smartpm help ai`).

**4. Keep a version where it is**

    smartpm pin pip:requests             # stays at the installed version
    smartpm pin pip:requests@2.31.0
    smartpm pins                         # list
    smartpm unpin pip:requests

Pinned packages are skipped by `upgrade --all`.
"""),
    Topic("remove", "Removing software and freeing space", "uninstall, why, duplicates, clean.", """
**Remove a package**

    smartpm uninstall winget:7zip.7zip

**Is it safe to remove?**

    smartpm why pip:idna

Lists what depends on it, per manager, and says SAFE or NOT SAFE to remove.

**Same app installed twice?**

    smartpm duplicates

Finds software installed through two managers (for example git via winget and Scoop).

**Free disk space**

    smartpm clean --dry-run              # show caches and leftovers, change nothing
    smartpm clean --caches               # empty download caches
    smartpm clean --duplicates --keep winget

Everything removed is recorded; `smartpm rollback` brings a package back.

**What did an installer really do? What did the uninstall leave?**

For every app it installs (winget, Chocolatey, Scoop, GitHub, ...) smartpm compares the
computer before and after and records the footprint: startup items, services, scheduled tasks,
ports that started listening, new folders (with size), "Apps & features" entries, PATH entries.
The install output shows one line; after an uninstall smartpm lists what is still there.

    smartpm footprint                      # every recorded app
    smartpm footprint winget:Zoom.Zoom     # the details, and what is still present
    smartpm footprint winget:Zoom.Zoom --clean --dry-run
    smartpm footprint winget:Zoom.Zoom --clean      # remove the leftovers (asks first)

Only items recorded for that app are removed; folders only when they sit directly in a watched
folder (Program Files, ProgramData, AppData, your profile). Services need an admin terminal.
Everything that changed during the install is listed, so another program can show up too.
Turn recording off with `SMARTPM_NO_FOOTPRINT=1`.
"""),
    Topic("undo", "History and undo", "history, rollback, snapshots, use.", """
**See every change**

    smartpm history
    smartpm history --limit 100

Each line has a number (#), the action, the package and its version before and after.

**Undo**

    smartpm rollback          # the last change
    smartpm rollback 42       # change number 42

An install is undone by removing; an upgrade by going back to the old version; an uninstall by
installing the old version again.

**Snapshots of the whole machine**

    smartpm snapshot save before-update
    smartpm snapshot list
    smartpm snapshot diff before-update  # what changed since

**Several versions side by side** (gh: and url: apps)

    smartpm use gh:junegunn/fzf@0.74.5
"""),
    Topic("dashboard", "The dashboard", "Everything in your browser, with buttons.", """
    smartpm dashboard

Opens a page in your browser (only this computer can open it). Keep the terminal open;
Ctrl+C there stops it.

| Tab | What you do there |
|---|---|
| Overview | Which managers are ready or missing (with an Install button), counts, recent changes |
| Find & install | Search by name, by task, or type exact references; Check, Install, Copy command |
| Installed | Everything installed, with a filter and Uninstall |
| Updates | Update one, or tick several and Update selected |
| History | Every change, with Undo |

Every button shows a plan first; nothing changes until you click Confirm.
`--no-browser` only prints the link; `--port 8800` picks a fixed port.
"""),
    Topic("project", "Setting up a project you cloned", "setup: the right Python/Node versions, then dependencies.", """
In the project's folder:

    smartpm setup --dry-run      # see what it would do
    smartpm setup

smartpm reads the project's files (`.nvmrc`, `.python-version`, `package.json`,
`requirements.txt`, `pyproject.toml`, `composer.json`, `Cargo.toml`, `go.mod`, `Gemfile`,
Dockerfile hints), installs the right Node.js / Python versions just for this project (fnm and
uv, no admin needed), then the dependencies with the project's own tool and lock file.
Running it again only redoes what changed.

GPU projects: `smartpm hardware` shows the GPU, driver and CUDA, and which PyTorch /
TensorFlow / llama.cpp build smartpm will pick.
"""),
    Topic("machine", "Setting up a whole machine, or one without internet", "export, apply, bundle.", """
**Copy this machine's software to another one**

    smartpm export setup.yaml            # on the old machine
    smartpm apply setup.yaml --dry-run   # on the new machine: look first
    smartpm apply setup.yaml

`export` lists everything installed (edit the file to trim it). `apply` installs what is
missing and changes nothing that already matches; you can run it again any time.

**A machine without internet**

    smartpm bundle create setup.yaml E:\\bundle    # on a machine with internet
    smartpm bundle install E:\\bundle              # on the offline machine

Works for pip, npm and gh:/url: packages (winget, Scoop and apt can't install from files).
"""),
    Topic("safety", "How smartpm keeps you safe", "check, scan, vulnerabilities, cooldown, scripts, readiness, policy, audit, sbom.", """
| Protection | What it does | Change it |
|---|---|---|
| Safety check | Every package is checked: does it exist, is the name a look-alike of a popular one, is it new or rarely used, known malware or vulnerabilities | `--force` (not for policy) |
| Vulnerabilities | Malware or a CRITICAL advisory: BLOCK. Any other known advisory: CAUTION, with the version that fixes it | `--force`; policy `block_vulnerabilities` |

**The verdicts**

| Verdict | When | What happens |
|---|---|---|
| ALLOW | Exists, normal name, no known problem | Installs |
| CAUTION | New or rarely used, look-alike name, deprecated, or known vulnerabilities (high, medium, low) | Asks first |
| BLOCK | Does not exist, likely typosquat, reported malware, or a CRITICAL vulnerability | Refused (`--force` to override) |

Each report also gives a **risk score (0-100)** and, when there are vulnerabilities, the
**impact on this machine** (none / low / medium / high / severe) with the reasons: can it be
attacked over the network or only locally, does someone have to click, can it leak data, run
code or crash, is it a program or a library, installed for everyone or one project, is this an
admin terminal, and which version fixes it.

    smartpm check pip:requests@2.25.0   # every advisory, severity, fix, impact here
    smartpm scan                        # what is ALREADY installed here and is vulnerable
    smartpm scan --fail-on high         # exit code 2 if anything high or critical (for scripts)
    smartpm scan --fix --dry-run        # the fix plan: each package -> its fixed version
    smartpm scan --fix                  # do it (asks first); a fix that breaks a package is undone
    smartpm scan --fix --level high     # only high and critical
    smartpm scan --maintainers          # who publishes what is installed (new publisher, archived)

**Who publishes it?** A version published by someone new to an npm package (the releases
before it came from one or two other people) is CAUTION: that is how event-stream was taken
over in 2018. An archived GitHub repository is CAUTION too. `smartpm check` also notes a
deleted repository, no release for 2+ years, new maintainers and a single maintainer. Policy
`block_new_publisher: true` refuses them. Warning signs, not proof.

`smartpm scan` covers Python, npm, Rust, Ruby, PHP, Go and .NET packages (the managers with a
public vulnerability database); winget, Scoop and Chocolatey apps cannot be scanned. It also runs
with the daily update check, so the "updates available" line and the central dashboard show
vulnerable packages too.
| Cooldown | Releases younger than 7 days are skipped | `--cooldown N` |
| npm scripts | Install scripts don't run | `--allow-scripts` |
| Readiness | Stops what can't work here (Python/Node version, OS, disk, admin) | `--force` |
| Checksums | gh:/url: downloads are SHA256-checked | - |
| History | Every change can be undone | `smartpm rollback` |

**For teams**

    smartpm policy show                  # the rules in force (allowed managers, licenses...)
    smartpm audit                        # who changed what, when, with which command
    smartpm sbom inventory.json --licenses   # everything installed, CycloneDX format
"""),
    Topic("ai", "Claude suggestions (optional)", "recommend --ai and upgrade --explain.", """
Without an API key smartpm uses its own checked catalog. With one, it can also ask Claude:

    ant auth login        # or set ANTHROPIC_API_KEY
    smartpm recommend "screen recorder" --ai
    smartpm upgrade pip:django --explain

Every package Claude suggests is checked against its real registry before it is shown.
Only the task text, the OS and the list of managers are sent, never what you have installed.
`SMARTPM_LLM=off` turns it off.
"""),
    Topic("jarvis", "Voice assistant API", "serve: let a voice assistant drive smartpm.", """
    smartpm serve --show-token    # the key your assistant needs
    smartpm serve                 # API on http://127.0.0.1:8765

Your assistant calls `/v1/plan`, reads out the `say` sentence ("I will install ... Shall I go
ahead?") and calls `/v1/confirm` only after you say yes. Only this computer can reach it.
Details and a Python example: the README, section "Local API for voice assistants".
"""),
    Topic("team", "Central dashboard for many machines", "server, join, report, link, usage: every machine's load and packages in one place.", """
**What it is:** one computer runs the dashboard; every other computer joins it once. The admin
sees all machines; each person signs in and sees only their own machine: its IP address, system,
the CPU and memory each installed package uses, installed packages, updates and recent changes.

**Step 1 (admin, once): start the server**

    smartpm server start

It prints the address (for example `http://10.0.0.5:8800`), the join code and, the first time,
the admin password. Keep it running; open port 8800 in that computer's firewall.

**Step 2 (each machine, once): join**

    smartpm join http://10.0.0.5:8800

The machine joins with its smartpm license (see `smartpm help license`), so no code is needed.
If the admin started the server with `--require-join-code`, add `--code ABCD-EFGH-JKLM`.

It prints this machine's dashboard link (`http://10.0.0.5:8800/machine/<its IP>`), a username
and a password. **Save the password**: it is shown once and never stored in plain text.

**Step 3: use it.** After every install, upgrade or uninstall smartpm sends a fresh report and
prints your link. Other commands:

    smartpm link                  # your link and username again
    smartpm link --new-password   # forgot the password
    smartpm report                # send a fresh report now (--every 15 keeps sending)
    smartpm usage                 # the same load figures, here in the terminal
    smartpm activity --problems   # the errors you hit (the admin sees them too)

**Problems and help:** every smartpm command is written to a log on the machine (what ran, how
it ended, the error and the fix shown). Joined machines send the recent part with each report,
and right away after a failed command, so the admin sees under **Problems users hit** which
person hit which error, and marks it resolved once fixed. Secrets in commands (join codes,
passwords, tokens) are masked before anything is written. The admin also sees **All packages on
all machines**: every installed package with its versions and machines, and the CPU and memory
each one uses.

**No join command at all:** put the address in the smartpm policy (`dashboard:` with `server`,
and `join_code` only if the server requires one), or set `SMARTPM_SERVER` (and
`SMARTPM_JOIN_CODE`), for example by Group Policy. Then each machine joins on its first smartpm
command and prints its sign-in there.

**Leaving:** `smartpm link --leave` removes the machine and its sign-in from the dashboard (and it
does not join again by itself). `pip uninstall smartpm` cannot tell the server: such a machine
shows as **offline** after 3 days without a report, and the admin removes it with
`smartpm server remove <name>`. Reinstalling smartpm keeps the machine joined, and if its join
details were lost, it gets its old dashboard entry and username back by its license.

Admin commands: `smartpm server join-code` (--new to change it), `smartpm server users`,
`smartpm server reset-password <user>`, `smartpm server remove <machine>`. The dashboard only
shows; it cannot install anything.
Plain HTTP can be read on the network: on shared networks start the server with
`--tls-cert` and `--tls-key`.
"""),
    Topic("license", "This machine's smartpm license", "license: the smartpm.licp file, its key, and what smartpm tracked here.", """
**What it is:** on its first command smartpm creates one license file for this user on this
computer, `smartpm.licp`, in the smartpm data folder (`%LOCALAPPDATA%\\smartpm` on Windows). It
holds a key such as `SPM-ABCD-EFGH-JKLM-NPQR`.

**Reinstalling keeps it:** `pip uninstall smartpm` does not delete the data folder, so after a
reinstall smartpm finds the same file and does **not** create a new key. A new key is made only
when the file is deleted (or damaged: then the old file is kept as `smartpm.licp.bad`).

**See it and what was tracked here:**

    smartpm license            # key, file, every change made with smartpm, current load
    smartpm license --top 0    # without the load sample
    smartpm --json license     # the same for scripts

The tracking (installs, upgrades, uninstalls, CPU and memory per package) stays on this machine.

**With a central dashboard:** the license is how the machine identifies itself, so it joins
without a join code (`smartpm join <server address>`) and keeps the same dashboard entry and
username even if smartpm is reinstalled. The key is shown on the dashboard; the file's secret
part never leaves the machine except to that server.

Keep the file private: anyone who copies it can report as this machine.
"""),
    Topic("scripts", "Scripts and scheduled tasks", "--yes, --json, --silent, exit codes.", """
    smartpm --yes install git            # answer yes to every question
    smartpm --json outdated              # machine-readable output (every command)
    smartpm --silent --yes upgrade --all # print nothing; read the exit code

Options go **before** the command. Without a terminal and without `--yes`, smartpm never waits
for input: it refuses the change.

| Exit code | Meaning |
|---|---|
| 0 | everything worked |
| 1 | something failed |
| 2 | blocked (policy or safety) |
| 3 | partly worked |
"""),
    Topic("problems", "When something goes wrong", "Common messages and their fixes.", """
| You see | Do this |
|---|---|
| `'smartpm' is not recognized` | `python -m smartpm doctor --fix-path`, then open a new terminal |
| `... is not installed` (npm, cargo, ...) | Say yes when smartpm offers to install it, or run the command `smartpm doctor` shows |
| `open a new terminal` | Close the terminal, open a new one, run the same command again |
| `BLOCKED ... needs Python >=3.13` | Use the fix shown, or install without an exact version |
| `BLOCKED: open Terminal (Admin)` | Right-click Start, "Terminal (Admin)", run it there |
| `Nothing found` | `smartpm find` with another word, or `smartpm recommend "what it does"` |
| A wrong result or a crash | Run the command again with `--json` and report it with the output |
| You need to see an earlier error again | `smartpm activity --problems` (joined machines: your admin sees it too) |

`smartpm doctor` is always a good first step. The full manual: docs/MANUAL.md on GitHub.
"""),
]

#: Every command, grouped by job. Subcommands are listed as "group sub".
COMMAND_GROUPS: list[tuple[str, list[tuple[str, str]]]] = [
    ("Start here", [
        ("help", "This guide: smartpm help <topic>"),
        ("doctor", "Which package managers are ready; --fix-path if 'smartpm' is not recognized"),
        ("dashboard", "Everything in your browser, with buttons"),
    ]),
    ("Find packages", [
        ("find", "Search every manager; best match first, with the install command"),
        ("search", "Raw search results per manager"),
        ("recommend", "Suggestions for a task (\"pdf editor\")"),
        ("info", "Details of one package"),
        ("check", "Safety verdict only (ALLOW / CAUTION / BLOCK), vulnerabilities and their impact"),
        ("scan", "Installed packages with known vulnerabilities, impact here, and the fix (--fix upgrades them)"),
    ]),
    ("Install, update, remove", [
        ("install", "Install packages (--dry-run to look first)"),
        ("upgrade", "Update packages, or --all; a package that breaks is put back"),
        ("uninstall", "Remove packages (and see what they left behind)"),
        ("footprint", "What an app install changed here, what an uninstall left, --clean"),
        ("use", "Switch a gh:/url: app to another installed version"),
        ("list", "What is installed"),
        ("updates", "Waiting updates and which won't run here (daily check)"),
        ("outdated", "What can be updated"),
    ]),
    ("Undo and history", [
        ("history", "Every change smartpm made"),
        ("activity", "Every smartpm command run here, and the errors it hit (--problems)"),
        ("rollback", "Undo a change"),
        ("pin", "Keep a package at a version"),
        ("unpin", "Remove a pin"),
        ("pins", "List pins"),
        ("snapshot save", "Record the whole machine"),
        ("snapshot list", "List snapshots"),
        ("snapshot diff", "What changed since a snapshot"),
    ]),
    ("Clean up", [
        ("why", "What depends on a package; safe to remove?"),
        ("duplicates", "Software installed through two managers"),
        ("clean", "Caches, unused dependencies, duplicates"),
    ]),
    ("Projects and machines", [
        ("setup", "Get a cloned project ready (right Python/Node, dependencies)"),
        ("hardware", "GPU, driver, CUDA; which builds smartpm picks"),
        ("export", "Write this machine's packages to a file"),
        ("apply", "Make a machine match a file"),
        ("bundle create", "Download packages for an offline machine"),
        ("bundle install", "Install them without internet"),
    ]),
    ("Teams and safety", [
        ("policy show", "The rules in force"),
        ("audit", "Who changed what, when"),
        ("sbom", "Everything installed, as a CycloneDX file"),
    ]),
    ("Central dashboard (many machines)", [
        ("server start", "Run the dashboard for all machines (admin)"),
        ("server join-code", "The code machines need to join"),
        ("server users", "Sign-ins and their machines"),
        ("server reset-password", "A new password for a user"),
        ("server remove", "Take a machine off the dashboard"),
        ("join", "Connect this machine (by its license, or --code); shows link, username, password"),
        ("report", "Send this machine's load and packages now"),
        ("link", "This machine's dashboard link; --new-password; --leave"),
        ("usage", "CPU, memory and disk, and the load of each package"),
        ("license", "This machine's license key (smartpm.licp) and what was tracked here"),
    ]),
    ("smartpm itself", [
        ("serve", "Local API for a voice assistant"),
        ("self-update", "Update smartpm"),
        ("completion", "Tab completion for your shell"),
    ]),
]

#: Words people may type instead of a topic key.
ALIASES = {
    "begin": "start", "quickstart": "start", "getting-started": "start", "first": "start",
    "search": "find", "name": "find", "package-name": "find", "recommend": "find", "info": "find", "check": "find",
    "add": "install", "dry-run": "install", "version": "install",
    "prefix": "names", "prefixes": "names", "reference": "names", "refs": "names", "ecosystems": "names",
    "upgrade": "update", "updates": "update", "notification": "update", "notify": "update", "outdated": "update", "pin": "update", "pins": "update", "unpin": "update",
    "uninstall": "remove", "footprint": "remove", "leftovers": "remove", "startup": "remove", "delete": "remove", "clean": "remove", "why": "remove", "duplicates": "remove",
    "rollback": "undo", "history": "undo", "snapshot": "undo", "use": "undo",
    "ui": "dashboard", "browser": "dashboard", "web": "dashboard",
    "setup": "project", "hardware": "project", "gpu": "project",
    "export": "machine", "apply": "machine", "bundle": "machine", "offline": "machine",
    "policy": "safety", "audit": "safety", "sbom": "safety", "security": "safety",
    "scan": "safety", "vulnerability": "safety", "vulnerabilities": "safety", "cve": "safety", "malware": "safety", "maintainer": "safety", "maintainers": "safety", "publisher": "safety",
    "claude": "ai", "llm": "ai", "explain": "ai",
    "serve": "jarvis", "voice": "jarvis", "api": "jarvis",
    "server": "team", "join": "team", "report": "team", "link": "team", "usage": "team", "fleet": "team",
    "admin": "team", "machines": "team", "load": "team", "password": "team", "login": "team",
    "licp": "license", "licence": "license", "key": "license", "tracking": "license",
    "json": "scripts", "yes": "scripts", "silent": "scripts", "exit-codes": "scripts", "automation": "scripts",
    "doctor": "problems", "activity": "problems", "error": "problems", "errors": "problems", "troubleshooting": "problems", "fix-path": "problems",
    "manual": "start", "self-update": "start",
}


def topic(key: str) -> Topic | None:
    key = key.strip().lower()
    key = ALIASES.get(key, key)
    return next((t for t in TOPICS if t.key == key), None)
