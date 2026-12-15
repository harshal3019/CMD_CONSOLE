"""This machine's smartpm license: one ``smartpm.licp`` file in the smartpm data folder.

smartpm creates it on its first command and reuses it from then on: ``pip uninstall smartpm``
does not remove the data folder, so a reinstall finds the same file and does not create a new
key. The key identifies this Windows/Linux/macOS user on this computer in the local tracking
(``smartpm license``) and, when the admin runs a central dashboard, on the server - without a
join code.

The file is JSON::

    {"format": "smartpm-license/1", "key": "SPM-ABCD-EFGH-JKLM-NPQR", "secret": "...",
     "created": "2026-12-15T10:00:00+00:00", "hostname": "...", "os_user": "...", "os": "...",
     "smartpm": "0.1.9", "checksum": "sha256 of the other fields"}

``key`` is the public id (shown on dashboards). ``secret`` proves to a server that a re-register
comes from the machine that first registered the key; it is never shown or sent anywhere else.
The checksum catches a damaged or hand-edited file (it is not a signature: anyone who can write
the file can also recompute it). A damaged file is kept as ``smartpm.licp.bad`` and a new license
is created.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import secrets
import socket
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from smartpm import __version__
from smartpm.paths import data_dir

FORMAT = "smartpm-license/1"
FILENAME = "smartpm.licp"
KEY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I: easy to read out


@dataclass
class License:
    key: str
    secret: str
    created: str
    hostname: str
    os_user: str
    os: str
    smartpm: str
    format: str = FORMAT

    def fields(self) -> dict[str, Any]:
        return asdict(self)

    def public(self) -> dict[str, Any]:
        """Everything except the secret."""
        out = self.fields()
        out.pop("secret")
        return out


def license_path() -> Path:
    return data_dir() / FILENAME


def new_key() -> str:
    return "SPM-" + "-".join("".join(secrets.choice(KEY_ALPHABET) for _ in range(4)) for _ in range(4))


def checksum(fields: dict[str, Any]) -> str:
    body = json.dumps({k: fields[k] for k in sorted(fields) if k != "checksum"}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _os_user() -> str:
    from smartpm.usage import os_user

    return os_user()


def _new() -> License:
    return License(key=new_key(), secret=secrets.token_hex(32),
                   created=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                   hostname=socket.gethostname(), os_user=_os_user(), os=platform.platform(), smartpm=__version__)


def parse(text: str) -> License:
    """A license from the file's text; ValueError when it is not a valid smartpm license."""
    data = json.loads(text)
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ValueError("not a smartpm license file")
    names = set(License.__dataclass_fields__)
    if set(data) != names | {"checksum"} or not all(isinstance(data[k], str) for k in names):
        raise ValueError("fields are missing or wrong")
    if data["checksum"] != checksum(data):
        raise ValueError("checksum does not match (the file was damaged or edited)")
    if not data["key"].startswith("SPM-") or len(data["secret"]) < 32:
        raise ValueError("bad key or secret")
    return License(**{k: data[k] for k in names})


def read(path: Path | None = None) -> License | None:
    """The license, or None when there is no file. ValueError when the file is damaged."""
    path = path or license_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return parse(text)


def _write_new(path: Path, lic: License) -> bool:
    """Create the file; False when another smartpm process created it first."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = lic.fields()
    data["checksum"] = checksum(data)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    return True


def ensure() -> tuple[License, bool, str | None]:
    """This machine's license: (license, created_now, note).

    An existing valid ``smartpm.licp`` is always reused. A damaged one is renamed to
    ``smartpm.licp.bad`` (the note says so) and replaced by a new license.
    """
    path = license_path()
    note = None
    for _ in range(3):
        try:
            found = read(path)
        except (ValueError, OSError) as exc:
            bad = path.with_name(FILENAME + ".bad")
            try:
                os.replace(path, bad)
            except OSError:
                pass
            note = f"The license file {path} was unusable ({exc}); it was kept as {bad} and a new license was created."
            found = None
        if found is not None:
            return found, False, note
        lic = _new()
        if _write_new(path, lic):
            return lic, True, note
    raise OSError(f"Could not create {path}")


def local_tracking(history: list[Any]) -> dict[str, Any]:
    """Counts of what smartpm changed on this machine (from its history), newest first."""
    counts: dict[str, int] = {}
    for h in history:
        if h.status == "ok":
            counts[h.op] = counts.get(h.op, 0) + 1
    return {
        "changes": sum(counts.values()), "by_action": dict(sorted(counts.items())),
        "failed": sum(1 for h in history if h.status != "ok"),
        "first": history[-1].ts if history else None, "last": history[0].ts if history else None,
        "recent": [{"when": h.ts, "op": h.op, "package": f"{h.ecosystem}:{h.name}", "to": h.to_version,
                    "status": h.status} for h in history[:5]],
    }
