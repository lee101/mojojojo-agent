"""Terminal image presentation with no image bytes in the model transcript."""

from __future__ import annotations

import base64
import io
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, TextIO

from .media import ImageInfo, ImageInputError, inspect_image


PROTOCOLS = ("auto", "kitty", "iterm2", "sixel", "ansi", "off")
ANSI_MAX_COLUMNS = 48
ANSI_MAX_ROWS = 18
ITERM2_MAX_BYTES = 2 * 1024 * 1024
SIXEL_MAX_WIDTH_PX = 480


@dataclass(frozen=True)
class TerminalImageResult:
    ok: bool
    protocol: str
    detail: str = ""


def terminal_image_protocol(
    *,
    environ: Mapping[str, str] | None = None,
    is_tty: bool | None = None,
) -> str:
    """Select a renderer without probing or writing to the terminal."""
    env = os.environ if environ is None else environ
    requested = env.get("MJJ_IMAGE_PROTOCOL", "auto").strip().lower()
    if requested not in PROTOCOLS:
        requested = "auto"
    if requested == "off":
        return "off"
    if requested != "auto":
        return requested
    tty = (
        bool(getattr(sys.stdout, "isatty", lambda: False)())
        if is_tty is None
        else is_tty
    )
    if not tty or env.get("TERM", "").strip().lower() == "dumb":
        return "off"
    if env.get("NO_COLOR"):
        return "off"
    term = env.get("TERM", "").lower()
    term_program = env.get("TERM_PROGRAM", "").strip()
    lc_terminal = env.get("LC_TERMINAL", "").strip()
    if env.get("KITTY_WINDOW_ID") or "kitty" in term:
        return "kitty"
    if not env.get("TMUX") and (
        term_program in {"iTerm.app", "WezTerm", "mintty", "Tabby"}
        or lc_terminal == "iTerm2"
    ):
        return "iterm2"
    if not env.get("TMUX") and (
        "sixel" in term
        or term_program in {"mlterm", "foot", "contour"}
    ) and shutil.which("img2sixel"):
        return "sixel"
    return "ansi"


def format_image_caption(
    info: ImageInfo,
    *,
    name: str | None = None,
    protocol: str = "",
    detail: str = "",
) -> str:
    """Build a compact single-line metadata caption for an image."""
    parts = [info.summary(name=name)]
    if protocol and protocol != "off":
        parts.append(protocol)
    if detail:
        parts.append(detail)
    return " · ".join(parts)


def render_terminal_image(
    path: str | Path,
    *,
    out: TextIO | None = None,
    environ: Mapping[str, str] | None = None,
    is_tty: bool | None = None,
    columns: int = ANSI_MAX_COLUMNS,
) -> TerminalImageResult:
    """Render one image in-place; ordinary failures become compact UI state."""
    stream = out or sys.stdout
    env = os.environ if environ is None else environ
    protocol = terminal_image_protocol(environ=env, is_tty=is_tty)
    if protocol == "off":
        return TerminalImageResult(False, "off", "terminal image display is disabled")
    try:
        info = inspect_image(path)
    except ImageInputError as exc:
        return TerminalImageResult(False, protocol, str(exc))
    if protocol == "kitty":
        rendered = _render_kitty(info.path, stream)
        if rendered.ok:
            return rendered
        fallback = _render_ansi(info.path, stream, columns)
        if fallback.ok:
            return TerminalImageResult(True, "ansi", f"Kitty failed: {rendered.detail}")
        return rendered
    if protocol == "iterm2":
        rendered = _render_iterm2(info, stream, environ=env)
        if rendered.ok:
            return rendered
        fallback = _render_ansi(info.path, stream, columns)
        if fallback.ok:
            return TerminalImageResult(True, "ansi", f"iTerm2 failed: {rendered.detail}")
        return rendered
    if protocol == "sixel":
        rendered = _render_sixel(info.path, stream)
        if rendered.ok:
            return rendered
        fallback = _render_ansi(info.path, stream, columns)
        if fallback.ok:
            return TerminalImageResult(True, "ansi", f"Sixel failed: {rendered.detail}")
        return rendered
    return _render_ansi(info.path, stream, columns)


