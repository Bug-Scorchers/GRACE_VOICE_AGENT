"""S10 / M9: interaction metrics, Ctrl+Alt+X, demo mode settings and warm-up, scripts/report.py
and scripts/demo_check.py (the pure parts). No hardware."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import demo_check  # noqa: E402
import report  # noqa: E402

from grace import legacy_voice  # noqa: E402
from grace.actions import create_fake_registry  # noqa: E402
from grace.actions.executor import ActionExecutor  # noqa: E402
from grace.actions.registry import ActionResult  # noqa: E402
from grace.config import CURSOR_PRESETS, GestureSettings, Settings, apply_demo  # noqa: E402
from grace.core.bus import EventBus  # noqa: E402
from grace.core.state import AppState  # noqa: E402
from grace.doctor import FAIL, NOT_CONFIGURED, PASS, WARN  # noqa: E402
from grace.input.stt import SttRouter  # noqa: E402
from grace.input.stt.fake import FakeStt  # noqa: E402
from grace.intent.router import RouteResult  # noqa: E402
from grace.intent.types import Intent  # noqa: E402
from grace.metrics.log import (  # noqa: E402
    InteractionLog,
    MetricsLog,
    VoiceOutcome,
    machine_info,
)
from grace.runtime import Runtime  # noqa: E402


# --------------------------------------------------------------------------- helpers
class Clock:
    def __init__(self, t: float = 100.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class Rows:
    """A Metrics that keeps rows in memory, shaped like MetricsLog's."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def write(self, kind: str, **fields: Any) -> None:
        self.rows.append({"kind": kind, **fields})

    def close(self) -> None:
        pass

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [r for r in self.rows if r["kind"] == kind]


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def rows() -> Rows:
    return Rows()


@pytest.fixture
def ilog(rows: Rows, clock: Clock) -> InteractionLog:
    return InteractionLog(rows, clock=clock, wall=lambda: 1_800_000_000.0, settle_s=1.0)


def outcome(**kw: Any) -> VoiceOutcome:
    base: dict[str, Any] = {
        "text": "open notepad",
        "mode": "command",
        "route": "grammar",
        "intents": ("apps.open",),
        "ok": True,
        "intent_s": 0.002,
        "action_s": 0.05,
    }
    base.update(kw)
    return VoiceOutcome(**base)


# --------------------------------------------------------------------------- voice rows
def test_voice_row_joins_the_stt_stage_and_the_outcome(ilog, rows, clock) -> None:
    ilog.voice_heard(7, vad_s=0.5, stt_s=0.12, engine="moonshine", eos_t=100.0)
    clock.t = 100.3
    ilog.voice_start(7)
    ilog.voice_done(outcome())
    [row] = rows.of("interaction")
    assert row["modality"] == "voice" and row["raw"] == "open notepad"
    assert row["intent"] == "apps.open" and row["route"] == "grammar"
    assert row["engine"] == "moonshine" and row["ok"] is True
    assert (row["vad_ms"], row["stt_ms"], row["intent_ms"], row["action_ms"]) == (
        500.0,
        120.0,
        2.0,
        50.0,
    )
    assert row["total_ms"] == pytest.approx(800.0)  # 500 ms of silence + 300 ms after the end


def test_push_to_talk_has_no_vad_stage(ilog, rows, clock) -> None:
    ilog.voice_heard(1, vad_s=None, stt_s=0.4, engine="groq", eos_t=100.0)
    clock.t = 101.0
    ilog.voice_start(1)
    ilog.voice_done(outcome())
    [row] = rows.of("interaction")
    assert row["vad_ms"] is None and row["total_ms"] == pytest.approx(1000.0)


def test_a_command_without_an_stt_stage_still_logs(ilog, rows) -> None:
    ilog.voice_done(outcome(route="router", provider="groq", intents=("app.answer",)))
    [row] = rows.of("interaction")
    assert row["engine"] is None and row["total_ms"] is None and row["provider"] == "groq"


