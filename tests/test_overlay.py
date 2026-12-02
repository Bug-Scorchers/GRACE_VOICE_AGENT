"""ui/overlay.py: offscreen pytest-qt smoke tests (windows marker). The pure view-model (wrapping,
paging, fade timers, layout rules, chip text) is tested in test_overlay_view_model.py."""

from __future__ import annotations

import threading

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402

from grace.core.bus import HEARD, PARTIAL, REPLY, WAKE, EventBus, qt_bridge  # noqa: E402
from grace.core.state import AppState  # noqa: E402
from grace.ui.overlay import BUTTON_GAP, BUTTON_SIZE, Overlay  # noqa: E402
from grace.ui.view_model import THEMES, OverlayStyle  # noqa: E402

TOPICS = ("state", HEARD, PARTIAL, REPLY, WAKE)


# --------------------------------------------------------------------------- Qt smoke test
@pytest.fixture
def overlay(qtbot):  # type: ignore[no-untyped-def]
    bus = EventBus()
    state = AppState(bus, provider="offline")
    bridge = qt_bridge(bus, TOPICS)
    shown: list[tuple[frozenset[str], float]] = []
    ov = Overlay(
        bridge,
        state.snapshot(),
        style=OverlayStyle(hold_s=0.2, fade_s=0.1),
        on_toggle_shown=lambda c, ms: shown.append((c, ms)),
    )
    ov.show()
    yield ov, bus, state, shown
    ov.close()
    bus.stop()


@pytest.mark.windows
def test_windows_are_click_through_frameless_on_top_without_taskbar(overlay) -> None:  # type: ignore[no-untyped-def]
    ov, *_ = overlay
    for w in (ov.subtitle, ov.chip, ov.history):
        flags = w.windowFlags()
        for flag in (
            Qt.WindowType.FramelessWindowHint,
            Qt.WindowType.WindowStaysOnTopHint,
            Qt.WindowType.Tool,
            Qt.WindowType.WindowTransparentForInput,
            Qt.WindowType.WindowDoesNotAcceptFocus,
        ):
            assert flags & flag, flag
        assert w.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert w.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        assert w.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    assert ov.chip.isVisible() and not ov.subtitle.isVisible() and not ov.history.isVisible()


@pytest.mark.windows
def test_subtitle_shows_heard_and_reply_then_fades(overlay, qtbot) -> None:  # type: ignore[no-untyped-def]
    ov, bus, *_ = overlay
    bus.publish(HEARD, text="open notepad")
    bus.publish(REPLY, text="Opening notepad.")
    bus.pump()
    assert ov.subtitle.isVisible()
    text = ov.subtitle.label.text()
    assert "<b>You:</b> open notepad" in text and "<b>GRACE:</b> Opening" in text
    qtbot.waitUntil(lambda: not ov.subtitle.isVisible(), timeout=3000)


@pytest.mark.windows
def test_partial_text_is_replaced_by_the_final(overlay) -> None:  # type: ignore[no-untyped-def]
    ov, bus, *_ = overlay
    bus.publish(PARTIAL, text="open note")
    bus.pump()
    assert ov.subtitle.isVisible() and "<i><b>You:</b> open note</i>" in ov.subtitle.label.text()
    bus.publish(HEARD, text="open notepad")
    bus.pump()
    text = ov.subtitle.label.text()
    assert "<b>You:</b> open notepad" in text and "<i>" not in text


@pytest.mark.windows
def test_positions_bottom_centre_and_bottom_right(overlay) -> None:  # type: ignore[no-untyped-def]
    from PySide6.QtGui import QGuiApplication

    ov, bus, *_ = overlay
    bus.publish(REPLY, text="hello")
    bus.pump()
    area = QGuiApplication.primaryScreen().availableGeometry()
    sub, chip = ov.subtitle.geometry(), ov.chip.geometry()
    assert abs(sub.center().x() - area.center().x()) <= 2
    assert sub.bottom() <= area.bottom() and sub.bottom() >= area.bottom() - 100
    assert chip.right() <= area.right() and chip.right() >= area.right() - 60


@pytest.mark.windows
def test_state_changes_update_the_chip_and_report_latency(overlay) -> None:  # type: ignore[no-untyped-def]
    ov, bus, state, shown = overlay
    state.update(cause_t=None, gesture_on=True, gesture="SCROLL")
    bus.pump()
    assert "Gesture: <b>SCROLL</b>" in ov.chip.label.text()
    assert shown == []  # no hotkey caused it: nothing to measure
    import time

    state.update(cause_t=time.monotonic(), mic_on=False)
    bus.pump()
    assert "Mic <b>off</b>" in ov.chip.label.text()
    [(changed, ms)] = shown
    assert changed == {"mic_on"} and 0 <= ms < 200


