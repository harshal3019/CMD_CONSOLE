"""Microsoft Store apps through winget's ``msstore`` source.

Same tool and output formats as the winget backend; only the source and a few
Store rules differ:

* ids are Store product ids (``9NBLGGH4NNS1``), resolved from monikers/names by winget;
* the Store only offers the current version, so ``name@version`` is refused;
* the source pins Microsoft's TLS certificate, so networks that inspect TLS fail
  with 0x8A15005E. smartpm reports that as "unknown" plus the fix, never as
  "package does not exist".
"""

from __future__ import annotations

from smartpm.backends.winget import AGREE, COMMON, WingetBackend, parse_upgrade
from smartpm.models import OpResult, OutdatedPackage


class MsStoreBackend(WingetBackend):
    """Microsoft Store (winget msstore source)."""

    name = "msstore"
    display = "Microsoft Store"
    source = "msstore"
    supports_version_install = False
    version_install_hint = "The Microsoft Store only offers the current version: smartpm install msstore:<id>"

    def _owns(self, source: str | None) -> bool:
        return (source or "").lower() == "msstore"

    def info(self, name: str):
        # `show --versions` is meaningless for the Store (one version only).
        return self._show(name)

    def outdated(self) -> list[OutdatedPackage]:
        res = self.run(["upgrade", *self._src(), *COMMON], timeout=300)
        return self._label(parse_upgrade(res.stdout))

    def install(self, name: str, version: str | None = None) -> OpResult:
        # Engine refuses versions first (supports_version_install); never pass one to the Store.
        return self._act(["install", "--id", name, "--exact", *self._src(), "--silent", *AGREE])

    def native_pin(self, name: str, version: str | None = None) -> OpResult | None:
        # winget pins apply to Store apps too; a version pin makes no sense with one version.
        return super().native_pin(name, None)