@pytest.mark.parametrize(
    ("kw", "keep", "why"),
    [
        (
            {"mode": "dictation", "route": "dictation", "intents": ("input.type",)},
            True,
            "dictation",
        ),
        ({"intents": ("input.type",)}, True, "typed text"),
        ({}, False, "metrics_text off"),
    ],
)
def test_private_text_is_never_logged(rows, clock, kw, keep, why) -> None:
    ilog = InteractionLog(rows, clock=clock, keep_text=keep)
    ilog.voice_done(outcome(text="my secret words", **kw))
    [row] = rows.of("interaction")
    assert row["raw"] is None and row["raw_withheld"] == why
    assert "secret" not in json.dumps(rows.rows)


def test_metrics_log_redacts_keys_in_raw_text(tmp_path: Path) -> None:
    key = "gsk_" + "a" * 40
    metrics = MetricsLog(tmp_path / "m.jsonl", secrets=[key])
    InteractionLog(metrics).voice_done(outcome(text=f"type {key}", intents=("apps.open",)))
    metrics.close()
    assert key not in (tmp_path / "m.jsonl").read_text(encoding="utf-8")


# --------------------------------------------------------------------------- gesture rows
def test_a_gesture_row_is_written_once_its_results_settle(ilog, rows, clock) -> None:
    ilog.gesture_changed("SCROLL")
    clock.t = 100.2
    ilog.gesture_result("input.scroll", True, submitted=100.1)
    ilog.gesture_result("input.scroll", True, submitted=100.15)
    clock.t = 100.5
    ilog.gesture_changed("READY")
    assert rows.of("interaction") == []  # a late result could still arrive
    clock.t = 101.6
    ilog.flush()
    [row] = rows.of("interaction")
    assert row["modality"] == "gesture" and row["gesture"] == "SCROLL"
    assert row["intent"] == "input.scroll" and row["actions"] == 2 and row["ok"] is True
    assert row["action_ms"] == pytest.approx(100.0) and row["held_ms"] == pytest.approx(500.0)


def test_a_late_result_goes_to_the_gesture_that_submitted_it(ilog, rows, clock) -> None:
    ilog.gesture_changed("CLICK")
    clock.t = 100.4
    ilog.gesture_changed("MOVE")  # click is sent on release, in the same frame
    clock.t = 100.45
    ilog.gesture_result("input.click", True, submitted=100.39)
    ilog.gesture_result("input.move_to", True, submitted=100.42)
    ilog.flush(force=True)
    by_name = {r["gesture"]: r for r in rows.of("interaction")}
    assert by_name["CLICK"]["intents"] == ["input.click"]
    assert by_name["MOVE"]["intents"] == ["input.move_to"]


def test_drag_continues_the_click_activation(ilog, rows, clock) -> None:
    ilog.gesture_changed("CLICK")
    ilog.gesture_result("input.mouse_down", True, submitted=100.0)
    clock.t = 101.0
    ilog.gesture_changed("DRAG")
    ilog.gesture_result("input.mouse_up", True, submitted=101.0)
    ilog.close()
    [row] = rows.of("interaction")
    assert row["gesture"] == "DRAG" and row["actions"] == 2


def test_states_that_are_not_gestures_are_not_logged(ilog, rows) -> None:
    for name in ("OFF", "NO CAMERA", "READY", "NONE", "PAUSED"):
        ilog.gesture_changed(name)
    ilog.close()
    assert rows.of("interaction") == []


def test_a_held_gesture_that_sent_nothing_has_no_verdict(ilog, rows) -> None:
    ilog.gesture_changed("VOLUME")  # inside the deadzone
    ilog.close()
    [row] = rows.of("interaction")
    assert row["ok"] is None and row["actions"] == 0


# --------------------------------------------------------------------------- hotkeys, Ctrl+Alt+X
def test_hotkey_and_button_rows(ilog, rows) -> None:
    ilog.hotkey("mic_off", handler_s=0.004)
    ilog.hotkey("gestures_on", source="button")
    hk, button = rows.of("interaction")
    assert hk["modality"] == "hotkey" and hk["raw"] == "mic_off" and hk["action_ms"] == 4.0
    assert button["modality"] == "button"


