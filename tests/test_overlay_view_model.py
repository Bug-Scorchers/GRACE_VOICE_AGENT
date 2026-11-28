"""grace/ui/view_model.py: subtitle queue / paging, fade timers, wrapping and truncation, chip,
history, themes and layout. Pure: no Qt, no screen. The "font" is one unit per character."""

from __future__ import annotations

import pytest

from grace.core.state import StateSnapshot, Turn
from grace.ui.view_model import (
    ELLIPSIS,
    THEMES,
    OverlayStyle,
    Pulse,
    SubtitleLine,
    SubtitleModel,
    chip_html,
    chip_origin,
    ellipsize_end,
    fit_head,
    fit_tail,
    history_html,
    history_origin,
    panel_style,
    provider_label,
    row_origins,
    style_from_settings,
    subtitle_html,
    subtitle_origin,
    theme,
    wake_label,
    wrap_text,
)

M = len  # one unit per character


# --------------------------------------------------------------------------- wrapping
def test_wrap_breaks_at_words_within_the_width() -> None:
    lines = wrap_text("the quick brown fox jumps over the lazy dog", 15, M)
    assert lines == ["the quick brown", "fox jumps over", "the lazy dog"]
    assert all(len(line) <= 15 for line in lines)


def test_wrap_leaves_room_for_the_label_on_the_first_line() -> None:
    lines = wrap_text("aaaa bbbb cccc", 10, M, first_offset=5)
    assert lines == ["aaaa", "bbbb cccc"]


def test_wrap_breaks_a_word_longer_than_a_line() -> None:
    assert wrap_text("x" * 25, 10, M) == ["x" * 10, "x" * 10, "x" * 5]
    assert wrap_text("ok " + "y" * 12, 10, M) == ["ok", "y" * 10, "yy"]


def test_wrap_collapses_whitespace_and_handles_empty_text() -> None:
    assert wrap_text("  a \n\t b  ", 10, M) == ["a b"]
    assert wrap_text("", 10, M) == []


def test_ellipsize_end_always_marks_the_cut() -> None:
    assert ellipsize_end("abc", 10, M) == "abc" + ELLIPSIS
    out = ellipsize_end("abcdefghij", 6, M)
    assert out.endswith(ELLIPSIS) and len(out) <= 6


def test_fit_head_keeps_the_start_and_marks_the_cut() -> None:
    text = "one two three four five six seven eight nine ten"
    lines = fit_head(text, 2, 12, M)
    assert len(lines) == 2 and lines[0] == "one two"
    assert lines[1].endswith(ELLIPSIS) and len(lines[1]) <= 12
    assert fit_head("short", 2, 12, M) == ["short"]


def test_fit_tail_keeps_the_newest_words() -> None:
    text = "one two three four five six seven eight nine ten"
    lines = fit_tail(text, 2, 12, M)
    assert len(lines) <= 2 and lines[0].startswith(ELLIPSIS) and lines[-1].endswith("ten")
    assert all(len(line) <= 12 for line in lines)
    assert fit_tail("short", 2, 12, M) == ["short"]


# --------------------------------------------------------------------------- subtitle model
def model(**kw: object) -> SubtitleModel:
    opts: dict[str, object] = {"max_lines": 2, "hold_s": 4.0, "fade_s": 0.4, "reading_wps": 3.0}
    opts.update(kw)
    return SubtitleModel(M, 40, **opts)  # type: ignore[arg-type]


def test_partial_then_final_then_reply_colours() -> None:
    m = model()
    m.show_partial("open note", 0)
    assert m.lines() == [SubtitleLine("partial", "open note", "You:")]
    m.show_heard("open notepad", 0.5)
    assert m.lines() == [SubtitleLine("final", "open notepad", "You:")]
    m.show_reply("Opening Notepad.", 0.6)
    assert m.lines() == [
        SubtitleLine("final", "open notepad", "You:"),
        SubtitleLine("reply", "Opening Notepad.", "GRACE:"),
    ]


def test_never_more_than_max_lines() -> None:
    for n in (1, 2, 3):
        m = model(max_lines=n)
        m.show_heard("word " * 60, 0)
        assert 1 <= len(m.lines()) <= n
        m.show_reply("answer " * 80, 0)
        for page in m.pages:
            assert 1 <= len(page) <= n
            assert all(len((x.label + " " if x.label else "") + x.text) <= 40 for x in page)


