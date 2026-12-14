"""Hardware-aware choices for packages whose right build depends on the GPU.

* PyTorch (torch, torchvision, torchaudio): pick the CUDA / ROCm / CPU wheel index from
  https://download.pytorch.org/whl/ that this machine's driver can run and that has a wheel
  for the target Python.
* TensorFlow, JAX, llama.cpp front-ends, Ollama: notes and warnings, since their GPU
  support depends on OS and driver in ways a plain ``pip install`` does not explain.

Nothing here installs anything; backends ask for a :class:`Choice` and act on it.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from smartpm.hardware import Hardware, version_tuple
from smartpm.http import Http

TORCH_INDEX = "https://download.pytorch.org/whl/torch/"
TORCH_VARIANT_INDEX = "https://download.pytorch.org/whl/{variant}"
TORCH_PACKAGES = {"torch", "torchvision", "torchaudio"}
CACHE_SECONDS = 24 * 3600
#: ``torch-2.15.0+cu132-cp313-cp313-win_amd64.whl`` (``+`` may be URL-encoded as ``%2B``).
WHEEL_RE = re.compile(r"torch-(\d+(?:\.\d+)+)(?:\+|%2B)([a-z0-9.]+)-(cp\d+)-(cp\d+t?|abi3|none)-([A-Za-z0-9_.]+?)\.whl")


@dataclass
class Choice:
    """How to install a hardware-sensitive package on this machine."""

    #: Extra installer arguments (e.g. ``--index-url ...``); empty = plain PyPI.
    args: list[str] = field(default_factory=list)
    #: The build that was chosen, e.g. ``cu130``, ``rocm7.2``, ``cpu``; None = default build.
    variant: str | None = None
    #: Sentences shown in the plan (what was detected and why this build).
    notes: list[str] = field(default_factory=list)
    #: True when the GPU cannot be used by this package (shown as a warning).
    warning: bool = False


@dataclass
class TorchWheel:
    version: str
    variant: str
    python: str
    platform: str


def parse_torch_index(html: str) -> list[TorchWheel]:
    """Every local-variant torch wheel listed on the PyTorch index page."""
    seen: set[tuple[str, ...]] = set()
    wheels = []
    for m in WHEEL_RE.finditer(html):
        key = (m.group(1), m.group(2), m.group(3), m.group(5))
        if key not in seen:
            seen.add(key)
            wheels.append(TorchWheel(m.group(1), m.group(2), m.group(3), m.group(5)))
    return wheels


def platform_matches(wheel_platform: str, target: str) -> bool:
    """``target`` is ``sysconfig.get_platform()`` of the Python that will install (``win-amd64``...)."""
    w, t = wheel_platform.lower(), target.lower()
    if t.startswith("win"):
        return w == t.replace("-", "_")
    if t.startswith("linux"):
        machine = t.split("-", 1)[-1]
        return "linux" in w and w.endswith(machine)
    if t.startswith("macosx"):
        return w.startswith("macosx") and w.endswith(t.rsplit("-", 1)[-1])
    return False


def cuda_of(variant: str) -> tuple[int, int] | None:
    """``cu132`` -> (13, 2); ``cu118`` -> (11, 8)."""
    m = re.fullmatch(r"cu(\d+)(\d)", variant)
    return (int(m.group(1)), int(m.group(2))) if m else None


def rocm_of(variant: str) -> tuple[int, ...] | None:
    m = re.fullmatch(r"rocm(\d+(?:\.\d+)*)", variant)
    return version_tuple(m.group(1)) if m else None


def _best(wheels: list[TorchWheel], variants: list[str], version: str | None) -> tuple[str, str] | None:
    """(variant, torch version): newest torch, then newest variant, among ``variants``."""
    best: tuple[tuple, str, str] | None = None
    for w in wheels:
        if w.variant not in variants or (version and w.version != version):
            continue
        key = (version_tuple(w.version), variants.index(w.variant))
        if best is None or key > best[0]:
            best = (key, w.variant, w.version)
    return (best[1], best[2]) if best else None


def choose_torch(hw: Hardware, wheels: list[TorchWheel], python_tag: str, platform: str,
                 version: str | None = None) -> Choice:
    """Pick the PyTorch build for this GPU, driver and Python. ``wheels`` = :func:`parse_torch_index`."""
    if hw.os == "darwin":
        return Choice(notes=["macOS: the PyPI build of PyTorch uses the Apple GPU (MPS) when available."
                             if hw.apple_silicon else "macOS on Intel: PyTorch runs on the CPU."])
    fit = [w for w in wheels if w.python == python_tag and platform_matches(w.platform, platform)]
    if not fit:
        return Choice(notes=[f"No PyTorch build on download.pytorch.org matches Python {python_tag} on {platform}; "
                             "using the default PyPI build."], warning=True)
    variants = sorted({w.variant for w in fit})
    notes: list[str] = []
    if hw.nvidia:
        gpu = next(g for g in hw.gpus if g.vendor == "nvidia")
        if hw.cuda_driver is None:
            notes.append(f"Found {gpu.name}, but its driver's CUDA version could not be read (nvidia-smi); using the CPU build.")
        else:
            limit = version_tuple(hw.cuda_driver)[:2]
            cuda = sorted((v for v in variants if cuda_of(v) and cuda_of(v) <= limit), key=lambda v: cuda_of(v) or (0, 0))
            pick = _best(wheels=fit, variants=cuda, version=version)
            if pick:
                return _index_choice(pick[0], [f"Found {gpu.name} (driver supports CUDA {hw.cuda_driver}): "
                                               f"using the CUDA {_cuda_text(pick[0])} build of PyTorch {pick[1]}."])
            oldest = min((cuda_of(v) for v in variants if cuda_of(v)), default=None)
            need = f"{oldest[0]}.{oldest[1]}" if oldest else "a newer version"
            notes.append(f"{gpu.name}'s driver supports CUDA {hw.cuda_driver}, but PyTorch builds need CUDA {need} or newer: "
                         "update the NVIDIA driver to use the GPU. Using the CPU build for now.")
    elif "amd" in hw.vendors and hw.os == "linux" and hw.rocm:
        limit = version_tuple(hw.rocm)
        rocm = sorted((v for v in variants if rocm_of(v) and rocm_of(v) <= limit), key=lambda v: rocm_of(v) or ())
        pick = _best(fit, rocm, version)
        if pick:
            return _index_choice(pick[0], [f"Found an AMD GPU with ROCm {hw.rocm}: using the {pick[0]} build of PyTorch {pick[1]}."])
        notes.append(f"ROCm {hw.rocm} is older than every PyTorch ROCm build; using the CPU build.")
    elif "amd" in hw.vendors:
        notes.append("AMD GPU found, but PyTorch's GPU builds for AMD need ROCm on Linux; using the CPU build.")
    elif "intel" in hw.vendors and "xpu" in variants:
        notes.append("Intel GPU found: PyTorch's XPU build exists (install with --index-url "
                     f"{TORCH_VARIANT_INDEX.format(variant='xpu')}), but smartpm uses the CPU build unless asked.")
    else:
        notes.append("No supported GPU found: using the CPU build of PyTorch.")
    pick = _best(fit, ["cpu"], version) if "cpu" in variants else None
    if pick is None:
        return Choice(notes=notes + ["No CPU build listed for this Python; using the default PyPI build."], warning=True)
    choice = _index_choice("cpu", notes)
    choice.warning = hw.nvidia or "amd" in hw.vendors
    return choice


def _cuda_text(variant: str) -> str:
    c = cuda_of(variant)
    return f"{c[0]}.{c[1]}" if c else variant


def _index_choice(variant: str, notes: list[str]) -> Choice:
    return Choice(["--index-url", TORCH_VARIANT_INDEX.format(variant=variant)], variant, notes)


def tensorflow_notes(hw: Hardware) -> Choice:
    """TensorFlow: GPU support depends on OS, not on which wheel index is used."""
    if hw.os == "windows" and hw.nvidia:
        return Choice(notes=["TensorFlow 2.11+ has no GPU support on native Windows: it will run on the CPU. "
                             "For the GPU use WSL2 and install tensorflow[and-cuda] there."], warning=True)
    if hw.os == "linux" and hw.nvidia:
        return Choice(variant="and-cuda", notes=["NVIDIA GPU found: installing tensorflow[and-cuda] so the CUDA libraries come with it."])
    if hw.os == "darwin" and hw.apple_silicon:
        return Choice(notes=["Apple Silicon: add the GPU plugin with `smartpm install pip:tensorflow-metal`."])
    return Choice(notes=["No NVIDIA GPU found: TensorFlow will run on the CPU."])


def ollama_notes(hw: Hardware) -> Choice:
    """Ollama ships one build; say which GPU it will use, or that it will be slow."""
    if hw.nvidia:
        gpu = next(g for g in hw.gpus if g.vendor == "nvidia")
        cap = gpu.compute_capability
        if cap and version_tuple(cap) < (5, 0):
            return Choice(notes=[f"{gpu.name} (compute capability {cap}) is too old for Ollama's CUDA build: it will use the CPU."], warning=True)
        return Choice(notes=[f"Ollama will use {gpu.name}."])
    if hw.apple_silicon:
        return Choice(notes=["Ollama will use the Apple GPU (Metal)."])
    if "amd" in hw.vendors:
        gpu = next(g for g in hw.gpus if g.vendor == "amd")
        if gpu.memory_mb is not None and gpu.memory_mb < 4096:
            return Choice(notes=[f"{gpu.name} has {gpu.memory_mb} MB of video memory; Ollama only uses supported discrete "
                                 "Radeon GPUs, so expect it to run on the CPU."], warning=True)
        return Choice(notes=[f"Ollama uses {gpu.name} only if it is a supported Radeon model; otherwise it runs on the CPU."])
    return Choice(notes=["No supported GPU found: Ollama will run models on the CPU (slower; prefer small models)."], warning=True)


#: Package keys (``ecosystem:name`` in lower case) -> note function, for non-PyPI managers.
NOTES = {
    "winget:ollama.ollama": ollama_notes,
    "brew:ollama": ollama_notes,
    "scoop:ollama": ollama_notes,
    "choco:ollama": ollama_notes,
    "github:ollama/ollama": ollama_notes,
    "pypi:tensorflow": tensorflow_notes,
}


def notes_for(ecosystem: str, name: str, hw: Hardware) -> Choice | None:
    fn = NOTES.get(f"{ecosystem}:{name}".lower())
    return fn(hw) if fn else None


def torch_wheels(http: Http, cache_dir: Path) -> list[TorchWheel]:
    """The PyTorch wheel list, cached for a day (the page is ~1.3 MB)."""
    cache = cache_dir / "pytorch-index.html"
    if cache.exists() and time.time() - cache.stat().st_mtime < CACHE_SECONDS:
        return parse_torch_index(cache.read_text(encoding="utf-8", errors="replace"))
    res = http.get_text(TORCH_INDEX)
    if res.ok and isinstance(res.data, str):
        cache.parent.mkdir(parents=True, exist_ok=True)
        with open(cache, "w", encoding="utf-8", newline="") as fh:
            fh.write(res.data)
        return parse_torch_index(res.data)
    if cache.exists():  # stale beats nothing when offline
        return parse_torch_index(cache.read_text(encoding="utf-8", errors="replace"))
    return []
