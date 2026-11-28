"""Overlay view-model: what the subtitle bar, status chip and history panel show, where, and when.

Pure Python, no Qt: ``grace/ui/overlay.py`` renders it; tests drive it with a fake clock and a
fake font (``measure=len``: one unit per character). Nothing here touches the screen.

    model = SubtitleModel(measure, max_width=900, max_lines=2, hold_s=4.0)
    model.show_heard("open notepad", now)       # final transcript, white
    model.show_reply("Opening Notepad.", now)   # GRACE's answer, accent colour
    model.lines()                               # <= max_lines SubtitleLine, wrapped to max_width
    model.tick(now); model.opacity(now)         # pages long replies, then fades out

Subtitle rules:
- at most ``max_lines`` lines on screen; words wrap at ``max_width`` (measured with the real font);
- a live partial transcript keeps its newest words ("You: …the latest words"), grey italics;
- a reply too long for the bar is paged, not cut: the first page keeps one line of what was
  heard, later pages use every line; each page stays up long enough to read (``reading_wps``),
  the last one for ``hold_s``; then the bar fades out over ``fade_s``.
"""

from __future__ import annotations

import html
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from grace.config import Settings
    from grace.core.state import StateSnapshot, Turn

Measure = Callable[[str], float]  # text -> width in pixels (QFontMetricsF.horizontalAdvance)
Rgba = tuple[int, int, int, int]
Rect = tuple[int, int, int, int]  # x, y, width, height
Size = tuple[int, int]
Point = tuple[int, int]
LineKind = Literal["partial", "final", "reply"]
Corner = Literal["bottom_right", "bottom_left", "top_right", "top_left"]
Edge = Literal["bottom", "top"]

ELLIPSIS = "…"


# --------------------------------------------------------------------------- themes
@dataclass(frozen=True)
class Theme:
    name: str
    panel: Rgba  # window background
    border: Rgba | None  # outline around every panel (high contrast); None = no outline
    partial: str  # live partial transcript
    final: str  # what GRACE heard
    reply: str  # what GRACE answered
    text: str  # chip / history body text
    on: str  # "on" dot
    off: str  # "off" dot, provider, muted text
    accent: str  # chip flags, wake pulse
    warn: str  # pending confirmation, camera problem
    button_on: Rgba
    button_off: Rgba
    glyph_on: str
    glyph_off: str
    slash: str  # the "off" slash across a button glyph
    button_outline: str | None  # always-visible ring around buttons (high contrast)


THEMES: dict[str, Theme] = {
    "dark": Theme(
        name="dark",
        panel=(18, 18, 20, 215),
        border=None,
        partial="#9aa0a6",
        final="#ffffff",
        reply="#8ab4f8",
        text="#f1f3f4",
        on="#5be37d",
        off="#9aa0a6",
        accent="#ffd166",
        warn="#ff8a80",
        button_on=(46, 160, 82, 235),
        button_off=(38, 38, 42, 235),
        glyph_on="#ffffff",
        glyph_off="#bec2c6",
        slash="#eb5757",
        button_outline=None,
    ),
    # Windows "High Contrast Black" palette: opaque black, white outline, yellow / cyan / green.
    "high_contrast": Theme(
        name="high_contrast",
        panel=(0, 0, 0, 255),
        border=(255, 255, 255, 255),
        partial="#c0c0c0",
        final="#ffffff",
        reply="#ffff00",
        text="#ffffff",
        on="#3ff23f",
        off="#c0c0c0",
        accent="#1aebff",
        warn="#ff6b6b",
        button_on=(0, 0, 0, 255),
        button_off=(0, 0, 0, 255),
        glyph_on="#3ff23f",
        glyph_off="#ffffff",
        slash="#ff6b6b",
        button_outline="#ffffff",
    ),
}


def theme(name: str) -> Theme:
    try:
        return THEMES[name]
    except KeyError:
        raise ValueError(f"unknown theme {name!r}; choose one of {sorted(THEMES)}") from None


