"""Render docs/demo.gif from REAL smartpm runs (maintainer tool; needs the network and Pillow).

    python -m pip install pillow
    python tools/make_demo_gif.py

Each command runs for real in a throwaway SMARTPM_HOME (PATH is not touched); its actual output is
drawn into terminal-style frames. Re-run after changing commands or output formats.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "demo.gif"
COMMANDS = [
    "smartpm check pypi:reqeusts",
    "smartpm check npm:lodash",
    'smartpm recommend "json processor" --limit 3',
    "smartpm --yes install gh:junegunn/fzf@0.74.5",
    "smartpm --yes upgrade gh:junegunn/fzf",
    "smartpm history",
    "smartpm --yes rollback",
]
COLS, ROWS = 92, 26
BG, FG, PROMPT, DIM = (24, 24, 27), (228, 228, 231), (74, 222, 128), (161, 161, 170)
COLORS = {"BLOCK": (248, 113, 113), "ALLOW": (74, 222, 128), "CAUTION": (250, 204, 21)}


def font() -> ImageFont.ImageFont:
    for name in ("consola.ttf", "DejaVuSansMono.ttf", "Menlo.ttc"):
        try:
            return ImageFont.truetype(name, 15)
        except OSError:
            continue
    return ImageFont.load_default()


def run(cmd: str, env: dict[str, str]) -> list[str]:
    args = cmd.split(" ", 1)[1]
    proc = subprocess.run(f'"{sys.executable}" -m smartpm --no-color {args}', shell=True, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", env=env, cwd=ROOT)
    text = (proc.stdout + proc.stderr).replace(env["SMARTPM_HOME"], "~\\.smartpm")
    lines = []
    for line in text.rstrip().splitlines():
        lines += [line[i:i + COLS] for i in range(0, max(len(line), 1), COLS)]
    return lines


def frame(lines: list[tuple[str, tuple[int, int, int]]], fnt: ImageFont.ImageFont, cell: tuple[int, int]) -> Image.Image:
    w, h = cell
    img = Image.new("RGB", (COLS * w + 32, ROWS * h + 32), BG)
    draw = ImageDraw.Draw(img)
    for row, (text, color) in enumerate(lines[-ROWS:]):
        y = 16 + row * h
        first = text.split(" ", 1)[0]
        if first in COLORS:  # colour the verdict word like the real terminal does
            draw.text((16, y), first, font=fnt, fill=COLORS[first])
            draw.text((16 + len(first) * w, y), text[len(first):], font=fnt, fill=color)
        else:
            draw.text((16, y), text, font=fnt, fill=color)
    return img


def main() -> int:
    fnt = font()
    box = fnt.getbbox("M")
    cell = (box[2] - box[0] + 1, 20)
    home = tempfile.mkdtemp(prefix="smartpm-demo-")
    env = {**os.environ, "SMARTPM_HOME": home, "SMARTPM_NO_PATH_UPDATE": "1", "COLUMNS": str(COLS),
           "PYTHONIOENCODING": "utf-8", "NO_COLOR": "1"}
    screen: list[tuple[str, tuple[int, int, int]]] = []
    frames: list[Image.Image] = []
    durations: list[int] = []
    for cmd in COMMANDS:
        shown = cmd if len(cmd) <= COLS - 4 else cmd[: COLS - 7] + "..."
        for i in range(0, len(shown) + 1, 3):  # typing
            frames.append(frame(screen + [("PS> " + shown[:i], PROMPT)], fnt, cell))
            durations.append(40)
        screen.append(("PS> " + shown, PROMPT))
        screen += [(line, FG if not line.startswith("  -") else DIM) for line in run(cmd, env)]
        screen.append(("", FG))
        frames.append(frame(screen, fnt, cell))
        durations.append(2600)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    frames[0].save(OUT, save_all=True, append_images=frames[1:], duration=durations, loop=0, optimize=True)
    print(f"{OUT} ({OUT.stat().st_size // 1024} KiB, {len(frames)} frames)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
