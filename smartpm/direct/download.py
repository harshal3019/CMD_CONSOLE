"""Resumable HTTPS downloads with SHA256.

A partial download is kept as ``<dest>.part``; the next attempt asks for the
rest with an HTTP Range request. Servers that ignore Range (200 instead of 206)
get a clean restart. The hash is computed from the finished file, so a resumed
download is verified exactly like a fresh one.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx

from smartpm.http import USER_AGENT

Progress = Callable[[int, int | None], None]


@dataclass
class DownloadResult:
    """Outcome of a download. ``error`` is None on success."""

    path: Path | None
    sha256: str | None = None
    size: int = 0
    resumed: bool = False
    error: str | None = None


def sha256_file(path: Path) -> str:
    """Hex SHA256 of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Downloader:
    """Downloads files. Tests substitute a fake with the same ``fetch`` signature."""

    def __init__(self, timeout: float = 60.0, transport: httpx.BaseTransport | None = None) -> None:
        self.timeout = timeout
        self.transport = transport  # tests: httpx.MockTransport

    def fetch(self, url: str, dest: Path, expected_size: int | None = None, progress: Progress | None = None) -> DownloadResult:
        """Download ``url`` to ``dest`` (resuming ``dest.part`` if present)."""
        if not url.lower().startswith("https://"):
            return DownloadResult(None, error=f"Refusing non-HTTPS download: {url}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        have = part.stat().st_size if part.exists() else 0
        if expected_size and have >= expected_size:
            have = 0  # a stale or oversized partial file: start again
            part.unlink(missing_ok=True)
        headers = {"User-Agent": USER_AGENT}
        if have:
            headers["Range"] = f"bytes={have}-"
        resumed = False
        try:
            with httpx.Client(timeout=self.timeout, follow_redirects=True, transport=self.transport) as client:
                with client.stream("GET", url, headers=headers) as resp:
                    if resp.status_code == 416:  # nothing left to fetch
                        resumed = have > 0
                    elif resp.status_code == 206 and have:
                        resumed = True
                        self._write(resp, part, "ab", have, expected_size, progress)
                    elif resp.status_code == 200:
                        self._write(resp, part, "wb", 0, expected_size, progress)
                    else:
                        return DownloadResult(None, error=f"Download failed: HTTP {resp.status_code} for {url}")
        except httpx.HTTPError as exc:
            kept = part.stat().st_size if part.exists() else 0
            note = f" ({kept} bytes kept; run the same command again to resume)" if kept else ""
            return DownloadResult(None, error=f"Download interrupted: {exc}{note}")
        size = part.stat().st_size
        if expected_size is not None and size != expected_size:
            return DownloadResult(None, error=f"Download incomplete: got {size} of {expected_size} bytes; run the same command again to resume.")
        part.replace(dest)
        return DownloadResult(dest, sha256_file(dest), size, resumed)

    @staticmethod
    def _write(resp: httpx.Response, part: Path, mode: str, start: int, total: int | None, progress: Progress | None) -> None:
        done = start
        with open(part, mode) as fh:
            for chunk in resp.iter_bytes(1 << 16):
                fh.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
