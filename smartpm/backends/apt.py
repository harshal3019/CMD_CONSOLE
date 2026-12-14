"""apt backend (Debian, Ubuntu and derivatives, including WSL distributions).

Machine-readable sources are preferred: ``dpkg-query -W -f`` for installed
packages, RFC 822 stanzas from ``apt-cache show``. State changes run through
``sudo -n`` when not root (never prompting).

Non-interactive installs: ``DEBIAN_FRONTEND=noninteractive`` must reach dpkg,
but ``sudo`` resets the environment, so it is passed as
``sudo -n env DEBIAN_FRONTEND=noninteractive apt-get ...`` (and as a normal
environment variable when already root). Conffile prompts are answered with
``--force-confdef --force-confold`` (keep the admin's config).
"""

from __future__ import annotations

import re
import sys
from typing import Mapping

from smartpm import platform as _platform
from smartpm.backends.base import Backend
from smartpm.backends.tables import clean_version
from smartpm.disk import dir_size
from smartpm.models import CacheInfo, InstalledPackage, OpResult, OutdatedPackage, PackageInfo, SearchResult
from smartpm.runner import RunResult

NONINTERACTIVE = {"DEBIAN_FRONTEND": "noninteractive"}
DPKG_OPTS = ["-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold"]
DPKG_FORMAT = "${Package}\\t${Version}\\t${db:Status-Abbrev}\\n"
UPGRADABLE_RE = re.compile(r"^(\S+?)/\S+\s+(\S+)\s+\S+\s+\[upgradable from:\s*([^\]]+)\]")


def sudo_run(
    backend: Backend,
    tool: str,
    args: list[str],
    env: Mapping[str, str] | None = None,
    timeout: float | None = 1800,
) -> RunResult:
    """Run ``tool`` as root: directly when root, else ``sudo -n [env K=V] tool ...``.

    ``Backend.run_privileged`` only covers ``backend.tool``; system managers
    need several executables (apt-get, apt-mark, ...), hence this helper.
    """
    if sys.platform == "win32" or _platform.is_admin():
        return backend.runner.run(tool, args, timeout=timeout, env=env)
    resolved = backend.runner.which(tool)
    prefix = ["-n"]
    if env:
        prefix += ["env", *[f"{k}={v}" for k, v in env.items()]]
    return backend.runner.run("sudo", [*prefix, resolved[0] if resolved else tool, *args], timeout=timeout)


def parse_dpkg_query(text: str) -> list[InstalledPackage]:
    """Parse ``dpkg-query -W -f='${Package}\\t${Version}\\t${db:Status-Abbrev}\\n'``.

    Only fully installed packages (status ``ii``) are returned; removed-but-
    configured (``rc``) entries are not installed.
    """
    result = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 2 or not parts[0].strip():
            continue
        status = parts[2].strip() if len(parts) > 2 else "ii"
        if status[:2] != "ii":
            continue
        result.append(InstalledPackage("apt", parts[0].strip(), clean_version(parts[1])))
    return result


def parse_search(text: str) -> list[SearchResult]:
    """Parse ``apt-cache search --names-only`` (``name - description``)."""
    out = []
    for line in text.splitlines():
        name, sep, desc = line.partition(" - ")
        if sep and name.strip() and " " not in name.strip():
            out.append(SearchResult("apt", name.strip(), description=desc.strip() or None))
    return out


def parse_stanzas(text: str) -> list[dict[str, str]]:
    """Parse RFC 822 style stanzas (``apt-cache show``); continuation lines start with a space."""
    stanzas: list[dict[str, str]] = []
    current: dict[str, str] = {}
    last: str | None = None
    for line in text.splitlines():
        if not line.strip():
            if current:
                stanzas.append(current)
            current, last = {}, None
            continue
        if line[:1] in (" ", "\t") and last:
            cont = line.strip()
            current[last] += "\n" + ("" if cont == "." else cont)
            continue
        key, sep, value = line.partition(":")
        if sep and key and " " not in key:
            last = key.strip().lower()
            current[last] = value.strip()
    if current:
        stanzas.append(current)
    return stanzas


def parse_policy(text: str) -> tuple[str | None, str | None]:
    """(installed, candidate) from ``apt-cache policy NAME``; ``(none)`` becomes None."""
    def field(label: str) -> str | None:
        m = re.search(rf"^\s*{label}:\s*(\S+)", text, re.MULTILINE)
        if not m or m.group(1) == "(none)":
            return None
        return m.group(1)

    return field("Installed"), field("Candidate")


def parse_madison(text: str) -> list[str]:
    """Versions from ``apt-cache madison NAME`` (``name | version | source``), newest first, unique."""
    seen: list[str] = []
    for line in text.splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= 3 and parts[1] and parts[1] not in seen:
            seen.append(parts[1])
    return seen


def parse_upgradable(text: str) -> list[OutdatedPackage]:
    """Parse ``apt list --upgradable``; skips ``Listing...`` and the unstable-CLI WARNING."""
    out = []
    for line in text.splitlines():
        m = UPGRADABLE_RE.match(line.strip())
        if m:
            out.append(OutdatedPackage("apt", m.group(1), clean_version(m.group(3)), clean_version(m.group(2))))
    return out