@dataclass(frozen=True)
class OverlayStyle:
    """Everything about the overlay's look a user can set (settings.yaml ``ui:``)."""

    theme: Theme = THEMES["dark"]
    text_scale: float = 1.0  # multiplies every font size and the button size
    subtitle_position: Edge = "bottom"
    chip_corner: Corner = "bottom_right"
    subtitle_lines: int = 2
    hold_s: float = 4.0  # the last subtitle page stays this long before it fades
    fade_s: float = 0.4  # fade-out duration
    reading_wps: float = 3.0  # words per second a page of a long reply is held for
    confirm_hotkey: str = "Ctrl+Alt+Y"

    # Base sizes in points before ``text_scale``.
    SUBTITLE_PT = 15.0
    CHIP_PT = 10.5
    HISTORY_PT = 11.0

    @property
    def subtitle_pt(self) -> float:
        return round(self.SUBTITLE_PT * self.text_scale, 1)

    @property
    def chip_pt(self) -> float:
        return round(self.CHIP_PT * self.text_scale, 1)

    @property
    def history_pt(self) -> float:
        return round(self.HISTORY_PT * self.text_scale, 1)


def style_from_settings(settings: Settings) -> OverlayStyle:
    """settings.yaml ``ui:`` (+ ``runtime.subtitle_fade_s`` and the confirm hotkey)."""
    from grace.actions.confirmation import format_hotkey

    ui = settings.ui
    return OverlayStyle(
        theme=theme(ui.theme),
        text_scale=ui.text_scale,
        subtitle_position=ui.subtitle_position,
        chip_corner=ui.chip_corner,
        subtitle_lines=ui.subtitle_lines,
        hold_s=settings.runtime.subtitle_fade_s,
        fade_s=ui.fade_ms / 1000,
        reading_wps=ui.reading_wpm / 60,
        confirm_hotkey=format_hotkey(settings.hotkeys.confirm),
    )


def _rgba_css(c: tuple[int, ...]) -> str:
    return f"rgba({c[0]}, {c[1]}, {c[2]}, {c[3]})"


def _hex_rgba(colour: str, alpha: int) -> Rgba:
    c = colour.lstrip("#")
    return (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16), alpha)


def panel_style(t: Theme, scale: float = 1.0, pulse: float = 0.0) -> str:
    """Stylesheet for a panel label. The border is always the same width (transparent when
    there is nothing to show), so a pulse never changes the window's size."""
    width = max(1, round(2 * scale))
    rest = t.border if t.border is not None else (0, 0, 0, 0)
    level = min(1.0, max(0.0, pulse))
    if level > 0:  # blend from the accent back to the theme's own outline
        accent = _hex_rgba(t.accent, 255)
        if t.border is None:  # nothing to blend with: fade the accent itself
            border = (*accent[:3], round(255 * level))
        else:
            border = tuple(round(r + (a - r) * level) for r, a in zip(rest, accent, strict=True))
    else:
        border = rest
    pad_v, pad_h = round(8 * scale), round(14 * scale)
    return (
        f"background-color: {_rgba_css(t.panel)}; color: {t.text}; "
        f"border: {width}px solid {_rgba_css(border)}; border-radius: {round(10 * scale)}px; "
        f"padding: {pad_v}px {pad_h}px;"
    )


def panel_padding(scale: float = 1.0) -> int:
    """Horizontal padding + border on both sides of a panel's text, in pixels."""
    return 2 * (round(14 * scale) + max(1, round(2 * scale)))


# --------------------------------------------------------------------------- wrapping
def _break_word(word: str, max_width: float, measure: Measure) -> list[str]:
    pieces, cur = [], ""
    for ch in word:
        if cur and measure(cur + ch) > max_width:
            pieces.append(cur)
            cur = ch
        else:
            cur += ch
    pieces.append(cur)
    return pieces