def test_last_markable_is_the_newest_voice_command_or_real_gesture(ilog, clock) -> None:
    assert ilog.last_markable() is None
    ilog.voice_done(outcome())
    marked, _ = ilog.last_markable()
    assert (marked.modality, marked.what) == ("voice", "apps.open")
    clock.t = 101.0
    ilog.gesture_changed("MOVE")
    ilog.gesture_result("input.move_to", True, submitted=101.0)  # cursor moves don't count
    assert ilog.last_markable()[0].modality == "voice"
    ilog.gesture_changed("CLICK")
    clock.t = 101.5
    ilog.gesture_result("input.click", True, submitted=101.4)
    marked, age = ilog.last_markable()
    assert (marked.modality, marked.what) == ("gesture", "CLICK") and age == 0.0
    ilog.hotkey("history")  # hotkeys are never the target
    assert ilog.last_markable()[0].what == "CLICK"


def test_dictation_is_not_a_markable_command(ilog) -> None:
    ilog.voice_done(outcome(mode="dictation", route="dictation", intents=("input.type",)))
    assert ilog.last_markable() is None


def test_machine_info_names_the_cpu_not_the_host() -> None:
    info = machine_info()
    assert set(info) == {"cpu", "logical_cpus", "os"} and info["cpu"]


# --------------------------------------------------------------------------- runtime wiring
class Harness:
    def __init__(self) -> None:
        self.bus = EventBus()
        self.state = AppState(self.bus)
        self.registry, _ = create_fake_registry()
        self.executor = ActionExecutor(self.registry)
        self.rows = Rows()
        self.clock = Clock()
        self.ilog = InteractionLog(self.rows, clock=self.clock)
        self.rt = Runtime(
            state=self.state,
            bus=self.bus,
            executor=self.executor,
            metrics=self.rows,
            interactions=self.ilog,
            clock=self.clock,
        )

    def replies(self) -> list[str]:
        return [t.text for t in self.state.snapshot().turns if t.speaker == "grace"]


def test_ctrl_alt_x_names_the_interaction(clock) -> None:
    h = Harness()
    h.ilog.voice_done(outcome(text="volume 40", intents=("volume.set",)))
    h.rt.on_action(Intent("volume.set", {"level": 40}), ActionResult(True, "Volume 40."))
    h.rt.mark_wrong()
    [marked] = h.rows.of("marked_wrong")
    [voice] = h.rows.of("interaction")
    assert marked["interaction"] == voice["id"] and marked["modality"] == "voice"
    assert marked["action"] == "volume.set"
    assert h.replies()[-1] == "Marked volume.set as wrong."


def test_hotkey_toggles_write_interaction_rows_with_handler_time() -> None:
    h = Harness()
    h.clock.t = 100.01
    h.rt.toggle_mic(100.0)  # key went down 10 ms ago
    h.rt.toggle_history(100.01)
    mic, hist = h.rows.of("interaction")
    assert mic["raw"] == "mic_off" and mic["action_ms"] == pytest.approx(10.0)
    assert hist["raw"] == "history"


def test_voice_toggles_are_not_hotkey_rows() -> None:
    h = Harness()
    h.rt.set_gestures(True, source="voice")
    assert h.rows.of("interaction") == []


def test_gesture_results_reach_the_log_with_their_submit_time() -> None:
    h = Harness()
    h.rt.on_gesture("CLICK")
    h.executor.last_submit_t = 100.0
    h.clock.t = 100.02
    h.rt.on_action(Intent("input.click", source="gesture"), ActionResult(True, ""))
    h.ilog.close()
    [row] = h.rows.of("interaction")
    assert row["gesture"] == "CLICK" and row["action_ms"] == pytest.approx(20.0)


