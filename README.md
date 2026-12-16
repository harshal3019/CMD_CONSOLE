# smartpm

A Windows-first **universal package manager**: one safe, reversible CLI for apps and libraries
from every ecosystem. smartpm does not replace winget, Scoop, Chocolatey, pip or npm. It drives
them with the same commands, checks every package before it is installed, and records every change
so it can be undone.

![smartpm demo: a typo is blocked, a real package is allowed, recommend, install, upgrade with SHA256 check, history and rollback](docs/demo.gif)

<sub>Real output, recorded with `tools/make_demo_gif.py`.</sub>

| Idea | What it means |
|---|---|
| Universal | `smartpm install git npm:typescript pip:requests@2.31.0` works the same for every ecosystem |
| Safe | ALLOW / CAUTION / BLOCK check before every install (non-existent/hallucinated names, typosquats, known-malicious and vulnerable versions) |
| Reversible | history with from/to versions, `rollback`, pins, machine snapshots |
| Smart | `recommend <task>` ranks verified options for *this* machine (optionally asking Claude); `why` and `duplicates` explain what is installed |
| Scriptable | `--json` on every command, `--yes` for unattended runs, meaningful exit codes |

## Status

**All seven phases complete, released on [PyPI](https://pypi.org/project/smartpm/)** (latest: Phase 7, differentiators: `setup`, hardware-aware installs, supply-chain safety, SBOM, `upgrade --explain`, offline bundles, `clean`, `serve`). 19 backends:

| Kind | Backends |
|---|---|
| Portable apps, smartpm's own installer | GitHub releases (`gh:`), plain URLs (`url:`) |
| Windows apps | winget, Microsoft Store (`msstore`), Scoop, Chocolatey |
| Linux / macOS apps | apt, dnf, pacman, Homebrew |
| Languages & tools | PyPI (uv/pip), npm, Composer, cargo, dotnet tool, PowerShell Gallery, go, RubyGems, conda |

| Manager | Live-tested on Windows 11 (2026-12-11) |
|---|---|
| winget 1.30 | doctor, search, info, check, install, list, outdated, pin/unpin, upgrade, uninstall, rollback, snapshot |
| Scoop 0.6.0 | all of the above **plus downgrade** (`scoop:fd@10.4.2`), upgrade back out of a version lock, `upgrade --all` |
| PyPI / npm | doctor, search, info, check, list, outdated (installs covered by tests) |
| Chocolatey | not installed on the test machine; parsers tested against documented-format fixtures |
| GitHub releases | live: fzf install 0.74.5 → upgrade 0.75.0 → `use` 0.74.5 → downgrade 0.74.4 → rollback → uninstall, every version SHA256-verified; jq (bare `.exe` + `sha256sum.txt`) and ripgrep (CertUtil `.sha256`) verified too |
| Composer 2.8 | live captures (global + project) |
| PowerShell Gallery | live: doctor, search, info, check (incl. typos), list, outdated on Windows PowerShell 5.1 / PowerShellGet 1.0.0.1 |
| Setup files / policy / audit | live (2026-12-14): `apply` of a url + PyPI + pinned-package file installed everything (ripgrep SHA256-verified), the re-run changed nothing, a denied package and a policy version violation were blocked with exit 2 (also with `--force`), and every step landed in the audit log |
| Smart layer | live (2026-12-14): `why` on PyPI (idna: NOT SAFE, needed by requests; requests: SAFE) and winget (UNKNOWN), `recommend --explain-score`, `duplicates`; all 159 catalog/equivalents ids confirmed by `tools/verify_data.py`. The Claude path is tested with recorded API replies only (no API key on the test machine) |
| Packaging | live (2026-12-14): wheel + sdist build and pass `twine check --strict`; the wheel installs in a clean venv and runs; the PyInstaller `smartpm.exe` (18 MB, no Python needed) runs doctor/recommend/check/completion; the generated winget manifest passes `winget validate`; PowerShell tab completion works (`TabExpansion2`). Not yet published |
| `setup` / hardware | live (2026-12-14), isolated sandbox: `setup` on a repo with `.nvmrc`, `package.json`, `requirements.txt` and a Dockerfile installed uv and fnm (from GitHub releases), Python 3.12 and Node 20, ran `npm install` under Node 20 and filled `.venv`; the second run did nothing. `smartpm hardware` read the AMD Radeon iGPU; `install gh:ggml-org/llama.cpp` picked the Vulkan build for it and `llama-cli --version` ran; `install pip:torch --dry-run` chose the CPU build with a warning. NVIDIA/CUDA, ROCm and Apple paths are tested with recorded outputs only |
| Bundles / clean / serve | live (2026-12-14), sandbox: `bundle create` of a setup file (pinned PyPI package + its dependencies, npm package, `gh:junegunn/fzf@0.74.5`; winget entry listed as skipped) and `bundle install` into a fresh venv, npm prefix and smartpm home **with the network blocked** installed all four, applied the pin, and fzf ran. `clean --dry-run` measured the pip, npm, Composer and Scoop caches (5 GB); a sandboxed `clean --caches -e pypi` emptied a pip cache through `pip cache purge` and recorded it. `serve`: health, 401 without/with a wrong token, 403 for a foreign Host, check, plan (a made-up package refused), confirm installed the package, a replayed plan_id got 404 |
| Microsoft Store | live: the test network breaks winget's Store certificate pinning (0x8A15005E); verified that smartpm reports *unknown* + the fix instead of a false BLOCK |
| apt, dnf, pacman, brew, cargo, go, gem, conda, dotnet | tested against registry-API captures and documented-format fixtures (tools not installed on the test machine) |

The roadmap is below.

## Install

**New to smartpm? Read the step-by-step [user manual](docs/MANUAL.md).** Every command with examples: [command reference](docs/COMMANDS.md). Changes per version: [CHANGELOG](CHANGELOG.md).

**`'smartpm' is not recognized` after `pip install`?** pip put the command in a folder that is not on
PATH. Run `python -m smartpm doctor --fix-path`, then open a new terminal.

| How | Command | Update with |
|---|---|---|
| winget (no Python needed; coming soon, not in winget yet) | `winget install harshal3019.smartpm` | `smartpm self-update` (runs `winget upgrade`) |
| pipx (recommended with Python) | `pipx install smartpm` | `smartpm self-update` (runs `pipx upgrade smartpm`) |
| pip | `python -m pip install smartpm` | `smartpm self-update` (runs `pip install --upgrade smartpm`) |
| standalone exe | download `smartpm-<version>-windows-x64.exe` from the [releases](https://github.com/harshal3019/CMD_CONSOLE/releases) | download the new one (`smartpm self-update --check` tells you when) |

`smartpm self-update --check` only reports whether a newer version exists (read from PyPI).

Requires Python 3.10+ (except the exe). Runtime dependencies: `typer`, `rich`, `httpx`, `pyyaml`, `psutil`.

### Development

```powershell
git clone https://github.com/harshal3019/CMD_CONSOLE.git; cd CMD_CONSOLE
python -m pip install -e ".[dev]"
python -m pytest
smartpm doctor
```

### Tab completion

```powershell
smartpm --install-completion          # detects your shell (PowerShell, bash, zsh, fish) and installs it
smartpm completion powershell | Out-String | Invoke-Expression   # this session only; add to $PROFILE to keep it
eval "$(smartpm completion bash)"     # bash
```

## Package references

```
[ecosystem:]name[@version]
```

| Prefix | Ecosystem | Example |
|---|---|---|
| `winget:` / `wg:` | winget (community source) | `winget:Git.Git` |
| `scoop:` | Scoop (per-user, no admin) | `scoop:extras/vscode` |
| `choco:` | Chocolatey (needs elevated terminal) | `choco:nodejs-lts@20.10.0` |
| `pip:` / `pypi:` / `py:` | PyPI via `uv pip` if installed, else `python -m pip` | `pip:requests@2.31.0` |
| `npm:` / `node:` | global npm packages | `npm:@types/node@20.1.0` |
| `msstore:` / `store:` | Microsoft Store via winget (latest version only) | `msstore:9NBLGGH4NNS1` |
| `composer:` / `php:` | Composer (global, or `--project`) | `composer:monolog/monolog@3.5.0` |
| `cargo:` / `rust:` | `cargo install` binaries from crates.io | `cargo:ripgrep` |
| `dotnet:` | .NET tools (global, or `--project` tool manifest) | `dotnet:dotnet-ef@8.0.0` |
| `psgallery:` / `ps:` / `pwsh:` | PowerShell Gallery modules (current user) | `ps:PSReadLine@2.3.4` |
| `go:` | `go install` binaries | `go:golang.org/x/tools/gopls@v0.16.0` |
| `gem:` / `ruby:` | RubyGems | `gem:rake@13.2.1` |
| `conda:` / `mamba:` | conda (active environment) | `conda:numpy@2.1.0` |
| `apt:` / `dnf:` / `pacman:` | Linux system packages (via `sudo -n`) | `apt:git@1:2.43.0-1ubuntu7` |
| `brew:` | Homebrew formulae and casks; `@` belongs to the name, no version installs | `brew:python@3.12` |
| `gh:` / `github:` | a GitHub release asset, installed by smartpm itself | `gh:junegunn/fzf@0.74.5` |
| `url:` (or a bare `https://` URL) | one file from a fixed https URL | `url:https://example.com/tool-1.2.0-windows-x64.zip` |

A bare name (`smartpm install git`) is resolved by app managers in order: **winget, Scoop,
Chocolatey** on Windows, **apt, dnf, pacman, Homebrew** on Linux and **Homebrew** on macOS.
winget matches the exact id first, then the moniker (`git` → `Git.Git`). The Store is only used
with an explicit `msstore:` prefix.

Versions with an epoch (`1:2.43.0`) compare epoch first, as dpkg and rpm do.

## Commands

| Command | Purpose |
|---|---|
| `smartpm help [topic\|commands\|<command>]` | Built-in guide: topics explained step by step (find, install, names, undo, project, machine, ...), every command grouped by purpose |
| `smartpm server start` / `join` / `report` / `link` | Central dashboard: every machine's IP, system, load per package, installed and outdated packages; admin sees all, each user their own (see below) |
| `smartpm usage` | CPU, memory, disks, and the load of each installed package, here |
| `smartpm license` | This machine's license key (`smartpm.licp`) and what smartpm tracked here |
| `smartpm doctor [--fix-path]` | Which managers are available, their versions, and the exact command to install missing ones; warns when the `smartpm` command itself is not on PATH, `--fix-path` adds it (user PATH, no admin) |
| `smartpm find <words> [-e eco] [--limit N]` | Search every available manager at once, best match first, with the exact `smartpm install ...` command for each hit; in a terminal, type a number to install it |
| `smartpm search <q> [-e eco]` | Search all available ecosystems (raw results per manager) |
| `smartpm info <ref>` | Registry details, installed version, available versions |
| `smartpm check <ref>` | Safety verdict only (exit 2 on BLOCK): risk 0-100, every known vulnerability with severity, CVSS and fixed version, and the impact on this machine |
| `smartpm scan [-e eco] [--fail-on LEVEL]` | Check every installed package against known vulnerabilities (OSV): worst first, impact here and the exact fix command; `--fail-on high` exits 2 for scripts/CI |
| `smartpm scan --maintainers` | Installed npm and Python packages with maintainer warnings (new publisher, archived repository) |
| `smartpm scan --fix [--level LEVEL] [--dry-run]` | Upgrade each vulnerable package to its fixed version (plan first, asks), each one checked and undone if it breaks |
| `smartpm install <ref>... [--dry-run] [--force] [--cooldown N] [--allow-scripts]` | Safety-check, plan, install; `name@version` installs/downgrades to that version |
| `smartpm uninstall <ref>...` | Remove; for apps, lists what the install left behind |
| `smartpm footprint [<ref>] [--clean] [--dry-run]` | What an app install changed on this computer (startup items, services, scheduled tasks, listening ports, new folders with size, Apps & features and PATH entries) and what the uninstall left; `--clean` removes the leftovers |
| `smartpm upgrade <ref>... \| --all [-e eco] [--cooldown N] [--dry-run]` | Upgrade; pinned packages are skipped. Each upgrade is checked (Python: import + `pip check`; npm: commands parse; `--test CMD`: your tests before and after) and put back if it broke; `--no-verify`, `--no-rollback` |
| `smartpm upgrade <ref>... --explain` | Release notes, breaking changes and affected project files (Claude summary when configured), then asks before upgrading |
| `smartpm sbom [file] [-e eco] [--licenses]` | Everything installed, all ecosystems, as a CycloneDX 1.6 JSON SBOM |
| `smartpm bundle create <setup> <folder>` / `bundle install <folder>` | Download a setup file's packages (with dependencies) into a folder; install them on a machine without internet |
| `smartpm clean [--caches] [--orphans] [--duplicates [--keep eco]] [--dry-run]` | Show and remove package-manager caches, unused dependencies, duplicate software |
| `smartpm dashboard [--port N] [--no-browser]` | Browser dashboard on 127.0.0.1: managers, installed, updates, history; search, install, update, uninstall and undo, each as a plan you confirm |
| `smartpm serve [--port N] [--show-token] [--new-token]` | Local HTTP/JSON API (127.0.0.1 + token) for voice assistants: recommend, check, plan, confirm |
| `smartpm list [-e eco]` / `outdated` | Installed / upgradable packages across ecosystems |
| `smartpm updates [--refresh]` | Waiting updates from the daily background check, and which new versions would not run on this machine |
| `smartpm pin <ref>[@ver]` / `unpin` / `pins` | Pin in smartpm *and* the native tool where it supports it (winget pin, scoop hold, choco pin) |
| `smartpm history` / `rollback [id]` | Every change with from/to versions; undo the last (or a specific) change |
| `smartpm use <ref>@<version>` | Switch a side-by-side app (`gh:`/`url:`) to another installed version |
| `smartpm snapshot save\|list\|diff <name>` | Record the whole machine; compare later |
| `smartpm recommend "<task>" [--explain-score] [--ai] [--refresh]` | Ranked verified options (catalog, plus Claude when configured) |
| `smartpm why <ref>` | Which installed packages depend on it (per ecosystem) and whether removing it is safe |
| `smartpm duplicates [-e eco]` | Software installed through more than one manager (git via winget *and* scoop) |
| `smartpm apply <file> [--dry-run]` | Bring the machine to a declarative setup file (YAML or JSON); shows the plan first |
| `smartpm export [file] [-e eco] [--no-versions]` | Write this machine as a setup file (stdout without a file) |
| `smartpm policy show` | The policy in force and where it came from |
| `smartpm audit [--limit N]` | The latest audit-log events |
| `smartpm setup [dir] [--dry-run]` | Get a cloned repo ready: right Python/Node versions, then its dependencies (idempotent) |
| `smartpm hardware [--no-advice]` | GPUs, driver, CUDA/ROCm/Vulkan, and which GPU build smartpm will pick for PyTorch, TensorFlow and Ollama |

`--project` / `-p` on `install`, `uninstall`, `upgrade`, `info`, `check`, `list` and `outdated`
acts on the project in the current directory (Composer's `composer.json`, the dotnet tool
manifest) instead of the user/machine. History records the scope, so `rollback` undoes it in the
same place.

Global options: `--json` (machine-readable output; every command supports it), `--yes` / `-y`
(answer yes, required for prompts when not running in a terminal), `--silent` / `-s` (print
nothing; read the exit code), `--no-color` (or `NO_COLOR=1`), `--version`. Without a terminal and without `--yes`, smartpm never
waits for input: it refuses the change and exits 1.

Output is plain-text safe: tables fall back to ASCII borders when the console cannot show box
characters, long cells wrap instead of being cut with "…", and a character the console's code page
lacks is printed as `?` instead of crashing (old conhost, output redirected to a file).

### Exit codes

| Code | Meaning |
|---|---|
| 0 | success |
| 1 | failed |
| 2 | blocked by policy, the safety check or a pin (nothing else failed) |
| 3 | partial (some packages succeeded, some failed or were blocked) |

## Direct installs: GitHub releases and URLs

For software that no package manager ships, smartpm installs it itself:

1. **Pick the asset** for this OS and CPU from the release (`x64`/`arm64`/`x86`; `.zip`, `.tar.gz`,
   a bare binary or `.exe`; `.msi` only as a last resort, unpacked with `msiexec /a`). Assets for
   other systems, source archives, `.deb`/`.rpm` packages and installers are skipped. On Windows
   ARM and Apple Silicon an x64 build is used when there is no native one.
2. **Find the expected SHA256**: the release's checksum file (`*checksums.txt`, `SHA256SUMS`,
   `sha256sum.txt`, `<asset>.sha256`, including CertUtil format), else the digest GitHub records
   for the asset. If both exist they must agree. With neither, the hash is recorded and the install
   is reported as *unverified*.
3. **Download with resume** (`.part` file + HTTP Range; just run the command again after a
   failure). A mismatching file is deleted and nothing is installed.
4. **Unpack** to `%LOCALAPPDATA%\smartpm\apps\<app>\<version>` (archive paths that escape the
   folder are refused) and write **shims** for its commands to `%LOCALAPPDATA%\smartpm\bin`
   (`.cmd` files on Windows, symlinks on Linux/macOS). The bin folder is added to your *user* PATH
   once (no admin); set `SMARTPM_NO_PATH_UPDATE=1` to manage PATH yourself.

Versions stay side by side: `install gh:x/y@1.0` downloads 1.0 and makes it current,
`use gh:x/y@2.0` switches back instantly, `rollback` undoes either, and `uninstall` removes every
version and its shims. Tags are shown without their prefix (`v0.75.0`, `jq-1.8.2` → `0.75.0`,
`1.8.2`); any spelling works as input.

Set `GITHUB_TOKEN` (or `GH_TOKEN`) to raise GitHub's API limit from 60 to 5000 requests an hour.
The token is only sent to `api.github.com`, never with downloads. `url:` installs have no registry
behind them, so their safety verdict is always at least CAUTION.

## Recommendations, `why` and duplicates

`smartpm recommend "fuzzy finder"` ranks options from the bundled catalog (36 tasks across all
ecosystems; every id checked against its registry with `tools/verify_data.py`). `--explain-score`
shows how each score is made: task match (up to 40) + manager installed here (30) + already
installed (20) + position in the list (up to 10).

**Claude (optional).** With `ANTHROPIC_API_KEY` set (or `ANTHROPIC_AUTH_TOKEN`), smartpm asks
Claude (`claude-opus-5-5`; `SMARTPM_LLM_MODEL` to change) when the catalog has no match, or always
with `--ai`. Claude only *suggests*: each suggested id is checked against its real registry and
dropped if it cannot be confirmed (`--explain-score` lists what was dropped), so an invented package
is never shown. Answers are cached for 30 days per task, OS and set of available managers
(`--refresh` asks again; the cache is `llm-cache.json` in the state directory). What is sent: the task
text, the OS name and the names of the available package managers; nothing about installed
packages. `SMARTPM_LLM=off` disables it even when a key is set.

**`smartpm why <ref>`** asks the ecosystem's own tool what depends on the package and gives a
verdict: *SAFE TO REMOVE* (nothing depends on it), *NOT SAFE* (lists the dependents) or *UNKNOWN*
(the ecosystem cannot tell, e.g. winget; never assumed safe). It also mentions pins and copies
installed through other managers. Without an ecosystem (`smartpm why git`) every manager is checked.

| Ecosystem | How dependents are found |
|---|---|
| PyPI | `pip show` *Required-by* |
| npm | `npm ls -g --all --json` tree |
| Composer | `composer depends` |
| RubyGems | `gem dependency --reverse-dependencies` |
| Homebrew | `brew uses --installed` |
| apt / dnf / pacman | `apt-cache rdepends --installed` / `dnf repoquery --whatrequires` / `pacman -Qi` |
| Chocolatey / Scoop | installed `.nuspec` dependencies / installed manifests' `depends` |
| cargo, go, dotnet tool, gh:, url: | standalone commands: nothing depends on them |
| winget, Store, conda, PowerShell Gallery | unknown |

**`smartpm duplicates`** finds the same software installed by two managers, e.g. git via winget and
scoop, or ripgrep via winget, cargo and `gh:`. Matching uses `data/equivalents.json` (verified id
groups such as winget `BurntSushi.ripgrep.MSVC` = scoop `ripgrep` = cargo `ripgrep`) and, for app
managers, the product name. Language libraries are never matched by name alone (PyPI `requests` and
npm `requests` are different things).

## Setup files (`apply` / `export`)

```yaml
version: 1
strict: [winget]            # optional: remove winget packages not listed (true = every listed ecosystem)
packages:                   # every OS
  - pypi:httpie
  - gh:junegunn/fzf@0.74.5  # exact version: installs, upgrades or downgrades to it
  - ref: npm:typescript
    pin: true               # pin at the installed version (or `version: 5.4.5`)
os:
  windows:
    packages: [winget:Git.Git, scoop:fd]
  linux:                    # also: macos / darwin
    packages: [apt:git]
```

`smartpm apply setup.yaml` shows a plan (install / upgrade / downgrade / pin / remove / already as
wanted / blocked) and applies it after confirmation; `--yes` for unattended runs, `--dry-run` to only
plan. It is idempotent: a second run reports *Nothing to do* and exits 0. Unknown keys are errors (a
typo never silently skips a package). One failing package does not stop the rest; the exit code says
what happened (0 / 1 / 2 / 3). A pin is skipped when its package failed to install.

`smartpm export machine.yaml` writes the current machine (all ecosystems, or `-e eco`) under its OS
section, with versions and pins, so `apply` on the same machine is a no-op.

## Project setup (`smartpm setup`)

Run `smartpm setup` in a freshly cloned repository (or `smartpm setup path/to/repo`). smartpm reads
the project's own files, shows a plan, and after confirmation runs it:

| Found | What setup does |
|---|---|
| `.nvmrc`, `.node-version`, `.tool-versions`, `package.json` `engines.node`, `FROM node:<v>` | installs that Node.js with **fnm** and runs the project's installer under it |
| `.python-version`, `.tool-versions`, `pyproject.toml` `requires-python`, `runtime.txt`, `FROM python:<v>` | installs that Python with **uv** (`uv python install`) |
| `package-lock.json` / `pnpm-lock.yaml` / `yarn.lock` / `bun.lock` (+ `packageManager`) | `npm ci`, `pnpm install --frozen-lockfile`, `yarn install`, `bun install` (the exact pnpm/yarn version from `packageManager`) |
| `uv.lock` / `poetry.lock` / `Pipfile` / `pyproject.toml` / `requirements.txt` | `uv sync --frozen`, `poetry install`, `pipenv sync`, or a `.venv` plus `uv pip install -e .` / `-r requirements.txt` |
| `composer.json`, `Cargo.toml`, `go.mod`, `Gemfile` | `composer install`, `cargo fetch`, `go mod download`, `bundle install` |
| `apt-get install` lines in a Dockerfile | listed as a note (not installed on your machine) |

The first matching source wins, in the order shown (version files before `engines`/`requires-python`
before the Dockerfile). uv and fnm are installed through smartpm from their GitHub releases
(`gh:astral-sh/uv`, `gh:Schniz/fnm`: SHA256-verified, no admin) when missing.

It is idempotent: runtimes count as done when uv/fnm already have them, and dependency steps when
their marker folder (`node_modules`, `.venv`, `vendor`) exists and the lockfile has not changed since
the last successful run (a hash per project, kept in the smartpm data folder). A changed lockfile
re-runs only that step. Policy applies: a denied ecosystem shows as `blocked` (exit 2), a missing
tool (composer, cargo, go, bundle) as `missing-tool` with the command that installs it. Each command
that runs is recorded in history and the audit log. `--json` prints what was detected, every step
with its status, and the results.

## Hardware-aware installs

`smartpm hardware` shows what the machine can accelerate with: GPUs (nvidia-smi, Win32_VideoController,
lspci or system_profiler), the CUDA version the NVIDIA driver supports, the CUDA toolkit (`nvcc`),
ROCm and Vulkan. Anything that cannot be read is shown as unknown, never guessed.

| Package | What smartpm does with that |
|---|---|
| `pip:torch`, `torchvision`, `torchaudio` | picks the wheel index from download.pytorch.org: the newest CUDA build the driver can run (`cu126`, `cu130`, ...), ROCm on Linux with ROCm, otherwise CPU; checked against the target Python's version and platform. A driver too old for every CUDA build gives a warning and the CPU build. macOS uses the normal PyPI build (MPS on Apple Silicon) |
| `pip:tensorflow` | Linux + NVIDIA: installs `tensorflow[and-cuda]`; native Windows: warns that TensorFlow has no GPU support there since 2.11 (use WSL2); Apple Silicon: points to `tensorflow-metal` |
| GitHub releases with GPU builds (`gh:ggml-org/llama.cpp`, ...) | chooses CUDA (highest version the driver supports, plus the matching `cudart` archive), ROCm, SYCL/OpenVINO, Vulkan, Metal or CPU from the asset names. If the release marked "latest" has nothing for this machine, the newest release that does is used (a prerelease only when no stable one fits, and the result says so) |
| Ollama (`winget:Ollama.Ollama`, `brew:ollama`, ...) | notes which GPU it will use, or warns that it will run on the CPU (old NVIDIA cards, small integrated Radeon GPUs) |

The notes and warnings appear in the `install` plan and in `--json` output (`notes`). The PyTorch
index list is cached for a day.

## Policy

A policy file restricts what may be installed. It is enforced in the engine, so every path obeys it:
`install`, `upgrade` (incl. `--all`), `apply`, `use`, `rollback`. `--force` overrides the safety
check, **never the policy**.

```yaml
ecosystems:
  allow: [winget, pypi, npm]      # omit allow = every ecosystem
  deny: [msstore]
packages:
  deny: ["npm:event-stream", "*crypto*"]   # globs; without "eco:" they match every ecosystem
  allow: ["pypi:*"]               # if present, only these may be installed
sources:                          # where gh:/url: installs may download from (globs)
  allow: ["github.com/junegunn/*", "github.com/burntsushi/ripgrep", "downloads.example.com/*"]
min_verdict: ALLOW                # refuse CAUTION as well as BLOCK
max_age_days: 730                 # last release must be newer than this
min_age_days: 14                  # first release must be older than this (new-package quarantine)
versions:
  "pypi:requests": ">=2.31,<3"
cooldown_days: 7                  # skip releases younger than this (default 7; 0 = off)
block_vulnerabilities: high       # refuse versions with a known vulnerability of this level or worse
block_new_publisher: true         # refuse a version from a new publisher (npm) or an archived repository
                                  # (critical | high | medium | low | any); --force cannot override it
licenses:
  deny: ["GPL-*", "AGPL-*"]       # SPDX globs; "MIT OR GPL-3.0" passes (usable under MIT)
  allow: ["MIT", "Apache-2.0", "BSD-*", "ISC"]   # if present, only these
  unknown: allow                  # or block: refuse packages whose license is unknown
npm_scripts:
  default: block                  # npm installs use --ignore-scripts (the default)
  allow: ["npm:esbuild", "@swc/*"]
```

Where smartpm looks, first match wins: `SMARTPM_POLICY` (a path or an `https://` URL; URL policies
are cached and the cache is used when offline), then the machine policy
(`%ProgramData%\smartpm\policy.yaml`, `/etc/smartpm/policy.yaml`), then `policy.yaml` in the smartpm
state directory. A policy that cannot be read or has unknown keys **fails closed**: every install is
refused until it is fixed. Unknown facts (a missing release date) do not satisfy an age rule.

## Supply-chain safety

**Update cooldown.** Most malicious releases are found and pulled within days, so smartpm does not take
a release younger than **7 days** when you install or upgrade to "the latest": it installs the newest
release that is old enough and says so (`Cooldown: 1.44.23 was published 4 day(s) ago ...; using
1.44.20 instead`). An upgrade with nothing old enough is skipped; a package whose every release is too
new is blocked (exit 2). An explicit `name@version` is never changed. `--cooldown N` (0 = off) on
`install`, `upgrade` and `apply`, or `cooldown_days` in the policy, changes the window. It applies
where the registry publishes a date per version: PyPI, npm, crates.io, RubyGems, Packagist; for other
managers the age is unknown and nothing changes. Prereleases are never chosen as the fallback.

**Safe upgrades with automatic undo.** Before an upgrade (or a version change of an installed
package) smartpm records a baseline; afterwards it checks again and undoes the change when a check
that passed before now fails. Python packages: their top-level modules must still import, and
`pip check` must show no new broken requirement. npm packages: their command files must still pass
`node --check` (a syntax check; nothing is run). `--test "pytest -q"` adds your own tests, run once
before and after each upgrade. Every manager: the new version must really be installed. The output
shows each check; an undone upgrade is `UNDO`, counted as "rolled back", with the command to keep the
new version anyway. `--no-verify` turns the checks off, `--no-rollback` keeps the new version and
only reports. This applies to `upgrade` and `scan --fix`; a fresh install has no baseline to compare.

**npm install scripts.** `preinstall` / `install` / `postinstall` scripts (and node-gyp builds) run
arbitrary code at install time, so smartpm installs npm packages with `--ignore-scripts` (also in
`smartpm setup`). The plan says when a package declares install scripts. Allow them for one command
with `--allow-scripts`, or permanently per package in the policy (`npm_scripts.allow`).

**License policy.** `licenses.deny` / `licenses.allow` in the policy are checked against the license
the registry states (SPDX expressions from PyPI's `License-Expression` and classifiers, npm, crates.io,
RubyGems, Packagist, GitHub). `A OR B` passes when either side passes, `A AND B` needs both. A denied
license blocks the install like any policy rule (exit 2, `--force` does not override it); an unknown
license is allowed unless `licenses.unknown: block`.

## SBOM (`smartpm sbom`)

`smartpm sbom machine.cdx.json` writes everything installed, across every available manager (or
`-e eco`), as a CycloneDX 1.6 JSON document; without a file it prints to stdout. Each component has a
package URL in its registry's type (`pkg:pypi`, `pkg:npm`, `pkg:cargo`, `pkg:golang`, `pkg:nuget`,
`pkg:composer`, `pkg:github`, `pkg:deb/<distro>`, `pkg:rpm`, `pkg:alpm`); winget, Scoop, Chocolatey,
the Store and Homebrew use `pkg:generic/...?manager=<name>`. `--licenses` adds each package's license
(one registry lookup per package). A manager that fails to list its packages is recorded under
`metadata.properties` (`smartpm:error`) instead of stopping the export. Live check: the SBOM of the test
machine (278 components) validates against the official CycloneDX 1.6 schema.