@pytest.mark.windows
def test_history_panel_toggles(overlay) -> None:  # type: ignore[no-untyped-def]
    ov, bus, state, _ = overlay
    state.add_turn("user", "volume 40")
    state.toggle("history_visible")
    bus.pump()
    assert ov.history.isVisible() and "volume 40" in ov.history.label.text()
    state.toggle("history_visible")
    bus.pump()
    assert not ov.history.isVisible()


@pytest.mark.windows
def test_events_from_worker_threads_arrive_on_the_qt_thread(overlay, qtbot) -> None:  # type: ignore[no-untyped-def]
    ov, bus, state, _ = overlay
    bus.start()
    seen_threads: list[str] = []
    original = ov._apply_state

    def spy(snap):  # type: ignore[no-untyped-def]
        seen_threads.append(threading.current_thread().name)
        original(snap)

    ov._apply_state = spy  # type: ignore[method-assign]
    worker = threading.Thread(target=lambda: state.update(gesture_on=True, gesture="VOLUME"))
    worker.start()
    worker.join()
    qtbot.waitUntil(lambda: "VOLUME" in ov.chip.label.text(), timeout=2000)
    assert seen_threads == [threading.main_thread().name]


@pytest.mark.windows
def test_a_bad_event_does_not_break_the_overlay(overlay) -> None:  # type: ignore[no-untyped-def]
    from grace.core.bus import Event

    ov, bus, *_ = overlay
    ov.on_event(Event("state", {"snapshot": None}))  # logged, not raised
    bus.publish(REPLY, text="still fine")
    bus.pump()
    assert "still fine" in ov.subtitle.label.text()


# --------------------------------------------------------------------------- mic button (A-001)
@pytest.fixture
def with_button(qtbot):  # type: ignore[no-untyped-def]
    bus = EventBus()
    state = AppState(bus)
    bridge = qt_bridge(bus, TOPICS)
    clicks: list[float] = []
    ov = Overlay(bridge, state.snapshot(), on_mic_click=clicks.append, mic_hotkey="ctrl+alt+m")
    ov.show()
    yield ov, bus, state, clicks
    ov.close()


def test_no_button_without_a_click_handler(overlay) -> None:  # type: ignore[no-untyped-def]
    ov, *_ = overlay
    assert ov.mic_button is None


@pytest.mark.windows
def test_button_takes_clicks_but_never_focus(with_button) -> None:  # type: ignore[no-untyped-def]
    ov, *_ = with_button
    btn = ov.mic_button
    flags = btn.windowFlags()
    assert not flags & Qt.WindowType.WindowTransparentForInput  # it must receive clicks
    assert not btn.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    for flag in (
        Qt.WindowType.FramelessWindowHint,
        Qt.WindowType.WindowStaysOnTopHint,
        Qt.WindowType.Tool,
        Qt.WindowType.WindowDoesNotAcceptFocus,
    ):
        assert flags & flag, flag
    assert btn.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    assert btn.focusPolicy() == Qt.FocusPolicy.NoFocus
    assert "ctrl+alt+m" in btn.toolTip()
    # The rest of the overlay stays click-through.
    for w in (ov.subtitle, ov.chip, ov.history):
        assert w.windowFlags() & Qt.WindowType.WindowTransparentForInput


@pytest.mark.windows
def test_click_calls_the_handler_with_the_click_time(with_button, qtbot) -> None:  # type: ignore[no-untyped-def]
    ov, _, _, clicks = with_button
    qtbot.mouseClick(ov.mic_button, Qt.MouseButton.LeftButton)
    assert len(clicks) == 1 and clicks[0] > 0
    qtbot.mouseClick(ov.mic_button, Qt.MouseButton.RightButton)  # only the left button counts
    assert len(clicks) == 1


@pytest.mark.windows
def test_press_then_release_outside_does_not_click(with_button, qtbot) -> None:  # type: ignore[no-untyped-def]
    from PySide6.QtCore import QPoint

    ov, _, _, clicks = with_button
    btn = ov.mic_button
    qtbot.mousePress(btn, Qt.MouseButton.LeftButton)
    qtbot.mouseRelease(btn, Qt.MouseButton.LeftButton, pos=QPoint(-20, -20))
    assert clicks == []