def wrap_text(
    text: str, max_width: float, measure: Measure, first_offset: float = 0.0
) -> list[str]:
    """Greedy word wrap. The first line is ``first_offset`` narrower (room for a "You:" label).
    A word wider than a whole line is broken by characters."""
    lines: list[str] = []
    cur = ""

    def room() -> float:
        return max_width - (first_offset if not lines else 0.0)

    for word in text.split():
        cand = f"{cur} {word}" if cur else word
        if measure(cand) <= room():
            cur = cand
            continue
        if cur:
            lines.append(cur)
            cur = ""
        if measure(word) <= room():
            cur = word
        else:
            *full, cur = _break_word(word, room(), measure)
            for piece in full:
                lines.append(piece)
    if cur:
        lines.append(cur)
    return lines


def ellipsize_end(line: str, max_width: float, measure: Measure) -> str:
    """``line`` + "…" (shortened until it fits): there is more text after it."""
    s = line
    while s and measure(s.rstrip() + ELLIPSIS) > max_width:
        s = s[:-1]
    return s.rstrip() + ELLIPSIS


def fit_head(
    text: str, max_lines: int, max_width: float, measure: Measure, first_offset: float = 0.0
) -> list[str]:
    """The start of ``text`` in at most ``max_lines`` lines; "…" ends the last one if cut."""
    lines = wrap_text(text, max_width, measure, first_offset)
    if len(lines) <= max_lines:
        return lines
    kept = lines[:max_lines]
    width = max_width - (first_offset if max_lines == 1 else 0.0)
    kept[-1] = ellipsize_end(kept[-1], width, measure)
    return kept


def fit_tail(
    text: str, max_lines: int, max_width: float, measure: Measure, first_offset: float = 0.0
) -> list[str]:
    """The newest words of ``text`` in at most ``max_lines`` lines, starting with "…" if cut
    (live captions: the user wants to see what they are saying now)."""
    words = text.split()
    lines = wrap_text(text, max_width, measure, first_offset)
    if len(lines) <= max_lines:
        return lines
    for start in range(1, len(words)):
        lines = wrap_text(ELLIPSIS + " ".join(words[start:]), max_width, measure, first_offset)
        if len(lines) <= max_lines:
            return lines
    # One enormous word: keep its end.
    tail = wrap_text(words[-1], max_width, measure, first_offset)[-max_lines:]
    tail[0] = ELLIPSIS + tail[0][1:]
    return tail


# --------------------------------------------------------------------------- subtitle model
@dataclass(frozen=True)
class SubtitleLine:
    kind: LineKind
    text: str
    label: str = ""  # "You:" / "GRACE:" on the first line of a block, else ""


LABELS: dict[LineKind, str] = {"partial": "You:", "final": "You:", "reply": "GRACE:"}


def _words(page: Sequence[SubtitleLine]) -> int:
    return sum(len(line.text.split()) for line in page)


