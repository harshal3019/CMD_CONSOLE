# Changelog

All notable changes to smartpm. Versions follow [Semantic Versioning](https://semver.org/).

## 0.1.18 - 2026-12-16

### Fixed
- `smartpm recommend "pdf editor"` suggested code editors: a task whose words cover the whole query
  is now preferred and partial matches are left out (one-word queries still list partial matches).
  The catalog has **pdf viewer** (SumatraPDF, Adobe Reader) and **pdf editor** (PDF24, PDFsam,
  LibreOffice) tasks, and "edit json in terminal" finds jq.

### Changed
- Central dashboard with no machine joined yet: the admin page explains that it shows joined
  computers (not the admin), and how to add this computer, other computers, or all of them by
  `SMARTPM_SERVER` / policy. `smartpm server start` says the same, and how to reset a forgotten
  admin password.

## 0.1.17 - 2026-12-16

### Changed
- Downloads and usage: changes smartpm refused (policy, safety, a package for another OS) are
  counted as **Blocked**, separate from **Failed** (started but did not finish): in the totals,
  the day table, most installed, per user and every change.
- A machine's page: the Updates table shows the upgrade command under the package name and both
  versions in one column, so it fits next to Installed packages; the note on when a machine
  reports mentions errors and the hourly report.

## 0.1.16 - 2026-12-16

### Added
- Central dashboard: **Downloads and usage** (`GET /api/stats?days=7|30|90|365`). The server now
  keeps every install, upgrade, uninstall, smartpm command and daily package use it receives
  (400 days; a machine removed from the dashboard takes its records with it), so it shows how many
  packages were installed, upgraded, uninstalled or failed, a chart per day, and tabs for the most
  installed packages, the most used ones (on how many machine-days they were running, with average
  CPU and memory), the most looked-up ones (`info`, `search`, `why`), totals per user, every change
  (when, which machine, which user) and how often each command ran. Users see their own.
- A joined machine also sends a report after any command when its last one is older than an hour,
  so commands such as `info` and `search` reach the dashboard without an install.

## 0.1.15 - 2026-12-16

### Added
- Activity log: every smartpm command is recorded on the machine (what ran, ok / failed / blocked /
  crash / wrong command, the error and fix shown, the file and line of a crash, how long it took).
  `smartpm activity [--problems]` shows it. Secret option values, URL credentials and API tokens
  are masked. `SMARTPM_NO_ACTIVITY=1` turns it off.
- Central dashboard: reports carry the recent commands; a failed command sends a report right away
  (at most every 45 seconds). The admin sees **Problems users hit** across machines (14 days) and
  marks them resolved (`POST /api/problems/resolve`, `GET /api/problems`); machines show a
  problems badge; each machine's page lists its problems and recent commands, and failed changes
  show their detail.
- **All packages on all machines** (`GET /api/packages`): every installed package with versions,
  outdated count and machines, and CPU and memory use summed across machines. Users see their own.

## 0.1.14 - 2026-12-15

### Added
- Maintainer risk in the safety check: a version published by someone new to an npm package
  (the 20 releases before it came from one or two other people) is CAUTION; an archived GitHub
  repository is CAUTION. `smartpm check` also notes CI publishing, new maintainers, a deleted
  repository, no release for 2+ years and a single maintainer. PyPI: repository and release age.
- `smartpm scan --maintainers`: the same for installed npm and Python packages.
- Policy `block_new_publisher: true`.

## 0.1.13 - 2026-12-15

### Added
- Install footprint: for every app install smartpm compares the computer before and after and
  records startup items, services, scheduled tasks, new listening ports, new folders (with size),
  Apps & features and PATH entries. One summary line after the install.
- After an uninstall: what the install added that is still there ("left behind").
- `smartpm footprint [<ref>] [--clean] [--dry-run]`: the records, each item present or gone, and
  removal of leftovers (only items recorded for that app, folders only directly inside a watched
  folder; asks first). `SMARTPM_NO_FOOTPRINT=1` turns recording off.

## 0.1.12 - 2026-12-15

### Added
- Safe upgrades: after each upgrade smartpm checks the package still works and puts the old
  version back if not (Python: imports and no new `pip check` conflict; npm: command files pass
  `node --check`; `--test CMD`: your tests before and after; every manager: the version is really
  installed). Only a check that passed before counts. `--no-verify`, `--no-rollback`.
- `smartpm scan --fix [--level LEVEL] [--dry-run]`: upgrade every vulnerable package to its fixed
  version, plan first, with the same checks and automatic undo; packages without a fix (and
  malware) are listed with the command to remove them.
- `smartpm upgrade --dry-run`: what would be upgraded (the docs already mentioned it, but the
  option was missing).

## 0.1.11 - 2026-12-15

### Added
- Vulnerability details in `smartpm check` and before every install: each known advisory with
  severity, CVSS score (v3 computed from the vector) and the first fixed version, duplicates merged;
  a risk score 0-100; and the impact on this machine (none to severe) with the reasons (attack
  route, what it affects, program or library, scope, admin terminal) and the fix command.
- `smartpm scan [--fail-on LEVEL]`: every installed package (PyPI, npm, crates.io, Go, RubyGems,
  NuGet, Packagist) against OSV, worst first, with fixes. Also part of the daily background check:
  the notice line mentions vulnerable packages.
- Central dashboard: "N vulnerable" badge per machine, a "Vulnerable packages" total and a
  "Known vulnerabilities" list on each machine page.
- Policy `block_vulnerabilities: critical|high|medium|low|any`.
- New suspicious-package signal: new, rarely used and runs install scripts -> CAUTION.

### Changed
- A **critical** known vulnerability in the version to install is now BLOCK (was CAUTION);
  `--force` overrides it.

## 0.1.10 - 2026-12-15

### Added
- Update notices: a daily background check (all package managers; readiness of the newest version
  for Python and Node.js packages; a newer smartpm). Any command prints one line when updates are
  waiting, at most every 6 hours (stderr; not in `--json`/`--silent`). `SMARTPM_NO_UPDATE_CHECK=1`
  turns it off.
- `smartpm updates [--refresh]`: the waiting updates, issues first, with fixes.
- Central dashboard: per machine an "issues" badge (updates that would not run there) and a newer
  smartpm badge; an "Update issues" total; the Updates list marks versions that won't run there.

### Fixed
- Background runs (the report after an install) ran pip without a console, so Windows stopped it
  and the dashboard missed every outdated Python package. They now get a hidden console.

## 0.1.9 - 2026-12-15

### Added
- License file `smartpm.licp`: created on the first smartpm command in the smartpm data folder
  (key `SPM-XXXX-XXXX-XXXX-XXXX` plus a secret, with a checksum) and reused from then on, so
  reinstalling smartpm does not create a new key. A damaged file is kept as `smartpm.licp.bad`.
- `smartpm license`: the key, the file, local tracking (every change smartpm made here) and the
  current load per package; `--json`. `doctor` and the local dashboard show the key.
- Joining the central dashboard by license, without a join code: `smartpm join <server>`, or only
  `SMARTPM_SERVER` / `dashboard: {server}` for automatic joining. The same license gets its old
  dashboard entry and username back (password kept); another secret for a known key is refused.
  `smartpm server start --require-join-code` turns this off. The dashboard shows each machine's key.

## 0.1.8 - 2026-12-15

### Added
- Join the dashboard without a join command: `dashboard: {server, join_code}` in the smartpm policy,
  or `SMARTPM_SERVER` + `SMARTPM_JOIN_CODE`; each machine joins on its first smartpm command and
  prints its sign-in once (stderr). Retries after 10 minutes / 6 hours when the server is away.
- `smartpm link --leave` now also removes the machine and its sign-in on the server, and stops
  automatic joining. `smartpm server remove <machine>` for the admin. Machines without a report for
  3 days are marked offline.

## 0.1.7 - 2026-12-15

### Fixed
- `smartpm doctor` crashed (UnboundLocalError: `escape`) when the `smartpm` command was on PATH and
  any package manager was missing. Broken since 0.1.3.

### Added
- `smartpm doctor --fix-path` also prints the line that fixes the terminal that is already open
  (`set "PATH=..."` for cmd, `$env:Path += ...` for PowerShell); an open window never sees a PATH
  change, only new ones do.

## 0.1.6 - 2026-12-15

### Added
- Central dashboard for many machines: `smartpm server start` (admin), `smartpm join <url> --code`
  (each machine, prints its link, username and password once), `smartpm report`, `smartpm link`.
  The admin sees every machine; each user signs in and sees only their own, at
  `/machine/<its IP>`: system, disks, load over time, CPU and memory per installed package,
  installed and outdated packages, recent changes. Installs, upgrades and uninstalls send a fresh
  report in the background and print the link. Read-only; passwords hashed; optional HTTPS.
- `smartpm usage`: CPU, memory, disks and the load of each installed package in the terminal.
- New dependency: `psutil`.

### Fixed
- npm: when npm's global folder does not exist yet, `npm outdated` returns an error object, which
  was shown as an outdated package named "error". It now means "nothing outdated"; other npm
  errors are reported.

## 0.1.5 - 2026-12-15

### Added
- `smartpm help`: a built-in guide in the terminal. `smartpm help` shows the topics and a quick
  start; `smartpm help <topic>` explains one task step by step (start, find, install, names, update,
  remove, undo, dashboard, project, machine, safety, ai, jarvis, scripts, problems);
  `smartpm help commands` lists every command grouped by purpose; `smartpm help <command>` says what
  one command is for. Works with `--json`.

### Fixed
- Manual: an install does not always ask "Proceed?". ALLOW installs right away, CAUTION asks first,
  BLOCK stops.

## 0.1.4 - 2026-12-15

### Added
- `smartpm find <words>`: searches every available package manager at once (in parallel; managers
  sharing a tool, like winget and msstore, take turns), ranks the hits (exact id or name first,
  apps before libraries) and shows the exact `smartpm install ...` command for each. In a terminal
  it offers "Install one now? Type its number". Managers that are not installed are listed as
  "Not searched" with the command that adds them. `--json` gives the commands too.
- The dashboard search uses the same ranking and has a Copy command button.

## 0.1.3 - 2026-12-14

### Added
- Missing package managers are installed first, on request: `smartpm install npm:typescript` on a
  machine without Node.js offers to install Node.js (Windows: winget `OpenJS.NodeJS.LTS`; macOS:
  Homebrew; Linux: apt or pacman), then installs the npm package in the same run. The same for
  Python (`pip:`), Rust (`cargo:`), Go, Ruby (`gem:`), the .NET SDK and conda. The runtime goes
  through the usual safety check, history and rollback; `--dry-run` only shows the step.
- `smartpm doctor` and the dashboard show that one command for every missing manager; the
  dashboard has an Install button for it, and plans for packages of a missing manager offer
  "Install Node.js first".

## 0.1.2 - 2026-12-14

### Added
- `smartpm dashboard`: a browser dashboard on 127.0.0.1 with Overview (package managers, counts,
  recent changes), Find & install (by name, by task, exact references), Installed (filter,
  uninstall), Updates (update one or several) and History (undo). Every change is shown as a plan
  first and needs Confirm; a new private key is made for each run.
- API (`serve` and the dashboard): `/v1/overview`, `/v1/installed`, `/v1/outdated`, `/v1/search`,
  `/v1/pins`, and `rollback` plans (`{"action": "rollback", "history_id": N}`). Install plans now
  include the readiness checks.

## 0.1.1 - 2026-12-14

### Added
- `smartpm doctor` warns when the `smartpm` command itself is not on PATH (common after
  `pip install --user`: "'smartpm' is not recognized"), and `smartpm doctor --fix-path` adds its
  folder to the user PATH (Windows, no admin; Linux/macOS print the line to add).
- Readiness checks before every install (also shown by `--dry-run`): does the package need a
  Python/Node.js version you don't have, is there a ready-made build for this OS/CPU/Python (or
  only source code that needs a compiler), is there enough disk space, and are admin/sudo rights
  needed. When you ask for "latest", smartpm picks the newest version that fits your Python;
  an exact version that can't work here is blocked with the fix (`--force` tries anyway).