def info_from_show(name: str, show_text: str, policy_text: str) -> PackageInfo | None:
    """Combine ``apt-cache show`` and ``apt-cache policy`` into PackageInfo."""
    stanzas = [s for s in parse_stanzas(show_text) if s.get("package") == name] or parse_stanzas(show_text)
    if not stanzas:
        return None
    installed, candidate = parse_policy(policy_text)
    first = stanzas[0]
    for stanza in stanzas:  # prefer the candidate's stanza
        if candidate and stanza.get("version") == candidate:
            first = stanza
            break
    desc = first.get("description") or first.get("description-en")
    return PackageInfo(
        ecosystem="apt",
        name=first.get("package", name),
        version=candidate or first.get("version"),
        publisher=first.get("maintainer") or None,
        description=desc.splitlines()[0] if desc else None,
        homepage=first.get("homepage") or None,
        versions=[s["version"] for s in stanzas if s.get("version")] or None,
        extra={k: v for k, v in (("section", first.get("section")), ("installed", installed)) if v},
    )


def parse_rdepends(text: str, name: str) -> list[str]:
    """Names under "Reverse Depends:" (``|`` marks an alternative dependency; still a dependent)."""
    out: list[str] = []
    section = False
    for line in text.splitlines():
        if line.strip().lower() == "reverse depends:":
            section = True
            continue
        if section and line.startswith((" ", "\t")):
            pkg = line.strip().lstrip("|").split(":")[0]
            if pkg and pkg != name and pkg not in out:
                out.append(pkg)
    return out



def parse_apt_autoremove(text: str) -> list[str]:
    """Package names from ``apt-get -s autoremove`` ("Remv libfoo1 [1.2-3]")."""
    return sorted({m.group(1) for m in re.finditer(r"^Remv (\S+)", text, re.M)})


class AptBackend(Backend):
    """apt / dpkg (Debian, Ubuntu, WSL)."""

    name = "apt"
    display = "apt"
    tool = "apt-get"
    platforms = ("linux",)
    kind = "app"
    needs_root = True
    install_hint = "apt ships with Debian/Ubuntu; on other distributions use their manager (dnf, pacman)."

    def _priv(self, tool: str, args: list[str]) -> OpResult:
        return self.privileged_result(sudo_run(self, tool, args, env=NONINTERACTIVE))

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        res = self.runner.run("apt-cache", ["search", "--names-only", query], timeout=120)
        return parse_search(res.stdout)[:limit]

    def info(self, name: str) -> PackageInfo | None:
        show = self.runner.run("apt-cache", ["show", name], timeout=120)
        if not show.ok or not show.stdout.strip():
            return None
        policy = self.runner.run("apt-cache", ["policy", name], timeout=120)
        info = info_from_show(name, show.stdout, policy.stdout)
        if info is not None:
            madison = self.runner.run("apt-cache", ["madison", name], timeout=120)
            info.versions = parse_madison(madison.stdout) or info.versions
        return info

    def installed(self) -> list[InstalledPackage]:
        return parse_dpkg_query(self.runner.run("dpkg-query", ["-W", "-f", DPKG_FORMAT], timeout=120).stdout)

    def installed_version(self, name: str) -> str | None:
        res = self.runner.run("dpkg-query", ["-W", "-f", DPKG_FORMAT, name], timeout=60)
        for pkg in parse_dpkg_query(res.stdout):
            if pkg.name == name:
                return pkg.version
        return None

    def dependents(self, name: str) -> list[str] | None:
        res = self.runner.run("apt-cache", ["rdepends", "--installed", "--no-recommends", "--no-suggests", "--no-conflicts",
                                            "--no-breaks", "--no-replaces", "--no-enhances", name], timeout=120)
        return parse_rdepends(res.stdout, name) if res.ok else None

    def outdated(self) -> list[OutdatedPackage]:
        return parse_upgradable(self.runner.run("apt", ["list", "--upgradable"], timeout=300).stdout)

    def install(self, name: str, version: str | None = None) -> OpResult:
        args = ["install", "-y", *DPKG_OPTS]
        if version:
            args += ["--allow-downgrades", f"{name}={version}"]
        else:
            args.append(name)
        return self._priv("apt-get", args)

    def uninstall(self, name: str) -> OpResult:
        return self._priv("apt-get", ["remove", "-y", name])

    def upgrade(self, name: str) -> OpResult:
        return self._priv("apt-get", ["install", "-y", *DPKG_OPTS, "--only-upgrade", name])

    def native_pin(self, name: str, version: str | None = None) -> OpResult | None:
        # apt-mark holds the installed version; a different version is tracked by smartpm only.
        return self.privileged_result(sudo_run(self, "apt-mark", ["hold", name], timeout=120))

    def native_unpin(self, name: str) -> OpResult | None:
        return self.privileged_result(sudo_run(self, "apt-mark", ["unhold", name], timeout=120))

    def cache_info(self) -> CacheInfo | None:
        path = "/var/cache/apt/archives"
        return CacheInfo(self.name, path, dir_size(path), "sudo apt-get clean")

    def clean_cache(self) -> OpResult:
        return self.privileged_result(self.run_privileged(["clean"], timeout=600))

    def orphans(self) -> list[str] | None:
        res = self.run(["-s", "autoremove"], timeout=300)
        return parse_apt_autoremove(res.stdout) if res.ok else None