class SubtitleModel:
    """What the subtitle bar shows and when it changes (see the module docstring)."""

    def __init__(
        self,
        measure: Measure,
        max_width: float,
        *,
        max_lines: int = 2,
        hold_s: float = 4.0,
        fade_s: float = 0.4,
        reading_wps: float = 3.0,
        min_page_s: float = 1.5,
        label_measure: Measure | None = None,
    ) -> None:
        if max_lines < 1:
            raise ValueError("max_lines must be at least 1")
        self.measure = measure
        self.label_measure = label_measure or measure
        self.max_width = max_width
        self.max_lines = max_lines
        self.hold_s = hold_s
        self.fade_s = fade_s
        self.reading_wps = reading_wps
        self.min_page_s = min_page_s
        self.heard: str | None = None
        self.partial = False
        self.reply: str | None = None
        self.pages: list[list[SubtitleLine]] = []
        self.page = 0
        self.visible = False
        self._page_until = 0.0
        self._fade_from: float | None = None

    # ------------------------------------------------------------------ input
    def show_partial(self, text: str, now: float) -> None:
        """Live transcript while the user speaks; show_heard replaces it."""
        self.heard, self.partial, self.reply = text, True, None
        self._relayout(now)

    def show_heard(self, text: str, now: float) -> None:
        self.heard, self.partial, self.reply = text, False, None  # a new subtitle
        self._relayout(now)

    def show_reply(self, text: str, now: float) -> None:
        self.reply = text
        if self.partial:  # a reply ends the utterance: what was heard is no longer "live"
            self.partial = False
        self._relayout(now)

    def set_width(self, max_width: float, now: float) -> None:
        """Screen or font changed: wrap again, keep the timing."""
        if max_width == self.max_width:
            return
        self.max_width = max_width
        if self.visible:
            page = self.page
            self.pages = self._paginate()
            self.page = min(page, len(self.pages) - 1)

    def clear(self) -> None:
        self.heard = self.reply = None
        self.partial = False
        self.pages, self.page = [], 0
        self.visible = False
        self._fade_from = None

    # ------------------------------------------------------------------ layout
    def _offset(self, kind: LineKind) -> float:
        return self.label_measure(LABELS[kind] + " ")

    def _paginate(self) -> list[list[SubtitleLine]]:
        n, width = self.max_lines, self.max_width
        heard: list[SubtitleLine] = []
        if self.heard:
            kind: LineKind = "partial" if self.partial else "final"
            heard_room = n if not self.reply else (1 if n > 1 else 0)
            if heard_room:
                fit = fit_tail if self.partial else fit_head
                texts = fit(self.heard, heard_room, width, self.measure, self._offset(kind))
                heard = [
                    SubtitleLine(kind, t, LABELS[kind] if i == 0 else "")
                    for i, t in enumerate(texts)
                ]
        if not self.reply:
            return [heard] if heard else []
        texts = wrap_text(self.reply, width, self.measure, self._offset("reply"))
        reply = [
            SubtitleLine("reply", t, LABELS["reply"] if i == 0 else "") for i, t in enumerate(texts)
        ]
        first_room = n - len(heard)
        pages = [heard + reply[:first_room]]
        rest = reply[first_room:]
        pages += [rest[i : i + n] for i in range(0, len(rest), n)]
        return pages

    def _page_hold(self, index: int) -> float:
        reading = _words(self.pages[index]) / self.reading_wps if self.reading_wps > 0 else 0.0
        if index == len(self.pages) - 1:
            return max(self.hold_s, reading)
        return max(self.min_page_s, reading)

    def _relayout(self, now: float) -> None:
        self.pages = self._paginate()
        self.page = 0
        self._fade_from = None
        self.visible = bool(self.pages)
        if self.visible:
            self._page_until = now + self._page_hold(0)

    # ------------------------------------------------------------------ output
    def lines(self) -> list[SubtitleLine]:
        if not self.visible or not self.pages:
            return []
        return list(self.pages[self.page])

    @property
    def fading(self) -> bool:
        return self._fade_from is not None

    def opacity(self, now: float) -> float:
        if not self.visible:
            return 0.0
        if self._fade_from is None:
            return 1.0
        if self.fade_s <= 0:
            return 0.0
        p = min(1.0, max(0.0, (now - self._fade_from) / self.fade_s))
        return (1.0 - p) ** 2

    def tick(self, now: float) -> bool:
        """Advance the page / fade. True when what is on screen changed."""
        if not self.visible:
            return False
        if self._fade_from is None:
            if now < self._page_until:
                return False
            if self.page < len(self.pages) - 1:
                self.page += 1
                self._page_until = now + self._page_hold(self.page)
                return True
            self._fade_from = now
            if self.fade_s <= 0:
                self.clear()
            return True
        if now >= self._fade_from + self.fade_s:
            self.clear()
        return True

    def next_wakeup(self, now: float, frame_s: float = 1 / 30) -> float | None:
        """Seconds until ``tick`` has something to do (None = nothing scheduled)."""
        if not self.visible:
            return None
        if self._fade_from is not None:
            return frame_s
        return max(0.0, self._page_until - now)