## Upgrade explanations (`upgrade --explain`)

`smartpm upgrade pip:boto3 --explain` shows, before anything changes:

1. the release notes between the installed and the new version: GitHub releases of the package's
   repository (from its registry metadata), else the matching section of its `CHANGELOG`/`CHANGES`/
   `HISTORY` file;
2. where the project in the current directory uses the package (import/require lines and manifest
   entries; `node_modules`, `.venv`, `vendor`, build output are skipped);
3. with Claude configured (`ant auth login` + `ANTHROPIC_AUTH_TOKEN`, or `ANTHROPIC_API_KEY`): a summary,
   each breaking change with what to do, the files that may be affected, and a risk level
   (low / medium / high). File names Claude did not get from smartpm are dropped. Answers are cached
   for 30 days.

Only the release notes, the version numbers and the matching lines (path, line number, the line) are
sent to Claude, never whole files. Then it asks `Upgrade now?` (`--yes` to go ahead; no answer = no
upgrade, exit 0). The target respects the cooldown. `--json` puts the explanations next to the results.

## Offline installs (`smartpm bundle`)

```
smartpm bundle create setup.yaml E:\bundle      # online: safety check + download
smartpm bundle install E:\bundle                # offline machine (same OS/CPU)
```

`create` reads a setup file (the same format as `apply`), safety-checks each package and downloads
everything an install needs into a new, empty folder:

