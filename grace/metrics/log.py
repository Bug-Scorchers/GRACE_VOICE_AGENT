"""JSONL metrics log: one JSON object per line, appended and flushed as it happens.

    metrics = MetricsLog(Path("logs/metrics/session.jsonl"))
    metrics.write("toggle", what="mic", on=False, latency_ms=12.4)

Every row gets ``t`` (wall clock, seconds) and ``kind``. String values are passed through the
secret redaction filter, and callers must not log typed text or clipboard contents (log the
action name and ok flag, not its args).

S10 (M9): ``InteractionLog`` writes one ``interaction`` row per thing the user did, which
``scripts/report.py`` turns into docs/results/report.md:

    voice    one command: what was heard, the intent(s), grammar / follow-up / router and the LLM
             provider, the STT engine, latency per stage (vad, stt, intent, action, total),
             success
    gesture  one gesture activation (from the pose activating until the next one): its name
             (CLICK, SCROLL, ...), the actions it caused, executor latency, success
    hotkey   one key press (button: one on-screen button click): what it did, handler latency
             (key-to-screen latency is the separate ``toggle_latency`` row)

Ctrl+Alt+X (grace/runtime.py) writes a ``marked_wrong`` row naming the last voice command or
gesture that did something (``interaction`` = its id); the report counts those as wrong. A
``session_start`` row records the machine, the inference thread count, demo mode and the run
label.

Privacy: dictation is never logged as text, and neither is a command that types text
(``input.type``); ``runtime.metrics_text: false`` keeps every transcript out of the log.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import platform
import sys
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import IO, Any, Literal, Protocol

from grace.redaction import redact

log = logging.getLogger(__name__)

DEFAULT_DIR = Path(__file__).resolve().parents[2] / "logs" / "metrics"


class Metrics(Protocol):
    def write(self, kind: str, **fields: Any) -> None: ...

    def close(self) -> None: ...


class NullMetrics:
    def write(self, kind: str, **fields: Any) -> None:
        pass

    def close(self) -> None:
        pass


def _clean(value: Any, secrets: Iterable[str]) -> Any:
    if isinstance(value, str):
        return redact(value, secrets)
    if isinstance(value, dict):
        return {str(k): _clean(v, secrets) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_clean(v, secrets) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact(str(value), secrets)


class MetricsLog:
    def __init__(
        self,
        path: Path,
        *,
        secrets: Iterable[str] = (),
        clock: Callable[[], float] = time.time,
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._file: IO[str] | None = path.open("a", encoding="utf-8")
        self._secrets = tuple(secrets)
        self._clock = clock
        self._lock = threading.Lock()

    def write(self, kind: str, **fields: Any) -> None:
        row = {"t": round(self._clock(), 3), "kind": kind, **_clean(fields, self._secrets)}
        line = json.dumps(row, ensure_ascii=False)
        with self._lock:
            if self._file is None:
                return
            try:
                self._file.write(line + "\n")
                self._file.flush()
            except OSError:
                log.exception("metrics: write failed")

    def close(self) -> None:
        with self._lock:
            if self._file is not None:
                self._file.close()
                self._file = None


def session_path(directory: Path = DEFAULT_DIR, now: datetime | None = None) -> Path:
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    return directory / f"session-{stamp}.jsonl"


# --------------------------------------------------------------------------- machine (S10)
def cpu_name() -> str:
    """The CPU's marketing name ("12th Gen Intel(R) Core(TM) i5-12450H"). Fast: the registry on
    Windows, /proc/cpuinfo on Linux, else whatever ``platform`` knows."""
    if sys.platform == "win32":
        try:
            import winreg

            key = winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
            )
            with key:
                return str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()
        except OSError:
            pass
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or platform.machine() or "unknown CPU"


def os_name() -> str:
    """platform.platform() calls Windows 11 "Windows-10"; the build number tells them apart."""
    if sys.platform == "win32":
        build = sys.getwindowsversion().build
        return f"Windows {'11' if build >= 22000 else '10'} build {build}"
    return platform.platform(terse=True)


def machine_info() -> dict[str, Any]:
    """Fields of the ``session_start`` row that describe the machine (no host or user name)."""
    return {"cpu": cpu_name(), "logical_cpus": os.cpu_count(), "os": os_name()}


# --------------------------------------------------------------------------- interactions (S10)
Modality = Literal["voice", "gesture", "hotkey", "button"]

# Actions too frequent or too trivial to be "the last action" Ctrl+Alt+X marks.
QUIET_ACTIONS = frozenset({"input.move_to"})
# A command that types text: the transcript holds that text, so it is not logged.
TEXT_INTENTS = frozenset({"input.type"})
# Gesture-chip names that are not a gesture (nothing to log).
NOT_GESTURES = frozenset({"OFF", "NO CAMERA", "READY", "NONE", "PAUSED", ""})
WITHHELD = None  # raw text that is not logged is written as null, with ``raw_withheld``


def _ms(seconds: float | None) -> float | None:
    return None if seconds is None else round(seconds * 1000, 1)


@dataclass(frozen=True)
class VoiceOutcome:
    """What the voice agent did with one final transcript (grace/legacy_voice.py)."""

    text: str
    mode: str  # command | dictation
    route: str  # grammar | followup | router | dictation
    intents: tuple[str, ...] = ()
    provider: str | None = None  # LLM provider that answered (route router)
    ok: bool | None = None
    intent_s: float | None = None  # transcript -> intents decided (grammar or LLM)
    action_s: float | None = None  # running the intents (executor, app handlers)


@dataclass
class _VoiceStages:
    vad_s: float | None
    stt_s: float | None
    engine: str | None
    eos_t: float  # perf_counter when the end of speech was decided


@dataclass
class _Episode:
    """One gesture activation, open until the next gesture starts and its results are in."""

    id: int
    name: str
    start: float  # perf_counter
    t_wall: float
    end: float | None = None
    intents: list[str] = field(default_factory=list)
    oks: list[bool] = field(default_factory=list)
    latencies_s: list[float] = field(default_factory=list)
    last_action: float | None = None  # perf_counter of the last non-quiet action

    @property
    def markable(self) -> bool:
        return any(name not in QUIET_ACTIONS for name in self.intents)


@dataclass(frozen=True)
class Marked:
    id: int
    modality: str
    what: str  # intent or gesture name, for the "Marked ... as wrong" reply


def _summary_intent(intents: Sequence[str]) -> str | None:
    """The one intent a row is filed under: the first non-quiet one (else the first)."""
    for name in intents:
        if name not in QUIET_ACTIONS:
            return name
    return intents[0] if intents else None


class InteractionLog:
    """Builds ``interaction`` rows from hooks on several threads (STT, intent, camera,
    executor, keyboard hook). Every method is quick and never raises into the caller.

    ``clock`` is perf_counter: the same clock as the voice pipeline's end-of-speech time and
    the executor's submit time. ``settle_s``: an ended gesture is written once no result for it
    can still arrive (results normally come within milliseconds).
    """

    def __init__(
        self,
        metrics: Metrics,
        *,
        keep_text: bool = True,
        clock: Callable[[], float] = time.perf_counter,
        wall: Callable[[], float] = time.time,
        settle_s: float = 1.0,
    ) -> None:
        self.metrics = metrics
        self.keep_text = keep_text
        self._clock = clock
        self._wall = wall
        self.settle_s = settle_s
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._stages: dict[int, _VoiceStages] = {}  # utterance id -> STT stage
        self._current_utt: int | None = None
        self._episode: _Episode | None = None
        self._ended: list[_Episode] = []  # ended, waiting for late results
        self._last_marked: tuple[float, Marked] | None = None  # (when, what) Ctrl+Alt+X targets
        self.written = 0

    # ------------------------------------------------------------------ writing
    def _write(self, **row: Any) -> None:
        try:
            self.metrics.write("interaction", **row)
            self.written += 1
        except Exception:  # noqa: BLE001 - metrics must never break the app
            log.exception("metrics: interaction row failed")

    def _remember(self, when: float, marked: Marked) -> None:
        if self._last_marked is None or when >= self._last_marked[0]:
            self._last_marked = (when, marked)

    def _raw(self, text: str, mode: str, intents: Sequence[str]) -> tuple[str | None, str | None]:
        """(raw text to log, why it is withheld)."""
        if mode == "dictation":
            return WITHHELD, "dictation"
        if TEXT_INTENTS.intersection(intents):
            return WITHHELD, "typed text"
        if not self.keep_text:
            return WITHHELD, "metrics_text off"
        return text, None

    # ------------------------------------------------------------------ voice
    def voice_heard(
        self,
        utt_id: int,
        *,
        vad_s: float | None,
        stt_s: float | None,
        engine: str | None,
        eos_t: float,
    ) -> None:
        """STT thread: the final transcript of utterance ``utt_id`` is ready."""
        with self._lock:
            self._stages[utt_id] = _VoiceStages(vad_s, stt_s, engine, eos_t)
            while len(self._stages) > 32:  # utterances that never became a command
                del self._stages[next(iter(self._stages))]

    def voice_start(self, utt_id: int | None) -> None:
        """Intent thread: utterance ``utt_id``'s command is about to run."""
        with self._lock:
            self._current_utt = utt_id

    def voice_done(self, outcome: VoiceOutcome) -> int:
        """Intent thread: the agent finished a command. Writes the row; returns its id."""
        now = self._clock()
        with self._lock:
            utt, self._current_utt = self._current_utt, None
            stages = self._stages.pop(utt, None) if utt is not None else None
            iid = next(self._ids)
        raw, withheld = self._raw(outcome.text, outcome.mode, outcome.intents)
        vad_s = stages.vad_s if stages else None
        total_s = (now - stages.eos_t) + (vad_s or 0.0) if stages and stages.eos_t else None
        intent = _summary_intent(outcome.intents)
        self._write(
            id=iid,
            modality="voice",
            raw=raw,
            raw_withheld=withheld,
            mode=outcome.mode,
            route=outcome.route,
            intent=intent,
            intents=list(outcome.intents),
            provider=outcome.provider,
            engine=stages.engine if stages else None,
            vad_ms=_ms(vad_s),
            stt_ms=_ms(stages.stt_s if stages else None),
            intent_ms=_ms(outcome.intent_s),
            action_ms=_ms(outcome.action_s),
            total_ms=_ms(total_s),
            ok=outcome.ok,
        )
        if outcome.mode == "command" and outcome.intents:
            with self._lock:
                self._remember(now, Marked(iid, "voice", intent or outcome.route))
        return iid

    # ------------------------------------------------------------------ gestures
    def gesture_changed(self, name: str) -> None:
        """Camera thread: the status-chip gesture name changed."""
        now = self._clock()
        with self._lock:
            current = self._episode
            if name == "DRAG" and current is not None and current.name == "CLICK":
                current.name = "DRAG"  # a held pinch: the same activation
                return
            if current is not None:
                current.end = now
                self._ended.append(current)
                self._episode = None
            if name not in NOT_GESTURES:
                self._episode = _Episode(next(self._ids), name, now, self._wall())
        self.flush()

    def gesture_result(self, name: str, ok: bool, submitted: float | None) -> None:
        """Executor thread: an action a gesture asked for ran. ``submitted``: when the camera
        thread submitted it (perf_counter; the executor's ``last_submit_t``)."""
        now = self._clock()
        t = submitted if submitted is not None else now
        with self._lock:
            episode = self._episode_at(t)
            if episode is not None:
                episode.intents.append(name)
                episode.oks.append(ok)
                episode.latencies_s.append(max(0.0, now - t))
                if name not in QUIET_ACTIONS:
                    episode.last_action = now
                    self._remember(now, Marked(episode.id, "gesture", episode.name))
        self.flush()

    def _episode_at(self, t: float) -> _Episode | None:
        for episode in reversed(self._ended):
            if episode.start <= t < (episode.end or float("inf")):
                return episode
        current = self._episode
        if current is not None and t >= current.start:
            return current
        return None

    def flush(self, *, force: bool = False) -> None:
        """Write ended gestures whose results are all in (``force``: all of them, and the open
        one too: shutdown)."""
        now = self._clock()
        with self._lock:
            ready = [e for e in self._ended if force or now - (e.end or now) >= self.settle_s]
            self._ended = [e for e in self._ended if e not in ready]
            if force and self._episode is not None:
                self._episode.end = now
                ready.append(self._episode)
                self._episode = None
        for episode in ready:
            self._write_episode(episode)

    def _write_episode(self, e: _Episode) -> None:
        lat = sorted(e.latencies_s)
        first = e.latencies_s[0] if e.latencies_s else None
        self._write(
            id=e.id,
            modality="gesture",
            raw=e.name,
            gesture=e.name,
            intent=_summary_intent(e.intents),
            intents=sorted(set(e.intents)),
            actions=len(e.intents),
            held_ms=_ms((e.end or e.start) - e.start),
            action_ms=_ms(first),  # first action: submitted -> done
            action_max_ms=_ms(lat[-1]) if lat else None,
            total_ms=_ms(first),
            ok=all(e.oks) if e.oks else None,
            started=round(e.t_wall, 3),
        )

    # ------------------------------------------------------------------ hotkeys / buttons
    def hotkey(self, name: str, *, source: str = "hotkey", handler_s: float | None = None) -> int:
        """Keyboard hook thread (or the Qt thread for a button): one press was handled."""
        with self._lock:
            iid = next(self._ids)
        modality = "button" if source == "button" else "hotkey"
        self._write(
            id=iid,
            modality=modality,
            raw=name,
            intent=name,
            action_ms=_ms(handler_s),
            total_ms=_ms(handler_s),
            ok=True,
        )
        return iid

    # ------------------------------------------------------------------ Ctrl+Alt+X
    def last_markable(self) -> tuple[Marked, float] | None:
        """(the last voice command or gesture that did something, seconds since it did), or
        None. Ctrl+Alt+X (grace/runtime.py) writes the ``marked_wrong`` row naming its id."""
        with self._lock:
            last = self._last_marked
        if last is None:
            return None
        when, marked = last
        return marked, max(0.0, self._clock() - when)

    def close(self) -> None:
        self.flush(force=True)