def subtitle_html(lines: Sequence[SubtitleLine], t: Theme) -> str:
    colours = {"partial": t.partial, "final": t.final, "reply": t.reply}
    out = []
    for line in lines:
        text = html.escape(line.text)
        label = f"<b>{html.escape(line.label)}</b> " if line.label else ""
        body = f"{label}{text}"
        if line.kind == "partial":
            body = f"<i>{body}</i>"
        out.append(f"<span style='color:{colours[line.kind]}'>{body}</span>")
    return "<br>".join(out)


# --------------------------------------------------------------------------- pulse
class Pulse:
    """Wake-word pulse on the status chip: two beats that fade out over ``duration_s``."""

    def __init__(self, duration_s: float = 0.9, beats: int = 2) -> None:
        self.duration_s = duration_s
        self.beats = beats
        self._t0: float | None = None

    def fire(self, now: float) -> None:
        self._t0 = now

    def level(self, now: float) -> float:
        """0..1: how strongly the chip outline glows now."""
        if self._t0 is None:
            return 0.0
        p = (now - self._t0) / self.duration_s
        if p < 0 or p >= 1:
            return 0.0
        return (1 - p) * (0.5 + 0.5 * math.cos(2 * math.pi * self.beats * p))

    def active(self, now: float) -> bool:
        return self._t0 is not None and 0 <= now - self._t0 < self.duration_s


# --------------------------------------------------------------------------- status chip
def provider_label(provider: str) -> str:
    """The chip's provider item: Local when no cloud LLM is answering, else Cloud: <name>."""
    name = (provider or "").strip().lower()
    if name in ("", "offline", "local", "none"):
        return "Local"
    return f"Cloud: {provider}"


def wake_label(s: StateSnapshot) -> str | None:
    """armed = waiting for the wake word; heard = it fired, follow-ups need no wake word;
    off = mic off. None when there is no wake word (voice off, or wakeword.enabled false)."""
    if s.wake_mode not in ("model", "text"):
        return None
    if not s.mic_on:
        return "off"
    return "heard" if s.listening else "armed"


def _flag(label: str, colour: str, value: str) -> str:
    return f"<span style='color:{colour}'>●</span> {label} <b>{html.escape(value)}</b>"


def chip_html(s: StateSnapshot, t: Theme = THEMES["dark"], confirm_hotkey: str = "") -> str:
    parts = [_flag("Mic", t.on if s.mic_on else t.off, "on" if s.mic_on else "off")]
    wake = wake_label(s)
    if wake is not None:
        colour = {"armed": t.on, "heard": t.accent, "off": t.off}[wake]
        parts.append(_flag("Wake", colour, wake))
    gesture = s.gesture if s.gesture_on else "off"
    parts.append(_flag("Gesture:", t.on if s.gesture_on else t.off, gesture))
    extras = []
    if s.ptt_active:
        extras.append("PUSH-TO-TALK")
    if s.listening:
        extras.append("LISTENING")
    if s.mode == "dictation":
        extras.append("DICTATION")
    if extras:
        parts.append(f"<span style='color:{t.accent}'><b>{' · '.join(extras)}</b></span>")
    if s.confirm:
        how = f" {confirm_hotkey}" if confirm_hotkey else ""
        text = html.escape(f"CONFIRM {s.confirm.upper()}?{how}")
        parts.append(f"<span style='color:{t.warn}'><b>{text}</b></span>")
    parts.append(f"<span style='color:{t.off}'>{html.escape(provider_label(s.provider))}</span>")
    return "&nbsp;&nbsp;&nbsp;".join(parts)


# --------------------------------------------------------------------------- history panel
def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + ELLIPSIS