# --------------------------------------------------------------------------- executor timing
def test_executor_reports_the_submit_time_and_merges_keep_the_first() -> None:
    registry, _ = create_fake_registry()
    times = iter([1.0, 2.0, 3.0])
    seen: list[float | None] = []
    ex = ActionExecutor(
        registry, lambda i, r: seen.append(ex.last_submit_t), clock=lambda: next(times)
    )
    ex.submit(Intent("volume.step", {"delta": 2}, source="gesture"))
    ex.submit(Intent("volume.step", {"delta": 2}, source="gesture"))  # merged
    ex.submit(Intent("input.click", source="gesture"))
    ex.run_pending()
    assert seen == [1.0, 3.0]


# --------------------------------------------------------------------------- agent outcomes
class FakeTTS:
    def speak_async(self, text: str) -> None:
        pass

    speak = speak_async


class FakeRouter:
    def __init__(self, result: RouteResult) -> None:
        self.result = result

    def route(self, text: str, dialogue: Any = None) -> RouteResult:
        return self.result


@pytest.fixture
def outcomes() -> Iterator[tuple[Any, list[VoiceOutcome]]]:
    got: list[VoiceOutcome] = []
    registry, _ = create_fake_registry()

    def make(router: Any = None) -> Any:
        return legacy_voice.GraceVoiceAgent(
            registry=registry,
            tts=FakeTTS(),
            screen_reader=object(),
            router=router,
            on_outcome=got.append,
        )

    yield make, got


def test_outcome_of_a_grammar_command(outcomes) -> None:
    make, got = outcomes
    make().handle_utterance("volume 40")
    [o] = got
    assert (o.route, o.intents, o.ok, o.mode) == ("grammar", ("volume.set",), True, "command")
    assert o.intent_s is not None and o.action_s is not None and o.action_s >= 0


def test_outcome_of_a_followup(outcomes) -> None:
    make, got = outcomes
    agent = make()
    agent.handle_utterance("volume 40")
    agent.handle_utterance("a bit more")
    assert got[-1].route == "followup" and got[-1].intents == ("volume.step",)


def test_outcome_of_the_router_names_the_provider(outcomes) -> None:
    make, got = outcomes
    result = RouteResult(
        intents=[Intent("volume.set", {"level": 20}, source="router")], provider="gemini"
    )
    make(FakeRouter(result)).handle_utterance("make it quieter please")
    [o] = got
    assert (o.route, o.provider, o.intents, o.ok) == ("router", "gemini", ("volume.set",), True)


def test_outcome_when_nothing_understood(outcomes) -> None:
    make, got = outcomes
    make(FakeRouter(RouteResult(reply="Sorry", ok=False))).handle_utterance("blah blah")
    assert got[-1].ok is False and got[-1].intents == ()


def test_outcome_of_dictation(outcomes) -> None:
    make, got = outcomes
    agent = make()
    agent.handle_utterance("dictate")
    agent.handle_utterance("hello there")
    agent.handle_utterance("stop dictation")
    assert [(o.mode, o.route, o.intents) for o in got] == [
        ("command", "grammar", ("app.dictation_start",)),
        ("dictation", "dictation", ("input.type",)),
        ("dictation", "grammar", ("app.dictation_stop",)),
    ]


def test_a_broken_outcome_hook_does_not_break_the_command() -> None:
    registry, backends = create_fake_registry()

    def boom(o: VoiceOutcome) -> None:
        raise RuntimeError("metrics down")

    agent = legacy_voice.GraceVoiceAgent(
        registry=registry, tts=FakeTTS(), screen_reader=object(), on_outcome=boom
    )
    agent.handle_utterance("volume 40")  # must not raise
    assert backends.volume.level == 40


# --------------------------------------------------------------------------- demo settings
def test_demo_mode_off_changes_nothing() -> None:
    s = Settings()
    assert apply_demo(s) is s


def test_demo_mode_filters_notifications_and_sets_the_cursor() -> None:
    s = Settings.model_validate(
        {
            "demo_mode": True,
            "demo": {"cursor_speed": "fast", "notification_apps": ["Demo App"]},
            "notifications": {"allow_apps": ["WhatsApp"]},
        }
    )
    d = apply_demo(s)
    assert d.notifications.allow_apps == ["Demo App"]
    assert (d.gestures.active_box_margin, d.gestures.cursor_min_cutoff, d.gestures.cursor_beta) == (
        CURSOR_PRESETS["fast"]
    )
    assert apply_demo(d) == d  # idempotent
    assert d.router == s.router  # the LLM router is untouched


