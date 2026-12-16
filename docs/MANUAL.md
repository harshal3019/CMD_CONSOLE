# smartpm user manual

This manual shows how to install smartpm and use it day to day, step by step. For the full
reference (every option, the architecture, how each feature was tested) see the
[README](../README.md).

- [1. Install smartpm](#1-install-smartpm)
- [2. First run](#2-first-run)
- [2a. The dashboard (everything in your browser)](#2a-the-dashboard-everything-in-your-browser)
- [3. Naming packages](#3-naming-packages)
- [4. Everyday commands](#4-everyday-commands)
- [5. Undo, pins and history](#5-undo-pins-and-history)
- [6. Safety features](#6-safety-features)
- [7. Set up a whole machine from a file](#7-set-up-a-whole-machine-from-a-file)
- [8. Set up a cloned project](#8-set-up-a-cloned-project)
- [9. GPU-aware installs](#9-gpu-aware-installs)
- [10. Machines without internet](#10-machines-without-internet)
- [11. Free up disk space](#11-free-up-disk-space)
- [12. Claude suggestions (optional)](#12-claude-suggestions-optional)
- [13. Voice assistant API](#13-voice-assistant-api)
- [13a. One dashboard for all machines](#13a-one-dashboard-for-all-machines)
- [13b. This machine's license (smartpm.licp)](#13b-this-machines-license-smartpmlicp)
- [14. Policies for a team or company](#14-policies-for-a-team-or-company)
- [15. Scripts and scheduled tasks](#15-scripts-and-scheduled-tasks)
- [16. Where smartpm keeps its files](#16-where-smartpm-keeps-its-files)
- [17. Troubleshooting](#17-troubleshooting)

---

## 1. Install smartpm

Pick **one** way.

### a) Standalone exe (Windows, no Python needed)

Download `smartpm-<version>-windows-x64.exe` from the
[releases page](https://github.com/harshal3019/CMD_CONSOLE/releases), rename it to `smartpm.exe`
and put it in a folder that is on your PATH. The exe is not code-signed, so Windows may show
"Windows protected your PC": click **More info -> Run anyway**.

Once smartpm is accepted into winget (not there yet), this will also work:

```powershell
winget install harshal3019.smartpm
```

### b) With Python 3.10 or newer (Windows, Linux, macOS)

```powershell
pipx install smartpm          # recommended: its own isolated environment, PATH handled for you
# or
python -m pip install smartpm
```

No pipx yet? `python -m pip install --user pipx`, then `python -m pipx ensurepath`, then open a
new terminal.

### c) From the source code (latest, unreleased changes)

```powershell
git clone https://github.com/harshal3019/CMD_CONSOLE.git
cd CMD_CONSOLE
python -m pip install -e .
```

`-e` means "editable": when you `git pull` new code, smartpm uses it straight away.

### "'smartpm' is not recognized"?

This is the most common first problem. smartpm installed fine, but pip put the `smartpm` command
in a folder that is not on your PATH, typically
`C:\Users\<you>\AppData\Roaming\Python\Python313\Scripts` (pip shows a yellow
"... which is not on PATH" warning when it happens). Fix it once:

```powershell
python -m smartpm doctor --fix-path      # adds that folder to your user PATH, no admin needed
```

Then **close the terminal and open a new one**, and `smartpm` works. Until then, every command
also works as `python -m smartpm ...` (for example `python -m smartpm doctor`).
`smartpm doctor` warns about this whenever it happens.

Don't use `setx PATH ...` for this: it cuts a long PATH at 1024 characters.

### Check it works

```powershell
smartpm --version
smartpm doctor
```

### Optional: tab completion

```powershell
smartpm --install-completion     # then open a new terminal
```

Now `smartpm ins<Tab>` completes to `smartpm install`.

### Update smartpm later

```powershell
smartpm self-update --check      # is there a newer version?
smartpm self-update              # update it the same way it was installed
```

---

## 2. First run

```powershell
smartpm doctor
```

`doctor` lists every package manager smartpm knows (winget, Scoop, Chocolatey, pip, npm, cargo,
...), which ones are installed on this machine, and the exact command to install a missing one.
smartpm does not replace these tools; it drives them for you, safely and with undo.

Lost? smartpm has this guide built in:

```powershell
smartpm help                 # topics and a quick start
smartpm help find            # how to find a package's name, step by step
smartpm help install         # how an install works
smartpm help commands        # every command, grouped by what it is for
smartpm help upgrade         # what one command does
```

Try a few read-only commands; they change nothing:

```powershell
smartpm find 7zip                # find a package; shows the command to install each hit
smartpm info pip:requests        # details from the registry
smartpm check pip:requests       # safety verdict: ALLOW / CAUTION / BLOCK
smartpm list                     # everything installed, all managers
smartpm outdated                 # what can be upgraded
```

---

## 2a. The dashboard (everything in your browser)

Prefer buttons to commands? Run:

```powershell
smartpm dashboard
```

Your browser opens a page (only this computer can open it) with five tabs:

| Tab | What you see and do |
|---|---|
| Overview | Which package managers are ready or missing (with the command to add one, and a Copy button), how many packages are installed, how many updates are waiting, the last changes |
| Find & install | Search by name, find software by task ("pdf editor"), or type exact references (`winget:7zip.7zip pip:requests@2.31.0`). **Check** shows the safety verdict; **Install** shows the plan |
| Installed | Everything installed by every manager, with a filter and **Uninstall** |
| Updates | Every available update; tick several and click **Update selected** (up to 20), pinned packages are left alone |
| History | Every change smartpm made, with **Undo** |

Every button first shows a **plan**: what will change, the safety verdict, and whether it fits this
computer (Python version, OS, disk space, admin rights). Nothing changes until you click
**Confirm**. Something that can't work here shows "won't do" with the reason and the fix.

Keep the terminal window open while you use the page; **Ctrl+C** there stops the dashboard. The
link contains a one-time key, so it stops working when smartpm stops; run `smartpm dashboard`
again for a new one. `--no-browser` only prints the link; `--port 8800` picks a fixed port.

---

## 3. Naming packages

A package is written as:

```
[manager:]name[@version]
```

| You type | Means |
|---|---|
| `git` | find "git" in the app managers (winget, then Scoop, then Chocolatey on Windows) |
| `winget:Git.Git` | exactly this winget id |
| `pip:requests` | the latest requests from PyPI |
| `pip:requests@2.31.0` | exactly that version (installs, upgrades or downgrades) |
| `npm:typescript` | a global npm package |
| `scoop:extras/vscode` | Scoop, from the extras bucket |
| `cargo:ripgrep`, `go:...`, `gem:rake`, `dotnet:dotnet-ef` | other language managers |
| `apt:git`, `dnf:git`, `pacman:git`, `brew:git` | Linux / macOS system packages |
| `gh:junegunn/fzf` | the latest release from a GitHub repository |
| `gh:junegunn/fzf@0.74.5` | that release |
| `https://example.com/tool-1.2.0-windows-x64.zip` | one file from a URL |

The README has the full list of prefixes and their short forms.

---

## 4. Everyday commands

### Install

```powershell
smartpm install git npm:typescript pip:requests@2.31.0
```

**No Node.js (or Python, Rust, Go...)?** You don't have to install it yourself. When an `npm:`
package needs Node.js and it isn't there, smartpm asks "Install Node.js first?". Say `y` and it
installs Node.js, then your package. `smartpm doctor` shows the same one command for every missing
manager (for example `smartpm install winget:OpenJS.NodeJS.LTS`). If smartpm then says "open a new
terminal", do that and run the same command again.

smartpm then, for each package:
1. checks it (safety check, your policy, and whether it fits this machine: Python/Node version,
   OS build, disk space, admin rights),
2. shows the plan (what will be installed, which version, from where),
3. acts on the safety verdict:
   - **ALLOW**: installs right away,
   - **CAUTION**: asks "Install ... despite CAUTION?" first (type `y`),
   - **BLOCK**, or a plan that can't work here: stops and tells you why and how to fix it.

To look before anything is installed, use `--dry-run` first (below).

See the plan without changing anything:

```powershell
smartpm install pip:requests --dry-run
```

Answer every question with yes (for scripts): put `--yes` (or `-y`) **before** the command:

```powershell
smartpm --yes install git
```

### Upgrade

You don't have to remember to look: once a day smartpm checks for updates in the background, and
any smartpm command then shows one line (at most every 6 hours):

```text
smartpm: 5 updates available, 1 of them won't run on this machine. Details: smartpm updates
```

`smartpm updates` lists them and, for Python and Node.js packages, says which new version would
not run on this computer and how to fix it. `smartpm updates --refresh` checks right now. If you
use the central dashboard, the admin sees the same per computer (an "issues" badge). To turn the
line off, set the environment variable `SMARTPM_NO_UPDATE_CHECK=1`.

```powershell
smartpm updates                      # what is waiting, and what won't run here
smartpm outdated                     # what is old
smartpm upgrade pip:requests         # one package
smartpm upgrade --all                # everything (pinned packages are skipped)
smartpm upgrade --all -e npm         # only npm packages
smartpm upgrade pip:requests --explain   # what changed in the new version, then asks
smartpm upgrade --all --dry-run      # what would be upgraded; nothing changes
```

**Upgrades that break are undone by themselves.** After each upgrade smartpm checks that the
package still works and, if not, puts the old version back. The output then says `UNDO`, with the
reason and the command to keep the new version anyway.

| Check | What it does |
|---|---|
| Python packages | Imports the package, and runs `pip check`: a new conflict (another package needs the old version) counts as broken |
| npm packages | The package's commands must still parse (`node --check`; nothing is run) |
| Your tests (`--test`) | Your own command, for example `--test "pytest -q"`, runs before and after the upgrade |
| Every manager | The new version must really be installed |

A check that already failed before the upgrade is not blamed on it. Other managers (winget,
Scoop, ...) get the version check and your tests.

```powershell
smartpm upgrade pip:django --test "pytest -q"   # your tests decide
smartpm upgrade --all --no-verify               # skip the checks
smartpm upgrade pip:x --no-rollback             # check, but keep the new version
```

### Remove

```powershell
smartpm uninstall npm:typescript
smartpm why pip:idna      # first: does anything still need it?
```

### What did an installer really do? (footprint)

For every app smartpm installs (winget, Chocolatey, Scoop, GitHub, ...) it looks at the computer
before and after, and keeps the difference:

| Recorded | Examples |
|---|---|
| Startup items | Run registry keys, Startup folder shortcuts |
| Services | A new Windows service, with its start type |
| Scheduled tasks | Updaters in Task Scheduler |
| Listening ports | A program that opened TCP 5939 |
| New folders | In Program Files, ProgramData, AppData or your profile, with size |
| Apps & features, PATH | A new uninstall entry, a new PATH folder |

The install prints one line, for example `Changed during the install: 1 service, 2 startup items,
listening on TCP 5939, 1 folder (312.4 MB)`. After `smartpm uninstall`, smartpm checks each recorded
item again and tells you what is still there.

```powershell
smartpm footprint                                   # every recorded app
smartpm footprint winget:Zoom.Zoom                  # details: each item, present or gone
smartpm footprint winget:Zoom.Zoom --clean --dry-run
smartpm footprint winget:Zoom.Zoom --clean          # remove the leftovers (asks first)
```

`--clean` only removes items recorded for that app, only after it is uninstalled, and folders only
when they sit directly inside one of the watched folders. Services need an admin terminal;
"Apps & features" entries and machine PATH entries are only reported. Everything that changed
during the install is recorded, so another program that changed something at the same moment can
appear too: read the list before cleaning. Set `SMARTPM_NO_FOOTPRINT=1` to turn recording off.
Packages installed before this version have no footprint.

### Find a package and get its install command

```powershell
smartpm find 7zip
smartpm find pdf reader          # several words are fine
smartpm find requests -e pip     # only one package manager
```

`find` searches every package manager on this computer at once and lists the best matches first,
each with the exact command to install it:

```text
#  Install command                    Version  About
1  smartpm install winget:7zip.7zip   26.06    7-Zip
2  smartpm install gh:ip7z/7zip                7-Zip
3  smartpm install npm:7zip-binaries  0.0.5    7zip binaries for node.js project
```

Copy a command and run it. In a terminal, `find` also asks "Install one now? Type its number": type
`1` and Enter to install the first one (you still see the plan and the safety check), or just
press Enter to skip. Managers that are not installed are listed as "Not searched"; `smartpm doctor`
shows how to add them. The dashboard's **Find & install** tab uses the same search and has a
**Copy command** button.

### Find software for a job

```powershell
smartpm recommend "pdf editor"
smartpm recommend "json in terminal" --explain-score
```

### Other useful commands

```powershell
smartpm duplicates        # the same app installed by two managers (e.g. git via winget AND scoop)
smartpm hardware          # your GPU, driver and CUDA/Vulkan support
smartpm sbom sbom.json    # list of everything installed, in the CycloneDX format
smartpm --help            # all commands
smartpm install --help    # all options of one command
```

---

## 5. Undo, pins and history

Every change is recorded.

```powershell
smartpm history           # newest first, with from -> to versions
smartpm rollback          # undo the last change
smartpm rollback 12       # undo change number 12 from history
```

Rollback reinstalls the previous version, or removes what was newly installed.

Pins stop a package from being upgraded:

```powershell
smartpm pin pip:requests          # keep the version installed now
smartpm pin pip:requests@2.31.0   # keep this version
smartpm pins                      # list pins
smartpm unpin pip:requests
```

Snapshots record the whole machine so you can compare later:

```powershell
smartpm snapshot save before-update
smartpm snapshot diff before-update
smartpm snapshot list
```

Several versions of a GitHub/URL app can be installed side by side; switch with:

```powershell
smartpm use gh:junegunn/fzf@0.74.5
```

---

## 6. Safety features

These are on by default; you don't need to do anything.

| Feature | What it does | How to change it |
|---|---|---|
| Safety check | Every install is checked first: package age, downloads, look-alike names of popular packages (typosquatting), known malware, and known vulnerabilities of the exact version. BLOCK stops the install. | `--force` installs anyway (not recommended) |
| Update cooldown | Releases younger than 7 days are skipped; the newest older release is used. Most malicious releases are pulled within days. | `--cooldown 0` turns it off once; `--cooldown 14` waits longer |
| npm install scripts | npm packages are installed with their install scripts turned off. | `--allow-scripts` |
| Checksums | GitHub/URL downloads are checked with SHA256; a mismatch installs nothing. | - |

Exact versions you ask for (`pip:requests@2.31.0`) are never changed by the cooldown.

### Known vulnerabilities: is it dangerous here?

| What smartpm finds | Result |
|---|---|
| Malware advisory, or a package that does not exist | BLOCK |
| A **critical** vulnerability in the version to install | BLOCK (`--force` overrides) |
| High / medium / low vulnerabilities | CAUTION: smartpm asks first and shows the fixed version |
| New, rarely used **and** runs install scripts | CAUTION (a common malware pattern) |
| A new publisher for this version (npm) | CAUTION: "published by X, but the releases before it by Y" |
| Its GitHub repository is archived | CAUTION: nobody fixes it any more |
| Nothing found | ALLOW |

`smartpm check <pkg>` shows the details: every advisory with its severity, CVSS score and fixed
version, a **risk** from 0 to 100, and the **impact on this machine** (none / low / medium / high /
severe) with the reasons: can it be attacked over the network or only by someone already on this
PC, what it affects (your data, running code, crashes), is it a program or a library inside your
own code, global or one project, and are you in an admin terminal.

```text
smartpm check pip:requests@2.25.0      # CAUTION, risk 61, 4 medium, fixed in 2.33.0, impact LOW
smartpm scan                            # every installed package, worst first, with fix commands
smartpm scan --fail-on high             # exit code 2 if anything high or critical (for scripts)
smartpm scan --fix --dry-run            # the plan: each vulnerable package -> its fixed version
smartpm scan --fix                      # do it (asks first)
smartpm scan --fix --level high         # only high and critical
```

`scan --fix` installs the fixed version of each package, one by one, with the same checks as an
upgrade: a fixed version that breaks something here is undone and listed as "rolled back".
Packages without a fixed version (and known malware) are listed with the command to remove them.

### Who publishes it? (maintainer risk)

Some attacks change the people, not the code: a package handed to a stranger (event-stream, 2018),
or a maintainer's account taken over (ua-parser-js, 2021). There was no CVE at the time, so a
vulnerability check cannot see them. smartpm looks at who publishes the package:

```text
> smartpm check npm:event-stream@3.3.5
CAUTION  npm:event-stream   risk 40/100
  - 3.3.5 was published by 'right9ctrl', but the 18 release(s) before it by 'dominictarr':
    a new publisher. Check that the hand-over is genuine (event-stream was taken over like this in 2018).
  - Its source repository github.com/dominictarr/event-stream is archived (read-only): nobody fixes it any more.
  Maintainers: published by right9ctrl; repository dominictarr/event-stream (archived)
```

- npm packages: the publisher of each version is compared with the 20 releases before it. Publishing
  from CI (GitHub Actions) and big teams are only notes.
- Python packages: PyPI does not say who uploaded a version, so only the repository (archived or
  deleted) and "no release for 2+ years" are checked.
- `smartpm scan --maintainers` checks what is already installed. Without a GitHub token only 40
  repositories are checked per run (GitHub allows 60 requests an hour); set `GITHUB_TOKEN` for all.
- Policy `block_new_publisher: true` refuses such versions instead of asking.

These are warning signs, not proof: maintainers change for good reasons too. Read the reason, look
at the package's page, then decide.

Covered: Python, Node.js, Rust, Go, Ruby, .NET and PHP packages (data from osv.dev). winget, Scoop,
Chocolatey and Linux system packages have no public advisory database and are shown as
"not scanned". The daily update check also runs the scan, so any command tells you when installed
packages are vulnerable, and the central dashboard shows them per machine.

### Will it install here? (readiness)

Before installing, smartpm also checks this machine. You don't need a separate command:
`smartpm install <pkg> --dry-run` shows the result without changing anything.

| Check | If it fails |
|---|---|
| Needs a newer Python / Node.js than you have | "latest": smartpm picks the newest version that works with yours and says so. An exact version: BLOCKED, with how to get the right Python (`uv python install 3.13`). npm: a warning. |
| No ready-made build for this OS / CPU / Python | Only source code: WARNING, a C/C++ compiler is needed. Nothing for this OS (e.g. a macOS-only package on Windows): BLOCKED. |
| Disk space | Not enough even for the download: BLOCKED. Low: WARNING, try `smartpm clean`. |
| Admin rights | Chocolatey without an admin terminal: BLOCKED, open "Terminal (Admin)". apt/dnf/pacman: WARNING, run `sudo -v` first. |

Example:

```text
> smartpm install pip:sphinx@9.2.0 --dry-run
error: Won't install pypi:sphinx: 9.2.0 needs Python >=3.13; you have 3.12.
hint: Install Python 3.13 (uv python install 3.13 ...) (or try anyway: smartpm install ... --force)
```

The exit code is 2 (blocked). A picture of all checks: [FLOWS.md, section 3](FLOWS.md#3-readiness-will-it-install-here).

---

## 7. Set up a whole machine from a file

Write `setup.yaml`:

```yaml
version: 1
packages:                      # on every OS
  - pip:httpie
  - gh:junegunn/fzf@0.74.5
  - ref: npm:typescript
    pin: true
os:
  windows:
    packages: [winget:Git.Git, winget:Microsoft.VisualStudioCode]
  linux:
    packages: [apt:git]
```

Then:

```powershell
smartpm apply setup.yaml --dry-run     # only show the plan
smartpm apply setup.yaml               # do it (asks first)
smartpm --yes apply setup.yaml         # do it without asking (new PCs, scripts)
```

Running it again changes nothing ("Nothing to do"), so it is safe to run every day.

Make a setup file from a machine you already like:

```powershell
smartpm export my-pc.yaml
```

(It lists *everything*, including system runtimes; delete the lines you don't want.)

---

## 8. Set up a cloned project

In any cloned repository:

```powershell
cd my-project
smartpm setup --dry-run     # see what it would do
smartpm setup               # do it
```

smartpm reads files like `.nvmrc`, `.python-version`, `package.json`, `requirements.txt`,
`pyproject.toml`, `composer.json`, `Cargo.toml`, `go.mod`, `Gemfile` and `Dockerfile`, then:

- installs the right **Node** version with fnm and the right **Python** version with uv (both are
  installed for you if missing, no admin needed),
- installs the dependencies with the project's own tool (npm, pnpm, yarn, uv, poetry, composer,
  cargo, ...).

Run it again after a `git pull`: only the steps whose files changed run again.

---

## 9. GPU-aware installs

```powershell
smartpm hardware
```

shows your GPU and which build smartpm will pick. Then normal installs choose the right build:

```powershell
smartpm install pip:torch              # CUDA build if your NVIDIA driver supports it, else CPU
smartpm install gh:ggml-org/llama.cpp  # CUDA / ROCm / Vulkan / Metal / CPU build
```

If your driver is too old, smartpm warns you and tells you what to update.

---

## 10. Machines without internet

On a machine **with** internet (same OS and CPU type as the target):

```powershell
smartpm bundle create setup.yaml D:\bundle     # D:\bundle must be empty or new
```

Copy the folder (USB drive, LAN share) to the offline machine, then there:

```powershell
smartpm bundle install D:\bundle
```

Every file is checked against the checksums in `bundle.json` first. Supported: PyPI and npm
packages (with all their dependencies) and GitHub/URL downloads. winget, Scoop, Chocolatey and
apt items are listed as skipped, because those tools can't install from local files.

---

## 11. Free up disk space

```powershell
smartpm clean --dry-run                 # only show sizes
smartpm clean --caches                  # empty the package-manager caches
smartpm clean --orphans                 # remove unused dependencies (apt, dnf, pacman, brew)
smartpm clean --duplicates --keep winget   # remove second copies, keep the winget one
smartpm clean --caches -e pypi          # only pip's cache
```

---

## 12. Claude suggestions (optional)

Without this, smartpm uses its built-in, verified catalog. With it, `recommend` and
`upgrade --explain` also ask Claude.

1. Get a key from the Claude Console (console.anthropic.com).
2. Set it:

   ```powershell
   setx ANTHROPIC_API_KEY "sk-ant-..."     # then open a new terminal
   ```

3. Use it:

   ```powershell
   smartpm recommend "edit videos" --ai
   smartpm upgrade pip:requests --explain
   ```

Every package Claude suggests is checked against its real registry before it is shown. Only your
question, the OS name and the list of managers are sent, never what you have installed. Turn it off
with `SMARTPM_LLM=off`.

---

## 13. Voice assistant API

`smartpm serve` lets another program on **this** computer (for example a voice assistant) use
smartpm over HTTP.

```powershell
smartpm serve --show-token      # copy this token into your assistant
smartpm serve                   # runs on http://127.0.0.1:8765 until Ctrl+C
```

The flow: the assistant asks for a **plan**, reads the sentence in `say` aloud, and only after you
say yes calls **confirm**.

```python
import httpx
H = {"Authorization": "Bearer " + TOKEN}
plan = httpx.post("http://127.0.0.1:8765/v1/plan",
                  json={"action": "install", "refs": ["7zip"]}, headers=H).json()
speak(plan["say"])               # "I will install ... Shall I go ahead?"
if user_said_yes():
    httpx.post("http://127.0.0.1:8765/v1/confirm", json={"plan_id": plan["plan_id"]}, headers=H)
```

Other calls: `POST /v1/recommend` `{"task": "pdf editor"}`, `POST /v1/check`
`{"ref": "pip:requests"}`, `GET /v1/history`, `GET /v1/health`. A plan works once, within 5
minutes. Only programs on this computer can connect; every call except health needs the token.
`smartpm serve --new-token` replaces a leaked token.

---

## 13a. One dashboard for all machines

Use this when you look after several computers (an office, a lab). One computer runs the
dashboard; the others join it once.

**On the admin computer (once):**

```powershell
smartpm server start
```

It prints the address to share (for example `http://10.0.0.5:8800`), the **join code**, and the
first time the **admin username and password**. Save the password: it is shown only once. Keep
the window open (or run it as a scheduled task) and allow port 8800 in Windows Firewall.

**On every other computer (once):**

```powershell
smartpm join http://10.0.0.5:8800
```

The computer joins with its smartpm license (see [13b](#13b-this-machines-license-smartpmlicp)),
so no code is needed. If the admin started the server with `--require-join-code`, add
`--code ABCD-EFGH-JKLM`.

It prints this computer's own link, `http://10.0.0.5:8800/machine/<its IP address>`, a username
and a password. **Save the password**; it is shown once. Open the link and sign in: you see only
this computer. The admin signs in with the admin account and sees every computer.

**What the dashboard shows:** the IP address, OS, processor, memory, disks, CPU and memory over
time, which installed package is using how much CPU and memory, every installed package, waiting
updates (with the `smartpm upgrade` command), recent changes, the smartpm commands run there and
**the errors the person hit** (with the fix smartpm showed, or the file and line of a smartpm crash).

The admin's page also has **Problems users hit** (every machine, last 14 days, newest first; press
**Mark resolved** after helping) and **All packages on all machines** (each package with its
versions and which computers have it; a second tab shows which packages use the most CPU and
memory). A failed command reaches the dashboard within a couple of minutes, without waiting for
the next install. Join codes, passwords and tokens typed in commands are masked first.

**Downloads and usage** (admin page; each user sees their own on their machine page): pick 7 days,
30 days, 90 days or 1 year. It shows how many packages were installed, upgraded, uninstalled,
failed (started but did not finish) and blocked (smartpm refused: policy, safety, wrong OS), a chart per day (hover a day for its numbers, or open the table under it), and tabs:

| Tab | What it lists |
|---|---|
| Most installed | Each package: times installed, upgraded, uninstalled, failed, blocked; on how many machines; by whom; when last |
| Most used | Packages whose programs were running: on how many machine-days, average CPU and memory |
| Most looked up | Packages people checked with `smartpm info`, `search` or `why` |
| By user | Installs, upgrades, uninstalls, failed, blocked and commands per person |
| Every change | Each install, upgrade and uninstall: when, which package and version, which machine and user |
| Commands | How often each smartpm command ran, and how often with an error |

The server keeps these records for 400 days. A computer reports after each change, after an
error, and at most once an hour while smartpm is used, so a computer that is switched off or not
using smartpm adds nothing until it reports again.

**Every day:** nothing to do. After each install, upgrade or uninstall smartpm updates the
dashboard and prints `Your dashboard: <link>`. Other commands:

| Command | What it does |
|---|---|
| `smartpm link` | Your link and username again |
| `smartpm link --new-password` | Forgot the password: get a new one |
| `smartpm report` | Send fresh figures now (`--every 15`: every 15 minutes) |
| `smartpm usage` | The same load figures in this terminal |
| `smartpm activity --problems` | The errors smartpm hit on this computer (what your admin sees) |
| `smartpm link --leave` | Leave the dashboard (the server removes this computer) |
| `smartpm server join-code --new` | (admin) a new join code; the old one stops working |
| `smartpm server users` | (admin) every sign-in and its computer |
| `smartpm server reset-password <user>` | (admin) a new password for someone |
| `smartpm server remove <computer>` | (admin) take a computer off the dashboard |

**Skip the join command on every computer:** the admin (or IT) adds this to the company smartpm
policy, or sets the environment variable `SMARTPM_SERVER` on every computer (plus
`SMARTPM_JOIN_CODE` if the server requires codes), for example by Group Policy:

```yaml
dashboard:
  server: http://10.0.0.5:8800
```

Then the first smartpm command on each computer (any command, e.g. `smartpm doctor`) joins it and
prints the link, username and password once.

**Removing a computer:** on that computer run `smartpm link --leave`; it disappears from the
dashboard and does not join again by itself. If smartpm was simply uninstalled, the computer shows
as **offline** after 3 days without a report; the admin removes it with
`smartpm server remove <computer name>`.

The dashboard only shows information; it cannot install or remove anything. On a shared network,
start the server with `--tls-cert` and `--tls-key` so passwords travel encrypted.

---

## 13b. This machine's license (smartpm.licp)

The first time you run any smartpm command, it creates a license for you on this computer and says
so once:

```text
smartpm license created for this machine: SPM-ABCD-EFGH-JKLM-NPQR
  Saved in C:\Users\<you>\AppData\Local\smartpm\smartpm.licp. Reinstalling smartpm reuses it.
```

**Reinstalling does not make a new one.** `pip uninstall smartpm` does not delete that folder, so
after `pip install smartpm` the same file is found and the same key is used. A new key is made only
if you delete the file. (If the file is damaged or edited, smartpm keeps it as `smartpm.licp.bad`
and creates a new one.)

**See your license and what was tracked:**

```powershell
smartpm license            # key, file, every change made with smartpm here, current load
smartpm license --top 0    # skip the load sample
smartpm --json license     # for scripts
```

The tracking stays on this computer. `smartpm doctor` and `smartpm dashboard` show the key too.

**With a central dashboard** ([13a](#13a-one-dashboard-for-all-machines)) the license is how the
computer identifies itself: it joins without a code, and if smartpm is reinstalled (or its join
details are lost) it gets its old dashboard entry and username back; the old password keeps
working. The admin sees each computer's key on the dashboard.

Keep `smartpm.licp` private: it contains a secret, and anyone with a copy can report as this
computer. Two people on one computer each get their own license (it lives in each user's folder).

---

## 14. Policies for a team or company

A policy file decides what may be installed. Save it as `policy.yaml`:

```yaml
ecosystems:
  deny: [msstore]
packages:
  deny: ["npm:event-stream"]
min_verdict: ALLOW            # refuse CAUTION too, not only BLOCK
cooldown_days: 7
block_vulnerabilities: high   # refuse versions with a high or critical vulnerability (cannot be forced)
block_new_publisher: true     # refuse a version from a new publisher or an archived repository
licenses:
  deny: ["GPL-*", "AGPL-*"]
```

Put it in one of these places (first one found wins):

1. the path or https URL in the `SMARTPM_POLICY` environment variable,
2. `C:\ProgramData\smartpm\policy.yaml` (Windows, whole machine) or `/etc/smartpm/policy.yaml`,
3. `policy.yaml` in smartpm's own folder (see section 16).

```powershell
smartpm policy show          # which policy is active, and from where
smartpm audit                # who changed what, when, with which command
```

`--force` never overrides a policy. A broken policy file blocks all installs until it's fixed.

---

## 15. Scripts and scheduled tasks

Global options go **before** the command:

```powershell
smartpm --yes --silent upgrade --all      # no questions, no output
smartpm --json outdated                   # machine-readable output
smartpm --no-color list > packages.txt
```

Check the exit code (`$LASTEXITCODE` in PowerShell, `$?` in bash):

| Code | Meaning |
|---|---|
| 0 | success |
| 1 | failed |
| 2 | blocked (policy, safety check or pin) |
| 3 | partly done (some packages worked, some didn't) |

Without `--yes`, a script that can't answer a question is refused (exit 1) instead of hanging.

Example: Windows scheduled task every night:

```powershell
schtasks /Create /SC DAILY /ST 02:00 /TN "smartpm upgrade" /TR "smartpm --yes --silent upgrade --all"
```

---

## 16. Where smartpm keeps its files

| What | Windows | Linux / macOS |
|---|---|---|
| History, pins, settings, caches, policy.yaml, API token, license (`smartpm.licp`) | `%LOCALAPPDATA%\smartpm` | `~/.local/share/smartpm` |
| Apps from GitHub/URL installs | `...\smartpm\apps\<app>\<version>` | same, under the folder above |
| Their commands (added to your PATH once) | `...\smartpm\bin` | same |

Useful environment variables:

| Variable | Does |
|---|---|
| `SMARTPM_HOME` | use another folder instead of the one above |
| `SMARTPM_POLICY` | policy file path or https URL |
| `SMARTPM_SERVER` | central dashboard to join automatically (`SMARTPM_JOIN_CODE` if it needs a code) |
| `SMARTPM_NO_UPDATE_CHECK=1` | no daily update check and no "updates available" line |
| `GITHUB_TOKEN` | more GitHub API requests per hour (60 → 5,000); sent only to api.github.com |
| `ANTHROPIC_API_KEY` | enables the Claude features |
| `SMARTPM_LLM=off` | turns the Claude features off |
| `NO_COLOR=1` | no colours |

To remove smartpm completely: `pipx uninstall smartpm` / `pip uninstall smartpm` /
`winget uninstall harshal3019.smartpm`, then delete the folder above.

---

## 17. Troubleshooting

| Problem | Fix |
|---|---|
| `smartpm` is not recognized | `python -m smartpm doctor --fix-path`, then open a new terminal (details in [section 1](#smartpm-is-not-recognized)); meanwhile use `python -m smartpm ...` |
| "No such option: --yes" | put `--yes` before the command: `smartpm --yes install git` |
| A package manager is "not available" | run `smartpm doctor`; it prints the command that installs it |
| Chocolatey says it needs admin | open the terminal with "Run as administrator" |
| "Could not reach the registry" | a network problem; try again. Behind a company proxy, set `HTTPS_PROXY` |
| GitHub "rate limit" | set `GITHUB_TOKEN` (a GitHub personal access token, no scopes needed) |
| Install blocked (exit 2) | `smartpm check <pkg>` shows why; `smartpm policy show` shows the policy |
| A command from a `gh:` install doesn't run | open a new terminal (PATH was just updated) |
| Something went wrong | `smartpm history`, then `smartpm rollback` |

Found a bug? Open an issue at https://github.com/harshal3019/CMD_CONSOLE/issues with the command
you ran and its output (add `--json` for more detail).
