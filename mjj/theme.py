"""Cohesive 80/20 terminal color palette and formatting helpers for ``mjj``.

80% of the surface stays calm and neutral (default terminal foreground plus
adaptive dim metadata/borders) so output reads cleanly on both dark and light
terminals. The remaining 20% uses restrained semantic accents for prompts,
headings, tool status, diffs, warnings, and errors, and degrades cleanly to
plain text whenever ``NO_COLOR`` is set or ``TERM=dumb``.
"""

from __future__ import annotations

import os
import re
from typing import Mapping


_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

# Adaptive standard SGR codes: high contrast on both dark and light terminals
# without hardcoding 256-color pure white (which disappears on light themes).
PALETTE: dict[str, str] = {
    "accent": "\x1b[36m",
    "accent_bold": "\x1b[1;36m",
    "badge_mojo": "\x1b[1;33m",
    "bold": "\x1b[1m",
    "border": "\x1b[2m",
    "code": "\x1b[33m",
    "diff_add": "\x1b[32m",
    "diff_del": "\x1b[31m",
    "diff_hunk": "\x1b[36m",
    "diff_meta": "\x1b[1m",
    "error": "\x1b[31m",
    "muted": "\x1b[2m",
    "reasoning": "\x1b[2;3m",
    "rule": "\x1b[2m",
    "success": "\x1b[32m",
    "warn": "\x1b[33m",
}

RESET = "\x1b[0m"


def color_enabled(
    *,
    environ: Mapping[str, str] | None = None,
    is_tty: bool | None = None,
) -> bool:
    """Return whether ANSI colors should be emitted.

    Follows https://no-color.org/ strictly: any non-empty ``NO_COLOR`` disables
    color unconditionally. ``TERM=dumb`` also disables color.
    """
    env = os.environ if environ is None else environ
    if env.get("NO_COLOR"):
        return False
    if env.get("TERM", "").strip().lower() == "dumb":
        return False
    force = env.get("FORCE_COLOR") or env.get("CLICOLOR_FORCE") or ""
    if force and force != "0":
        return True
    if is_tty is not None:
        return bool(is_tty)
    return True


def style(
    text: str,
    role: str,
    *,
    enabled: bool | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Wrap ``text`` in the SGR sequence for ``role`` unless color is off."""
    if not text:
        return text
    use_color = color_enabled(environ=environ) if enabled is None else enabled
    if not use_color:
        return text
    code = PALETTE.get(role)
    if not code:
        return text
    return f"{code}{text}{RESET}"


def strip_ansi(text: str) -> str:
    """Remove ANSI CSI escape sequences from ``text``."""
    return _ANSI_ESCAPE.sub("", text)


def format_diff_line(
    line: str,
    *,
    enabled: bool | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Apply restrained 80/20 diff coloring to one unified-diff line."""
    if line.startswith(("diff --git ", "index ", "--- ", "+++ ")):
        return style(line, "diff_meta", enabled=enabled, environ=environ)
    if line.startswith("@@"):
        return style(line, "diff_hunk", enabled=enabled, environ=environ)
    if line.startswith("+"):
        return style(line, "diff_add", enabled=enabled, environ=environ)
    if line.startswith("-"):
        return style(line, "diff_del", enabled=enabled, environ=environ)
    return line


def format_diff(
    text: str,
    *,
    enabled: bool | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Colorize a unified diff block while keeping context lines neutral."""
    if not text:
        return text
    use_color = color_enabled(environ=environ) if enabled is None else enabled
    if not use_color:
        return text
    return "\n".join(
        format_diff_line(line, enabled=True) for line in text.splitlines()
    )


def prompt_html(
    *,
    enabled: bool | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Return prompt-toolkit HTML for the primary composer prompt."""
    env = os.environ if environ is None else environ
    use_color = (not bool(env.get("NO_COLOR"))) if enabled is None else enabled
    if not use_color:
        return "› "
    return "<ansicyan>›</ansicyan> "


def live_prompt_html(
    queued: int = 0,
    *,
    enabled: bool | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Return prompt-toolkit HTML for the live steering/queue prompt."""
    queue = f" · {queued} queued" if queued else ""
    env = os.environ if environ is None else environ
    use_color = (not bool(env.get("NO_COLOR"))) if enabled is None else enabled
    if not use_color:
        return (
            f"↪ steer · Enter send · Tab queue · Ctrl+T details{queue}\n"
            "› "
        )
    return (
        "<ansicyan>↪</ansicyan> <ansigray>steer · Enter send · Tab queue"
        f" · Ctrl+T details{queue}</ansigray>\n"
        "<ansicyan>›</ansicyan> "
    )


def prompt_toolkit_style_dict(
    *,
    enabled: bool | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Subtle, high-contrast 80/20 prompt-toolkit style dictionary.

    Avoids prompt-toolkit's default harsh reverse-video bottom toolbar while
    remaining legible on both dark and light terminal themes.
    """
    use_color = color_enabled(environ=environ) if enabled is None else enabled
    if not use_color:
        return {
            "bottom-toolbar": "noreverse",
            "bottom-toolbar.text": "noreverse",
            "completion-menu": "noreverse",
            "completion-menu.completion.current": "bold underline",
        }
    return {
        "bottom-toolbar": "noreverse ansigray",
        "bottom-toolbar.text": "noreverse ansigray",
        "completion-menu": "bg:default fg:default",
        "completion-menu.completion": "bg:default fg:default",
        "completion-menu.completion.current": "ansicyan bold reverse",
        "completion-menu.meta.completion": "ansigray",
        "completion-menu.meta.completion.current": "ansicyan reverse",
    }


def format_rule(
    label: str = "",
    *,
    width: int = 56,
    enabled: bool | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Return a clean op-inspired horizontal rule with an optional label."""
    if not label:
        return style("─" * max(width, 8), "rule", enabled=enabled, environ=environ)
    prefix = "── "
    suffix_len = max(4, width - len(prefix) - len(label) - 1)
    left = style(prefix, "rule", enabled=enabled, environ=environ)
    mid = style(label, "muted", enabled=enabled, environ=environ)
    right = style(" " + "─" * suffix_len, "rule", enabled=enabled, environ=environ)
    return f"{left}{mid}{right}"


__all__ = [
    "PALETTE",
    "RESET",
    "color_enabled",
    "format_diff",
    "format_diff_line",
    "format_rule",
    "live_prompt_html",
    "prompt_html",
    "prompt_toolkit_style_dict",
    "strip_ansi",
    "style",
]
