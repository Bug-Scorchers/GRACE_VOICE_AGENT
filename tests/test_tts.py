"""feedback/tts.py: the TTS thread (queue, interrupt, failures) with a fake engine; the Piper
backend with a fake voice and audio device; real SAPI / Piper only where marked or installed."""

from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pytest

from grace.config import TtsSettings
from grace.feedback import tts as tts_mod
from grace.feedback.tts import (
    PiperBackend,
    SilentSpeech,
    SpeechWorker,
    create_speech,
    pick_voice,
    piper_problem,
)
from grace.models import ROOT


class FakeBackend:
    """Says each text for ``seconds`` (wall time); records what was begun, finished, halted."""

    name = "fake"

    def __init__(self, seconds: float = 0.15, fail_open: bool = False) -> None:
        self.seconds = seconds
        self.fail_open = fail_open
        self.begun: list[str] = []
        self.finished: list[str] = []
        self.halted: list[str] = []
        self.threads: set[str] = set()
        self.closed = False
        self._text = ""
        self._until = 0.0

    def open(self) -> None:
        self.threads.add(threading.current_thread().name)
        if self.fail_open:
            raise RuntimeError("no voices installed")

    def begin(self, text: str) -> None:
        self.threads.add(threading.current_thread().name)
        if text == "explode":
            raise RuntimeError("engine hiccup")
        self.begun.append(text)
        self._text, self._until = text, time.monotonic() + self.seconds

    def wait(self, timeout_s: float) -> bool:
        remaining = self._until - time.monotonic()
        if remaining > timeout_s:
            time.sleep(timeout_s)
            return False
        time.sleep(max(0.0, remaining))
        self.finished.append(self._text)
        return True

    def halt(self) -> None:
        self.halted.append(self._text)

    def close(self) -> None:
        self.closed = True


def worker(backend: FakeBackend, **kw: object) -> SpeechWorker:
    w = SpeechWorker(backend, poll_s=0.01, **kw).start()  # type: ignore[arg-type]
    assert w.ready.wait(2)
    return w


def test_replies_are_spoken_in_order_on_the_tts_thread() -> None:
    b = FakeBackend(0.02)
    w = worker(b)
    for text in ("one", "two", "three"):
        w.speak_async(text)
    assert w.is_speaking()
    assert w.wait_until_done(3)
    assert b.finished == ["one", "two", "three"] and not w.is_speaking()
    assert b.threads == {"grace-tts"}
    w.close()
    assert b.closed


def test_speak_async_returns_at_once() -> None:
    w = worker(FakeBackend(1.0))
    started = time.perf_counter()
    w.speak_async("a long reply")
    assert time.perf_counter() - started < 0.01
    w.close()


def test_stop_interrupts_quickly_and_drops_the_queue() -> None:
    b = FakeBackend(5.0)
    w = worker(b)
    w.speak_async("a very long answer")
    w.speak_async("queued, must never be said")
    deadline = time.monotonic() + 2
    while not b.begun and time.monotonic() < deadline:
        time.sleep(0.005)
    started = time.perf_counter()
    w.stop()
    assert w.wait_until_done(1)
    assert time.perf_counter() - started < 0.2
    assert b.halted == ["a very long answer"] and b.begun == ["a very long answer"]
    assert w.interrupted == 1
    w.speak_async("after the stop")  # still works
    b.seconds = 0.01
    assert w.wait_until_done(2) and b.finished[-1] == "after the stop"
    w.close()


def test_stop_from_another_thread_while_idle_is_harmless() -> None:
    w = worker(FakeBackend())
    t = threading.Thread(target=w.stop)
    t.start()
    t.join()
    assert not w.is_speaking()
    w.close()


def test_full_queue_drops_the_oldest_waiting_reply() -> None:
    b = FakeBackend(0.3)
    w = worker(b, max_queued=2)
    w.speak_async("first")  # being spoken
    deadline = time.monotonic() + 2
    while not b.begun and time.monotonic() < deadline:
        time.sleep(0.005)
    for text in ("a", "b", "c"):
        w.speak_async(text)
    b.seconds = 0.01
    assert w.wait_until_done(3)
    assert b.finished == ["first", "b", "c"] and w.dropped == 1
    w.close()


def test_blank_text_is_ignored_and_whitespace_collapsed() -> None:
    b = FakeBackend(0.01)
    w = worker(b)
    w.speak_async("   ")
    w.speak_async("two\n   lines")
    assert w.wait_until_done(2) and b.finished == ["two lines"]
    w.close()


def test_engine_that_cannot_open_leaves_grace_silent() -> None:
    b = FakeBackend(fail_open=True)
    w = SpeechWorker(b).start()
    assert w.ready.wait(2)
    assert w.error is not None and "no voices" in w.error
    w.speak_async("hello")
    assert not w.is_speaking()  # nothing queues on a dead engine
    w.close()


def test_a_failing_reply_does_not_end_speech() -> None:
    b = FakeBackend(0.01)
    w = worker(b)
    w.speak_async("explode")
    w.speak_async("still talking")
    assert w.wait_until_done(2) and b.finished == ["still talking"]
    w.close()


def test_close_interrupts_and_joins() -> None:
    b = FakeBackend(10.0)
    w = worker(b)
    w.speak_async("long")
    time.sleep(0.05)
    started = time.perf_counter()
    w.close()
    assert time.perf_counter() - started < 1 and b.closed
    w.speak_async("ignored after close")
    assert not w.is_speaking()