def test_long_partial_shows_the_newest_words() -> None:
    m = model()
    m.show_partial(" ".join(f"w{i}" for i in range(60)), 0)
    lines = m.lines()
    assert len(lines) == 2 and lines[0].text.startswith(ELLIPSIS)
    assert lines[-1].text.endswith("w59") and lines[0].label == "You:"


def test_long_final_is_cut_at_the_end_with_an_ellipsis() -> None:
    m = model()
    m.show_heard(" ".join(f"w{i}" for i in range(60)), 0)
    lines = m.lines()
    assert lines[0].text.startswith("w0") and lines[-1].text.endswith(ELLIPSIS)


def test_long_reply_is_paged_not_cut() -> None:
    m = model()
    m.show_heard("tell me about paris", 0)
    words = [f"r{i}" for i in range(50)]
    m.show_reply(" ".join(words), 0)
    assert len(m.pages) > 2
    # page 1: one line of what was heard + the start of the reply; later pages: reply only
    assert [x.kind for x in m.pages[0]] == ["final", "reply"]
    assert all(x.kind == "reply" for page in m.pages[1:] for x in page)
    shown = " ".join(x.text for page in m.pages for x in page if x.kind == "reply").split()
    assert shown == words  # every word is shown once, in order


def test_with_one_line_a_reply_replaces_what_was_heard() -> None:
    m = model(max_lines=1)
    m.show_heard("volume 40", 0)
    m.show_reply("Volume set to 40.", 0)
    assert m.lines() == [SubtitleLine("reply", "Volume set to 40.", "GRACE:")]


def test_page_timing_then_fade_then_hidden() -> None:
    m = model(min_page_s=1.5)
    m.show_reply(" ".join(f"r{i}" for i in range(60)), 0)  # several pages
    pages = len(m.pages)
    assert pages >= 3
    t = 0.0
    seen = [m.page]
    while not m.fading:
        wait = m.next_wakeup(t)
        assert wait is not None and wait >= 0
        t += wait
        m.tick(t)
        if not m.fading:
            seen.append(m.page)
    assert seen == list(range(pages))  # every page, in order
    # each page was held for at least its reading time; the last one at least hold_s
    assert t >= 4.0 + 1.5 * (pages - 1)
    fade_start = t
    assert m.opacity(t) == 1.0
    assert 0.0 < m.opacity(t + 0.2) < 1.0
    assert m.next_wakeup(t) == pytest.approx(1 / 30)
    m.tick(fade_start + 0.41)
    assert not m.visible and m.lines() == [] and m.next_wakeup(t) is None


def test_reading_time_extends_a_dense_page() -> None:
    m = SubtitleModel(M, 200, max_lines=2, hold_s=1.0, reading_wps=2.0)
    m.show_reply(" ".join(["w"] * 20), 0)  # one page, 20 words at 2 words/s = 10 s
    assert m.next_wakeup(0) == pytest.approx(10.0)


def test_new_text_resets_the_fade() -> None:
    m = model()
    m.show_heard("hello", 0)
    m.tick(4.0)
    assert m.fading
    m.show_reply("Hi.", 4.1)
    assert not m.fading and m.opacity(4.1) == 1.0 and m.next_wakeup(4.1) == pytest.approx(4.0)


def test_a_new_utterance_clears_the_old_reply() -> None:
    m = model()
    m.show_heard("volume 40", 0)
    m.show_reply("Volume set to 40.", 0)
    m.show_partial("open", 1)
    assert [x.kind for x in m.lines()] == ["partial"]


def test_zero_fade_hides_at_once() -> None:
    m = model(fade_s=0)
    m.show_heard("hi", 0)
    assert m.tick(4.0) and not m.visible


def test_tick_before_the_deadline_changes_nothing() -> None:
    m = model()
    m.show_heard("hi", 0)
    assert not m.tick(1.0) and m.visible and not m.fading
    assert not model().tick(10)  # nothing shown: nothing to do


def test_set_width_rewraps() -> None:
    m = model()
    m.show_reply("alpha beta gamma delta epsilon zeta eta theta", 0)
    before = len(m.pages[0])
    m.set_width(12, 0)
    assert len(m.pages) > 1 or len(m.pages[0]) > before


def test_subtitle_html_escapes_and_colours() -> None:
    t = THEMES["dark"]
    out = subtitle_html(
        [
            SubtitleLine("partial", "type <b>", "You:"),
            SubtitleLine("final", "x & y", "You:"),
            SubtitleLine("reply", "Done.", "GRACE:"),
        ],
        t,
    )
    assert "&lt;b&gt;" in out and "x &amp; y" in out
    assert f"color:{t.partial}'><i><b>You:</b> type" in out
    assert f"color:{t.final}'><b>You:</b> x" in out
    assert f"color:{t.reply}'><b>GRACE:</b> Done." in out
    assert out.count("<br>") == 2


