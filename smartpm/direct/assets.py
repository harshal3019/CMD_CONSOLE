"""Choosing a release asset for this OS/architecture, and reading checksum files.

Pure functions: no network, no filesystem. Asset names follow no standard, so
selection is a score over name tokens (``windows``/``win64``/``pc-windows-msvc``,
``x86_64``/``amd64``/``x64``, ...) plus the file type. Anything for another OS
or CPU is rejected outright; ties go to the preferred file type, then the
shorter name.
"""

from __future__ import annotations

import os
import platform
import re
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from smartpm.hardware import Hardware

# ----- this machine --------------------------------------------------------------


def current_os() -> str:
    """``windows``, ``linux`` or ``darwin``."""
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "darwin"
    return "linux"


def current_arch() -> str:
    """``x64``, ``arm64`` or ``x86`` (the real CPU, also under x64 emulation on Windows ARM)."""
    if sys.platform == "win32":
        raw = os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE") or platform.machine()
    else:
        raw = platform.machine()
    raw = (raw or "").lower()
    if raw in ("arm64", "aarch64", "armv8", "arm64e"):
        return "arm64"
    if raw in ("x86", "i386", "i686"):
        return "x86"
    return "x64"


# ----- token tables --------------------------------------------------------------
OS_TOKENS = {
    "windows": {"windows", "win", "win64", "win32", "msvc", "mingw", "mingw32", "mingw64"},
    "linux": {"linux", "linux64", "linux32", "ubuntu", "debian", "fedora", "musllinux", "manylinux"},
    "darwin": {"darwin", "macos", "mac", "osx", "apple", "universal"},
}
FOREIGN_OS = {"freebsd", "openbsd", "netbsd", "android", "illumos", "solaris", "dragonfly", "aix", "ios", "wasm", "wasi", "js"}
ARCH_TOKENS = {
    "x64": {"x86_64", "amd64", "x64", "win64", "linux64", "64bit", "x86-64"},
    "arm64": {"arm64", "aarch64", "armv8"},
    "x86": {"i386", "i686", "386", "x86", "win32", "32bit", "linux32", "ia32"},
}
# 32-bit ARM only: armv7, armv6l, arm7, armhf (but never arm64).
FOREIGN_ARCH_RE = re.compile(r"^(armv[5-7]\w*|arm[5-7]l?|armhf|armel|arm|mips\w*|ppc\w*|powerpc\w*|s390x?|riscv\w*|loong\w*|sparc\w*)$")
#: Fallback CPUs that can run another architecture's binaries (emulation / Rosetta).
EMULATED = {("windows", "arm64"): "x64", ("darwin", "arm64"): "x64", ("windows", "x64"): "x86"}

REJECT_EXT = (
    ".sha256", ".sha512", ".sha1", ".md5", ".sig", ".asc", ".pem", ".crt", ".sbom", ".spdx", ".json", ".txt",
    ".md", ".deb", ".rpm", ".apk", ".pkg", ".dmg", ".vsix", ".nupkg", ".whl", ".jar", ".appimage", ".snap",
    ".flatpak", ".yml", ".yaml", ".intoto.jsonl", ".bundle", ".pdb", ".xz.sig", ".7z", ".zst", ".tar.bz2",
)
#: Preferred file types per OS (earlier = better). "" = a bare binary without extension.
EXT_PREFERENCE = {
    "windows": (".zip", ".exe", ".tar.gz", ".tgz", ".msi"),
    "linux": (".tar.gz", ".tgz", ".tar.xz", ".zip", ""),
    "darwin": (".tar.gz", ".tgz", ".tar.xz", ".zip", ""),
}
INSTALLER_WORDS = ("setup", "installer", "install", "uninstall")


@dataclass
class Asset:
    """One downloadable file of a release."""

    name: str
    url: str
    size: int | None = None
    digest: str | None = None  # "sha256:<hex>" from the GitHub API, if present


def asset_ext(name: str) -> str:
    """Archive-aware extension: ``.tar.gz`` for ``x.tar.gz``, ``""`` for ``jq-linux-amd64``."""
    low = name.lower()
    for ext in (".tar.gz", ".tar.xz", ".tar.bz2", ".tgz", ".zip", ".exe", ".msi"):
        if low.endswith(ext):
            return ext
    for ext in REJECT_EXT:
        if low.endswith(ext):
            return ext
    stem = low.rsplit("/", 1)[-1]
    tail = stem.rsplit(".", 1)
    # "fd-v10.4.2-x86_64" has dots in the version, not an extension.
    if len(tail) == 2 and tail[1].isalpha() and 1 <= len(tail[1]) <= 9:
        return "." + tail[1]
    return ""