@pytest.mark.windows
def test_a_crashing_click_handler_is_contained(qtbot) -> None:  # type: ignore[no-untyped-def]
    bus = EventBus()
    bridge = qt_bridge(bus, ("state",))

    def boom(t: float) -> None:
        raise RuntimeError("bad")

    ov = Overlay(bridge, AppState(bus).snapshot(), on_mic_click=boom)
    ov.show()
    qtbot.mouseClick(ov.mic_button, Qt.MouseButton.LeftButton)  # logged, not raised
    ov.close()


@pytest.mark.windows
def test_button_mirrors_mic_and_listening_state(with_button) -> None:  # type: ignore[no-untyped-def]
    ov, bus, state, _ = with_button
    btn = ov.mic_button
    assert btn.on and not btn.listening and btn.ring() is None
    state.update(mic_on=False)
    bus.pump()
    assert not btn.on and btn.ring() is None
    state.update(mic_on=True, listening=True)
    bus.pump()
    assert btn.on and btn.ring() is not None
    assert btn.grab().width() > 0  # it paints without error (both looks)
    state.update(mic_on=False)
    bus.pump()
    assert btn.grab().width() > 0


@pytest.mark.windows
def test_button_sits_left_of_the_chip_and_follows_its_width(with_button) -> None:  # type: ignore[no-untyped-def]
    from PySide6.QtGui import QGuiApplication

    ov, bus, state, _ = with_button
    area = QGuiApplication.primaryScreen().availableGeometry()
    btn, chip = ov.mic_button, ov.chip
    assert btn.geometry().right() < chip.geometry().left()
    assert btn.geometry().bottom() <= area.bottom()
    gap = chip.x() - btn.width() - BUTTON_GAP
    assert btn.x() == max(area.x(), gap)
    state.update(gesture_on=True, gesture="BRIGHTNESS", mode="dictation", ptt_active=True)
    bus.pump()  # the chip's text (and so its width and x) changes; the button keeps its place
    assert btn.x() == max(area.x(), chip.x() - btn.width() - BUTTON_GAP)


@pytest.mark.windows
def test_click_to_screen_latency_is_reported(qtbot) -> None:  # type: ignore[no-untyped-def]
    """Click -> Runtime.toggle_mic(t) -> state -> chip repaint: reported through on_toggle_shown."""
    bus = EventBus()
    state = AppState(bus)
    shown: list[float] = []
    bridge = qt_bridge(bus, ("state",))
    ov = Overlay(
        bridge,
        state.snapshot(),
        on_toggle_shown=lambda c, ms: shown.append(ms),
        on_mic_click=lambda t: state.update(cause_t=t, mic_on=not state.mic_on),
    )
    ov.show()
    qtbot.mouseClick(ov.mic_button, Qt.MouseButton.LeftButton)
    bus.pump()
    assert state.mic_on is False and len(shown) == 1 and 0 <= shown[0] < 200
    assert not ov.mic_button.on
    ov.close()


@pytest.mark.windows
def test_status_chip_is_a_single_line(overlay) -> None:  # type: ignore[no-untyped-def]
    """Regression: a word-wrapping QLabel made the chip three lines tall and 139 px wide."""
    ov, bus, state, _ = overlay
    state.update(gesture_on=True, gesture="BRIGHTNESS", mode="dictation", ptt_active=True)
    bus.pump()
    line = ov.chip.label.fontMetrics().height()
    assert _content_height(ov.chip) < line * 1.5, ov.chip.height()
    assert ov.chip.width() > ov.chip.height() * 5


# --------------------------------------------------------------------------- gesture button (A-002)
@pytest.fixture
def with_buttons(qtbot):  # type: ignore[no-untyped-def]
    bus = EventBus()
    state = AppState(bus)
    bridge = qt_bridge(bus, TOPICS)
    mic: list[float] = []
    cam: list[float] = []
    ov = Overlay(
        bridge,
        state.snapshot(),
        on_mic_click=mic.append,
        on_gesture_click=cam.append,
        gesture_hotkey="ctrl+alt+g",
    )
    ov.show()
    yield ov, bus, state, mic, cam
    ov.close()