def history_html(
    turns: Sequence[Turn], t: Theme = THEMES["dark"], limit: int = 10, clip: int = 140
) -> str:
    """The last ``limit`` turns, oldest first, each clipped to ``clip`` characters."""
    if not turns:
        return f"<span style='color:{t.off}'>No conversation yet.</span>"
    rows = []
    for turn in list(turns)[-limit:]:
        user = turn.speaker == "user"
        who, colour = ("You", t.final) if user else ("GRACE", t.reply)
        text = html.escape(_clip(turn.text, clip))
        rows.append(f"<span style='color:{colour}'><b>{who}:</b> {text}</span>")
    return "<br>".join(rows)


# --------------------------------------------------------------------------- layout
def _overlaps(a: Rect, b: Rect) -> bool:
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


def _is_bottom(corner: Corner) -> bool:
    return corner.startswith("bottom")


def _is_right(corner: Corner) -> bool:
    return corner.endswith("right")


def chip_origin(area: Rect, size: Size, corner: Corner, margin: int) -> Point:
    ax, ay, aw, ah = area
    w, h = size
    x = ax + aw - w - margin if _is_right(corner) else ax + margin
    y = ay + ah - h - margin if _is_bottom(corner) else ay + margin
    return x, y


def row_origins(
    area: Rect, chip: Rect, sizes: Sequence[Size], corner: Corner, gap: int, margin: int
) -> list[Point]:
    """Buttons in a row from the chip towards the screen centre (left of a right-corner chip,
    right of a left-corner one), aligned with the chip's screen edge, clamped on screen."""
    ax, ay, aw, ah = area
    out: list[Point] = []
    edge = chip[0] if _is_right(corner) else chip[0] + chip[2]
    for w, h in sizes:
        if _is_right(corner):
            x = max(ax, edge - gap - w)
            edge = x
        else:
            x = min(ax + aw - w, edge + gap)
            edge = x + w
        y = ay + ah - h - margin if _is_bottom(corner) else ay + margin
        out.append((x, y))
    return out


def history_origin(area: Rect, chip: Rect, size: Size, corner: Corner, gap: int) -> Point:
    """Stacked on the inner side of the chip (above a bottom chip, below a top one), aligned to
    the chip's outer side, clamped on screen."""
    ax, ay, aw, ah = area
    w, h = size
    x = chip[0] + chip[2] - w if _is_right(corner) else chip[0]
    y = chip[1] - h - gap if _is_bottom(corner) else chip[1] + chip[3] + gap
    # Clamp on screen; if it is bigger than the screen, its top-left corner stays visible.
    x = max(ax, min(x, ax + aw - w))
    y = max(ay, min(y, ay + ah - h))
    return x, y


def subtitle_origin(
    area: Rect, size: Size, position: Edge, margin: int, avoid: Sequence[Rect] = (), gap: int = 8
) -> Point:
    """Centred at the bottom (or top) edge. If that covers the chip, a button or the history
    panel, slide sideways away from them; if there is no room, lift it clear of them."""
    ax, ay, aw, ah = area
    w, h = size
    x = ax + (aw - w) // 2
    y = ay + ah - h - margin if position == "bottom" else ay + margin
    hits = [r for r in avoid if _overlaps((x, y, w, h), r)]
    if not hits:
        return x, y
    left = min(r[0] for r in hits)
    right = max(r[0] + r[2] for r in hits)
    centre = (left + right) / 2
    if centre >= ax + aw / 2:
        x2 = left - gap - w
        fits = x2 >= ax + margin
    else:
        x2 = right + gap
        fits = x2 + w <= ax + aw - margin
    if fits and not any(_overlaps((x2, y, w, h), r) for r in avoid):
        return x2, y
    if position == "bottom":
        y2 = min(r[1] for r in hits) - gap - h
    else:
        y2 = max(r[1] + r[3] for r in hits) + gap
    return x, max(ay, min(y2, ay + ah - h))
