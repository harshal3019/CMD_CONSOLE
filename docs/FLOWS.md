# How smartpm works: flow diagrams

Each diagram shows one process: what smartpm checks, in which order, and where it stops. GitHub draws
them as pictures; each section also links a ready-made PNG (in `docs/images/flows/`) for slides or
chat. For every command and option see the [README](../README.md); for step-by-step
use see the [manual](MANUAL.md).

- [1. The big picture](#1-the-big-picture)
- [2. `smartpm install`](#2-smartpm-install)
- [3. Readiness: will it install here?](#3-readiness-will-it-install-here)
- [4. Upgrade, history and rollback](#4-upgrade-history-and-rollback)
- [5. `smartpm apply` (a whole machine from a file)](#5-smartpm-apply-a-whole-machine-from-a-file)
- [6. `smartpm setup` (a cloned project)](#6-smartpm-setup-a-cloned-project)
- [7. Offline bundles](#7-offline-bundles)
- [8. Voice assistant API (`smartpm serve`)](#8-voice-assistant-api-smartpm-serve)
- [9. `smartpm clean`](#9-smartpm-clean)
- [10. Releasing a new version](#10-releasing-a-new-version)

---

## 1. The big picture

[Picture (PNG)](images/flows/01-big-picture.png)

smartpm does not replace package managers; it drives them through one engine that checks, records
and can undo every change.

```mermaid
flowchart LR
    U([You / a script / Jarvis]) --> CLI[smartpm CLI<br/>or local API]
    CLI --> E{{Engine}}
    E --> P[Policy<br/>allowed? licenses?]
    E --> S[Safety check<br/>ALLOW / CAUTION / BLOCK]
    E --> R[Readiness<br/>Python/Node, builds,<br/>disk, admin]
    E --> B[Backends]
    B --> W[winget · Store · Scoop<br/>Chocolatey · PS Gallery]
    B --> L[pip · npm · cargo · go<br/>gem · conda · dotnet · composer]
    B --> X[apt · dnf · pacman · brew]
    B --> D[GitHub releases · URLs<br/>smartpm's own installer]
    E --> H[(History + audit log)]
    H --> RB[rollback]
```

## 2. `smartpm install`

[Picture (PNG)](images/flows/02-install.png)

Every install goes through the same gates. Policy can never be skipped; the safety check and
readiness can be overridden with `--force`.

```mermaid
flowchart TD
    A([smartpm install pip:numpy]) --> B[Find the package manager<br/>pip:, npm:, gh:, or bare name]
    B --> C{Policy allows it?}
    C -- no --> X1[/Refused, exit 2<br/>recorded in audit log/]
    C -- yes --> D[Safety check:<br/>age, downloads, look-alike names,<br/>known vulnerabilities]
    D --> E{Verdict}
    E -- BLOCK --> X2[/Refused, exit 2<br/>--force to override/]
    E -- CAUTION --> F[Ask: install anyway?]
    E -- ALLOW --> G
    F -- yes --> G
    F -- no --> X3[/Skipped/]
    G[Cooldown:<br/>skip releases younger than 7 days] --> H[Readiness check<br/>see diagram 3]
    H --> I{Fits this machine?}
    I -- no --> X4[/Won't install, exit 2<br/>shows the exact fix/]
    I -- "older version fits" --> J[Pick newest version that fits]
    I -- yes --> K
    J --> K[Show the plan:<br/>install / upgrade / downgrade,<br/>version, notes, warnings]
    K --> L{--dry-run?}
    L -- yes --> Y([Stop: nothing changed])
    L -- no --> M[Confirm, unless --yes]
    M --> N[Run the native tool<br/>pip, npm, winget, ...]
    N --> O[(Record before → after<br/>in history + audit log)]
    O --> Z([Done · smartpm rollback can undo it])
```

## 3. Readiness: will it install here?

[Picture (PNG)](images/flows/03-readiness.png)

Checked before every install and shown by `--dry-run`. Unknown facts are skipped, never guessed.

```mermaid
flowchart TD
    A([Package + version]) --> R1{Needs a Python / Node.js<br/>version you don't have?}
    R1 -- "no / unknown" --> R2
    R1 -- "yes, you asked for 'latest'" --> P1[Pick the newest version<br/>that supports your runtime]
    R1 -- "yes, exact version (pip)" --> B1[/BLOCKED + how to get<br/>the right Python/]
    R1 -- "yes (npm)" --> W1[/WARNING: may not run/]
    P1 --> R2
    W1 --> R2
    R2{Ready-made build for<br/>this OS / CPU / Python?}
    R2 -- yes --> R3
    R2 -- "only source code" --> W2[/WARNING: needs a C/C++ compiler/]
    R2 -- "nothing for this OS" --> B2[/BLOCKED: e.g. a macOS-only package/]
    W2 --> R3
    R3{Enough disk space?}
    R3 -- yes --> R4
    R3 -- low --> W3[/WARNING + smartpm clean/]
    R3 -- "not even for the download" --> B3[/BLOCKED/]
    W3 --> R4
    R4{Admin / sudo rights needed<br/>and missing?}
    R4 -- no --> OK([Fits: install])
    R4 -- "Chocolatey, not elevated" --> B4[/BLOCKED: open Terminal Admin/]
    R4 -- "apt/dnf/pacman, no sudo" --> W4[/WARNING: run sudo -v first/]
    W4 --> OK
```

## 4. Upgrade, history and rollback

[Picture (PNG)](images/flows/04-upgrade-rollback.png)

```mermaid
sequenceDiagram
    actor You
    participant S as smartpm
    participant T as Native tool
    participant H as History
    You->>S: smartpm upgrade --all
    S->>S: skip pinned packages, apply cooldown
    loop each outdated package
        S->>T: upgrade (e.g. pip install -U requests)
        T-->>S: result
        S->>H: record no. 42: requests 2.31.0 → 2.32.3
    end
    Note over You,H: something broke?
    You->>S: smartpm history
    S-->>You: 42 upgrade requests 2.31.0 → 2.32.3
    You->>S: smartpm rollback 42
    S->>T: install requests==2.31.0
    S->>H: record the rollback (it can be undone too)
```

## 5. `smartpm apply` (a whole machine from a file)

[Picture (PNG)](images/flows/05-apply.png)

```mermaid
flowchart LR
    F[setup.yaml<br/>packages, versions, pins,<br/>per-OS sections] --> A[smartpm apply]
    A --> C[Compare with what is installed]
    C --> P[Plan: install / upgrade /<br/>downgrade / pin / remove /<br/>already OK / blocked]
    P --> Q{--dry-run?}
    Q -- yes --> S([Show the plan only])
    Q -- no --> R[Each change through the engine<br/>policy · safety · readiness · history]
    R --> Z([Exit 0 ok · 1 failed · 2 blocked · 3 partial])
    Z -. "run it again" .-> N([Nothing to do])
```

## 6. `smartpm setup` (a cloned project)

[Picture (PNG)](images/flows/06-setup.png)

```mermaid
flowchart TD
    A([cd my-project · smartpm setup]) --> D[Read project files:<br/>.nvmrc · .python-version · package.json<br/>pyproject.toml · requirements.txt<br/>composer.json · Cargo.toml · go.mod · Dockerfile]
    D --> T{uv / fnm installed?}
    T -- no --> I[Install them from GitHub releases<br/>checksum-verified, no admin]
    T -- yes --> V
    I --> V[Install the right Python with uv<br/>and the right Node.js with fnm]
    V --> Dep[Install dependencies with the project's tool:<br/>npm/pnpm/yarn · uv/poetry/pip · composer · cargo ...]
    Dep --> St[(Remember lockfile hashes)]
    St --> Z([Next run: only changed steps run again])
```

## 7. Offline bundles

[Picture (PNG)](images/flows/07-offline-bundles.png)

```mermaid
sequenceDiagram
    participant Net as Machine WITH internet
    participant USB as Folder / USB / LAN share
    participant Air as Machine WITHOUT internet
    Net->>Net: smartpm bundle create setup.yaml D:\bundle
    Note right of Net: downloads PyPI and npm packages with<br/>all dependencies, GitHub/URL files,<br/>writes bundle.json with SHA256 of every file
    Net->>USB: copy the folder
    USB->>Air: copy the folder
    Air->>Air: smartpm bundle install D:\bundle
    Note right of Air: checks every checksum and the OS/CPU,<br/>then installs with policy, pins and history
```

## 8. Voice assistant API (`smartpm serve`)

[Picture (PNG)](images/flows/08-voice-api.png)

Nothing changes in a single call: `plan` only describes, `confirm` acts once, within 5 minutes.

```mermaid
sequenceDiagram
    actor You
    participant J as Jarvis
    participant S as smartpm serve<br/>127.0.0.1 + token
    You->>J: "Install 7zip"
    J->>S: POST /v1/plan {"action":"install","refs":["7zip"]}
    S->>S: policy · safety · readiness · cooldown
    S-->>J: {"say":"I will install 7zip 24.09. Shall I go ahead?","plan_id":"..."}
    J->>You: speaks the sentence
    You->>J: "Yes"
    J->>S: POST /v1/confirm {"plan_id":"..."}
    S-->>J: installed, recorded in history
    J->>You: "Done"
```

## 9. `smartpm clean`

[Picture (PNG)](images/flows/09-clean.png)

```mermaid
flowchart LR
    A([smartpm clean --dry-run]) --> C1[Caches: pip · npm · scoop<br/>composer · go · conda ... with sizes]
    A --> C2[Unused dependencies:<br/>apt · dnf · pacman · brew]
    A --> C3[Duplicates: same app<br/>from two managers]
    C1 --> R{Remove?}
    C2 --> R
    C3 --> K["only with --keep &lt;manager&gt;"]
    R -- "--caches / --orphans" --> D[Native clean commands<br/>each removal recorded]
```

## 10. Releasing a new version

[Picture (PNG)](images/flows/10-release.png)

```mermaid
flowchart LR
    V[Bump __version__<br/>+ CHANGELOG] --> C[commit + push]
    C --> CI{CI green?<br/>Windows + Ubuntu,<br/>Python 3.10 + 3.12}
    CI -- no --> F[Fix: failing tests are<br/>annotations on the run page]
    F --> C
    CI -- yes --> T[git tag vX.Y.Z<br/>git push origin vX.Y.Z]
    T --> RW[Release workflow]
    RW --> PK[wheel + sdist]
    RW --> EXE[Windows exe<br/>+ winget manifests]
    PK --> GH[GitHub release]
    EXE --> GH
    PK --> PY[PyPI<br/>trusted publishing]
    GH --> WG[winget-pkgs PR<br/>by hand]
```