def _tokens(name: str) -> set[str]:
    low = name.lower()
    toks = set(re.split(r"[-_.\s+]", low))
    # Multi-part triples: x86_64, pc-windows-msvc, unknown-linux-gnu, apple-darwin.
    for joined in ("x86_64", "x86-64", "pc-windows", "unknown-linux", "apple-darwin"):
        if joined in low:
            toks.add(joined)
    if "pc-windows" in toks:
        toks.add("windows")
    if "x86-64" in toks:
        toks.add("x86_64")
    if "x86_64" in toks:
        toks -= {"x86", "64"}  # fragments of x86_64, not a 32-bit marker
    return {t for t in toks if t}


# ----- accelerators (GPU builds) -------------------------------------------------------------
CUDA_RE = re.compile(r"(?:^|[-_.])cuda[-_]?(\d+)(?:\.(\d+))?|(?:^|[-_.+])cu(\d{2})(\d)(?=$|[-_.])")
#: Build flavours that need a GPU runtime; "cpu" marks an explicit CPU build.
ACCEL_TOKENS = {"vulkan", "rocm", "hip", "sycl", "openvino", "opencl", "metal", "snapdragon", "adreno", "npu",
                "zdnn", "directml", "kompute", "cpu", "cuda"}


def cuda_version_in(name: str) -> str | None:
    """CUDA version a build targets: "cuda-12.4" -> "12.4", "cu124" -> "12.4"."""
    m = CUDA_RE.search(name.lower())
    if not m:
        return None
    if m.group(1):
        return f"{m.group(1)}.{m.group(2) or 0}"
    return f"{m.group(3)}.{m.group(4)}"


def has_accelerator(name: str) -> bool:
    """True if the file name says which GPU/CPU runtime it is built for."""
    return bool(cuda_version_in(name)) or bool(_tokens(name) & ACCEL_TOKENS)


def _vt(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v))


def accelerator_score(name: str, hw: Hardware | None) -> int | None:
    """Score for the GPU flavour of a build on this hardware (None = cannot run here).

    NVIDIA: the newest CUDA build the driver supports (driver CUDA from nvidia-smi), then Vulkan,
    then CPU. AMD/Intel: Vulkan, then CPU (ROCm/SYCL only when their runtime is installed).
    Apple Silicon: Metal. Unknown hardware: CPU builds only.
    """
    low, toks = name.lower(), _tokens(name)
    if low.startswith("cudart"):
        return None  # CUDA runtime libraries: installed only next to a CUDA build (companion_assets)
    cuda = cuda_version_in(name)
    if cuda:
        if hw is None or not hw.nvidia or not hw.cuda_driver or _vt(cuda) > _vt(hw.cuda_driver):
            return None
        major, minor = (_vt(cuda) + (0, 0))[:2]
        return 60 + major * 2 + (1 if minor >= 5 else 0)
    vendors = hw.vendors if hw else set()
    if "vulkan" in toks:
        return 30 if hw and hw.gpus and hw.vulkan else None
    if toks & {"rocm", "hip"}:
        return 50 if "amd" in vendors and hw and hw.rocm else None
    if toks & {"sycl", "openvino"}:
        return 35 if "intel" in vendors and (os.environ.get("ONEAPI_ROOT") or os.environ.get("INTEL_OPENVINO_DIR")) else None
    if "metal" in toks:
        return 50 if hw and hw.apple_silicon else None
    if toks & {"opencl", "snapdragon", "adreno", "npu", "zdnn", "directml", "kompute"}:
        return None  # special hardware/runtimes smartpm does not detect
    return 10  # explicit "cpu" build, or a build without a GPU flavour


def companion_assets(chosen: Asset, assets: list[Asset], os_name: str, arch: str) -> list[Asset]:
    """Runtime libraries a GPU build needs next to it (llama.cpp's ``cudart-...-cuda-12.4-x64.zip``)."""
    cuda = cuda_version_in(chosen.name)
    if not cuda:
        return []
    out = []
    for a in assets:
        if a.name.lower().startswith("cudart") and cuda_version_in(a.name) == cuda and \
                score_asset(a.name[len("cudart"):].lstrip("-_"), os_name, arch) is not None:
            out.append(a)
    return out


