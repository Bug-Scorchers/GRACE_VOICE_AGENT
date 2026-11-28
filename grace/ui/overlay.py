"""Overlay: transparent, click-through, always-on-top windows on the primary screen.

    app = create_app()                                  # before anything imports pyautogui
    overlay = Overlay(bridge, state.snapshot(), style=OverlayStyle(...), on_toggle_shown=...)
    overlay.show()

Small top-level windows, each frameless, translucent, always on top, without a taskbar entry
(Qt.Tool) and never activated or focused. Three are also transparent for mouse and keyboard input
(WindowTransparentForInput sets WS_EX_TRANSPARENT on Windows, so clicks reach the app below):

- subtitle bar, bottom-centre (or top): the live partial transcript (grey italics), what GRACE
  heard (white) and what it replied (accent); at most ``ui.subtitle_lines`` lines, long replies
  paged; fades out ``runtime.subtitle_fade_s`` after the last page;
- status chip, in a corner (bottom-right by default): mic, wake word (armed / heard / off),
  gestures and the current gesture name, push-to-talk / listening / dictation flags, a pending
  confirmation, and the provider (Local or Cloud: <name>). Its outline pulses when the wake word
  fires;
- history panel (Ctrl+Alt+H), on the inner side of the chip: the last dialogue turns.

The mic and gesture buttons (docs/additions.md A-001, A-002), in a row from the chip towards the
screen centre, are the only windows that take mouse clicks. They still never take keyboard focus,
so clicking one does not change which application is in front. More controls subclass
``FloatingButton`` and are added to ``Overlay._buttons()``.

What is shown, where and when is decided by the pure ``grace.ui.view_model`` (tested without Qt);
this module only renders it. All widget code runs on the Qt main thread: events arrive through
the bus bridge signal (``grace.core.bus.qt_bridge``), which Qt queues onto this thread. Qt 6
makes the process per-monitor DPI aware; sizes are in points / device-independent pixels, so
text scales with the display, and again with ``ui.text_scale``. Positions use the primary
screen's available geometry (above the taskbar) and follow it when the resolution or scaling
changes.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QTimer, Slot
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QGuiApplication, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

from grace.core.bus import HEARD, PARTIAL, REPLY, STATE, WAKE, Event
from grace.core.state import StateSnapshot
from grace.ui.view_model import (
    OverlayStyle,
    Pulse,
    Rect,
    SubtitleLine,
    SubtitleModel,
    chip_html,
    chip_origin,
    history_html,
    history_origin,
    panel_padding,
    panel_style,
    row_origins,
    subtitle_html,
    subtitle_origin,
)

log = logging.getLogger(__name__)

MARGIN = 24  # px from the screen edges
GAP = 8  # between stacked panels
SUBTITLE_WIDTH = 0.6  # of the screen width
HISTORY_WIDTH = 0.32
FRAME_MS = 33  # fade / pulse animation frame
FONT_FAMILY = "Segoe UI"
SHOWN_CHANGES = frozenset({"mic_on", "gesture_on", "ptt_active", "history_visible"})


def _font(pt: float, bold: bool = False) -> QFont:
    font = QFont(FONT_FAMILY)
    font.setPointSizeF(pt)
    font.setBold(bold)
    return font


def _area() -> Rect | None:
    screen = QGuiApplication.primaryScreen()
    if screen is None:
        return None
    g = screen.availableGeometry()
    return g.x(), g.y(), g.width(), g.height()


def _rect(w: QWidget) -> Rect:
    return w.x(), w.y(), w.width(), w.height()


# --------------------------------------------------------------------------- windows
OVERLAY_FLAGS = (
    Qt.WindowType.FramelessWindowHint
    | Qt.WindowType.WindowStaysOnTopHint
    | Qt.WindowType.Tool  # no taskbar entry, no Alt+Tab
    | Qt.WindowType.WindowTransparentForInput  # click-through (WS_EX_TRANSPARENT)
    | Qt.WindowType.WindowDoesNotAcceptFocus  # never steals focus (WS_EX_NOACTIVATE)
    | Qt.WindowType.NoDropShadowWindowHint
)


class OverlayWindow(QWidget):
    """A click-through panel holding one rich-text label."""

    def __init__(self, style: OverlayStyle, font_pt: float, wrap: bool = False) -> None:
        super().__init__(None, OVERLAY_FLAGS)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.overlay_style = style
        self.label = QLabel(self)
        self.label.setTextFormat(Qt.TextFormat.RichText)
        self.label.setWordWrap(wrap)  # a wrapping QLabel picks a narrow width: chip stays 1 line
        self.label.setFont(_font(font_pt))
        self.restyle()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.label)

    def restyle(self, pulse: float = 0.0) -> None:
        s = self.overlay_style
        self.label.setStyleSheet(panel_style(s.theme, s.text_scale, pulse))

    def set_html(self, text: str, max_width: int | None = None) -> None:
        if max_width is not None:
            self.label.setMaximumWidth(max_width)
        self.label.setText(text)
        self.label.adjustSize()
        self.adjustSize()


class SubtitleBar(OverlayWindow):
    """Renders a ``SubtitleModel``; a single-shot timer wakes it for the next page or fade frame.
    ``on_resize`` tells the overlay to place the windows again."""

    def __init__(
        self,
        style: OverlayStyle,
        *,
        clock: Callable[[], float] = time.monotonic,
        on_resize: Callable[[], None] = lambda: None,
    ) -> None:
        super().__init__(style, style.subtitle_pt)
        self._clock = clock
        self._on_resize = on_resize
        metrics = QFontMetricsF(self.label.font())
        bold = QFontMetricsF(_font(style.subtitle_pt, bold=True))
        self.model = SubtitleModel(
            metrics.horizontalAdvance,
            self._text_width(),
            max_lines=style.subtitle_lines,
            hold_s=style.hold_s,
            fade_s=style.fade_s,
            reading_wps=style.reading_wps,
            label_measure=bold.horizontalAdvance,
        )
        self._shown: list[SubtitleLine] | None = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._tick)

    def _text_width(self) -> float:
        area = _area()
        width = area[2] if area else 1500
        # A little slack: the bold "GRACE:" label and rich-text spacing are a few px wider.
        return width * SUBTITLE_WIDTH - panel_padding(self.overlay_style.text_scale) - 8

    # -- input --------------------------------------------------------------------------------
    def show_partial(self, text: str) -> None:
        self.model.show_partial(text, self._clock())
        self._render()

    def show_heard(self, text: str) -> None:
        self.model.show_heard(text, self._clock())
        self._render()

    def show_reply(self, text: str) -> None:
        self.model.show_reply(text, self._clock())
        self._render()

    def rewidth(self) -> None:
        """The screen changed: wrap the text to the new width."""
        self.model.set_width(self._text_width(), self._clock())
        self._shown = None
        self._render()

    # -- output -------------------------------------------------------------------------------
    def _tick(self) -> None:
        self.model.tick(self._clock())
        self._render()

    def _render(self) -> None:
        now = self._clock()
        if not self.model.visible:
            self._timer.stop()
            self._shown = None
            if self.isVisible():
                self.hide()
            return
        lines = self.model.lines()
        if lines != self._shown:
            self._shown = lines
            self.set_html(subtitle_html(lines, self.overlay_style.theme))
            self._on_resize()
        self.setWindowOpacity(self.model.opacity(now))
        if not self.isVisible():
            self.show()
            self.raise_()
        wait = self.model.next_wakeup(now, FRAME_MS / 1000)
        if wait is None:
            self._timer.stop()
        else:
            self._timer.start(max(1, round(wait * 1000)))

    @property
    def lines(self) -> list[SubtitleLine]:
        return self.model.lines()

    @property
    def fading(self) -> bool:
        return self.model.fading


class StatusChip(OverlayWindow):
    def __init__(self, style: OverlayStyle, *, clock: Callable[[], float] = time.monotonic):
        super().__init__(style, style.chip_pt)
        self._clock = clock
        self.pulse = Pulse()
        self._timer = QTimer(self)
        self._timer.setInterval(FRAME_MS)
        self._timer.timeout.connect(self._pulse_frame)

    def fire_pulse(self) -> None:
        """The wake word fired: the outline glows twice and fades (size never changes)."""
        self.pulse.fire(self._clock())
        self._timer.start()
        self._pulse_frame()

    def _pulse_frame(self) -> None:
        now = self._clock()
        if not self.pulse.active(now):
            self._timer.stop()
            self.restyle(0.0)
            return
        self.restyle(self.pulse.level(now))

    @property
    def pulsing(self) -> bool:
        return self._timer.isActive()


class HistoryPanel(OverlayWindow):
    def __init__(self, style: OverlayStyle) -> None:
        super().__init__(style, style.history_pt, wrap=True)

    def max_width(self) -> int:
        area = _area()
        return int((area[2] if area else 1500) * HISTORY_WIDTH)


# --------------------------------------------------------------------------- clickable controls
BUTTON_SIZE = 48  # before ui.text_scale
BUTTON_GAP = 10  # between the buttons and the chip
# Same as OVERLAY_FLAGS minus WindowTransparentForInput: it must receive clicks, but it must still
# never take focus or activation (WS_EX_NOACTIVATE), so the app in front stays in front.
CONTROL_FLAGS = (
    Qt.WindowType.FramelessWindowHint
    | Qt.WindowType.WindowStaysOnTopHint
    | Qt.WindowType.Tool
    | Qt.WindowType.WindowDoesNotAcceptFocus
    | Qt.WindowType.NoDropShadowWindowHint
)


def _qcolor(c: tuple[int, int, int, int] | str) -> QColor:
    if isinstance(c, str):
        return QColor(c)
    return QColor(*c)


class FloatingButton(QWidget):
    """Round, always-on-top, non-focusable button. A click (press and release inside) calls
    ``on_click()`` on the Qt thread; the callback must return quickly. Subclasses draw the glyph
    in a BUTTON_SIZE box; the painter is scaled by ``ui.text_scale``."""

    def __init__(
        self, on_click: Callable[[], None], tooltip: str = "", style: OverlayStyle | None = None
    ) -> None:
        super().__init__(None, CONTROL_FLAGS)
        self.overlay_style = style or OverlayStyle()
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        side = round(BUTTON_SIZE * self.overlay_style.text_scale)
        self.setFixedSize(side, side)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(tooltip)
        self._on_click = on_click
        self._down = False
        self._hover = False

    # -- look (subclasses) --------------------------------------------------------------------
    def fill(self) -> QColor:
        return _qcolor(self.overlay_style.theme.button_off)

    def ring(self) -> QColor | None:
        return None

    def draw_glyph(self, p: QPainter, box: QRectF) -> None:  # overridden
        pass

    def _glyph_colour(self, on: bool) -> QColor:
        t = self.overlay_style.theme
        return _qcolor(t.glyph_on if on else t.glyph_off)

    def _draw_slash(self, p: QPainter, c: QPointF, half: float) -> None:
        pen = QPen(_qcolor(self.overlay_style.theme.slash), 3)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawLine(QPointF(c.x() - half, c.y() + 12), QPointF(c.x() + half, c.y() - 12))

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.scale(self.width() / BUTTON_SIZE, self.height() / BUTTON_SIZE)
        box = QRectF(0, 0, BUTTON_SIZE, BUTTON_SIZE).adjusted(3, 3, -3, -3)
        colour = self.fill()
        if self._down:
            colour = colour.darker(130)
        elif self._hover:
            colour = colour.lighter(115)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(colour)
        p.drawEllipse(box)
        ring = self.ring()
        outline = self.overlay_style.theme.button_outline
        if ring is None and outline is not None:
            ring = _qcolor(outline)
        if ring is not None:
            p.setPen(QPen(ring, 3))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(box.adjusted(1.5, 1.5, -1.5, -1.5))
        self.draw_glyph(p, box)

    # -- input --------------------------------------------------------------------------------
    def enterEvent(self, _event: Any) -> None:
        self._hover = True
        self.update()

    def leaveEvent(self, _event: Any) -> None:
        self._hover = False
        self.update()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._down = True
            self.update()
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        was_down, self._down = self._down, False
        self.update()
        if was_down and event.button() == Qt.MouseButton.LeftButton:
            if self.rect().contains(event.position().toPoint()):
                try:
                    self._on_click()
                except Exception:  # noqa: BLE001 - a broken handler must not take the app down
                    log.exception("button click handler failed")
        event.accept()


class MicButton(FloatingButton):
    """Microphone on / off. Green with a mic when listening is on, dark with a red slash when off;
    an amber ring while a command is being captured."""

    def __init__(
        self, on_click: Callable[[], None], hotkey: str = "", style: OverlayStyle | None = None
    ) -> None:
        tip = "Microphone on/off" + (f" ({hotkey})" if hotkey else "")
        super().__init__(on_click, tip, style)
        self.on = True
        self.listening = False

    def set_state(self, on: bool, listening: bool) -> None:
        if (on, listening) != (self.on, self.listening):
            self.on, self.listening = on, listening
            self.update()

    def fill(self) -> QColor:
        t = self.overlay_style.theme
        return _qcolor(t.button_on if self.on else t.button_off)

    def ring(self) -> QColor | None:
        return _qcolor(self.overlay_style.theme.accent) if self.on and self.listening else None

    def draw_glyph(self, p: QPainter, box: QRectF) -> None:
        c = box.center()
        colour = self._glyph_colour(self.on)
        pen = QPen(colour, 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.setBrush(colour)
        p.drawRoundedRect(QRectF(c.x() - 5, c.y() - 13, 10, 17), 5, 5)  # capsule
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawArc(QRectF(c.x() - 9, c.y() - 8, 18, 16), 180 * 16, 180 * 16)  # cradle
        p.drawLine(QPointF(c.x(), c.y() + 8), QPointF(c.x(), c.y() + 13))  # stem
        p.drawLine(QPointF(c.x() - 5, c.y() + 13), QPointF(c.x() + 5, c.y() + 13))  # base
        if not self.on:
            self._draw_slash(p, c, 11)


class GestureButton(FloatingButton):
    """Gesture control (camera) on / off. Green with a camera when on, dark with a red slash when
    off; a red ring when gestures are on but the camera is missing or busy (state "NO CAMERA")."""

    def __init__(
        self, on_click: Callable[[], None], hotkey: str = "", style: OverlayStyle | None = None
    ) -> None:
        tip = "Gesture control (camera) on/off" + (f" ({hotkey})" if hotkey else "")
        super().__init__(on_click, tip, style)
        self.on = False
        self.no_camera = False

    def set_state(self, on: bool, gesture: str) -> None:
        no_camera = on and gesture == "NO CAMERA"
        if (on, no_camera) != (self.on, self.no_camera):
            self.on, self.no_camera = on, no_camera
            self.update()

    def fill(self) -> QColor:
        t = self.overlay_style.theme
        return _qcolor(t.button_on if self.on else t.button_off)

    def ring(self) -> QColor | None:
        return _qcolor(self.overlay_style.theme.warn) if self.no_camera else None

    def draw_glyph(self, p: QPainter, box: QRectF) -> None:
        c = box.center()
        p.setPen(
            QPen(self._glyph_colour(self.on), 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        )
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(QRectF(c.x() - 12, c.y() - 7, 24, 17), 4, 4)  # camera body
        p.drawRect(QRectF(c.x() - 5, c.y() - 11, 10, 4))  # viewfinder bump
        p.drawEllipse(c + QPointF(0, 1.5), 4.5, 4.5)  # lens
        if not self.on:
            self._draw_slash(p, c, 13)


# --------------------------------------------------------------------------- controller
class Overlay(QObject):
    def __init__(
        self,
        bridge: Any,
        initial: StateSnapshot,
        *,
        style: OverlayStyle | None = None,
        on_toggle_shown: Callable[[frozenset[str], float], None] | None = None,
        on_mic_click: Callable[[float], None] | None = None,
        mic_hotkey: str = "",
        on_gesture_click: Callable[[float], None] | None = None,
        gesture_hotkey: str = "",
        history_turns: int = 10,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``on_mic_click(t)`` / ``on_gesture_click(t)`` get the monotonic time of the click;
        None = no such button. Buttons line up from the chip towards the screen centre: mic,
        then gesture."""
        super().__init__()
        self.style = style or OverlayStyle()
        self.subtitle = SubtitleBar(self.style, clock=clock, on_resize=self._layout)
        self.chip = StatusChip(self.style, clock=clock)
        self.history = HistoryPanel(self.style)
        self.history_turns = history_turns
        self.mic_button: MicButton | None = None
        if on_mic_click is not None:
            self.mic_button = MicButton(lambda: on_mic_click(clock()), mic_hotkey, self.style)
        self.gesture_button: GestureButton | None = None
        if on_gesture_click is not None:
            self.gesture_button = GestureButton(
                lambda: on_gesture_click(clock()), gesture_hotkey, self.style
            )
        self._on_toggle_shown = on_toggle_shown
        self._clock = clock
        self.snapshot = initial
        self._bridge = bridge  # keep it alive: a collected bridge unsubscribes from the bus
        bridge.event.connect(self.on_event)
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            screen.availableGeometryChanged.connect(self._screen_changed)

    def _buttons(self) -> list[FloatingButton]:
        return [b for b in (self.mic_button, self.gesture_button) if b is not None]

    def _windows(self) -> list[QWidget]:
        return [self.subtitle, self.chip, self.history, *self._buttons()]

    def show(self) -> None:
        self._apply_state(self.snapshot)
        self.chip.show()
        for button in self._buttons():
            button.show()

    def close(self) -> None:
        for w in self._windows():
            w.close()

    @Slot(object)
    def on_event(self, event: Event) -> None:
        try:
            if event.topic == STATE:
                self._on_state(event)
            elif event.topic == PARTIAL:
                self.subtitle.show_partial(event.data.get("text", ""))
            elif event.topic == HEARD:
                self.subtitle.show_heard(event.data.get("text", ""))
            elif event.topic == REPLY:
                self.subtitle.show_reply(event.data.get("text", ""))
            elif event.topic == WAKE:
                self.chip.fire_pulse()
        except Exception:  # noqa: BLE001 - a UI glitch must never take the app down
            log.exception("overlay: event %s failed", event.topic)

    def _on_state(self, event: Event) -> None:
        snap: StateSnapshot = event.data["snapshot"]
        self.snapshot = snap
        self._apply_state(snap)
        changed: frozenset[str] = event.data.get("changed", frozenset())
        cause_t = event.data.get("cause_t")
        if cause_t is not None and changed & SHOWN_CHANGES:
            self.chip.repaint()  # paint now, so the measurement includes reaching the screen
            for button in self._buttons():
                button.repaint()
            latency_ms = (self._clock() - cause_t) * 1000
            if self._on_toggle_shown is not None:
                self._on_toggle_shown(changed, latency_ms)

    def _apply_state(self, snap: StateSnapshot) -> None:
        theme = self.style.theme
        self.chip.set_html(chip_html(snap, theme, self.style.confirm_hotkey))
        if self.mic_button is not None:
            self.mic_button.set_state(snap.mic_on, snap.listening)
        if self.gesture_button is not None:
            self.gesture_button.set_state(snap.gesture_on, snap.gesture)
        if snap.history_visible:
            html = history_html(snap.turns, theme, limit=self.history_turns)
            self.history.set_html(html, self.history.max_width())
            self.history.show()  # placed below, before Qt paints it
        else:
            self.history.hide()
        self._layout()

    def _layout(self) -> None:
        """Place every window from the primary screen's available area (pure rules in
        grace.ui.view_model)."""
        area = _area()
        if area is None:
            return
        s = self.style
        self.chip.move(
            *chip_origin(area, (self.chip.width(), self.chip.height()), s.chip_corner, MARGIN)
        )
        chip = _rect(self.chip)
        buttons = self._buttons()
        sizes = [(b.width(), b.height()) for b in buttons]
        for button, origin in zip(
            buttons, row_origins(area, chip, sizes, s.chip_corner, BUTTON_GAP, MARGIN), strict=True
        ):
            button.move(*origin)
        avoid = [chip, *(_rect(b) for b in buttons)]
        if self.history.isVisible():  # the subtitle avoids it only while it is shown
            size = (self.history.width(), self.history.height())
            self.history.move(*history_origin(area, chip, size, s.chip_corner, GAP))
            avoid.append(_rect(self.history))
        size = (self.subtitle.width(), self.subtitle.height())
        self.subtitle.move(*subtitle_origin(area, size, s.subtitle_position, MARGIN, avoid, GAP))

    def _screen_changed(self, *_: Any) -> None:
        self.subtitle.rewidth()
        self._apply_state(self.snapshot)


def create_app(argv: list[str] | None = None) -> QApplication:
    """The QApplication. Create it before pyautogui is imported: Qt then sets per-monitor DPI
    awareness (v2) and pyautogui's later SetProcessDPIAware is a harmless no-op."""
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(argv or ["grace"])
    app.setQuitOnLastWindowClosed(False)  # overlay windows hide and show; the app stays
    app.setApplicationName("GRACE")
    return app