def test_empty_demo_app_list_keeps_the_allow_list() -> None:
    s = Settings.model_validate(
        {
            "demo_mode": True,
            "demo": {"notification_apps": []},
            "notifications": {"allow_apps": ["X"]},
        }
    )
    assert apply_demo(s).notifications.allow_apps == ["X"]


@pytest.mark.parametrize("preset", sorted(CURSOR_PRESETS))
def test_cursor_presets_are_valid_gesture_settings(preset: str) -> None:
    margin, cutoff, beta = CURSOR_PRESETS[preset]
    GestureSettings(active_box_margin=margin, cursor_min_cutoff=cutoff, cursor_beta=beta)


def test_load_settings_applies_demo_mode(tmp_path: Path) -> None:
    from grace.config import load_settings

    path = tmp_path / "settings.yaml"
    path.write_text("demo_mode: true\ndemo:\n  cursor_speed: slow\n", encoding="utf-8")
    s = load_settings(path, tmp_path / ".env", environ={})
    assert s.gestures.active_box_margin == CURSOR_PRESETS["slow"][0]
    assert s.notifications.allow_apps == ["Windows PowerShell"]


def test_warm_up_runs_local_engines_only() -> None:
    local = FakeStt(["", ""], name="moonshine")
    cloud = FakeStt(["", ""], name="groq", uploads=True)
    router = SttRouter(
        {"moonshine": lambda: local, "groq": lambda: cloud},
        groq_key_set=True,
        demo_mode=True,
    )
    desc = router.warm(seconds=0.2)
    assert "moonshine warmed" in desc
    assert len(local.utterances) == 1 and cloud.utterances == []


def test_warm_up_without_a_local_engine_says_so() -> None:
    cloud = FakeStt([""], name="groq", uploads=True)
    router = SttRouter({"groq": lambda: cloud}, groq_key_set=True, moonshine_installed=False)
    assert "no local engine" in router.warm(seconds=0.1)
    assert cloud.utterances == []


# --------------------------------------------------------------------------- scripts/report.py
def _session(tmp_path: Path, name: str, rows: list[dict[str, Any]]) -> Path:
    path = tmp_path / f"session-{name}.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n", encoding="utf-8")
    return path


def _start(label: str, t: float = 1_800_000_000.0, **kw: Any) -> dict[str, Any]:
    return {
        "t": t,
        "kind": "session_start",
        "label": label,
        "cpu": "12th Gen Intel(R) Core(TM) i5-12450H",
        "inference_threads": 4,
        "os": "Windows 11 build 26300",
        "demo_mode": True,
        **kw,
    }


def _voice(i: int, ok: bool | None, total: float, **kw: Any) -> dict[str, Any]:
    row = {
        "t": 1_800_000_001.0 + i,
        "kind": "interaction",
        "id": i,
        "modality": "voice",
        "raw": f"cmd {i}",
        "intent": "volume.set",
        "route": "grammar",
        "engine": "moonshine",
        "vad_ms": 500.0,
        "stt_ms": 100.0 + i,
        "intent_ms": 1.0,
        "action_ms": 20.0,
        "total_ms": total,
        "ok": ok,
    }
    row.update(kw)
    return row