@pytest.mark.windows
def test_gesture_button_takes_clicks_but_never_focus(with_buttons, qtbot) -> None:  # type: ignore[no-untyped-def]
    ov, _, _, mic, cam = with_buttons
    btn = ov.gesture_button
    assert not btn.windowFlags() & Qt.WindowType.WindowTransparentForInput
    assert btn.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus
    assert btn.focusPolicy() == Qt.FocusPolicy.NoFocus and "ctrl+alt+g" in btn.toolTip()
    qtbot.mouseClick(btn, Qt.MouseButton.LeftButton)
    assert len(cam) == 1 and mic == []  # each button only calls its own handler


@pytest.mark.windows
def test_buttons_line_up_from_the_chip_towards_the_centre(with_buttons) -> None:  # type: ignore[no-untyped-def]
    ov, bus, state, *_ = with_buttons
    mic, cam, chip = ov.mic_button, ov.gesture_button, ov.chip
    assert cam.geometry().right() < mic.geometry().left() < mic.geometry().right()
    assert mic.geometry().right() < chip.geometry().left()
    assert cam.y() == mic.y()
    state.update(gesture_on=True, gesture="SCROLL", ptt_active=True)
    bus.pump()  # the chip's text changes; both buttons keep their places relative to it
    assert mic.x() == max(0, chip.x() - mic.width() - BUTTON_GAP)
    assert cam.x() == max(0, mic.x() - cam.width() - BUTTON_GAP)


@pytest.mark.windows
def test_gesture_button_mirrors_state_and_camera_problems(with_buttons) -> None:  # type: ignore[no-untyped-def]
    ov, bus, state, *_ = with_buttons
    btn = ov.gesture_button
    assert not btn.on and btn.ring() is None  # gestures start off
    state.update(gesture_on=True, gesture="READY")
    bus.pump()
    assert btn.on and btn.ring() is None
    state.update(gesture="NO CAMERA")
    bus.pump()
    assert btn.on and btn.ring() is not None  # on, but the camera is missing / busy
    state.update(gesture_on=False, gesture="OFF")
    bus.pump()
    assert not btn.on and btn.ring() is None
    assert btn.grab().width() > 0  # paints in every look


def test_only_requested_buttons_exist(overlay) -> None:  # type: ignore[no-untyped-def]
    ov, *_ = overlay
    assert ov.mic_button is None and ov.gesture_button is None


# --------------------------------------------------------------------------- S08 polish
def _content_height(window) -> int:  # type: ignore[no-untyped-def]
    """Label height without the stylesheet padding (8 px) and border (2 px), top and bottom."""
    return window.label.height() - 2 * (8 + 2)


def _make(qtbot, style: OverlayStyle, **kw):  # type: ignore[no-untyped-def]
    bus = EventBus()
    state = AppState(bus, wake_mode="model")
    ov = Overlay(qt_bridge(bus, TOPICS), state.snapshot(), style=style, **kw)
    ov.show()
    return ov, bus, state


@pytest.mark.windows
def test_partial_final_and_reply_colours(overlay) -> None:  # type: ignore[no-untyped-def]
    ov, bus, *_ = overlay
    t = THEMES["dark"]
    bus.publish(PARTIAL, text="what is")
    bus.pump()
    assert f"color:{t.partial}" in ov.subtitle.label.text()
    bus.publish(HEARD, text="what is the time")
    bus.publish(REPLY, text="It is ten.")
    bus.pump()
    text = ov.subtitle.label.text()
    assert f"color:{t.final}" in text and f"color:{t.reply}" in text
    assert f"color:{t.partial}" not in text


@pytest.mark.windows
def test_subtitle_is_at_most_two_lines_and_pages_long_replies(overlay) -> None:  # type: ignore[no-untyped-def]
    ov, bus, *_ = overlay
    bus.publish(HEARD, text="tell me everything about the history of paris " * 3)
    bus.publish(REPLY, text="Paris has a long history. " * 30)
    bus.pump()
    assert len(ov.subtitle.lines) == 2 and len(ov.subtitle.model.pages) > 2
    line = ov.subtitle.label.fontMetrics().height()
    assert line * 1.5 < _content_height(ov.subtitle) < line * 2.5, ov.subtitle.height()
    from PySide6.QtGui import QGuiApplication

    area = QGuiApplication.primaryScreen().availableGeometry()
    assert ov.subtitle.width() <= area.width() * 0.62


@pytest.mark.windows
def test_wake_word_pulses_the_chip(overlay, qtbot) -> None:  # type: ignore[no-untyped-def]
    ov, bus, *_ = overlay
    width, height = ov.chip.width(), ov.chip.height()
    bus.publish(WAKE, score=0.9)
    bus.pump()
    assert ov.chip.pulsing and "rgba(255, 209, 102" in ov.chip.label.styleSheet()
    assert (ov.chip.width(), ov.chip.height()) == (width, height)  # the pulse never resizes
    qtbot.waitUntil(lambda: not ov.chip.pulsing, timeout=3000)
    assert "rgba(0, 0, 0, 0)" in ov.chip.label.styleSheet()


