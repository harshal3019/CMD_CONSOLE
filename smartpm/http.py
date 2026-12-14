"""Tiny JSON-over-HTTP helper that distinguishes 'not found' from 'unknown'."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from smartpm import __version__

USER_AGENT = f"smartpm/{__version__} (+https://github.com/smartpm)"


@dataclass
class HttpResult:
    """status is None when the request failed (network error => unknown)."""

    status: int | None
    data: Any = None
    #: Response headers (lower-case names), when known.
    headers: dict[str, str] | None = None

    @property
    def ok(self) -> bool:
        return self.status is not None and 200 <= self.status < 300

    @property
    def not_found(self) -> bool:
        return self.status == 404


class Http:
    """JSON HTTP client. Tests substitute a fake with the same interface."""

    def __init__(self, timeout: float = 10.0) -> None:
        self.timeout = timeout

    def _request(self, method: str, url: str, json: Any = None, headers: dict[str, str] | None = None) -> HttpResult:
        try:
            with httpx.Client(timeout=self.timeout, headers={"User-Agent": USER_AGENT}, follow_redirects=True) as c:
                resp = c.request(method, url, json=json, headers=headers)
        except httpx.HTTPError:
            return HttpResult(None)
        try:
            data = resp.json() if resp.content else None
        except ValueError:
            data = None
        return HttpResult(resp.status_code, data, {k.lower(): v for k, v in resp.headers.items()})

    def get_json(self, url: str, headers: dict[str, str] | None = None) -> HttpResult:
        """GET ``url`` and decode JSON."""
        return self._request("GET", url, headers=headers)

    def get_text(self, url: str, headers: dict[str, str] | None = None) -> HttpResult:
        """GET ``url``; ``data`` is the body as text (XML feeds, checksum files)."""
        try:
            with httpx.Client(timeout=self.timeout, headers={"User-Agent": USER_AGENT}, follow_redirects=True) as c:
                resp = c.get(url, headers=headers)
        except httpx.HTTPError:
            return HttpResult(None)
        return HttpResult(resp.status_code, resp.text, {k.lower(): v for k, v in resp.headers.items()})

    def post_json(self, url: str, body: Any, headers: dict[str, str] | None = None) -> HttpResult:
        """POST ``body`` as JSON to ``url`` and decode the JSON reply."""
        return self._request("POST", url, json=body, headers=headers)