def test_partial_final_and_reply_have_distinct_colours_in_every_theme() -> None:
    for t in THEMES.values():
        assert len({t.partial, t.final, t.reply}) == 3


# --------------------------------------------------------------------------- pulse
def test_pulse_starts_bright_and_dies_out() -> None:
    p = Pulse(duration_s=1.0, beats=2)
    assert p.level(0) == 0 and not p.active(0)
    p.fire(10.0)
    assert p.level(10.0) == pytest.approx(1.0)
    assert p.level(10.25) < 0.05  # between the beats
    assert 0.2 < p.level(10.5) < 0.6  # second beat, weaker
    assert p.level(11.0) == 0 and not p.active(11.0) and p.active(10.9)


def test_panel_style_border_is_constant_width() -> None:
    t = THEMES["dark"]
    for pulse in (0.0, 0.5, 1.0):
        assert "border: 2px solid" in panel_style(t, 1.0, pulse)
    assert "rgba(0, 0, 0, 0)" in panel_style(t)  # invisible when not pulsing
    assert "rgba(255, 209, 102, 255)" in panel_style(t, 1.0, 1.0)  # accent at full pulse
    assert "rgba(255, 255, 255, 255)" in panel_style(THEMES["high_contrast"])  # HC outline
    assert "border: 4px" in panel_style(t, 2.0)


def test_high_contrast_pulse_blends_back_to_the_white_outline() -> None:
    hc = THEMES["high_contrast"]
    assert "rgba(26, 235, 255, 255)" in panel_style(hc, 1.0, 1.0)  # full accent
    nearly_done = panel_style(hc, 1.0, 0.02)
    assert "rgba(250, 255, 255, 255)" in nearly_done  # almost white, never transparent


# --------------------------------------------------------------------------- chip
def test_chip_shows_mic_wake_gesture_and_provider() -> None:
    s = StateSnapshot(
        mic_on=True, gesture_on=True, gesture="SCROLL", provider="groq", wake_mode="model"
    )
    out = chip_html(s)
    assert "Mic <b>on</b>" in out and "Wake <b>armed</b>" in out
    assert "Gesture: <b>SCROLL</b>" in out and "Cloud: groq" in out
    off = chip_html(StateSnapshot(mic_on=False, gesture_on=False, gesture="READY"))
    assert "Mic <b>off</b>" in off and "Gesture: <b>off</b>" in off and "Local" in off
    assert "Wake" not in off  # no voice: no wake word to show


def test_wake_label_states() -> None:
    assert wake_label(StateSnapshot(wake_mode="text")) == "armed"
    assert wake_label(StateSnapshot(wake_mode="model", listening=True)) == "heard"
    assert wake_label(StateSnapshot(wake_mode="model", mic_on=False)) == "off"
    assert wake_label(StateSnapshot(wake_mode="off")) is None
    assert wake_label(StateSnapshot(wake_mode="none")) is None


def test_provider_label_local_or_cloud() -> None:
    assert provider_label("offline") == "Local" and provider_label("") == "Local"
    assert provider_label("gemini") == "Cloud: gemini"


def test_chip_flags_and_pending_confirmation() -> None:
    busy = chip_html(StateSnapshot(ptt_active=True, listening=True, mode="dictation"))
    assert "PUSH-TO-TALK · LISTENING · DICTATION" in busy
    out = chip_html(StateSnapshot(confirm="shutdown"), confirm_hotkey="Ctrl+Alt+Y")
    assert "CONFIRM SHUTDOWN? Ctrl+Alt+Y" in out
    assert "CONFIRM" not in chip_html(StateSnapshot())


def test_chip_escapes_gesture_names() -> None:
    assert "&lt;x&gt;" in chip_html(StateSnapshot(gesture_on=True, gesture="<x>"))


# --------------------------------------------------------------------------- history
def test_history_html_last_ten_turns_escaped_and_clipped() -> None:
    assert "No conversation yet" in history_html(())
    turns = tuple(Turn("user" if i % 2 else "grace", f"turn {i} <x>", i) for i in range(14))
    out = history_html(turns)
    assert out.count("<br>") == 9  # 10 rows
    assert "turn 3 " not in out and "turn 4 &lt;x&gt;" in out and "turn 13" in out
    long = history_html((Turn("grace", "y" * 500, 0),), clip=50)
    assert ELLIPSIS in long and len(long) < 200


