"""Hardware detection for hardware-aware installs: GPUs, NVIDIA driver/CUDA, ROCm, Vulkan, Apple Silicon.

Everything is read from the machine (nvidia-smi, Win32_VideoController, lspci, system_profiler);
anything that cannot be read is None (unknown), never guessed.
"""

from __future__ import annotations

import ctypes.util
import json
import os
import platform
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from smartpm.runner import Runner

CUDA_HEADER_RE = re.compile(r"CUDA Version:\s*(\d+\.\d+)")
NVCC_RE = re.compile(r"release (\d+\.\d+)")
VENDORS = (("nvidia", ("nvidia", "geforce", "quadro", "tesla", "rtx")), ("amd", ("amd", "radeon", "ati ")),
           ("intel", ("intel", "arc ", "iris", "uhd graphics")), ("apple", ("apple",)))
#: Virtual adapters that are not real GPUs.
IGNORE_GPU = ("microsoft basic display", "remote display", "hyper-v", "virtualbox", "vmware svga", "parsec", "citrix")


@dataclass
class Gpu:
    """One graphics adapter."""

    vendor: str  # nvidia | amd | intel | apple | other
    name: str
    driver: str | None = None
    memory_mb: int | None = None
    compute_capability: str | None = None  # NVIDIA only, e.g. "8.6"


@dataclass
class Hardware:
    """What the machine can accelerate with. None = could not be determined."""

    os: str
    arch: str
    gpus: list[Gpu] = field(default_factory=list)
    #: Highest CUDA version the installed NVIDIA driver supports (nvidia-smi header), e.g. "12.4".
    cuda_driver: str | None = None
    #: CUDA toolkit installed for building (nvcc), if any.
    cuda_toolkit: str | None = None
    rocm: str | None = None
    vulkan: bool | None = None
    apple_silicon: bool = False

    @property
    def vendors(self) -> set[str]:
        return {g.vendor for g in self.gpus}

    @property
    def nvidia(self) -> bool:
        return "nvidia" in self.vendors


def vendor_of(name: str) -> str:
    low = name.lower() + " "
    return next((v for v, words in VENDORS if any(w in low for w in words)), "other")


def parse_nvidia_query(text: str) -> list[Gpu]:
    """``nvidia-smi --query-gpu=name,driver_version,memory.total,compute_cap --format=csv,noheader,nounits``."""
    gpus = []
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 2 and parts[0] and not parts[0].lower().startswith(("name", "nvidia-smi has failed")):
            mem = int(float(parts[2])) if len(parts) > 2 and re.fullmatch(r"\d+(\.\d+)?", parts[2]) else None
            cap = parts[3] if len(parts) > 3 and re.fullmatch(r"\d+\.\d+", parts[3]) else None
            gpus.append(Gpu("nvidia", parts[0], parts[1] or None, mem, cap))
    return gpus


def parse_cuda_header(text: str) -> str | None:
    m = CUDA_HEADER_RE.search(text)
    return m.group(1) if m else None


def parse_win_video(text: str) -> list[Gpu]:
    """``Get-CimInstance Win32_VideoController | Select Name, DriverVersion, AdapterRAM | ConvertTo-Json``."""
    try:
        data = json.loads(text or "null")
    except ValueError:
        return []
    items = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
    gpus = []
    for item in items:
        name = str(item.get("Name") or "").strip()
        if not name or any(x in name.lower() for x in IGNORE_GPU):
            continue
        ram = item.get("AdapterRAM")
        # AdapterRAM is a 32-bit field: anything at the cap is "4 GB or more", i.e. unknown.
        mem = int(ram) // (1024 * 1024) if isinstance(ram, int) and 0 < ram < 0xFFF00000 else None
        gpus.append(Gpu(vendor_of(name), name, item.get("DriverVersion"), mem))
    return gpus


def parse_lspci(text: str) -> list[Gpu]:
    """``lspci`` lines for display controllers."""
    gpus = []
    for line in text.splitlines():
        m = re.match(r"^\S+\s+(VGA compatible controller|3D controller|Display controller):\s*(.+)$", line.strip())
        if m:
            gpus.append(Gpu(vendor_of(m.group(2)), m.group(2).strip()))
    return gpus