@pytest.fixture
def sessions(tmp_path: Path) -> list[report.Session]:
    a = [
        _start("rehearsal-1"),
        _voice(1, True, 700.0),
        _voice(2, True, 800.0),
        _voice(3, False, 900.0, raw="foo | bar"),
        _voice(4, True, 750.0, route="router", provider="groq", engine="groq"),
        {"t": 1.0, "kind": "marked_wrong", "interaction": 2},
        {
            "kind": "interaction",
            "id": 5,
            "modality": "gesture",
            "gesture": "CLICK",
            "raw": "CLICK",
            "intent": "input.click",
            "actions": 1,
            "action_ms": 8.0,
            "total_ms": 8.0,
            "ok": True,
        },
        {
            "kind": "interaction",
            "id": 6,
            "modality": "gesture",
            "gesture": "VOLUME",
            "raw": "VOLUME",
            "actions": 0,
            "action_ms": None,
            "total_ms": None,
            "ok": None,
        },
        {
            "kind": "interaction",
            "id": 7,
            "modality": "hotkey",
            "raw": "mic_off",
            "action_ms": 1.0,
            "total_ms": 1.0,
            "ok": True,
        },
        {"kind": "toggle_latency", "ms": 40.0},
        {"kind": "toggle_latency", "ms": 60.0},
        {"kind": "stt", "engine": "groq", "fallback_from": "moonshine"},
        {"t": 1_800_000_600.0, "kind": "session_end", "minutes": 10.0},
    ]
    b = [_start("smoke", dry_run=True), _voice(1, True, 1.0)]
    old = [{"t": 1.0, "kind": "toggle", "what": "mic"}]  # before S10: no session_start
    paths = [_session(tmp_path, n, r) for n, r in (("a", a), ("b", b), ("old", old))]
    return report.load_sessions(paths)


def test_select_skips_dry_runs_old_logs_and_other_labels(sessions) -> None:
    assert [s.label for s in report.select(sessions)] == ["rehearsal-1"]
    assert [s.label for s in report.select(sessions, include_dry_run=True)] == [
        "rehearsal-1",
        "smoke",
    ]
    assert report.select(sessions, label="REHEARSAL")[0].label == "rehearsal-1"
    assert report.select(sessions, label="demo") == []


def test_accuracy_counts_marked_and_failed_as_wrong(sessions) -> None:
    rows = report.items(report.select(sessions))
    [voice] = [g for g in report.group_by(rows, lambda i: i.get("modality")) if g.name == "voice"]
    assert (voice.n, voice.correct, voice.failed, voice.wrong) == (4, 2, 1, 1)
    assert voice.accuracy == "50 %"
    [gesture] = [
        g for g in report.group_by(rows, lambda i: i.get("modality")) if g.name == "gesture"
    ]
    assert gesture.no_action == 1 and gesture.accuracy == "100 %"  # no-action is not an error


def test_render_has_every_table_and_the_machine(sessions) -> None:
    from datetime import datetime

    text = report.render(report.select(sessions), generated=datetime(2026, 12, 4, 10, 0))
    for heading in (
        "Runs",
        "per modality",
        "per stage",
        "Per gesture",
        "speech-to-text engine",
        "intent route",
        "Marked wrong or failed",
    ):
        assert heading in text
    assert "i5-12450H, inference.threads = 4" in text
    assert "hotkey (key to screen) | 1 | 1 | 0 | 0 | 0 | 100 % | 50 | 60 |" in text
    assert "router: groq" in text and "foo / bar" in text  # pipes can't break the table
    assert "| groq | 1 | 100 % | 104 | 104 | 1 |" in text  # took over from moonshine once