def test_silent_speech() -> None:
    s = SilentSpeech()
    s.speak_async("x")
    s.stop()
    assert not s.is_speaking()
    s.close()


# --------------------------------------------------------------------------- voice choice
def test_pick_voice() -> None:
    names = ["Microsoft David Desktop", "Microsoft Zira Desktop"]
    assert pick_voice(names, "zira") == 1
    assert pick_voice(names, "ZIRA") == 1
    assert pick_voice(names, "hazel") is None  # not installed: Windows default
    assert pick_voice(names, None) is None
    assert pick_voice(names, "zira", index=0) == 0  # --voice-index wins
    assert pick_voice(names, "zira", index=9) is None


# --------------------------------------------------------------------------- assembly
def test_create_speech_disabled_is_silent() -> None:
    speech, how = create_speech(TtsSettings(enabled=False))
    assert isinstance(speech, SilentSpeech) and how.startswith("off")


def test_create_speech_falls_back_from_piper(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[object] = []
    monkeypatch.setattr(SpeechWorker, "start", lambda self: started.append(self) or self)
    monkeypatch.setattr(sys, "platform", "win32")
    speech, how = create_speech(
        TtsSettings(engine="piper", piper_model="models/does-not-exist.onnx"), rate_wpm=200
    )
    assert isinstance(speech, SpeechWorker) and speech.backend.name == "sapi"
    assert "piper unavailable" in how and "200 wpm" in how and started == [speech]


def test_create_speech_off_windows_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    speech, how = create_speech(TtsSettings())
    assert isinstance(speech, SilentSpeech) and "Windows" in how


def test_piper_problem_names_the_fix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tts_mod, "piper_installed", lambda: False)
    assert "uv sync --extra tts-piper" in (piper_problem(tmp_path / "x.onnx") or "")
    monkeypatch.setattr(tts_mod, "piper_installed", lambda: True)
    assert "fetch_models.py --piper" in (piper_problem(tmp_path / "x.onnx") or "")
    (tmp_path / "x.onnx").write_bytes(b"")
    (tmp_path / "x.onnx.json").write_text("{}")
    assert piper_problem(tmp_path / "x.onnx") is None


# --------------------------------------------------------------------------- Piper (fakes)
@dataclass
class Chunk:
    audio_float_array: np.ndarray
    sample_rate: int


class FakeVoice:
    def synthesize(self, text: str, syn: object = None):  # type: ignore[no-untyped-def]
        for sentence in text.split(". "):
            yield Chunk(np.full(220, len(sentence), dtype=np.float32), 22050)


class FakeAudio:
    """sounddevice stand-in: each play() is 'active' for ``seconds``."""

    def __init__(self, seconds: float = 0.03) -> None:
        self.seconds = seconds
        self.played: list[int] = []
        self.stopped = 0
        self._until = 0.0

    def play(self, data: np.ndarray, rate: int) -> None:
        self.played.append(int(data[0]))
        self._until = time.monotonic() + self.seconds

    def stop(self) -> None:
        self.stopped += 1
        self._until = 0.0

    def get_stream(self):  # type: ignore[no-untyped-def]
        if not self.played:
            raise RuntimeError("no stream yet")
        audio = self

        class _S:
            @property
            def active(self) -> bool:
                return time.monotonic() < audio._until

        return _S()


def test_piper_backend_plays_every_sentence_in_order() -> None:
    audio = FakeAudio()
    b = PiperBackend(Path("x.onnx"), audio=audio, voice=FakeVoice())
    w = SpeechWorker(b, poll_s=0.01).start()
    assert w.ready.wait(2)
    w.speak_async("One. Three. Five")
    assert w.wait_until_done(3)
    assert audio.played == [3, 5, 4]  # sentence lengths, in order
    w.close()


def test_piper_backend_halts_playback() -> None:
    audio = FakeAudio(seconds=5.0)
    b = PiperBackend(Path("x.onnx"), audio=audio, voice=FakeVoice())
    w = SpeechWorker(b, poll_s=0.01).start()
    assert w.ready.wait(2)
    w.speak_async("A long first sentence. A second one")
    time.sleep(0.1)
    w.stop()
    assert w.wait_until_done(1) and audio.stopped == 1 and audio.played == [21]
    w.close()


PIPER_MODEL = ROOT / TtsSettings().piper_model


@pytest.mark.skipif(
    piper_problem(PIPER_MODEL) is not None,
    reason="needs --extra tts-piper and fetch_models.py --piper",
)
def test_real_piper_voice_synthesises_with_the_configured_threads() -> None:
    audio = FakeAudio(seconds=0.0)
    b = PiperBackend(PIPER_MODEL, threads=2, audio=audio)
    b.open()
    assert b._voice.session.get_session_options().intra_op_num_threads == 2
    b.begin("Hello there. This is GRACE.")
    while not b.wait(0.05):
        pass
    assert len(audio.played) == 2  # one chunk per sentence
    b.close()


# --------------------------------------------------------------------------- real SAPI
@pytest.mark.hardware
@pytest.mark.windows
def test_real_sapi_speaks_and_stops_fast() -> None:
    from grace.feedback.tts import SapiBackend

    w = SpeechWorker(SapiBackend(volume=0.0)).start()  # silent, but real timing
    assert w.ready.wait(10) and w.error is None
    w.speak_async("This is a long reply that would take many seconds to finish speaking. " * 3)
    time.sleep(0.8)
    started = time.perf_counter()
    w.stop()
    assert w.wait_until_done(2)
    assert time.perf_counter() - started < 0.3
    w.close()
