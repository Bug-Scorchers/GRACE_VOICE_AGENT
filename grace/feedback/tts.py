"""Spoken replies: one TTS thread with a queue, interruptible at any moment.

    speech, how = create_speech(settings.tts, threads=settings.inference.threads)
    speech.speak_async("Opening Notepad.")   # returns at once; replies are spoken in order
    speech.stop()                            # any thread: stop talking now, drop the queue
    speech.is_speaking()                     # talking, or something is waiting to be said
    speech.close()

``Runtime`` calls ``stop`` when the mic hotkey (or the mic button) toggles, when push-to-talk is
pressed and on panic stop, so the user can always cut GRACE off. The voice pipeline ignores the
mic while ``is_speaking()`` (GRACE must not hear itself), so this is also how to barge in.

Engines (``tts.engine``):

    sapi   Windows voices through pyttsx3 (default; no download).
    piper  offline neural voice (extra ``[tts-piper]``, model from ``fetch_models.py --piper``),
           synthesised sentence by sentence with ``inference.threads`` CPU threads and played
           with sounddevice. Falls back to sapi when the extra or the model is missing.

Why SAPI is driven asynchronously: pyttsx3 2.90's SAPI5 driver calls ``SpVoice.Speak``
synchronously, so the speaking thread is stuck until the sentence ends and stopping it needs a COM
call from another thread. Here the TTS thread owns the voice: it creates it (after
``CoInitialize``), starts each reply with ``SVSFlagsAsync``, waits in 50 ms steps and purges it on
stop, so every COM call stays on the thread that created the object. pyttsx3 still picks the voice
and converts the words-per-minute rate. The worker holds no audio device while idle.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from grace.config import TtsSettings

log = logging.getLogger(__name__)

POLL_S = 0.05  # how often the TTS thread checks for stop while talking
# SpeechVoiceSpeakFlags (SAPI 5.4)
SVSF_ASYNC = 1
SVSF_PURGE_BEFORE_SPEAK = 2
SVSF_IS_NOT_XML = 16  # "<" in an LLM answer is text, not SAPI markup


class Speech(Protocol):
    """What the agent and the runtime use (grace.legacy_voice, grace.runtime)."""

    def speak_async(self, text: str) -> None: ...

    def stop(self) -> None: ...

    def is_speaking(self) -> bool: ...

    def close(self) -> None: ...


class Backend(Protocol):
    """One speech engine. Every method runs on the TTS thread."""

    name: str

    def open(self) -> None: ...  # create the engine (slow: model load, COM init)

    def begin(self, text: str) -> None: ...  # start saying ``text``; return quickly

    def wait(self, timeout_s: float) -> bool: ...  # True when ``text`` has been said

    def halt(self) -> None: ...  # stop now

    def close(self) -> None: ...


class SilentSpeech:
    """TTS off (or unavailable): replies are only shown on the overlay."""

    def speak_async(self, text: str) -> None:
        pass

    speak = speak_async

    def stop(self) -> None:
        pass

    def is_speaking(self) -> bool:
        return False

    def close(self) -> None:
        pass


class SpeechWorker:
    """The TTS thread. Replies queue in order (at most ``max_queued`` waiting; the oldest is
    dropped). ``stop`` interrupts within ``poll_s`` and drops everything queued; a generation
    counter makes sure nothing queued before the stop is said after it."""

    def __init__(
        self,
        backend: Backend,
        *,
        max_queued: int = 4,
        poll_s: float = POLL_S,
        name: str = "grace-tts",
    ) -> None:
        self.backend = backend
        self.max_queued = max_queued
        self.poll_s = poll_s
        self._name = name
        self._cond = threading.Condition()
        self._queue: deque[tuple[int, str]] = deque()
        self._gen = 0
        self._busy = False
        self._closed = False
        self._thread: threading.Thread | None = None
        self.ready = threading.Event()  # set once the engine is open (or failed to open)
        self.error: str | None = None  # why the engine could not open
        self.dropped = 0  # replies dropped because the queue was full
        self.interrupted = 0  # replies cut off by stop()

    # ------------------------------------------------------------------ any thread
    def start(self) -> SpeechWorker:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name=self._name, daemon=True)
            self._thread.start()
        return self

    def speak_async(self, text: str) -> None:
        text = " ".join((text or "").split())
        if not text:
            return
        with self._cond:
            if self._closed or self.error is not None:
                return
            while len(self._queue) >= self.max_queued:
                self._queue.popleft()
                self.dropped += 1
                log.info("tts: queue full, dropped the oldest reply")
            self._queue.append((self._gen, text))
            self._cond.notify_all()

    speak = speak_async  # the old tts.TextToSpeech name

    def stop(self) -> None:
        """Stop talking now and forget what is queued. Never blocks."""
        with self._cond:
            self._gen += 1
            self._queue.clear()
            self._cond.notify_all()

    def is_speaking(self) -> bool:
        with self._cond:
            return self._busy or bool(self._queue)

    def wait_until_done(self, timeout: float | None = None) -> bool:
        """Block until nothing is being said or queued (tests, --list-voices)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while self._busy or self._queue:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return False
                self._cond.wait(remaining)
        return True

    def close(self, timeout: float = 2.0) -> None:
        with self._cond:
            self._closed = True
            self._gen += 1
            self._queue.clear()
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    # ------------------------------------------------------------------ TTS thread
    def _run(self) -> None:
        try:
            self.backend.open()
        except Exception as exc:  # noqa: BLE001 - no voices / no model: GRACE stays silent
            with self._cond:
                self.error = f"{type(exc).__name__}: {exc}"
                self._queue.clear()
                self._cond.notify_all()
            log.warning("text to speech unavailable (%s): %s", self.backend.name, self.error)
            self.ready.set()
            return
        self.ready.set()
        try:
            while True:
                with self._cond:
                    while not self._queue and not self._closed:
                        self._cond.wait()
                    if self._closed:
                        return
                    gen, text = self._queue.popleft()
                    if gen != self._gen:
                        continue
                    self._busy = True
                try:
                    self._say(gen, text)
                except Exception:  # noqa: BLE001 - one bad reply must not end speech
                    log.exception("tts: speaking failed")
                finally:
                    with self._cond:
                        self._busy = False
                        self._cond.notify_all()
        finally:
            try:
                self.backend.close()
            except Exception:  # noqa: BLE001
                log.debug("tts: close failed", exc_info=True)

    def _say(self, gen: int, text: str) -> None:
        self.backend.begin(text)
        while not self.backend.wait(self.poll_s):
            if self._gen != gen:  # stop() or close() since this reply started
                self.backend.halt()
                self.interrupted += 1
                return