### Fixed
- `smartpm serve` no longer resets the connection when it rejects a request before reading its body.

### Docs
- Manual: a "'smartpm' is not recognized" section, pipx setup, SmartScreen note for the exe.
- `docs/FLOWS.md`: 10 flow diagrams (install, readiness, rollback, apply, setup, bundles, serve,
  clean, release), with PNG copies in `docs/images/flows/`.

## 0.1.0 - first release

The first public release. Everything below is new.

### Package managers (17 backends)
- **Windows:** winget, Microsoft Store (through winget's msstore source), Scoop, Chocolatey,
  PowerShell Gallery.
- **Languages:** PyPI (pip), npm, Composer, Cargo, .NET tools, Go, RubyGems, conda.
- **Linux and macOS:** apt, dnf, pacman, Homebrew.
- **Direct installs** for software with no package manager: `gh:owner/repo[@tag]` (GitHub
  releases) and `url:https://...`, with the right file picked for this OS and CPU, SHA256 checks,
  resumable downloads and side-by-side versions (`smartpm use`).
- `--project` installs for Composer and .NET tool manifests.

### Safety and undo
- `smartpm check`: ALLOW / CAUTION / BLOCK before anything is installed (package age, downloads,
  typosquatting of popular names, maintainers, a registry that can't be reached counts as unknown).
- Every change is recorded in history; `smartpm rollback` undoes it. Pins, snapshots.
- Update cooldown: releases younger than 7 days are skipped by default (`--cooldown N`).
- npm install scripts are blocked by default (`--allow-scripts` to run them).
- License policy (for example, deny GPL).

### For sysadmins
- `smartpm apply setup.yaml` / `smartpm export`: declarative, idempotent machine setup.
- Policy files (local path, machine-wide, or an https URL): allowed ecosystems, packages, sources,
  licenses, minimum safety verdict. `--force` never overrides policy.
- Append-only audit log (`smartpm audit`).
- Unattended mode: `--yes`, `--silent`, `--json` on every command, exit codes 0/1/2/3.
- `smartpm sbom`: CycloneDX 1.6 JSON of everything installed, across all ecosystems.
- Offline installs: `smartpm bundle create` / `smartpm bundle install`.

### Smart features
- `smartpm recommend "<task>"`: verified suggestions from a built-in catalog, optionally from
  Claude (every suggested package is checked against its real registry first).
- `smartpm why <pkg>`, `smartpm duplicates`, `smartpm clean`.
- `smartpm setup`: in a cloned repo, installs the right Python/Node versions (uv, fnm) and the
  dependencies, in one command.
- Hardware-aware installs: the right PyTorch / llama.cpp build for your GPU and driver.
- `smartpm upgrade <pkg> --explain`: release notes and the project files that use the package.
- `smartpm serve`: local HTTP/JSON API (127.0.0.1 + token) for voice assistants.

### Polish
- Tab completion, `smartpm self-update`, plain-text-safe output (`--no-color`).
- Standalone Windows exe (no Python needed), PyPI package, winget manifest.