def _render_kitty(path: Path, out: TextIO) -> TerminalImageResult:
    kitten = shutil.which("kitten")
    command = [kitten, "icat"] if kitten else []
    if not command:
        kitty = shutil.which("kitty")
        if kitty:
            command = [kitty, "+kitten", "icat"]
    if not command:
        return TerminalImageResult(False, "kitty", "kitten icat is not installed")
    command.extend(["--align", "left", "--stdin", "no", "--loop", "0", str(path)])
    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stderr": subprocess.PIPE,
        "check": False,
        "timeout": 10,
    }
    # Keep native graphics escapes in the same presentation stream when it has
    # a real descriptor. Test doubles and prompt-toolkit capture still work.
    try:
        out.fileno()
    except (AttributeError, OSError):
        return TerminalImageResult(False, "kitty", "output has no file descriptor")
    else:
        kwargs["stdout"] = out
    try:
        completed = subprocess.run(command, **kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return TerminalImageResult(False, "kitty", str(exc))
    if completed.returncode == 0:
        return TerminalImageResult(True, "kitty")
    error = (completed.stderr or b"").decode("utf-8", "replace").strip()
    return TerminalImageResult(
        False,
        "kitty",
        error[:160] or f"exit {completed.returncode}",
    )


def _render_iterm2(
    info: ImageInfo,
    out: TextIO,
    *,
    environ: Mapping[str, str],
) -> TerminalImageResult:
    if environ.get("TMUX"):
        return TerminalImageResult(
            False, "iterm2", "OSC 1337 disabled inside tmux to protect layout"
        )
    try:
        raw = _bounded_image_bytes(info.path, limit=ITERM2_MAX_BYTES)
    except (ImageInputError, OSError, ValueError) as exc:
        return TerminalImageResult(False, "iterm2", str(exc))
    name_b64 = base64.b64encode(info.path.name.encode("utf-8")).decode("ascii")
    payload = base64.b64encode(raw).decode("ascii")
    try:
        out.write(
            f"\x1b]1337;File=name={name_b64};size={len(raw)};inline=1;"
            f"width=auto;preserveAspectRatio=1:{payload}\x07\n"
        )
        out.flush()
    except OSError as exc:
        return TerminalImageResult(False, "iterm2", str(exc))
    return TerminalImageResult(True, "iterm2")


def _bounded_image_bytes(path: Path, *, limit: int) -> bytes:
    raw = path.read_bytes()
    if len(raw) <= limit:
        return raw
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise ImageInputError(
            f"image exceeds {limit // 1024} KiB inline limit"
        ) from exc
    with Image.open(path) as opened:
        image = ImageOps.exif_transpose(opened)
        image.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
        if image.mode not in ("RGB", "RGBA"):
            image = image.convert("RGBA" if "transparency" in image.info else "RGB")
        buf = io.BytesIO()
        image.save(buf, format="PNG", optimize=True)
        return buf.getvalue()


def _render_sixel(path: Path, out: TextIO) -> TerminalImageResult:
    binary = shutil.which("img2sixel")
    if not binary:
        return TerminalImageResult(False, "sixel", "img2sixel is not installed")
    try:
        out.fileno()
    except (AttributeError, OSError):
        return TerminalImageResult(False, "sixel", "output has no file descriptor")
    command = [binary, "-w", str(SIXEL_MAX_WIDTH_PX), str(path)]
    try:
        completed = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.PIPE,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return TerminalImageResult(False, "sixel", str(exc))
    if completed.returncode == 0:
        try:
            out.write("\n")
            out.flush()
        except OSError:
            pass
        return TerminalImageResult(True, "sixel")
    error = (completed.stderr or b"").decode("utf-8", "replace").strip()
    return TerminalImageResult(
        False,
        "sixel",
        error[:160] or f"exit {completed.returncode}",
    )


def _render_ansi(path: Path, out: TextIO, columns: int) -> TerminalImageResult:
    term_cols = shutil.get_terminal_size((ANSI_MAX_COLUMNS, 24)).columns
    max_cols = max(8, min(int(columns), ANSI_MAX_COLUMNS, max(8, term_cols - 2)))
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return TerminalImageResult(
            False,
            "ansi",
            "ANSI previews require mojojojo-agent[vision]; Kitty icat works without it",
        )
    try:
        with Image.open(path) as opened:
            image = ImageOps.exif_transpose(opened)
            if image.mode in ("RGBA", "LA") or (
                image.mode == "P" and "transparency" in image.info
            ):
                rgba = image.convert("RGBA")
                backdrop = Image.new("RGBA", rgba.size, (24, 24, 28, 255))
                image = Image.alpha_composite(backdrop, rgba).convert("RGB")
            else:
                image = image.convert("RGB")
            # One half-block cell represents two vertical pixels. Typical cells
            # are roughly twice as tall as wide, so this preserves the aspect.
            rows = max(
                1,
                min(
                    ANSI_MAX_ROWS,
                    round(max_cols * image.height / image.width / 2),
                ),
            )
            width = max(
                1,
                min(max_cols, round(rows * 2 * image.width / image.height)),
            )
            image = image.resize((width, rows * 2), Image.Resampling.LANCZOS)
            pixels = image.load()
            for y in range(rows):
                line = []
                for x in range(width):
                    top = pixels[x, y * 2]
                    bottom = pixels[x, y * 2 + 1]
                    line.append(
                        f"\x1b[38;2;{top[0]};{top[1]};{top[2]}m"
                        f"\x1b[48;2;{bottom[0]};{bottom[1]};{bottom[2]}m▀"
                    )
                out.write("".join(line) + "\x1b[0m\n")
            out.flush()
    except (OSError, ValueError) as exc:
        return TerminalImageResult(False, "ansi", str(exc))
    return TerminalImageResult(True, "ansi")
