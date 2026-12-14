"""Check every package id in smartpm/data/catalog.json and equivalents.json against its registry.

Maintainer tool (needs the network; not part of the offline test suite). Run it after editing
either file and before committing:

    python tools/verify_data.py

Exit code 0 = every id was confirmed. Ids that do not exist are listed as MISSING; ids that
could not be checked (network) as UNKNOWN. Never commit a MISSING id.
"""

from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from smartpm.backends import Registry  # noqa: E402

UA = {"User-Agent": "smartpm-verify-data"}
client = httpx.Client(timeout=30, headers=UA, follow_redirects=True)


def _status(url: str) -> int | None:
    try:
        return client.get(url).status_code
    except httpx.HTTPError:
        return None


def _exists(url: str) -> bool | None:
    code = _status(url)
    return None if code is None or code >= 500 or code == 429 else code == 200


def winget(pid: str) -> bool | None:
    parts = pid.split(".")
    path = "/".join([parts[0][0].lower(), *parts])
    return _exists(f"https://github.com/microsoft/winget-pkgs/tree/master/manifests/{path}")


def scoop(pid: str) -> bool | None:
    results = [_exists(f"https://raw.githubusercontent.com/ScoopInstaller/{b}/master/bucket/{pid}.json") for b in ("Main", "Extras")]
    return True if True in results else None if None in results else False


def chocolatey(pid: str) -> bool | None:
    return _exists(f"https://community.chocolatey.org/packages/{pid}")


def brew(pid: str) -> bool | None:
    results = [_exists(f"https://formulae.brew.sh/api/{kind}/{pid}.json") for kind in ("formula", "cask")]
    return True if True in results else None if None in results else False


def apt(pid: str) -> bool | None:
    """Ubuntu (noble), then Debian (bookworm); the sites throttle parallel requests, so retry."""
    for _ in range(3):
        misses = 0
        for url in (f"https://packages.ubuntu.com/noble/{pid}", f"https://packages.debian.org/bookworm/{pid}"):
            try:
                r = client.get(url)
            except httpx.HTTPError:
                continue
            if r.status_code == 200 and "No such package" not in r.text:
                return True
            if r.status_code in (200, 404):
                misses += 1
        if misses == 2:
            return False  # both sites answered: not packaged
    return None


def dnf(pid: str) -> bool | None:
    code = _status(f"https://mdapi.fedoraproject.org/rawhide/pkg/{pid}")
    return None if code is None or code >= 500 else code == 200


def pacman(pid: str) -> bool | None:
    try:
        r = client.get(f"https://archlinux.org/packages/search/json/?name={quote(pid)}")
        return bool(r.json().get("results")) if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None


def github(pid: str) -> bool | None:
    try:
        r = client.get(f"https://github.com/{pid}/releases/latest")
    except httpx.HTTPError:
        return None
    if r.status_code == 404:
        return False
    return "/releases/tag/" in str(r.url) if r.status_code == 200 else None


CUSTOM = {"winget": winget, "scoop": scoop, "chocolatey": chocolatey, "brew": brew, "apt": apt, "dnf": dnf,
          "pacman": pacman, "github": github}
registry = Registry()


def check(eco: str, pid: str) -> bool | None:
    if eco in CUSTOM:
        return CUSTOM[eco](pid)
    return registry.get(eco).facts(pid).exists  # pypi, npm, cargo, gem, composer, dotnet, psgallery, go, conda


def main() -> int:
    data = ROOT / "smartpm" / "data"
    pairs: set[tuple[str, str]] = set()
    for spec in json.loads((data / "catalog.json").read_text(encoding="utf-8"))["tasks"].values():
        pairs |= {(c["ecosystem"], c["id"]) for c in spec["candidates"]}
    for group in json.loads((data / "equivalents.json").read_text(encoding="utf-8"))["software"].values():
        pairs |= {(eco, pid) for eco, ids in group.items() for pid in ids}
    ordered = sorted(pairs)
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda p: check(*p), ordered))
    bad = 0
    for (eco, pid), ok in zip(ordered, results):
        if ok is not True:
            bad += 1
            print(f"{'MISSING' if ok is False else 'UNKNOWN'}  {eco}:{pid}")
    print(f"{len(ordered) - bad}/{len(ordered)} ids confirmed.")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