| Manager | What goes in the bundle | How it installs offline |
|---|---|---|
| PyPI | the package and all dependencies (`pip download`, for this OS and Python; GPU-specific PyTorch builds included) | `pip install --no-index --find-links` |
| npm | an npm cache holding the whole dependency tree | `npm install -g --offline --cache` (install scripts still blocked by default) |
| `gh:` / `url:` | the release asset (plus GPU runtime companions), SHA256-verified while downloading | smartpm's own installer, from the local file |

Versions are fixed when the bundle is made (the cooldown applies to "latest"); pins in the setup file
are applied after install. `bundle.json` records every file's SHA256: `install` refuses a bundle with
a missing, changed or extra file, or one made for another OS/CPU (`--any-platform` to override), and
installs nothing in that case. Installs go through the engine, so the **policy of the offline machine**
applies, and history, `rollback` and the audit log work as usual. winget, Scoop, Chocolatey, the Store,
apt and the other managers cannot install from local files; they are listed as skipped (exit 3) when
the bundle is made. Dependencies of a bundled package are not subject to the cooldown.

## Install footprint (`smartpm footprint`)

For every app install (any manager whose packages are apps: winget, Microsoft Store, Chocolatey,
Scoop, GitHub/URL, apt, dnf, pacman, Homebrew casks) smartpm takes a snapshot of this computer
before and after (about 2 seconds each) and saves the difference in
`<data dir>/footprints/<ref>.json`:

| Category | Windows | Linux / macOS |
|---|---|---|
| Startup items | `Run`/`RunOnce` registry values (HKCU, HKLM, WOW6432Node), Startup folders | `~/.config/autostart`, `/etc/xdg/autostart`, LaunchAgents |
| Services | Windows services (with start type and status) | systemd unit files, LaunchDaemons |
| Scheduled tasks | `schtasks /query` | `/etc/cron.d` |
| Listening ports | New TCP listeners and their process | same |
| Folders | New folders in Program Files (x86), ProgramData, LocalAppData, LocalAppData\Programs, AppData, the profile; with size | `/opt`, `/Applications`, `~/Applications`, `~/.local/share`, `~/.config`, home |
| Apps & features, PATH | Uninstall registry entries; user and machine PATH | - |

The install prints a one-line summary. After an uninstall each recorded item is checked again; what
still exists is listed as left behind. `smartpm footprint <ref> --clean` removes leftovers after the
uninstall (plan, then asks): files and folders (only directly inside a watched folder, never the
folder itself or smartpm's data), startup registry values, services (`sc delete`, admin), scheduled
tasks and user PATH entries; uninstall entries and machine PATH entries are reported only.
Libraries (pip, npm, ...) and upgrades are not recorded. Anything else that changed during the
install is included, so the output says "during the install". `SMARTPM_NO_FOOTPRINT=1` turns it off.

## Cleaning up (`smartpm clean`)

`smartpm clean` shows, then (after confirmation) removes:

* **caches**: each manager's download cache, emptied with its own command (`pip cache purge` or
  `uv cache clean`, `npm cache clean --force`, `scoop cache rm *`, `composer clear-cache`,
  `go clean -modcache`, `conda clean --all`, `brew cleanup --prune=all`, `sudo apt-get clean`,
  `sudo dnf clean all`, `sudo pacman -Sc`), plus smartpm's leftover downloads, with sizes and the total;