# --------------------------------------------------------------------------- SAPI (pyttsx3)
def pick_voice(names: Sequence[str], wanted: str | None, index: int | None = None) -> int | None:
    """Index of the voice to use: ``index`` if valid, else the first name containing ``wanted``
    (case-insensitive), else None (the Windows default voice)."""
    if index is not None:
        return index if 0 <= index < len(names) else None
    if wanted:
        for i, name in enumerate(names):
            if wanted.lower() in name.lower():
                return i
    return None


class SapiBackend:
    """Windows SAPI voices through pyttsx3, spoken asynchronously (see the module docstring)."""

    name = "sapi"

    def __init__(
        self,
        *,
        voice: str | None = "zira",
        voice_index: int | None = None,
        rate_wpm: int = 170,
        volume: float = 1.0,
    ) -> None:
        self.voice = voice
        self.voice_index = voice_index
        self.rate_wpm = rate_wpm
        self.volume = volume
        self.voice_name: str | None = None
        self._engine: Any = None
        self._sapi: Any = None
        self._com = False

    def open(self) -> None:
        import comtypes

        comtypes.CoInitialize()
        self._com = True
        import pyttsx3.engine

        # Not pyttsx3.init(): it caches one engine per driver and hands it to every thread.
        engine = pyttsx3.engine.Engine("sapi5")
        voices = engine.getProperty("voices")
        chosen = pick_voice([v.name for v in voices], self.voice, self.voice_index)
        if chosen is not None:
            engine.setProperty("voice", voices[chosen].id)
        engine.setProperty("rate", self.rate_wpm)
        engine.setProperty("volume", self.volume)
        engine.runAndWait()  # pyttsx3 queues property changes until its loop runs once
        self._engine = engine
        self._sapi = engine.proxy._driver._tts  # the SpVoice (pyttsx3==2.90 is pinned)
        self._sapi.EventInterests = 0  # nobody pumps its events on this thread
        self.voice_name = self._sapi.Voice.GetDescription()
        log.info("tts: SAPI voice %s at %d wpm", self.voice_name, self.rate_wpm)

    def begin(self, text: str) -> None:
        self._sapi.Speak(text, SVSF_ASYNC | SVSF_IS_NOT_XML)

    def wait(self, timeout_s: float) -> bool:
        return bool(self._sapi.WaitUntilDone(max(1, round(timeout_s * 1000))))

    def halt(self) -> None:
        self._sapi.Speak("", SVSF_ASYNC | SVSF_PURGE_BEFORE_SPEAK)

    def close(self) -> None:
        self._sapi = self._engine = None
        if self._com:
            import comtypes

            comtypes.CoUninitialize()
            self._com = False


def list_voices() -> list[str]:
    """Names of the installed SAPI voices, in index order (for --list-voices)."""
    import pyttsx3.engine

    return [v.name for v in pyttsx3.engine.Engine("sapi5").getProperty("voices")]