# --------------------------------------------------------------------------- themes / style
def test_theme_lookup() -> None:
    assert theme("high_contrast").panel[3] == 255  # opaque
    with pytest.raises(ValueError, match="unknown theme"):
        theme("neon")


def test_style_scales_fonts() -> None:
    s = OverlayStyle(text_scale=1.5)
    assert (s.subtitle_pt, s.chip_pt, s.history_pt) == (22.5, 15.8, 16.5)
    assert OverlayStyle().subtitle_pt == 15.0


# --------------------------------------------------------------------------- layout
AREA = (0, 0, 1920, 1040)  # above a 40 px taskbar


@pytest.mark.parametrize(
    ("corner", "expected"),
    [
        ("bottom_right", (1920 - 300 - 24, 1040 - 30 - 24)),
        ("bottom_left", (24, 1040 - 30 - 24)),
        ("top_right", (1920 - 300 - 24, 24)),
        ("top_left", (24, 24)),
    ],
)
def test_chip_corners(corner: str, expected: tuple[int, int]) -> None:
    assert chip_origin(AREA, (300, 30), corner, 24) == expected  # type: ignore[arg-type]


def test_buttons_line_up_from_the_chip_towards_the_centre() -> None:
    chip = (1596, 986, 300, 30)
    right = row_origins(AREA, chip, [(48, 48), (48, 48)], "bottom_right", 10, 24)
    assert right == [(1596 - 10 - 48, 1040 - 48 - 24), (1596 - 10 - 48 - 10 - 48, 1040 - 48 - 24)]
    chip_l = (24, 24, 300, 30)
    left = row_origins(AREA, chip_l, [(48, 48), (48, 48)], "top_left", 10, 24)
    assert left == [(334, 24), (392, 24)]


def test_buttons_stay_on_screen() -> None:
    ((x, _),) = row_origins(AREA, (5, 986, 300, 30), [(48, 48)], "bottom_right", 10, 24)
    assert x >= 0


def test_history_sits_on_the_inner_side_of_the_chip() -> None:
    chip = (1596, 986, 300, 30)
    assert history_origin(AREA, chip, (400, 200), "bottom_right", 8) == (1496, 778)
    top_chip = (24, 24, 300, 30)
    assert history_origin(AREA, top_chip, (400, 200), "top_left", 8) == (24, 62)
    # too tall: clamped on screen
    assert history_origin(AREA, chip, (400, 2000), "bottom_right", 8)[1] == 0


def test_subtitle_centred_when_nothing_is_in_the_way() -> None:
    assert subtitle_origin(AREA, (800, 60), "bottom", 24) == (560, 956)
    assert subtitle_origin(AREA, (800, 60), "top", 24) == (560, 24)


def test_subtitle_slides_away_from_the_chip_row() -> None:
    chip = (1500, 986, 396, 30)
    x, y = subtitle_origin(AREA, (900, 60), "bottom", 24, [chip], gap=8)
    assert y == 956 and x + 900 <= 1500 - 8 and x >= 24


def test_subtitle_lifts_when_there_is_no_room_beside() -> None:
    row = (600, 968, 1296, 48)  # chip + buttons span most of the width
    x, y = subtitle_origin(AREA, (1100, 60), "bottom", 24, [row], gap=8)
    assert x == 410 and y == 968 - 8 - 60
    top_row = (600, 24, 1296, 48)
    assert subtitle_origin(AREA, (1100, 60), "top", 24, [top_row], gap=8) == (410, 80)


def test_style_from_settings() -> None:
    from grace.config import Settings

    settings = Settings.model_validate(
        {
            "ui": {
                "theme": "high_contrast",
                "text_scale": 1.25,
                "chip_corner": "top_left",
                "subtitle_position": "top",
                "subtitle_lines": 3,
                "fade_ms": 0,
                "reading_wpm": 120,
            },
            "runtime": {"subtitle_fade_s": 6.0},
            "hotkeys": {"confirm": "ctrl+shift+y"},
        }
    )
    s = style_from_settings(settings)
    assert s.theme is THEMES["high_contrast"] and s.text_scale == 1.25
    assert (s.chip_corner, s.subtitle_position, s.subtitle_lines) == ("top_left", "top", 3)
    assert (s.hold_s, s.fade_s, s.reading_wps) == (6.0, 0.0, 2.0)
    assert s.confirm_hotkey == "Ctrl+Shift+Y"
    assert style_from_settings(Settings()) == OverlayStyle()  # defaults agree