* **unused dependencies**: packages installed only as dependencies that nothing needs any more (apt,
  dnf, pacman, Homebrew; other managers do not record why a package was installed and are listed as
  such), removed one by one through the engine so `rollback` can undo each;
* **duplicates**: software installed through two managers. Listed only, unless `--keep <manager>`
  says which copy stays; the other copies are then removed.

`--caches`, `--orphans`, `--duplicates` limit it to one kind, `-e` to some managers, `--dry-run` only
shows. Every cleaning step is recorded in history and the audit log; `--json` reports sizes and results.

## Dashboard (`smartpm dashboard`)

`smartpm dashboard` starts a local web page and opens it in the browser: package managers (ready /
missing, with the install command), installed packages and updates from every manager (loaded per
manager, so a slow one doesn't hold up the rest), history, search, recommendations and exact
references. Install, update, uninstall and undo always go through the same **plan -> confirm** steps
as the voice API (`/v1/plan`, `/v1/confirm`), so policy, the safety check, cooldown, readiness, pins,
history and the audit log apply exactly as on the command line, and `--force` is never used.

Security: the server listens on 127.0.0.1 only and refuses other `Host` headers. The page itself
holds no data; every data call needs a bearer token that is **new for each run** (it travels in
the link's `#t=` fragment, which browsers never send to a server, and the page keeps it only for
that tab). The page has a strict Content-Security-Policy (no outside scripts, no framing) and
writes all text with `textContent`.

## Central dashboard for many machines (`smartpm server`)

One computer runs the dashboard; every other computer joins it once. The **admin** sees every
machine; each **user** signs in and sees only their own machine, at `<server>/machine/<its IP>`:
IP addresses, OS, processor, memory, disks, CPU/memory load over time, **the CPU and memory each
installed package uses**, installed packages and waiting updates from every manager, and smartpm's
recent changes.

```powershell
# admin, once (keep it running; open port 8800 in the firewall)
smartpm server start              # prints the address, the join code and (first start) the admin password

# each machine, once (joins by its smartpm license; add --code if the server needs one)
smartpm join http://10.0.0.5:8800
#   Dashboard: http://10.0.0.5:8800/machine/10.0.0.23
#   Username:  alex
#   Password:  ****************   (shown once; never stored in plain text)
```

After every successful `install`, `upgrade` or `uninstall`, smartpm sends a fresh report in the
background and prints `Your dashboard: <link> (sign in as <user>)` (in `--json`: a `dashboard` key).
`smartpm report` sends one now (`--every 15` keeps sending), `smartpm link` shows the link again,
`smartpm link --new-password` replaces a forgotten password, `smartpm link --leave` disconnects.
Admin: `smartpm server join-code [--new]`, `smartpm server users`, `smartpm server reset-password <user>`,
`smartpm server remove <machine>`.

**Problems users hit and packages everywhere.** smartpm writes every command to a local log
(`smartpm activity`, `--problems` for the failed ones): what ran, how it ended (ok, failed,
blocked, crash with the file and line, wrong command), the error and the fix it showed. Joined
machines send the recent part with each report, and right after a failed command (at most one
report every 45 seconds). The admin's page lists **Problems users hit** across all machines (last 14 days) with
the user, the command, the error and the fix, and a **Mark resolved** button; each machine's page
shows its problems and its recent commands. **All packages on all machines** lists every installed
package with its versions, outdated count and machines, and which packages use the most CPU and
memory across machines. Users see the same for their own machine only. Option values that are
secrets (`--code`, `--password`, `--token`, ...), credentials in URLs and API tokens are masked
before they are written. `SMARTPM_NO_ACTIVITY=1` turns the log off.

**Downloads and usage.** The server keeps every install, upgrade, uninstall and smartpm command
machines report, and which packages were running each day (for 400 days). The admin's page shows,
for the last 7, 30 or 90 days or a year: how many packages were installed, upgraded, uninstalled,
failed or blocked by smartpm, a chart per day, the most installed packages, the most used ones (machine-days running,
average CPU and memory), the most looked-up ones (`info`, `search`, `why`), totals per user, every
change with its time, machine and user, and how often each command ran. Users see their own. A
joined machine reports after each change, after an error, and at most hourly while smartpm is used.

**Joining without a join command.** Put the server in the smartpm policy (any policy source works:
`SMARTPM_POLICY` file or https URL, or the machine-wide `policy.yaml`), or set the environment
variable `SMARTPM_SERVER` (and `SMARTPM_JOIN_CODE` when the server requires codes), e.g. by Group Policy:

```yaml
dashboard:
  server: http://10.0.0.5:8800
  # join_code: ABCD-EFGH-JKLM  # only for a server started with --require-join-code
  # cafile: C:\certs\ca.pem   # only for an https server with a private CA
```

Each machine then joins on its first smartpm command and prints its link, username and password
there (on stderr, so `--json` output stays valid). If the server cannot be reached it tries again
after 10 minutes (environment variables) or 6 hours (policy), with a 5-second limit per try.

**Leaving.** `smartpm link --leave` asks the server to remove the machine and its sign-in, and stops
smartpm from joining again by itself (`smartpm join` reconnects it). `pip uninstall` cannot run any
code, so it cannot tell the server; reinstalling keeps the machine joined. A machine without a report
for 3 days is shown as **offline**; the admin removes it with `smartpm server remove <name|user|IP>`.

**License (`smartpm.licp`).** On its first command smartpm creates one license file for this user
on this computer, `smartpm.licp` in the smartpm data folder, holding a key like
`SPM-ABCD-EFGH-JKLM-NPQR` and a secret. `pip uninstall smartpm` leaves the data folder, so a
reinstall finds the file and **reuses the same key**; only deleting the file makes a new one (a
damaged file is kept as `smartpm.licp.bad`). `smartpm license` shows the key and what smartpm
tracked on this machine (every install, upgrade and uninstall, and the current load per package);
that tracking stays local. With a server, the license is the machine's identity: it joins without a
join code, and after a reinstall it gets its old dashboard entry and username back (the password
is kept). The key is shown on the dashboard; the secret goes only to the server, which stores a
hash of it and refuses the same key with another secret. `smartpm server start --require-join-code`
turns license-only joining off. Keep the file private: a copy of it can report as this machine.

**Update notices.** Once a day smartpm checks every available package manager for updates in the
background (a hidden `smartpm updates --refresh --quiet`, so no command waits; offline it tries
again an hour later). For Python and Node.js packages it also runs the install readiness check on
the newest version (Python/Node.js version, OS, CPU; up to 40 per day). Any smartpm command then
prints one line, at most every 6 hours, on stderr:

```text
smartpm: 185 updates available, 1 of them won't run on this machine. Details: smartpm updates
```

`smartpm updates` lists them, issues first, with the fix ("won't run: torch 2.6 needs Python
>=3.14 ... Fix: smartpm install pypi:torch@2.5"), and says when a newer smartpm is out. Reports to
the central dashboard carry the result: the machine list shows an **issues** badge and a newer
**smartpm** badge per machine, the totals show "Update issues", and each machine's Updates list
marks the versions that would not run there. `SMARTPM_NO_UPDATE_CHECK=1` turns it all off.

`smartpm usage` shows the same load figures in the terminal. Load per package comes from the
program's path: the "Installed apps" registry entries (winget, Chocolatey, installers), Scoop,
Store apps, smartpm's own installs, Homebrew and `.app` bundles, and `dpkg`/`rpm`/`pacman` on Linux;
a program smartpm can't place is listed as "program only". It needs `psutil`.

Security: passwords are PBKDF2-SHA256 hashes, machine tokens and sessions SHA-256 hashes; joining
needs the join code, reports need the machine's own token, wrong passwords and join codes are rate
limited (joining by license too). Without `--require-join-code`, any computer that can reach the
server can join by license, so keep the server on your internal network. Sessions are `HttpOnly; SameSite=Strict` cookies, every POST must be JSON (no cross-site
requests), the page loads nothing from outside, has a strict CSP and renders data as text. The
dashboard is read-only: it cannot install or remove anything. **Plain HTTP can be read on the
network**: on shared networks start it with `--tls-cert cert.pem --tls-key key.pem` (machines
with a private CA join with `--cafile ca.pem`).

## Local API for voice assistants (`smartpm serve`)

`smartpm serve` starts an HTTP/JSON API on `http://127.0.0.1:8765` (`--port`). It listens on this
machine only, refuses requests whose `Host` is not `127.0.0.1`/`localhost`, and every call except
`/v1/health` needs `Authorization: Bearer <token>` (`smartpm serve --show-token`; `--new-token`
replaces it). No CORS headers are sent, so web pages cannot call it.

| Call | Body | Does |
|---|---|---|
| `GET /v1/health` | - | `{"ok": true, "version": ...}` |
| `POST /v1/recommend` | `{"task": "pdf editor", "ai": false}` | ranked, verified options |
| `POST /v1/check` | `{"ref": "pip:requests"}` | safety verdict and reasons |
| `POST /v1/plan` | `{"action": "install", "refs": ["git", "npm:typescript"]}` | what would happen, a sentence to read out (`say`), and a `plan_id` |
| `POST /v1/confirm` | `{"plan_id": "..."}` | carries the plan out |
| `GET /v1/history?limit=20` | - | recent changes |

Nothing changes in a single call: `plan` only describes, and `confirm` acts on a plan once, within 5
minutes. A voice assistant reads `say` ("I will install pypi:six 1.17.0. Shall I go ahead?"), and calls
`confirm` only after the user says yes. Policy, the safety check (a BLOCK is never forced through the
API), cooldown, pins, history and the audit log apply as on the command line. Changes run one at a time.

```python
import httpx
H = {"Authorization": "Bearer " + TOKEN}
plan = httpx.post("http://127.0.0.1:8765/v1/plan", json={"action": "install", "refs": ["7zip"]}, headers=H).json()
speak(plan["say"])
if user_said_yes():
    httpx.post("http://127.0.0.1:8765/v1/confirm", json={"plan_id": plan["plan_id"]}, headers=H)
```

## Audit log

Every change and every refusal is appended to `audit.jsonl` in the state directory (or
`SMARTPM_AUDIT_LOG`), one JSON object per line: time (UTC), user, machine, smartpm version, the full
command line, operation, package, version before and after, result, reason, scope and the policy in
force. The file is only ever appended to and flushed to disk after each event. `smartpm audit` shows
the latest events.

## Safety check

Facts come from the registry (PyPI JSON API, npm registry, `winget show`, `scoop info`, `choco info`)
plus [OSV](https://osv.dev) for PyPI, npm, crates.io, Go, RubyGems, NuGet and Packagist. OSV is
queried for the version that will **actually** be installed (the requested or latest version), so
old advisories do not taint the current release. Duplicate advisories (a GHSA and a PYSEC entry for
the same bug) are merged.

| Signal | Verdict |
|---|---|
| Package does not exist (typo / hallucinated name) | **BLOCK** |
| Known-malicious advisory (`MAL-*`) | **BLOCK** |
| A **critical** known vulnerability in the target version | **BLOCK** |
| Name within 1-2 edits of a popular package **and** new (<30 days) or rarely downloaded | **BLOCK** |
| Name close to a popular package (established) | CAUTION |
| Known vulnerabilities (low / medium / high) in the target version | CAUTION, with the fixed version |
| New **and** rarely used **and** runs install scripts (a common malware pattern) | CAUTION |
| The version was published by someone new to the package (npm), when earlier releases came from one or two people | CAUTION |
| Its GitHub repository is archived | CAUTION |
| First published < 30 days ago, < 500 weekly downloads, deprecated/yanked | CAUTION |
| Registry unreachable | CAUTION ("unknown", never assumed safe) |

BLOCK can be overridden with `--force`. CAUTION asks for confirmation (or `--yes`). A policy
`block_vulnerabilities` limit cannot be overridden.

**Who publishes it? (maintainer risk)** Several big supply-chain attacks had no CVE when they
happened: the package was handed to a stranger (event-stream, 2018) or the maintainer's account was
taken over (ua-parser-js, 2021). npm records who published every version, so smartpm compares the
publisher of the version to install with the publishers of the 20 releases before it. A new name,
when those releases came from one or two people, is CAUTION (risk +25); publishing from CI (npm
trusted publishing) and teams with many publishers are notes only. A GitHub repository that is
archived is CAUTION (+15); a deleted repository, no release for 2+ years, new maintainers in this
version and a single maintainer are notes shown by `smartpm check`. PyPI does not say who uploaded a
version, so Python packages get the repository and release-age signals. Repository status comes
from the GitHub API and is cached for a day (60 requests an hour without `GITHUB_TOKEN`; when the
limit is reached the status is "unknown", never a warning). `smartpm scan --maintainers` checks the
installed npm and Python packages. Policy `block_new_publisher: true` turns the CAUTION signals into
refusals. These are warning signs, not proof: maintainers change for good reasons too.

**How bad is it here?** `smartpm check` shows, for every advisory, its severity (from the advisory,
otherwise from the CVSS v3 score that smartpm computes from the vector), the CVSS score and the
first fixed version, plus two summary numbers:

- **Risk 0-100**: the worst advisory's CVSS score x 10 (malware = 100), plus the other warning
  signs (typosquat, very new, rarely used, unreachable registry).
- **Impact on this machine** (none / low / medium / high / severe), worked out from the advisory
  and this computer, without a model: how it can be attacked (over the network without a click or a
  login is worse than "someone already on this computer"), what it affects (data, code, crashes),
  whether it is a program or a library used inside your own code, global or one project, and
  whether you are in an admin terminal. Each point is listed, with the fix.

```text
$ smartpm check pip:requests@2.25.0
CAUTION requests   risk 61/100
  - 4 known vulnerabilities (4 medium). Worst: GHSA-j8r2-6x86-q33q (medium, CVSS 6.1) ...
    Fixed in 2.33.0: smartpm install pypi:requests@2.33.0
Impact on this machine: LOW
```

**Already installed?** `smartpm scan` checks every installed package of the managers above in one
OSV request (plus details for the hits), sorted worst first, with the impact here and the exact
fix command. The daily background check runs it too, so any smartpm command mentions vulnerable
packages and the central dashboard shows a "N vulnerable" badge and a list per machine.
winget, Scoop, Chocolatey and system packages have no public advisory database, so they are not
scanned (listed as "not scanned").

**Fix them:** `smartpm scan --fix` installs the fixed version of each one (plan first, then asks;
`--dry-run` for the plan only, `--level high` for high and critical only). Each fix goes through the
same checks as an upgrade, so a fixed version that breaks something here is put back.

## Missing package managers are installed first

`npm:` packages need Node.js, `pip:` needs Python, `cargo:` needs Rust. If one is missing,
`smartpm install` says so and offers to install it first, through a manager that is already here,
then continues with your packages in the same run:

```text
> smartpm install npm:typescript
npm (global) ('npm') is not installed. npm packages need Node.js.
  smartpm can install it first: winget:OpenJS.NodeJS.LTS
Install Node.js first (winget:OpenJS.NodeJS.LTS)? [y/N]: y
```

| Needed for | Windows (winget) | macOS (Homebrew) | Linux (apt / pacman) |
|---|---|---|---|
| `npm:` | `OpenJS.NodeJS.LTS` | `node` | `nodejs npm` / `nodejs npm` |
| `pip:` | `Python.Python.3.13` | `python@3.13` | `python3-pip` / `python-pip` |
| `cargo:` | `Rustlang.Rustup` | `rustup` | `cargo` / `rust` |
| `go:` | `GoLang.Go` | `go` | `golang-go` / `go` |
| `gem:` | `RubyInstallerTeam.RubyWithDevKit.3.3` | `ruby` | `ruby-full` / `ruby` |
| `dotnet:` | `Microsoft.DotNet.SDK.8` | - | - |
| `conda:` | `CondaForge.Miniforge3` | - | - |

The runtime install is a normal smartpm install (safety check, policy, history, `rollback`).
`--dry-run` only shows the step; `--yes` accepts it; without a terminal and without `--yes` nothing
is installed. If the runtime's installer only updates PATH for new terminals, smartpm says to open
one and run the command again. Every id was checked against its registry (dnf is not covered:
Fedora has no single Node.js package name). For a project's own Node/Python versions, use
`smartpm setup` instead.

## Readiness: will it install here?

After the safety check and policy, every `install` (and `--dry-run`) checks this machine:

| Check | Result |
|---|---|
| `requires_python` (PyPI) / `engines.node` (npm) vs. your Python/Node | "latest": the newest fitting version is picked, with a note. Exact PyPI version: **BLOCK** + fix. npm: warning |
| Wheel for this Python/OS/CPU (PyPI), `os`/`cpu` fields (npm) | sdist only: warning (needs a compiler). No build for this OS: **BLOCK** |
| Free disk space vs. package size | below download size: **BLOCK**; tight: warning |
| Admin / sudo (Chocolatey, apt, dnf, pacman) | Chocolatey not elevated: **BLOCK**; no cached sudo: warning |

Unknown facts never block. `--force` installs anyway. Diagrams of every flow:
[docs/FLOWS.md](docs/FLOWS.md).

## Architecture

```
smartpm/
  cli.py            Typer commands. No ecosystem-specific code.
  engine.py         All state changes: resolve -> safety -> pin check -> backend -> history.
  backends/
    base.py         The Backend contract (search, info, resolve, plan, facts, installed,
                    installed_version, outdated, install, uninstall, upgrade, native_pin/unpin).
    tables.py       Fixed-width table parser (dash-group or header columns, CJK widths,
                    truncation "…", footers, localised headers via positional fallback).
    winget.py msstore.py scoop.py choco.py            Windows apps
    apt.py dnf.py pacman.py brew.py                   Linux/macOS apps (root via sudo -n)
    pypi.py npm.py composer.py cargo.py dotnet.py     languages and tools
    psgallery.py go.py gem.py conda.py
    direct.py         github + url backends (the only ones that install without a native tool)
  direct/
    assets.py         asset choice for OS/CPU, checksum file formats (pure functions)
    download.py       resumable HTTPS download + SHA256
    store.py          apps/<app>/<version> layout, manifests, safe extraction, shims
    userpath.py       user PATH update (HKCU\Environment on Windows)
    __init__.py     Registry of backends + default app order.
  runner.py         Runs native tools: .cmd/.ps1 shims, encoding detection (UTF-8/UTF-16/OEM/ANSI),
                    strips \r spinners, progress bars and ANSI codes.
  safety.py         Verdict logic (pure) + fact collection.
  db.py             SQLite: history, pins, snapshots (%LOCALAPPDATA%\smartpm\smartpm.db).
  setupfile.py      Setup files: parse, plan, apply, export.
  policy.py         Policy files: load (path/URL/machine/user), rules, fail-closed.
  audit.py          Append-only JSONL audit log.
  fileformat.py     YAML/JSON read and write.
  spec.py           Ref parsing + ecosystem aliases. Rejects shell metacharacters.
  recommend.py      Ranking with explainable score breakdown (catalog + verified Claude suggestions).
  llm.py            Optional Claude client (Messages API over httpx), answer cache.
  insight.py        `why` (dependents, removal verdict) and duplicate detection. Read-only.
  data/catalog.json Task -> package ids. Every id verified against its registry.
  data/equivalents.json  Same software under different managers (verified ids).
  selfupdate.py     How smartpm was installed (winget/exe/pipx/pip/source) and how to upgrade it.
tools/verify_data.py     Re-checks every id in the data files against the live registries.
tools/make_demo_gif.py   Renders docs/demo.gif from real smartpm runs.
packaging/               PyInstaller entry point and the winget manifest generator.
.github/workflows/       ci.yml (tests on every push), release.yml (tag -> PyPI, exe, GitHub release).
  data/popular.json Typosquat reference names.
```

Rules: each ecosystem is a `Backend` subclass registered in `backends/__init__.py`. Installers and
resolvers are never re-implemented. smartpm delegates to the native tool. Machine-readable output
(`winget export`, `scoop export`, `--limit-output`, `--json`) is preferred over tables. Unknown data is
`None`, never guessed.

Set `SMARTPM_HOME` to relocate the state directory, and `SMARTPM_PYTHON` to choose which Python
PyPI packages go into (by default the first `python`/`python3`/`py` on PATH, skipping the Windows Store alias).

## Windows behaviour you should know

smartpm handles these automatically; this is what you will see.

| Situation | What smartpm does |
|---|---|
| A manager was just installed and is not on this terminal's PATH yet | Finds it in its standard location (`~\scoop\shims`, `%ProgramData%\chocolatey\bin`); `doctor` shows `ok (PATH)` |
| winget download fails with `0x80072F19` / `0x80092013` | Your network blocks certificate-revocation (CRL/OCSP) checks for the download host (often GitHub). smartpm explains this and suggests another manager |
| winget portable install changes PATH | Shows *Note: open a new terminal* |
| `scoop install app@old` when that version's folder still exists | Scoop prints "already installed" and does nothing; smartpm runs `scoop reset app@old` |
| `scoop:app@x` installs are version-locked (`scoop status`/`update` ignore them) | `outdated` still lists them; `upgrade` uses `scoop update app --force` |
| A native tool exits 0 but the version did not change | Recorded as **failed**; smartpm always re-reads the installed version |
| Chocolatey without admin | Refuses before running, with the exact command for an elevated terminal |
| Upgrade with nothing to do | Shown as `skip`, not written to history (so `rollback` stays meaningful) |
| winget fails with `0x8A15005E` on `msstore:` | Your network inspects TLS and winget pins the Store certificate. Shown as *unknown* (CAUTION), never "does not exist", with the fix (exempt `storeedgefd.dsx.mp.microsoft.com`, or admin: `winget settings --enable BypassCertificatePinningForMicrosoftStore`) |
| PowerShell Gallery on stock Windows PowerShell 5.1 | PowerShellGet 1.x needs the NuGet provider and cannot prompt non-interactively; smartpm prints the exact `Install-PackageProvider` command instead of bootstrapping silently. `pwsh` is used when installed, and PSResourceGet when present |
| `name@version` on the Store or Homebrew | Refused before any prompt, with the alternative |

`smartpm rollback` always prints what it will do (`Undo #5 [...] by running: install scoop:fd@10.4.2`)
before asking.

## Troubleshooting / reporting parser bugs

Set `SMARTPM_CAPTURE_DIR` to save the raw bytes, argv and exit code of every native command:

```powershell
$env:SMARTPM_CAPTURE_DIR = "$env:TEMP\smartpm-capture"
smartpm outdated
```

Attach those files to a bug report; they become test fixtures.

## Releasing (maintainers)

**Release checklist** (example: v0.1.18; the PyPI and GitHub setup lines were one-time and are done):

- [ ] pypi.org: *Your projects -> Publishing -> Add a pending publisher* (values in step 3).
- [ ] GitHub *Settings -> Environments*: create `pypi` (optionally require your approval).
- [ ] GitHub *Settings -> General -> Default branch*: `main`.
- [ ] CI is green on `main` (Actions tab).
- [ ] `CHANGELOG.md` has a section for the version.
- [ ] `git tag v0.1.18 && git push origin v0.1.18`, then watch the *Release* workflow.
- [ ] Submit the winget manifests (step 4); check `pipx install smartpm` on a clean machine.

1. Bump `__version__` in `smartpm/__init__.py` (the only place the version lives), add a
   `CHANGELOG.md` section, commit.
2. `git tag vX.Y.Z && git push origin vX.Y.Z`. `.github/workflows/release.yml` then runs the tests,
   builds the sdist/wheel and `smartpm-<version>-windows-x64.exe`, creates the GitHub release (exe,
   `SHA256SUMS.txt`, winget manifests) and publishes to PyPI.
3. **One-time PyPI setup** (before the first tag): on pypi.org, *Your projects -> Publishing -> Add a
   pending publisher*: project `smartpm`, owner `harshal3019`, repository `CMD_CONSOLE`, workflow
   `release.yml`, environment `pypi`; and in GitHub *Settings -> Environments* create `pypi`. No
   token is stored anywhere (trusted publishing).
4. **winget:** unzip `winget-manifests-<version>.zip` from the release and submit it to
   [microsoft/winget-pkgs](https://github.com/microsoft/winget-pkgs) (`wingetcreate submit <folder>`
   or a pull request). Later versions: the same, or `wingetcreate update harshal3019.smartpm`.

Local checks: `python -m pip install ".[release]"`, then `python -m build`, `twine check --strict dist/*`,
`pyinstaller ... packaging/smartpm_entry.py` (same flags as the workflow) and
`python packaging/winget/make_manifest.py --version X --exe <exe>` + `winget validate --manifest <folder>`.

## Tests

```powershell
python -m pytest
$env:SMARTPM_TEST_PLATFORM = "linux"; python -m pytest   # emulate the ubuntu CI leg on Windows
```

The suite runs fully offline and never touches a real package manager. Native-tool parsers are
tested against fixtures in `tests/fixtures/` (real winget and Scoop captures from live
install/upgrade/downgrade/uninstall runs, plus documented-format fixtures for Chocolatey/pip/npm;
see `tests/fixtures/README.md`). Fixtures are byte-exact (`.gitattributes` disables line-ending
conversion).

CI (`.github/workflows/ci.yml`) runs the suite on windows-latest and ubuntu-latest with Python 3.10 and 3.12.

## Roadmap

1. ~~**Windows hardening**~~ (done; open item: live Chocolatey run + real fixtures).
2. ~~**More ecosystems**~~ (done; open items: live runs where the tools are missing, `check` without the native tool installed, pins per project scope).
3. ~~**direct backend**~~ (done; open items: removing one old side-by-side version, `.7z` assets, GitHub Enterprise hosts).
4. ~~**Sysadmin**~~ (done; open items: MCP server enforcement arrives with the MCP server, signed policy files).
5. ~~**Smart layer**~~ (done; open items: live Claude run with a real key, `why` for winget/conda/PowerShell Gallery, recursive dependents).
6. ~~**Polish**~~ (done; open items: first tagged release, PyPI publisher setup and winget submission by the maintainer, arm64 exe, code-signing the exe).
7. **Differentiators**: A ~~`setup`, hardware-aware installs~~ (done; open items: live NVIDIA/ROCm runs, Intel XPU builds opt-in); B ~~supply-chain safety (cooldown, npm install scripts, license policy, SBOM) and `upgrade --explain`~~ (done; open items: live Claude run, cooldown for GitHub releases and OS managers, licenses for winget/Scoop/apt); C ~~offline bundles, `clean`, `serve`~~ (done; open items: offline installs for winget/Scoop/apt, cargo/go bundles, TLS and multi-user tokens for `serve`).
