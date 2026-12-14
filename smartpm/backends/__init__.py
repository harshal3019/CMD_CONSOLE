"""Backend registry. Add new ecosystems to ``BACKEND_CLASSES``."""

from __future__ import annotations

import sys

from smartpm.backends.apt import AptBackend
from smartpm.backends.base import Backend
from smartpm.backends.brew import BrewBackend
from smartpm.backends.cargo import CargoBackend
from smartpm.backends.choco import ChocoBackend
from smartpm.backends.composer import ComposerBackend
from smartpm.backends.conda import CondaBackend
from smartpm.backends.direct import GithubBackend, UrlBackend
from smartpm.backends.dnf import DnfBackend
from smartpm.backends.dotnet import DotnetToolBackend
from smartpm.backends.gem import GemBackend
from smartpm.backends.go import GoBackend
from smartpm.backends.msstore import MsStoreBackend
from smartpm.backends.npm import NpmBackend
from smartpm.backends.pacman import PacmanBackend
from smartpm.backends.psgallery import PsGalleryBackend
from smartpm.backends.pypi import PypiBackend
from smartpm.backends.scoop import ScoopBackend
from smartpm.backends.winget import WingetBackend
from smartpm.http import Http
from smartpm.runner import Runner

BACKEND_CLASSES: dict[str, type[Backend]] = {
    cls.name: cls
    for cls in (
        # apps
        WingetBackend, MsStoreBackend, ScoopBackend, ChocoBackend, AptBackend, DnfBackend, PacmanBackend, BrewBackend,
        # smartpm's own installer (portable apps)
        GithubBackend, UrlBackend,
        # language / tool ecosystems
        PypiBackend, NpmBackend, ComposerBackend, CargoBackend, DotnetToolBackend, PsGalleryBackend,
        GoBackend, GemBackend, CondaBackend,
    )
}

#: Order tried for a bare ref like ``smartpm install git`` (apps only), by sys.platform prefix.
DEFAULT_APP_ORDER: dict[str, tuple[str, ...]] = {
    "win32": ("winget", "scoop", "chocolatey"),
    # Only one of apt/dnf/pacman exists on a given distro; brew is the per-user fallback.
    "linux": ("apt", "dnf", "pacman", "brew"),
    "darwin": ("brew",),
}


class Registry:
    """Lazily constructed backends sharing one runner and HTTP client."""

    def __init__(
        self,
        runner: Runner | None = None,
        http: Http | None = None,
        classes: dict[str, type[Backend]] | None = None,
    ) -> None:
        self.runner = runner or Runner()
        self.http = http or Http()
        self.classes = classes if classes is not None else BACKEND_CLASSES
        self._cache: dict[str, Backend] = {}

    def names(self) -> list[str]:
        """All registered ecosystem keys."""
        return list(self.classes)

    def get(self, name: str, scope: str = "global") -> Backend:
        """Backend instance for an ecosystem key and scope (KeyError if unknown)."""
        key = f"{name}#{scope}"
        if key not in self._cache:
            self._cache[key] = self.classes[name](runner=self.runner, http=self.http, scope=scope)
        return self._cache[key]

    def all(self) -> list[Backend]:
        """Every registered backend."""
        return [self.get(n) for n in self.classes]

    def available(self) -> list[Backend]:
        """Backends whose native tool is installed here."""
        return [b for b in self.all() if b.available()]

    def default_order(self) -> list[Backend]:
        """App backends to try for a ref without an ecosystem prefix."""
        names = next((v for k, v in DEFAULT_APP_ORDER.items() if sys.platform.startswith(k)), ())
        return [self.get(n) for n in names if n in self.classes]


__all__ = ["Backend", "BACKEND_CLASSES", "Registry"]