@pytest.mark.windows
def test_chip_shows_wake_provider_and_pending_confirmation(qtbot) -> None:  # type: ignore[no-untyped-def]
    ov, bus, state = _make(qtbot, OverlayStyle(confirm_hotkey="Ctrl+Alt+Y"))
    state.update(provider="groq", confirm="shutdown")
    bus.pump()
    text = ov.chip.label.text()
    assert "Wake <b>armed</b>" in text and "Cloud: groq" in text
    assert "CONFIRM SHUTDOWN? Ctrl+Alt+Y" in text
    state.update(confirm="", provider="offline")
    bus.pump()
    assert "CONFIRM" not in ov.chip.label.text() and "Local" in ov.chip.label.text()
    ov.close()


@pytest.mark.windows
def test_high_contrast_theme_and_text_scale(qtbot) -> None:  # type: ignore[no-untyped-def]
    small, *_ = _make(qtbot, OverlayStyle(), on_mic_click=lambda t: None)
    big, bus, _ = _make(
        qtbot,
        OverlayStyle(theme=THEMES["high_contrast"], text_scale=1.5),
        on_mic_click=lambda t: None,
        on_gesture_click=lambda t: None,
    )
    sheet = big.chip.label.styleSheet()
    assert "rgba(0, 0, 0, 255)" in sheet and "rgba(255, 255, 255, 255)" in sheet
    assert big.chip.label.font().pointSizeF() == pytest.approx(15.8)
    assert big.chip.height() > small.chip.height()
    assert big.mic_button.width() == round(BUTTON_SIZE * 1.5)
    assert big.mic_button.ring() is None and big.mic_button.grab().width() > 0  # outline drawn
    bus.publish(REPLY, text="High contrast.")
    bus.pump()
    assert f"color:{THEMES['high_contrast'].reply}" in big.subtitle.label.text()
    small.close()
    big.close()


@pytest.mark.windows
def test_top_left_corner_and_top_subtitle(qtbot) -> None:  # type: ignore[no-untyped-def]
    from PySide6.QtGui import QGuiApplication

    style = OverlayStyle(chip_corner="top_left", subtitle_position="top")
    ov, bus, state = _make(qtbot, style, on_mic_click=lambda t: None)
    area = QGuiApplication.primaryScreen().availableGeometry()
    chip, mic = ov.chip.geometry(), ov.mic_button.geometry()
    assert chip.left() - area.left() <= 30 and chip.top() - area.top() <= 30
    assert mic.left() > chip.right()  # buttons go towards the centre
    state.add_turn("user", "volume 40")
    state.toggle("history_visible")
    bus.publish(REPLY, text="hello")
    bus.pump()
    assert ov.history.geometry().top() > chip.bottom()  # below a top chip
    assert ov.subtitle.geometry().top() - area.top() <= 200
    ov.close()


@pytest.mark.windows
def test_subtitle_never_covers_the_chip_or_buttons(qtbot) -> None:  # type: ignore[no-untyped-def]
    ov, bus, state = _make(
        qtbot, OverlayStyle(), on_mic_click=lambda t: None, on_gesture_click=lambda t: None
    )
    state.update(gesture_on=True, gesture="BRIGHTNESS", ptt_active=True, mode="dictation")
    bus.publish(REPLY, text="A fairly long reply that fills the whole width of the bar. " * 4)
    bus.pump()
    sub = ov.subtitle.geometry()
    for w in (ov.chip, ov.mic_button, ov.gesture_button):
        assert not sub.intersects(w.geometry()), w
    state.add_turn("grace", "x " * 200)
    state.toggle("history_visible")
    bus.pump()
    assert not ov.subtitle.geometry().intersects(ov.history.geometry())
    ov.close()


@pytest.mark.windows
def test_history_shows_the_last_turns_only(qtbot) -> None:  # type: ignore[no-untyped-def]
    ov, bus, state = _make(qtbot, OverlayStyle(), history_turns=3)
    for i in range(6):
        state.add_turn("user", f"turn {i}")
    state.toggle("history_visible")
    bus.pump()
    text = ov.history.label.text()
    assert "turn 2" not in text and "turn 3" in text and "turn 5" in text
    ov.close()
