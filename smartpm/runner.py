"""Running native tools safely and decoding their output defensively.

Windows quirks handled here:
* ``.cmd`` / ``.bat`` / ``.ps1`` shims (Scoop, npm) are resolved explicitly.
* ``.ps1``-only shims run through PowerShell with ``-ExecutionPolicy Bypass``.
* Output may be UTF-8, UTF-16, the OEM code page or the ANSI code page.
* Progress spinners and bars rewrite the line with ``\\r``; only the final
  state of each line is kept. ANSI colour codes are stripped.
"""

from __future__ import annotations

import locale
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

# CSI sequences (colours), and OSC sequences such as hyperlinks ("ESC ] 8 ;; url ESC \"), which
# end with BEL or with ST (ESC \).
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
SPINNER_RE = re.compile(r"^\s*[-\\|/]\s*$")
PROGRESS_RE = re.compile(r"^\s*[▀-▟\s]+\s+[\d.]+\s*(?:[KMG]?B|%)")

WINDOWS_SHIM_EXTS = (".exe", ".cmd", ".bat", ".ps1")


@dataclass
class RunResult:
    """Decoded result of a native command."""

    args: list[str]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    @property
    def output(self) -> str:
        """stdout and stderr combined, for error messages."""
        return "\n".join(p for p in (self.stdout.strip(), self.stderr.strip()) if p)


def _oem_encoding() -> str | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        return f"cp{ctypes.windll.kernel32.GetOEMCP()}"
    except Exception:  # pragma: no cover - defensive
        return None


def decode_output(data: bytes) -> str:
    """Decode bytes from a native tool, trying the likely encodings in order."""
    if not data:
        return ""
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", errors="replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    # UTF-16LE without BOM: many NUL bytes in odd positions.
    if len(data) >= 4 and data[1::2].count(0) > len(data) // 4:
        try:
            return data.decode("utf-16-le")
        except UnicodeDecodeError:
            pass
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    for enc in (_oem_encoding(), locale.getpreferredencoding(False), "cp1252"):
        if not enc:
            continue
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def clean_output(text: str) -> str:
    """Strip ANSI codes and collapse ``\\r`` rewrites to each line's final state."""
    text = ANSI_RE.sub("", text)
    lines: list[str] = []
    for raw in text.split("\n"):
        segments = [s for s in raw.split("\r") if s.strip()]
        line = segments[-1] if segments else ""
        if SPINNER_RE.match(line) or PROGRESS_RE.match(line):
            continue
        lines.append(line.rstrip())
    return "\n".join(lines)


def resolve_command(tool: str) -> list[str] | None:
    """Return the argv prefix that runs ``tool``, or None if it is not installed."""
    if sys.platform == "win32":
        for ext in WINDOWS_SHIM_EXTS:
            path = shutil.which(tool + ext)
            if not path:
                continue
            if ext == ".ps1":
                shell = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
                return [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", path]
            return [path]
    path = shutil.which(tool)
    return [path] if path else None


_capture_seq = 0


def capture_raw(tool: str, args: list[str], code: int, stdout: bytes, stderr: bytes) -> Path | None:
    """Save raw native output when ``SMARTPM_CAPTURE_DIR`` is set (for bug reports/fixtures).

    Files are named ``NNN-<tool>-<subcommand>.out`` with a ``.meta`` sidecar
    holding argv and exit code.
    """
    global _capture_seq
    target = os.environ.get("SMARTPM_CAPTURE_DIR")
    if not target:
        return None
    _capture_seq += 1
    sub = re.sub(r"[^A-Za-z0-9_-]+", "_", "-".join(a for a in args[:2] if not a.startswith("-")))[:40]
    base = Path(target) / f"{os.getpid()}-{_capture_seq:03d}-{Path(tool).stem}-{sub or 'run'}"
    try:
        base.parent.mkdir(parents=True, exist_ok=True)
        base.with_suffix(".out").write_bytes(stdout)
        if stderr:
            base.with_suffix(".err").write_bytes(stderr)
        base.with_suffix(".meta").write_text(f"argv: {[tool, *args]}\nexit: {code} (0x{code & 0xFFFFFFFF:08X})\n", encoding="utf-8")
    except OSError:
        return None
    return base


class Runner:
    """Runs native commands. Tests substitute a fake with the same interface."""

    def which(self, tool: str) -> list[str] | None:
        """Resolve a tool name to an argv prefix (None if missing)."""
        return resolve_command(tool)

    def run(
        self,
        tool: str,
        args: Sequence[str],
        timeout: float | None = 1800,
        env: Mapping[str, str] | None = None,
        cwd: str | os.PathLike[str] | None = None,
    ) -> RunResult:
        """Run ``tool`` with ``args`` (in ``cwd``) and return decoded, cleaned output."""
        prefix = self.which(tool)
        if prefix is None:
            return RunResult([tool, *args], 127, "", f"'{tool}' was not found on PATH.")
        argv = [*prefix, *args]
        full_env = {**os.environ, **(env or {})}
        full_env.setdefault("PYTHONIOENCODING", "utf-8")
        full_env.setdefault("NO_COLOR", "1")
        try:
            proc = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                env=full_env,
                cwd=cwd,
            )
        except subprocess.TimeoutExpired:
            return RunResult(argv, 124, "", f"'{tool}' timed out after {timeout}s.")
        except OSError as exc:
            return RunResult(argv, 126, "", f"Could not start '{tool}': {exc}")
        capture_raw(tool, list(args), proc.returncode, proc.stdout, proc.stderr)
        return RunResult(
            argv,
            proc.returncode,
            clean_output(decode_output(proc.stdout)),
            clean_output(decode_output(proc.stderr)),
        )