def score_asset(name: str, os_name: str, arch: str, hw: Hardware | None = None, gpu_aware: bool = False) -> int | None:
    """Higher is better; None = unusable on this OS/CPU (or, with ``gpu_aware``, this GPU)."""
    ext = asset_ext(name)
    if ext not in EXT_PREFERENCE[os_name] or ext in REJECT_EXT:
        return None
    low = name.lower()
    toks = _tokens(name)
    if toks & FOREIGN_OS:
        return None
    os_hits = {o for o, words in OS_TOKENS.items() if toks & words}
    # "win32"/"win64" name an OS *and* an arch; "universal" is only a macOS hint.
    if os_hits and os_name not in os_hits:
        return None
    if not os_hits:
        if ext in (".exe", ".msi"):
            os_hits = {"windows"}
            if os_name != "windows":
                return None
        elif ext == "" or ext in (".zip", ".tar.gz", ".tgz", ".tar.xz"):
            # No OS in the name: usually a source archive. Never guess.
            return None
    if os_name != "windows" and ext in (".exe", ".msi"):
        return None
    score = 100
    # architecture
    arch_hits = {a for a, words in ARCH_TOKENS.items() if toks & words}
    if any(FOREIGN_ARCH_RE.match(t) for t in toks):
        return None
    if arch_hits:
        if arch in arch_hits:
            score += 50
        elif EMULATED.get((os_name, arch)) in arch_hits:
            score += 10
        else:
            return None
    elif "universal" in toks:
        score += 40
    else:
        score += 20  # no arch in the name: assume a single build
    # file type
    prefs = EXT_PREFERENCE[os_name]
    score += (len(prefs) - prefs.index(ext)) * 5
    # toolchain flavour
    if os_name == "windows":
        if "msvc" in toks:
            score += 4
        if "gnu" in toks or "mingw" in toks:
            score -= 2
    if os_name == "linux" and "musl" in toks:
        score += 3  # statically linked: runs on any distro
    if ext in (".exe", ".msi") and any(w in low for w in INSTALLER_WORDS):
        score -= 60  # an installer, not the portable program
    if "debug" in toks or "symbols" in toks or "dbg" in toks:
        score -= 40
    if gpu_aware:
        accel = accelerator_score(name, hw)
        if accel is None:
            return None
        score += accel
    return score


def pick_asset(assets: list[Asset], os_name: str | None = None, arch: str | None = None,
               hw: Hardware | None = None, gpu_aware: bool | None = None) -> Asset | None:
    """Best asset for the OS/CPU (and GPU, when the release ships GPU-specific builds), or None.

    ``gpu_aware`` defaults to "any asset names a GPU/CPU flavour"; then ``hw`` (None = no GPU
    known) decides between CUDA / Vulkan / ROCm / Metal / CPU builds.
    """
    os_name = os_name or current_os()
    arch = arch or current_arch()
    if gpu_aware is None:
        gpu_aware = any(has_accelerator(a.name) for a in assets)
    best: tuple[int, int, Asset] | None = None
    for a in assets:
        s = score_asset(a.name, os_name, arch, hw, gpu_aware)
        if s is None:
            continue
        key = (s, -len(a.name))
        if best is None or key > best[:2]:
            best = (key[0], key[1], a)
    return best[2] if best else None


# ----- checksums ----------------------------------------------------------------
HEX64 = re.compile(r"\b([0-9a-fA-F]{64})\b")


def checksum_candidates(assets: list[Asset], target: str) -> list[Asset]:
    """Checksum files that may cover ``target``, most specific first."""
    low = target.lower()
    exact, shared = [], []
    for a in assets:
        n = a.name.lower()
        if n in (low + ".sha256", low + ".sha256sum", low + ".sha256.txt"):
            exact.append(a)
        elif ("checksum" in n or "sha256" in n or n in ("shasums", "sha256sums")) and not n.endswith((".sig", ".asc", ".pem")):
            if "sha512" in n or "sha1" in n or "md5" in n:
                continue
            shared.append(a)
    return exact + shared


def parse_checksum(text: str, target: str, single_file: bool = False) -> str | None:
    """SHA256 for ``target`` from a checksum file.

    Handles ``<hash>  <file>`` / ``<hash> *<file>`` (sha256sum), ``SHA256 (file) = <hash>``
    (BSD), and single-hash files such as ``<asset>.sha256`` or CertUtil output.
    """
    low = target.lower()
    for line in text.splitlines():
        hashes = HEX64.findall(line)
        if not hashes:
            continue
        rest = HEX64.sub("", line).strip().lstrip("*").strip()
        bsd = re.match(r"(?i)^sha256\s*\((.+)\)\s*=\s*$", rest)
        fname = (bsd.group(1) if bsd else rest).strip().lstrip("*").replace("\\", "/").rsplit("/", 1)[-1]
        if fname.lower() == low:
            return hashes[0].lower()
    if single_file:
        found = HEX64.findall(text)
        if len(set(h.lower() for h in found)) == 1:
            return found[0].lower()
    return None


def digest_sha256(digest: str | None) -> str | None:
    """``sha256:<hex>`` (GitHub API asset digest) -> ``<hex>``."""
    if digest and digest.lower().startswith("sha256:"):
        value = digest.split(":", 1)[1].strip().lower()
        return value if HEX64.fullmatch(value) else None
    return None
