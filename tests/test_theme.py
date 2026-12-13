from __future__ import annotations

from mjj import theme


def test_color_enabled_respects_no_color_term_dumb_and_force_color() -> None:
    assert theme.color_enabled(environ={"TERM": "xterm-256color"}) is True
    assert theme.color_enabled(environ={"NO_COLOR": "1", "TERM": "xterm-256color"}) is False
    assert theme.color_enabled(environ={"NO_COLOR": "1", "FORCE_COLOR": "1"}) is False
    assert theme.color_enabled(environ={"NO_COLOR": "", "TERM": "xterm-256color"}) is True
    assert theme.color_enabled(environ={"TERM": "dumb"}) is False
    assert theme.color_enabled(environ={"TERM": "xterm-256color"}, is_tty=False) is False
    assert theme.color_enabled(environ={"FORCE_COLOR": "1"}, is_tty=False) is True


def test_style_and_strip_ansi_handle_all_roles_and_no_color() -> None:
    for role in theme.PALETTE:
        colored = theme.style("sample", role, enabled=True)
        assert colored.startswith("\x1b[") and colored.endswith(theme.RESET)
        assert theme.strip_ansi(colored) == "sample"
        plain = theme.style("sample", role, environ={"NO_COLOR": "1"})
        assert plain == "sample"
        assert "\x1b[" not in plain
    assert theme.style("", "accent", enabled=True) == ""
    assert theme.style("plain", "unknown_role", enabled=True) == "plain"


def test_format_diff_highlights_changes_and_keeps_context_neutral() -> None:
    sample = "\n".join(
        [
            "diff --git a/app.py b/app.py",
            "--- a/app.py",
            "+++ b/app.py",
            "@@ -1,3 +1,3 @@",
            " context line",
            "-old line",
            "+new line",
        ]
    )
    rendered = theme.format_diff(sample, enabled=True)
    lines = rendered.splitlines()
    assert lines[0].startswith(theme.PALETTE["diff_meta"])
    assert lines[3].startswith(theme.PALETTE["diff_hunk"])
    assert lines[4] == " context line"  # 80% neutral context
    assert lines[5].startswith(theme.PALETTE["diff_del"])
    assert lines[6].startswith(theme.PALETTE["diff_add"])
    assert theme.strip_ansi(rendered) == sample

    plain = theme.format_diff(sample, environ={"NO_COLOR": "1"})
    assert plain == sample
    assert "\x1b[" not in plain


def test_prompt_helpers_and_toolbar_style_respect_no_color() -> None:
    assert "<ansicyan>" in theme.prompt_html(environ={})
    assert theme.prompt_html(environ={"NO_COLOR": "1"}) == "› "

    live_color = theme.live_prompt_html(2, environ={})
    assert "<ansicyan>" in live_color and "2 queued" in live_color
    live_plain = theme.live_prompt_html(2, environ={"NO_COLOR": "1"})
    assert "<ansicyan>" not in live_plain and "2 queued" in live_plain

    pt_color = theme.prompt_toolkit_style_dict(enabled=True)
    assert "noreverse" in pt_color["bottom-toolbar"]
    pt_plain = theme.prompt_toolkit_style_dict(environ={"NO_COLOR": "1"})
    assert "ansicyan" not in str(pt_plain)