def parse_system_profiler(text: str) -> list[Gpu]:
    """``system_profiler SPDisplaysDataType -json`` (macOS)."""
    try:
        items = json.loads(text or "{}").get("SPDisplaysDataType", [])
    except (ValueError, AttributeError):
        return []
    return [Gpu(vendor_of(i.get("sppci_model", "")) if "apple" not in i.get("sppci_model", "").lower() else "apple",
                i.get("sppci_model", "")) for i in items if i.get("sppci_model")]


def _vulkan_present(os_name: str) -> bool | None:
    if os_name == "windows":
        root = os.environ.get("SystemRoot", r"C:\Windows")
        return (Path(root) / "System32" / "vulkan-1.dll").exists()
    if os_name == "linux":
        return ctypes.util.find_library("vulkan") is not None
    return False  # macOS: no native Vulkan


def _rocm_version(os_name: str) -> str | None:
    if os_name == "linux":
        info = Path("/opt/rocm/.info/version")
        if info.exists():
            return info.read_text(encoding="utf-8", errors="replace").strip().split("-")[0] or None
        return None
    if os_name == "windows" and os.environ.get("HIP_PATH"):
        m = re.search(r"(\d+\.\d+)", os.environ["HIP_PATH"])
        return m.group(1) if m else "unknown"
    return None


def current_os() -> str:
    return "windows" if sys.platform == "win32" else "darwin" if sys.platform == "darwin" else "linux"


def detect(runner: Runner | None = None) -> Hardware:
    """Read the hardware of this machine (a few seconds at most; tools that are missing are skipped)."""
    runner = runner or Runner()
    os_name = current_os()
    machine = platform.machine().lower()
    hw = Hardware(os_name, "arm64" if machine in ("arm64", "aarch64") else "x64" if machine in ("amd64", "x86_64") else machine)
    smi = runner.run("nvidia-smi", ["--query-gpu=name,driver_version,memory.total,compute_cap", "--format=csv,noheader,nounits"], timeout=30)
    nvidia = parse_nvidia_query(smi.stdout) if smi.ok else []
    if nvidia:
        hw.cuda_driver = parse_cuda_header(runner.run("nvidia-smi", [], timeout=30).stdout)
    others: list[Gpu] = []
    if os_name == "windows":
        ps = runner.run("powershell", ["-NoProfile", "-NonInteractive", "-Command",
                                       "Get-CimInstance Win32_VideoController | Select-Object Name, DriverVersion, AdapterRAM | ConvertTo-Json"],
                        timeout=60)
        others = parse_win_video(ps.stdout) if ps.ok else []
    elif os_name == "linux":
        lspci = runner.run("lspci", [], timeout=30)
        others = parse_lspci(lspci.stdout) if lspci.ok else []
    else:
        sp = runner.run("system_profiler", ["SPDisplaysDataType", "-json"], timeout=60)
        others = parse_system_profiler(sp.stdout) if sp.ok else []
        hw.apple_silicon = hw.arch == "arm64"
    # nvidia-smi knows NVIDIA GPUs best; keep the other vendors from the OS listing.
    hw.gpus = nvidia + [g for g in others if g.vendor != "nvidia" or not nvidia]
    nvcc = runner.run("nvcc", ["--version"], timeout=30)
    m = NVCC_RE.search(nvcc.stdout) if nvcc.ok else None
    hw.cuda_toolkit = m.group(1) if m else None
    hw.rocm = _rocm_version(os_name)
    hw.vulkan = _vulkan_present(os_name)
    return hw


def version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v))


def summary(hw: Hardware) -> dict[str, Any]:
    """Short, JSON-friendly view."""
    return {
        "os": hw.os, "arch": hw.arch,
        "gpus": [{"vendor": g.vendor, "name": g.name, "driver": g.driver, "memory_mb": g.memory_mb,
                  "compute_capability": g.compute_capability} for g in hw.gpus],
        "cuda_driver": hw.cuda_driver, "cuda_toolkit": hw.cuda_toolkit, "rocm": hw.rocm, "vulkan": hw.vulkan,
        "apple_silicon": hw.apple_silicon,
    }