# --------------------------------------------------------------------------- Piper
def piper_installed() -> bool:
    try:
        import piper  # noqa: F401
    except ImportError:
        return False
    return True


def piper_problem(model_path: Path) -> str | None:
    """Why Piper can't be used (None = it can)."""
    if not piper_installed():
        return "extra not installed (uv sync --extra tts-piper)"
    if not model_path.is_file() or not Path(f"{model_path}.json").is_file():
        return f"voice model missing: uv run python scripts/fetch_models.py --piper ({model_path})"
    return None


class PiperBackend:
    """Piper voice: one sentence is synthesised while the previous one plays. ``audio`` is the
    sounddevice module (tests pass a fake); ``voice`` a loaded PiperVoice (tests pass a fake)."""

    name = "piper"

    def __init__(
        self,
        model_path: Path,
        *,
        threads: int = 4,
        length_scale: float = 1.0,
        volume: float = 1.0,
        audio: Any = None,
        voice: Any = None,
    ) -> None:
        self.model_path = model_path
        self.threads = threads
        self.length_scale = length_scale
        self.volume = volume
        self._audio = audio
        self._voice = voice
        self._syn: Any = None
        self._chunks: Any = None
        self._next_chunk: Any = None
        self._playing = False

    def open(self) -> None:
        if self._audio is None:
            import sounddevice

            self._audio = sounddevice
        if self._voice is None:
            import onnxruntime as ort
            from piper import PiperVoice
            from piper.config import PiperConfig

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = self.threads  # inference.threads, never 12
            opts.inter_op_num_threads = 1
            config = json.loads(Path(f"{self.model_path}.json").read_text(encoding="utf-8"))
            started = time.perf_counter()
            self._voice = PiperVoice(
                config=PiperConfig.from_dict(config),
                session=ort.InferenceSession(
                    str(self.model_path), sess_options=opts, providers=["CPUExecutionProvider"]
                ),
            )
            log.info(
                "tts: Piper %s loaded in %.0f ms",
                self.model_path.name,
                (time.perf_counter() - started) * 1000,
            )
        try:
            from piper.config import SynthesisConfig

            self._syn = SynthesisConfig(length_scale=self.length_scale, volume=self.volume)
        except ImportError:  # fake voice in tests, extra not installed
            self._syn = None

    def begin(self, text: str) -> None:
        self._chunks = iter(self._voice.synthesize(text, self._syn))
        self._next_chunk = next(self._chunks, None)
        self._play_next()

    def _play_next(self) -> bool:
        chunk = self._next_chunk
        if chunk is None:
            self._playing = False
            return False
        self._audio.play(chunk.audio_float_array, chunk.sample_rate)
        self._playing = True
        # Synthesise the next sentence while this one plays (no gap between sentences).
        self._next_chunk = next(self._chunks, None) if self._chunks is not None else None
        return True

    def _active(self) -> bool:
        try:
            return bool(self._audio.get_stream().active)
        except RuntimeError:  # nothing played yet
            return False

    def wait(self, timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        while True:
            if not self._active() and not self._play_next():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)

    def halt(self) -> None:
        self._chunks = self._next_chunk = None
        self._playing = False
        self._audio.stop()

    def close(self) -> None:
        self._voice = None


# --------------------------------------------------------------------------- assembly
def create_speech(
    tts: TtsSettings,
    *,
    threads: int = 4,
    voice_index: int | None = None,
    rate_wpm: int | None = None,
) -> tuple[Speech, str]:
    """The TTS from settings, started, and a line describing it. Never raises: anything
    missing falls back (piper -> sapi -> silent)."""
    if not tts.enabled:
        return SilentSpeech(), "off (tts.enabled: false)"
    from grace.models import resolve

    backend: Backend | None = None
    how = ""
    if tts.engine == "piper":
        model = resolve(tts.piper_model)
        why = piper_problem(model)
        if why is None:
            backend = PiperBackend(
                model, threads=threads, length_scale=tts.piper_length_scale, volume=tts.volume
            )
            how = f"piper {model.stem}"
        else:
            log.warning("tts: piper unavailable (%s); using SAPI", why)
            how = f"piper unavailable ({why}); "
    if backend is None:
        if sys.platform != "win32":
            return SilentSpeech(), how + "off (SAPI voices need Windows)"
        backend = SapiBackend(
            voice=tts.voice,
            voice_index=voice_index,
            rate_wpm=rate_wpm or tts.rate_wpm,
            volume=tts.volume,
        )
        how += f"sapi (voice {tts.voice or 'default'}, {rate_wpm or tts.rate_wpm} wpm)"
    return SpeechWorker(backend, max_queued=tts.max_queued).start(), how
