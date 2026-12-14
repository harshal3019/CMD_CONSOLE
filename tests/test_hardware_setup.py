"""Phase 7 batch A: hardware-aware installs and ``smartpm setup``."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import FIXTURES, FakeHttp, FakeRunner
from smartpm import accel, cli, hardware, project
from smartpm.backends.direct import GithubBackend
from smartpm.backends.pypi import PypiBackend
from smartpm.direct.assets import Asset, companion_assets, pick_asset
from smartpm.hardware import Gpu, Hardware
from smartpm.http import HttpResult
from smartpm.policy import Policy
from smartpm.runner import RunResult

TORCH_HTML = (FIXTURES / "hardware" / "pytorch-index.html").read_text(encoding="utf-8")
WHEELS = accel.parse_torch_index(TORCH_HTML)


def nvidia(driver_cuda: str | None, cap: str = "8.6", os_name: str = "windows") -> Hardware:
    return Hardware(os_name, "x64", [Gpu("nvidia", "NVIDIA GeForce RTX 3060", "566.03", 12288, cap)], cuda_driver=driver_cuda)


AMD_LAPTOP = Hardware("windows", "x64", [Gpu("amd", "AMD Radeon (TM) Graphics", "31.0.12042.2002", 2048)], vulkan=True)
NO_GPU = Hardware("linux", "x64", [])


# ----- detection parsers ------------------------------------------------------------------
def test_parse_nvidia_smi_query_and_header():
    gpus = hardware.parse_nvidia_query("NVIDIA GeForce RTX 4090, 566.03, 24564, 8.9\nNVIDIA RTX A2000, 566.03, 6138, 8.6\n")
    assert [(g.name, g.memory_mb, g.compute_capability) for g in gpus] == [
        ("NVIDIA GeForce RTX 4090", 24564, "8.9"), ("NVIDIA RTX A2000", 6138, "8.6")]
    header = "| NVIDIA-SMI 566.03                 Driver Version: 566.03         CUDA Version: 12.7     |"
    assert hardware.parse_cuda_header(header) == "12.7"
    assert hardware.parse_nvidia_query("NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver.") == []


def test_parse_windows_video_controllers_real_capture():
    # Captured from this project's dev machine (Win32_VideoController | ConvertTo-Json).
    text = (FIXTURES / "hardware" / "win32_videocontroller.json").read_text(encoding="utf-8")
    gpus = hardware.parse_win_video(text)
    assert [(g.vendor, g.name, g.memory_mb) for g in gpus] == [("amd", "AMD Radeon (TM) Graphics", 2048)]
    many = json.dumps([{"Name": "Microsoft Basic Display Adapter", "AdapterRAM": 0},
                       {"Name": "NVIDIA GeForce RTX 3080", "DriverVersion": "32.0.15.6603", "AdapterRAM": 4293918720}])
    (gpu,) = hardware.parse_win_video(many)
    assert gpu.vendor == "nvidia" and gpu.memory_mb is None  # 32-bit AdapterRAM cap = unknown, not 4 GB


def test_parse_lspci_and_system_profiler():
    lspci = ("00:02.0 VGA compatible controller: Intel Corporation Alder Lake-P GT2 [Iris Xe Graphics] (rev 0c)\n"
             "01:00.0 3D controller: NVIDIA Corporation GA107M [GeForce RTX 3050 Mobile] (rev a1)\n"
             "00:1f.3 Audio device: Intel Corporation Alder Lake PCH-P High Definition Audio Controller\n")
    assert [g.vendor for g in hardware.parse_lspci(lspci)] == ["intel", "nvidia"]
    sp = json.dumps({"SPDisplaysDataType": [{"sppci_model": "Apple M3 Pro"}]})
    assert [(g.vendor, g.name) for g in hardware.parse_system_profiler(sp)] == [("apple", "Apple M3 Pro")]


def test_detect_windows_with_nvidia(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    smi_q = RunResult([], 0, "NVIDIA GeForce RTX 3060, 566.03, 12288, 8.6\n", "")
    smi = RunResult([], 0, "| NVIDIA-SMI 566.03   Driver Version: 566.03   CUDA Version: 12.7 |", "")
    ps = RunResult([], 0, json.dumps([{"Name": "NVIDIA GeForce RTX 3060", "DriverVersion": "32.0.15.6603", "AdapterRAM": 4293918720},
                                      {"Name": "Intel(R) UHD Graphics 770", "DriverVersion": "31.0.101.4502", "AdapterRAM": 1073741824}]), "")
    runner = FakeRunner(["nvidia-smi", "powershell"], {("nvidia-smi", "--query-gpu=name,driver_version,memory.total,compute_cap"): smi_q,
                                                       ("nvidia-smi",): smi, ("powershell",): ps})
    hw = hardware.detect(runner)
    assert hw.nvidia and hw.cuda_driver == "12.7" and hw.cuda_toolkit is None
    assert [g.vendor for g in hw.gpus] == ["nvidia", "intel"]  # NVIDIA from nvidia-smi, not listed twice
    assert hardware.summary(hw)["gpus"][0]["compute_capability"] == "8.6"


# ----- PyTorch build choice -------------------------------------------------------------------
def test_parse_real_pytorch_index():
    variants = {w.variant for w in WHEELS}
    assert {"cpu", "cu126", "cu130", "cu132", "rocm7.2", "xpu"} <= variants
    assert any(w.version == "2.15.0" and w.variant == "cu132" and w.platform == "win_amd64" for w in WHEELS)


@pytest.mark.parametrize("driver, variant, version", [
    ("12.7", "cu126", "2.14.1"),   # driver supports 12.7: newest build at or below it
    ("13.1", "cu130", "2.14.1"),
    ("13.5", "cu132", "2.15.0"),   # newest torch wins over newest CUDA
])
def test_torch_cuda_build_follows_driver(driver, variant, version):
    choice = accel.choose_torch(nvidia(driver), WHEELS, "cp313", "win-amd64")
    assert choice.variant == variant and choice.args == ["--index-url", f"https://download.pytorch.org/whl/{variant}"]
    assert version in choice.notes[0] and not choice.warning


def test_torch_old_driver_warns_and_uses_cpu():
    choice = accel.choose_torch(nvidia("11.4"), WHEELS, "cp313", "win-amd64")
    assert choice.variant == "cpu" and choice.warning
    assert "update the NVIDIA driver" in choice.notes[0] and "12.6" in choice.notes[0]


def test_torch_pinned_version_restricts_variants():
    choice = accel.choose_torch(nvidia("13.5"), WHEELS, "cp313", "win-amd64", version="2.13.0")
    assert choice.variant == "cu132"  # 2.13.0 exists for cu132 too: highest CUDA the driver allows


def test_torch_amd_windows_linux_rocm_mac_and_none():
    amd = accel.choose_torch(AMD_LAPTOP, WHEELS, "cp313", "win-amd64")
    assert amd.variant == "cpu" and amd.warning and "ROCm on Linux" in amd.notes[0]
    rocm = Hardware("linux", "x64", [Gpu("amd", "Radeon RX 7900 XTX")], rocm="7.2.1")
    assert accel.choose_torch(rocm, WHEELS, "cp313", "linux-x86_64").variant == "rocm7.2"
    mac = accel.choose_torch(Hardware("darwin", "arm64", [Gpu("apple", "Apple M3")], apple_silicon=True), WHEELS, "cp313", "macosx-14.0-arm64")
    assert mac.args == [] and "MPS" in mac.notes[0]
    none = accel.choose_torch(NO_GPU, WHEELS, "cp312", "linux-x86_64")
    assert none.variant == "cpu" and not none.warning


def test_torch_python_without_builds_falls_back_to_pypi():
    choice = accel.choose_torch(nvidia("13.5"), WHEELS, "cp39", "win-amd64")
    assert choice.args == [] and choice.warning and "cp39" in choice.notes[0]


def pypi_with(hw: Hardware, tools=("python", "uv")) -> tuple[PypiBackend, FakeRunner]:
    runner = FakeRunner(list(tools), {("python", "-c"): RunResult([], 0, "cp313 win-amd64\n", "")})
    http = FakeHttp()
    http.routes[accel.TORCH_INDEX] = HttpResult(200, TORCH_HTML)
    b = PypiBackend(runner, http)
    b._hw = hw
    return b, runner


def test_pypi_installs_torch_from_the_matching_index(monkeypatch):
    monkeypatch.setenv("SMARTPM_PYTHON", "python")
    b, runner = pypi_with(nvidia("12.7"))
    assert b.install("torch").ok
    assert runner.calls[-1] == ["uv", "pip", "install", "torch", "--index-url", "https://download.pytorch.org/whl/cu126", "--python", "python"]
    b.install("torchvision")
    assert "--index-url" in runner.calls[-1] and "torchvision" in runner.calls[-1]
    b.install("requests")  # ordinary packages are untouched
    assert runner.calls[-1] == ["uv", "pip", "install", "requests", "--python", "python"]
    # the index page is cached for a day: a second backend reads it from disk
    b2, _ = pypi_with(nvidia("12.7"))
    b2.http.routes.clear()
    assert b2.gpu_choice("torch").variant == "cu126"


def test_pypi_plan_carries_gpu_notes(monkeypatch):
    monkeypatch.setenv("SMARTPM_PYTHON", "python")
    b, _ = pypi_with(nvidia("11.4"))
    b.info = lambda name: None  # type: ignore[method-assign]
    b.installed = lambda: []  # type: ignore[method-assign]
    plan = b.plan("torch")
    assert plan.notes and plan.notes[0].startswith("WARNING: ") and "driver" in plan.notes[0]
    assert b.plan("requests").notes == []


def test_tensorflow_gpu_rules(monkeypatch):
    monkeypatch.setenv("SMARTPM_PYTHON", "python")
    b, runner = pypi_with(nvidia("12.7", os_name="linux"))
    b.install("tensorflow", "2.20.0")
    assert runner.calls[-1][:4] == ["uv", "pip", "install", "tensorflow[and-cuda]==2.20.0"]
    win = accel.tensorflow_notes(nvidia("12.7"))
    assert win.warning and "WSL2" in win.notes[0]


def test_ollama_notes():
    assert "RTX 3060" in accel.ollama_notes(nvidia("12.7")).notes[0]
    assert accel.ollama_notes(nvidia("12.7", cap="3.5")).warning
    amd = accel.ollama_notes(AMD_LAPTOP)
    assert amd.warning and "2048 MB" in amd.notes[0]
    assert accel.ollama_notes(NO_GPU).warning


# ----- GPU-aware release assets (llama.cpp naming, from a real release) ------------------------
LLAMA = [Asset(n, f"https://example.invalid/{n}") for n in (
    "llama-b13171-bin-win-cpu-x64.zip", "llama-b13171-bin-win-cuda-12.4-x64.zip", "llama-b13171-bin-win-cuda-13.5-x64.zip",
    "llama-b13171-bin-win-vulkan-x64.zip", "llama-b13171-bin-win-sycl-x64.zip", "llama-b13171-bin-win-rocm-10.0-x64.zip",
    "llama-b13171-bin-win-openvino-2026.5-x64.zip", "llama-b13171-bin-ubuntu-x64.tar.gz", "llama-b13171-bin-ubuntu-vulkan-x64.tar.gz",
    "llama-b13171-bin-macos-arm64.tar.gz", "cudart-llama-bin-win-cuda-12.4-x64.zip", "cudart-llama-bin-win-cuda-13.5-x64.zip",
    "llama-b13171-xcframework.zip")]


@pytest.mark.parametrize("hw, os_name, arch, expected", [
    (nvidia("13.5"), "windows", "x64", "llama-b13171-bin-win-cuda-13.5-x64.zip"),
    (nvidia("12.7"), "windows", "x64", "llama-b13171-bin-win-cuda-12.4-x64.zip"),   # 13.5 build needs a newer driver
    (nvidia("11.8"), "windows", "x64", "llama-b13171-bin-win-vulkan-x64.zip"),      # no CUDA build fits: Vulkan
    (AMD_LAPTOP, "windows", "x64", "llama-b13171-bin-win-vulkan-x64.zip"),
    (Hardware("windows", "x64", []), "windows", "x64", "llama-b13171-bin-win-cpu-x64.zip"),
    (Hardware("darwin", "arm64", [Gpu("apple", "Apple M3")], apple_silicon=True), "darwin", "arm64", "llama-b13171-bin-macos-arm64.tar.gz"),
])
def test_llama_cpp_build_for_this_gpu(hw, os_name, arch, expected):
    if hw.nvidia and hw.cuda_driver == "11.8":
        hw.vulkan = True
    picked = pick_asset(LLAMA, os_name, arch, hw=hw)
    assert picked is not None and picked.name == expected


def test_cuda_build_brings_its_runtime_companion():
    picked = pick_asset(LLAMA, "windows", "x64", hw=nvidia("13.5"))
    assert [a.name for a in companion_assets(picked, LLAMA, "windows", "x64")] == ["cudart-llama-bin-win-cuda-13.5-x64.zip"]
    cpu = pick_asset(LLAMA, "windows", "x64", hw=Hardware("windows", "x64", []))
    assert companion_assets(cpu, LLAMA, "windows", "x64") == []


def test_github_falls_back_to_newest_release_with_a_build(monkeypatch):
    b = GithubBackend(FakeRunner(), FakeHttp())
    b._hw = Hardware("windows", "x64", [])
    releases = [
        {"tag_name": "v1.1.1", "published_at": "2026-01-01T00:00:00Z", "assets": [{"name": "nightly-tag.txt", "browser_download_url": "u0"}]},
        {"tag_name": "b13171", "published_at": "2026-12-10T00:00:00Z",
         "assets": [{"name": a.name, "browser_download_url": a.url} for a in LLAMA]},
        {"tag_name": "b13170", "published_at": "2026-12-09T00:00:00Z", "prerelease": True, "assets": []},
    ]
    monkeypatch.setattr(b, "_releases", lambda name: releases)
    from smartpm.direct import assets as assets_mod
    monkeypatch.setattr(assets_mod, "current_os", lambda: "windows")
    monkeypatch.setattr(assets_mod, "current_arch", lambda: "x64")
    rel, _, asset = b._newest_installable("ggml-org/llama.cpp")
    assert rel["tag_name"] == "b13171" and asset.name == "llama-b13171-bin-win-cpu-x64.zip"


# ----- smartpm setup --------------------------------------------------------------------------
def write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        (root / name).write_text(text, encoding="utf-8")
    return root


def test_detect_node_and_python_versions(tmp_path):
    root = write(tmp_path, {
        "package.json": json.dumps({"engines": {"node": ">=18.17 <21"}, "packageManager": "pnpm@9.12.0+sha512.abc"}),
        "pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
        "pyproject.toml": "[project]\nname = 'x'\nrequires-python = '>=3.11'\n",
        "Dockerfile": "FROM node:22-alpine AS build\nRUN apt-get update && apt-get install -y --no-install-recommends git curl\n",
    })
    found = project.detect(root)
    assert found["node"] == "18" and found["node_source"] == "package.json engines.node"
    assert found["node_deps"] == {"manager": "pnpm", "version": "9.12.0", "lock": "pnpm-lock.yaml"}
    assert found["python"] == ">=3.11" and found["python_deps"]["kind"] == "pyproject"
    assert found["docker_apt"] == ["curl", "git"]
    steps, notes = project.build_steps(found)
    by_id = {s.id: s for s in steps}
    assert by_id["runtime:python"].command == ["uv", "python", "install", ">=3.11"]
    node_cmd = by_id["deps:node"].command
    assert node_cmd[:3] == ["fnm", "exec", "--using=18"] and node_cmd[-4:] == ["pnpm@9.12.0", "install", "--frozen-lockfile", "--ignore-scripts"]
    assert by_id["deps:python"].command[-2:] == ["-e", "."]
    assert any("apt" in n for n in notes)


def test_version_files_beat_weaker_hints(tmp_path):
    root = write(tmp_path, {".nvmrc": "v20.11.1\n", ".python-version": "3.12\n", ".tool-versions": "nodejs 18.0.0\npython 3.10.1\n",
                            "Dockerfile": "FROM python:3.9-slim\n", "uv.lock": "version = 1\n", "pyproject.toml": "[project]\nname='x'\n",
                            "package.json": "{}", "package-lock.json": "{}"})
    found = project.detect(root)
    assert (found["node"], found["node_source"]) == ("20.11.1", ".nvmrc")
    assert (found["python"], found["python_source"]) == ("3.12", ".python-version")
    steps, _ = project.build_steps(found)
    cmds = {s.id: s.command for s in steps}
    assert cmds["deps:python"] == ["uv", "sync", "--frozen", "--python", "3.12"]
    npm = "npm.cmd" if sys.platform == "win32" else "npm"
    assert cmds["deps:node"] == ["fnm", "exec", "--using=20.11.1", npm, "ci", "--ignore-scripts"]
    allowed, _ = project.build_steps(found, node_scripts=True)
    assert [s.command for s in allowed if s.id == "deps:node"] == [["fnm", "exec", "--using=20.11.1", npm, "ci"]]


def test_other_ecosystems_and_empty_dir(tmp_path):
    root = write(tmp_path, {"composer.json": "{}", "Cargo.toml": "[package]\n", "rust-toolchain.toml": "", "go.mod": "module x\n\ngo 1.23.2\n",
                            "Gemfile": "source 'https://rubygems.org'\n"})
    steps, notes = project.build_steps(project.detect(root))
    assert [s.id for s in steps] == ["deps:php", "deps:rust", "deps:go", "deps:ruby"]
    assert any("1.23.2" in n for n in notes) and any("rustup" in n for n in notes)
    empty = tmp_path / "empty"
    empty.mkdir()
    steps, notes = project.build_steps(project.detect(empty))
    assert steps == [] and "No project files" in notes[0]


def setup_runner(tools=("uv", "fnm", "npm")) -> FakeRunner:
    # runtime checks fail until installed
    return FakeRunner(list(tools), {("uv", "python", "find"): RunResult([], 2, "", "No interpreter found"),
                                    ("fnm", "exec", "--using=20", "node"): RunResult([], 1, "", "not installed")})


def test_setup_runs_in_order_then_is_idempotent(tmp_path, engine):
    root = write(tmp_path, {".nvmrc": "20\n", "package.json": "{}", "package-lock.json": "{}", "requirements.txt": "requests==2.32.3\n"})
    runner = setup_runner()
    ps = project.ProjectSetup(root, engine, runner)
    plan = ps.plan()
    assert [(s.id, s.status) for s in plan.steps] == [
        ("tool:uv", "done"), ("tool:fnm", "done"), ("runtime:node", "todo"), ("deps:node", "todo"),
        ("venv:python", "todo"), ("deps:python", "todo")]
    results = ps.run(plan)
    assert all(r.ok for r in results)
    ran = [c for c in runner.calls if c[:3] != ["fnm", "exec", "--using=20"] or c[3] != "node"]
    npm = "npm.cmd" if sys.platform == "win32" else "npm"
    assert ["fnm", "install", "20"] in ran and ["fnm", "exec", "--using=20", npm, "ci", "--ignore-scripts"] in ran
    assert ["uv", "pip", "install", "--python", ".venv", "-r", "requirements.txt"] in ran
    assert all(c == root.resolve() for c in runner.cwds)
    assert [e.name for e in engine.db.history(limit=10)][:1] == ["deps:python"]
    # the commands produced their marker directories; now everything is done
    (root / "node_modules").mkdir()
    (root / ".venv").mkdir()
    runner.responses[("fnm", "exec", "--using=20", "node")] = RunResult([], 0, "v20.18.0", "")
    assert [s.status for s in project.ProjectSetup(root, engine, runner).plan().steps] == ["done"] * 6
    # a changed lockfile means the deps run again, nothing else
    (root / "requirements.txt").write_text("requests==2.32.4\n", encoding="utf-8")
    todo = [s.id for s in project.ProjectSetup(root, engine, runner).plan().todo]
    assert todo == ["deps:python"]


def test_setup_installs_missing_tools_through_smartpm(tmp_path, engine, monkeypatch):
    root = write(tmp_path, {"requirements.txt": "x\n"})
    runner = FakeRunner([])
    installed = []

    def fake_install(ref, **kw):
        installed.append(f"{ref.ecosystem}:{ref.name}")
        runner.tools.add("uv")
        from smartpm.engine import ActionOutcome
        return ActionOutcome(ref.ecosystem, ref.name, "install", True, None, "0.9.0")

    monkeypatch.setattr(engine, "install", fake_install)
    ps = project.ProjectSetup(root, engine, runner)
    plan = ps.plan()
    assert plan.steps[0].status == "todo" and plan.steps[1].status == "todo"  # uv missing, but setup will install it
    results = ps.run(plan)
    assert installed == ["github:astral-sh/uv"] and all(r.ok for r in results)


def test_setup_policy_and_missing_tool(tmp_path, engine):
    root = write(tmp_path, {"package.json": "{}", "composer.json": "{}"})
    engine.policy = Policy(deny_ecosystems={"npm"})
    plan = project.ProjectSetup(root, engine, FakeRunner(["npm"])).plan()
    by_id = {s.id: s for s in plan.steps}
    assert by_id["deps:node"].status == "blocked" and "denied" in by_id["deps:node"].reason
    assert by_id["deps:php"].status == "missing-tool" and "composer" in by_id["deps:php"].reason


def test_setup_and_hardware_cli_json(tmp_path, engine, monkeypatch):
    root = write(tmp_path, {".python-version": "3.12\n", "requirements.txt": "x\n"})
    monkeypatch.setattr(cli, "engine_factory", lambda: engine)
    monkeypatch.setattr(project.ProjectSetup, "__init__", lambda self, path, eng, runner=None: (
        setattr(self, "path", path.resolve()), setattr(self, "engine", eng), setattr(self, "runner", setup_runner())) and None)
    res = CliRunner().invoke(cli.app, ["--json", "setup", str(root), "--dry-run"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["detected"]["python"] == "3.12" and data["dry_run"] is True
    assert [s["id"] for s in data["steps"]] == ["tool:uv", "runtime:python", "venv:python", "deps:python"]

    from smartpm.backends.base import Backend
    monkeypatch.setattr(Backend, "_hardware", lambda self: AMD_LAPTOP)
    monkeypatch.setattr(engine.registry, "get", lambda name, *a, **k: PypiBackend(FakeRunner([]), FakeHttp()))
    res = CliRunner().invoke(cli.app, ["--json", "hardware"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["gpus"][0]["vendor"] == "amd" and data["advice"]["ollama"]["warning"] is True


def test_github_uses_newest_prerelease_only_when_no_stable_fits(monkeypatch):
    b = GithubBackend(FakeRunner(), FakeHttp())
    b._hw = Hardware("windows", "x64", [])
    from smartpm.direct import assets as assets_mod
    monkeypatch.setattr(assets_mod, "current_os", lambda: "windows")
    monkeypatch.setattr(assets_mod, "current_arch", lambda: "x64")
    files = [{"name": a.name, "browser_download_url": a.url} for a in LLAMA]
    releases = [  # llama.cpp publishes every build as a prerelease
        {"tag_name": "v1.1.1", "published_at": "2026-01-01T00:00:00Z", "assets": [{"name": "nightly-tag.txt", "browser_download_url": "u0"}]},
        {"tag_name": "b13170", "published_at": "2026-12-10T00:00:00Z", "prerelease": True, "assets": files},
        {"tag_name": "b13171", "published_at": "2026-12-11T00:00:00Z", "prerelease": True, "assets": files},
    ]
    monkeypatch.setattr(b, "_releases", lambda name: releases)
    assert b._newest_installable("ggml-org/llama.cpp")[0]["tag_name"] == "b13171"
    releases.append({"tag_name": "v0.9", "published_at": "2025-06-01T00:00:00Z", "assets": files})
    assert b._newest_installable("ggml-org/llama.cpp")[0]["tag_name"] == "v0.9"  # a stable build wins
