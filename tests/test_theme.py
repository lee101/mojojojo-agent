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


def test_format_rule_and_reasoning_style_respect_no_color() -> None:
    from mjj.theme import format_rule, strip_ansi, style

    styled_rule = format_rule("ready · 1.2s", enabled=True)
    assert "ready · 1.2s" in strip_ansi(styled_rule)
    assert "──" in strip_ansi(styled_rule)
    plain_rule = format_rule("ready · 1.2s", enabled=False)
    assert "\x1b[" not in plain_rule
    assert "ready · 1.2s" in plain_rule
    assert "\x1b[2;3m" in style("thinking", "reasoning", enabled=True)
    assert style("thinking", "reasoning", enabled=False) == "thinking"


def test_autonomous_prompt_rotates_and_reviews() -> None:
    from mjj.agent import _autonomous_prompt

    p1 = _autonomous_prompt(False, True, turn=1)
    p2 = _autonomous_prompt(False, True, turn=2)
    p3 = _autonomous_prompt(False, True, turn=3)
    assert p1 != p2
    assert "prioritized" in p1.lower()
    assert "prioritized" in p2.lower()
    assert "review:" in p3.lower()

    s1 = _autonomous_prompt(True, False, turn=1)
    s2 = _autonomous_prompt(True, False, turn=2)
    s3 = _autonomous_prompt(True, False, turn=3)
    assert s1 != s2
    assert "review:" in s3.lower()

    both = _autonomous_prompt(True, True, turn=1)
    assert "transition seamlessly" in both.lower()
