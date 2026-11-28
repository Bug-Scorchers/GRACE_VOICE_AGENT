"""Scripted overlay walkthrough: every subtitle / chip / history state in about 60 s.

    uv run python scripts/overlay_demo.py                         # settings.yaml look
    uv run python scripts/overlay_demo.py --theme high_contrast --text-scale 1.5
    uv run python scripts/overlay_demo.py --corner top_left --position top
    uv run python scripts/overlay_demo.py --snapshots out/   # also save PNGs of the overlay

No microphone, camera, hotkeys, speech or OS actions: a timeline publishes the same bus events
the real app does (partial / final transcript, replies, wake word, gesture names, toggles, a
pending confirmation, the history panel). Use it to check the look on a given screen, or to
rehearse the M7 screen capture before recording the real thing with ``python -m grace``.

``--snapshots DIR`` renders only GRACE's own windows onto a grey canvas the size of the screen
(nothing else on the desktop is captured) at each step.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from grace.config import ConfigError, load_settings  # noqa: E402
from grace.core.bus import HEARD, PARTIAL, REPLY, STATE, WAKE, EventBus  # noqa: E402
from grace.core.state import AppState  # noqa: E402

Step = tuple[float, str, Callable[[], object]]


def timeline(bus: EventBus, state: AppState) -> list[Step]:
    def heard(text: str) -> Callable[[], None]:
        def run() -> None:
            state.add_turn("user", text)
            bus.publish(HEARD, text=text)

        return run

    def reply(text: str) -> Callable[[], None]:
        def run() -> None:
            state.add_turn("grace", text)
            bus.publish(REPLY, text=text)

        return run

    def partial(text: str) -> Callable[[], None]:
        return lambda: bus.publish(PARTIAL, text=text)

    def update(**kw: object) -> Callable[[], None]:
        return lambda: state.update(cause_t=time.monotonic(), **kw)

    long_answer = (
        "Paris is the capital of France and its largest city, with about two million people "
        "in the city itself and over twelve million in the wider region. It sits on the Seine, "
        "is known for the Louvre and the Eiffel Tower, and has been a centre of art, science "
        "and government for centuries."
    )
    return [
        (0.0, "idle: wake word armed", lambda: None),
        (2.0, "wake word fires (pulse)", lambda: bus.publish(WAKE, score=0.91)),
        (2.1, "listening", update(listening=True)),
        (2.6, "partial", partial("open")),
        (3.0, "partial", partial("open note")),
        (3.4, "partial", partial("open notepad")),
        (3.8, "final", heard("open notepad")),
        (4.1, "reply", reply("Opening Notepad.")),
        (6.5, "provider in use", update(provider="groq")),
        (6.6, "question", heard("what is the capital of france and tell me about it")),
        (7.4, "long reply, paged", reply(long_answer)),
        (19.0, "gestures on", update(gesture_on=True, gesture="READY", listening=False)),
        (20.0, "gesture", update(gesture="MOVE")),
        (22.0, "gesture", update(gesture="CLICK")),
        (23.0, "gesture", update(gesture="SCROLL")),
        (25.0, "gesture", update(gesture="VOLUME")),
        (27.0, "gesture", update(gesture="BRIGHTNESS")),
        (29.0, "push-to-talk", update(ptt_active=True, listening=True)),
        (29.5, "partial", partial("shut down the")),
        (30.2, "final", heard("shut down the computer")),
        (30.3, "release", update(ptt_active=False, listening=False)),
        (30.5, "confirmation pending", update(confirm="shutdown")),
        (30.6, "prompt", reply("Confirm shutdown? Say yes or press Ctrl+Alt+Y.")),
        (34.0, "cancelled", update(confirm="")),
        (34.1, "reply", reply("Cancelled shutdown.")),
        (36.0, "history panel", lambda: state.toggle("history_visible")),
        (41.0, "history hidden", lambda: state.toggle("history_visible")),
        (42.0, "dictation", update(mode="dictation", listening=True)),
        (42.5, "partial", partial("dear team the demo is")),
        (43.5, "partial", partial("dear team the demo is ready for friday")),
        (45.0, "dictation off", update(mode="command", listening=False)),
        (46.0, "camera missing", update(gesture="NO CAMERA")),
        (48.0, "gestures off", update(gesture_on=False, gesture="OFF")),
        (49.0, "provider local", update(provider="offline")),
        (50.0, "mic off", update(mic_on=False)),
        (50.1, "reply", reply("Stopped. Mic and gestures are off.")),
        (54.0, "mic on", update(mic_on=True)),
        (60.0, "end", lambda: None),
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--theme", choices=["dark", "high_contrast"])
    parser.add_argument("--text-scale", type=float)
    parser.add_argument(
        "--corner", choices=["bottom_right", "bottom_left", "top_right", "top_left"]
    )
    parser.add_argument("--position", choices=["bottom", "top"])
    parser.add_argument("--lines", type=int)
    parser.add_argument("--speed", type=float, default=1.0, help="2 = twice as fast")
    parser.add_argument("--snapshots", type=Path, help="save a PNG of the overlay at each step")
    args = parser.parse_args(argv)

    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    ui = settings.ui.model_copy(
        update={
            k: v
            for k, v in {
                "theme": args.theme,
                "text_scale": args.text_scale,
                "chip_corner": args.corner,
                "subtitle_position": args.position,
                "subtitle_lines": args.lines,
            }.items()
            if v is not None
        }
    )
    settings = settings.model_copy(update={"ui": ui})

    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter

    from grace.core.bus import qt_bridge
    from grace.ui.overlay import Overlay, create_app
    from grace.ui.view_model import style_from_settings

    app = create_app([sys.argv[0]])
    bus = EventBus()
    state = AppState(bus, wake_mode="model", provider="offline")
    bridge = qt_bridge(bus, (STATE, HEARD, PARTIAL, REPLY, WAKE))
    overlay = Overlay(
        bridge,
        state.snapshot(),
        style=style_from_settings(settings),
        history_turns=settings.runtime.history_turns,
        on_mic_click=lambda t: state.update(cause_t=t, mic_on=not state.mic_on),
        mic_hotkey=settings.hotkeys.mic_toggle,
        on_gesture_click=lambda t: state.update(cause_t=t, gesture_on=not state.gesture_on),
        gesture_hotkey=settings.hotkeys.gesture_toggle,
    )
    overlay.show()
    bus.start()

    if args.snapshots:
        args.snapshots.mkdir(parents=True, exist_ok=True)

    def snapshot(index: int, label: str) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None or args.snapshots is None:
            return
        g = screen.geometry()
        canvas = QImage(g.width(), g.height(), QImage.Format.Format_ARGB32)
        canvas.fill(QColor(110, 118, 126))
        p = QPainter(canvas)
        for w in overlay._windows():
            if w.isVisible():
                p.setOpacity(w.windowOpacity())
                p.drawPixmap(w.x() - g.x(), w.y() - g.y(), w.grab())
        p.end()
        name = f"{index:02d}-{label.replace(' ', '_').replace(':', '')}.png"
        canvas.save(str(args.snapshots / name))

    steps = timeline(bus, state)
    for i, (at, label, action) in enumerate(steps):

        def fire(i: int = i, label: str = label, action: Callable[[], object] = action) -> None:
            print(f"{steps[i][0]:5.1f} s  {label}")
            action()
            # Let the bus thread and Qt deliver the event before taking the picture.
            QTimer.singleShot(250, lambda: snapshot(i, label))

        QTimer.singleShot(int(at * 1000 / args.speed), fire)
    QTimer.singleShot(int((steps[-1][0] + 1) * 1000 / args.speed), app.quit)
    app.exec()
    overlay.close()
    bus.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
