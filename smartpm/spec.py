"""Parsing package references: ``[ecosystem:]name[@version]``.

Examples: ``git``, ``winget:Git.Git``, ``pip:requests@2.31.0``,
``npm:@types/node@20.1.0``, ``choco:nodejs-lts``.
"""

from __future__ import annotations

import re

from smartpm.errors import SmartpmError
from smartpm.models import PackageRef

#: Alias -> canonical ecosystem key.
ALIASES: dict[str, str] = {
    "winget": "winget", "wg": "winget",
    "scoop": "scoop",
    "choco": "chocolatey", "chocolatey": "chocolatey",
    "pypi": "pypi", "pip": "pypi", "py": "pypi", "python": "pypi", "uv": "pypi",
    "npm": "npm", "node": "npm", "js": "npm",
    "composer": "composer", "php": "composer", "packagist": "composer",
    "cargo": "cargo", "crates": "cargo", "rust": "cargo",
    "dotnet": "dotnet", "dotnet-tool": "dotnet",
    "psgallery": "psgallery", "ps": "psgallery", "pwsh": "psgallery", "powershell": "psgallery",
    "go": "go", "golang": "go",
    "gem": "gem", "ruby": "gem", "rubygems": "gem",
    "conda": "conda", "mamba": "conda",
    "msstore": "msstore", "store": "msstore",
    "apt": "apt", "deb": "apt",
    "dnf": "dnf", "yum": "dnf", "rpm": "dnf",
    "pacman": "pacman", "arch": "pacman",
    "brew": "brew", "homebrew": "brew",
    "gh": "github", "github": "github",
    "url": "url",
}

# Letters, digits and the punctuation real ids use (Notepad++.Notepad++,
# @scope/pkg, extras/bucket, golang.org/x/tools/gopls). Shell metacharacters
# are rejected because .cmd shims are run through cmd.exe and PowerShell.
NAME_RE = re.compile(r"^@?[A-Za-z0-9][A-Za-z0-9._+\-/]*$")
#: https URLs without shell metacharacters (downloads never go through a shell, but refs end up in logs and scripts).
URL_RE = re.compile(r"^https://[^\s\"'<>|^`{}\;]+$")
#: Ecosystems whose names contain '@' (Homebrew's versioned formulae and casks).
NAME_AT_ECOSYSTEMS = frozenset({"brew"})
BREW_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+\-/@]*$")
# ':' allows Debian epochs (apt:openssl@1:3.0.2-0ubuntu1).
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+\-~:]*$")


def canonical_ecosystem(alias: str) -> str:
    """Map an alias (``pip``) to its ecosystem key (``pypi``)."""
    key = alias.strip().lower()
    if key not in ALIASES:
        known = ", ".join(sorted(set(ALIASES)))
        raise SmartpmError(f"Unknown ecosystem '{alias}'.", hint=f"Use one of: {known}")
    return ALIASES[key]


def parse_ref(text: str) -> PackageRef:
    """Parse a package reference string."""
    raw = text.strip()
    if not raw:
        raise SmartpmError("Empty package name.")
    if raw.lower().startswith(("https://", "http://")):
        raw = "url:" + raw
    eco: str | None = None
    head, sep, rest = raw.partition(":")
    if sep and head and not head.startswith("@") and "/" not in head and "@" not in head:
        eco = canonical_ecosystem(head)
        raw = rest
    if eco == "url":
        # The whole URL is the name; a fixed file has no separate version.
        if raw.lower().startswith("http://"):
            raise SmartpmError("Only https:// URLs are allowed.", hint="Use the https:// address of the file.")
        if "://" not in raw and NAME_RE.match(raw):
            return PackageRef(eco, raw, None)  # an installed app's name: smartpm uninstall url:fzf
        if not URL_RE.match(raw):
            raise SmartpmError(f"Invalid URL '{raw}'.", hint="smartpm install url:https://example.com/tool-1.0-windows-x64.zip")
        return PackageRef(eco, raw, None)
    if eco in NAME_AT_ECOSYSTEMS:
        # '@' is part of the name (python@3.12, firefox@esr); these tools cannot install other versions.
        if not BREW_NAME_RE.match(raw):
            raise SmartpmError(f"Invalid package name '{raw}'.", hint="Names may use letters, digits and . _ - + / @")
        return PackageRef(eco, raw, None)
    # The version separator is the last '@' that is not the scope prefix.
    at = raw.rfind("@")
    name, version = (raw[:at], raw[at + 1 :]) if at > 0 else (raw, None)
    if not NAME_RE.match(name):
        raise SmartpmError(f"Invalid package name '{name}'.", hint="Names may use letters, digits and . _ - + / @")
    if version is not None and not VERSION_RE.match(version):
        raise SmartpmError(f"Invalid version '{version}'.")
    return PackageRef(eco, name, version)