def test_report_main_writes_between_markers_and_keeps_notes(tmp_path: Path, sessions) -> None:
    out = tmp_path / "report.md"
    out.write_text("# Notes kept\n\nhand-written\n", encoding="utf-8")
    paths = [str(s.path) for s in sessions]
    assert report.main([*paths, "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "hand-written" in text and "<!-- report:start -->" in text
    assert report.main([*paths, "--out", str(out), "--label", "nothing"]) == 1


# --------------------------------------------------------------------------- scripts/demo_check
@pytest.mark.parametrize(
    ("cpu", "threads", "status"),
    [
        ("12th Gen Intel(R) Core(TM) i5-12450H", 4, PASS),
        ("12th Gen Intel(R) Core(TM) i5-12450H", 6, WARN),
        ("AMD Ryzen 5 5500U with Radeon Graphics", 6, PASS),
        ("AMD Ryzen 5 5500U with Radeon Graphics", 4, WARN),
        ("AMD Ryzen 5 5500U with Radeon Graphics", 12, FAIL),
        ("Some other CPU", 4, WARN),
    ],
)
def test_judge_threads(cpu: str, threads: int, status: str) -> None:
    assert demo_check.judge_threads(cpu, threads, 12).status == status


def test_level_db() -> None:
    assert demo_check.level_db(np.zeros(100)) == (-120.0, -120.0)
    rms, peak = demo_check.level_db(np.full(100, 0.1, dtype=np.float32))
    assert rms == pytest.approx(-20.0, abs=0.1) and peak == pytest.approx(-20.0, abs=0.1)


@pytest.mark.parametrize(
    ("peak", "speech_ms", "status"),
    [
        (-60.0, 0.0, FAIL),
        (-20.0, 0.0, FAIL),
        (-20.0, 1500.0, PASS),
        (-35.0, 1500.0, WARN),
        (-0.1, 1500.0, WARN),
    ],
)
def test_judge_mic(peak: float, speech_ms: float, status: str) -> None:
    assert demo_check.judge_mic(peak, speech_ms, "default mic").status == status


def test_judge_stt() -> None:
    assert (
        demo_check.judge_stt("groq", "Open notepad.", ("apps.open", "notepad"), 400).status == PASS
    )
    assert demo_check.judge_stt("groq", "Open no pad", None, 400).status == FAIL
    assert demo_check.judge_stt("groq", "open chrome", ("apps.open", "chrome"), 400).status == FAIL


def test_judge_local_stt() -> None:
    local = frozenset({"moonshine", "whisper_local"})
    assert demo_check.judge_local_stt(["moonshine", "groq"], local).status == PASS
    assert demo_check.judge_local_stt(["groq", "moonshine"], local).status == WARN
    assert demo_check.judge_local_stt(["groq"], local).status == WARN
    assert demo_check.judge_local_stt([], local).status == FAIL


def test_judge_power_frames_budget_and_demo_mode() -> None:
    assert demo_check.judge_power(True).status == PASS
    assert demo_check.judge_power(False).status == WARN
    assert demo_check.judge_power(None).status == NOT_CONFIGURED
    assert demo_check.judge_frames(0, 0, 4.0, 0).status == FAIL
    assert demo_check.judge_frames(12, 0, 4.0, 0).status == PASS
    assert demo_check.judge_budget(59.0).status == PASS
    assert demo_check.judge_budget(61.0).status == WARN
    assert demo_check.judge_demo_mode(False, False).status == WARN


def test_doctor_summary_hides_passes_and_skipped_hardware() -> None:
    from grace.doctor import Result

    results = [
        Result("a", PASS),
        Result("b", WARN, "slow"),
        Result("microphone", WARN, "skipped (--no-hardware)"),
    ]
    out = demo_check.doctor_summary(results, verbose=False)
    assert [r.name for r in out] == ["b", "doctor"]
    assert out[-1].status == PASS and out[-1].detail == "1 PASS, 1 WARN, 0 FAIL"
    assert demo_check.doctor_summary([Result("x", FAIL)], False)[-1].status == FAIL


# --------------------------------------------------------------------------- doctor
def test_doctor_demo_and_metrics_checks(tmp_path: Path) -> None:
    from grace import doctor

    env = tmp_path / ".env"
    off = tmp_path / "off.yaml"
    off.write_text("demo_mode: false\nruntime:\n  metrics: false\n", encoding="utf-8")
    assert doctor.check_demo(off, env).status == NOT_CONFIGURED
    assert doctor.check_metrics(off, env).status == NOT_CONFIGURED
    on = tmp_path / "on.yaml"
    on.write_text("demo_mode: true\ndemo:\n  cursor_speed: fast\n", encoding="utf-8")
    r = doctor.check_demo(on, env)
    assert r.status in (PASS, WARN) and "Windows PowerShell" in r.detail and "fast" in r.detail
    assert doctor.check_metrics(on, env).status == PASS
