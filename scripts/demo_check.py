"""60-second preflight before a demo (S10 / M9). Run it on the demo laptop before every demo.

    uv run python scripts/demo_check.py            # everything (asks you to speak, then to
                                                   # show your hand to the camera)
    uv run python scripts/demo_check.py --demo     # judge as if demo_mode were on
    uv run python scripts/demo_check.py --no-network
    uv run python scripts/demo_check.py --verbose  # every doctor line, not only problems

Checks, in this order (the ones that need you come first):

    demo settings   demo mode on, inference.threads right for this CPU (4 on the i5-12450H,
                    6 on the Ryzen 5 5500U, never the logical count), a local STT engine
    power           on mains power (battery saver slows inference)
    mic level       3 s from the configured mic: Silero VAD must hear speech, not too quiet,
                    not clipping
    camera+gesture  MediaPipe Hands on the configured camera: one processed frame (a hand is
                    reported, not required)
    stt round trip  tests/fixtures/audio/one_command.wav through the engine demo mode would use;
                    the fixed grammar must read "open notepad" from the text
    doctor          `python -m grace doctor` without hardware and network (they are above/below)
    providers       the LLM / tool keys answer a request that spends no quota (model list).
                    Replaces the old llama-server ping: there is no local LLM since 2026-11-26
                    (docs/PLAN.md section 6). Cloud problems are WARN: fixed commands, gestures
                    and hotkeys work offline.

Exit code 0 when nothing FAILs (green). WARN never fails the run. Nothing is logged or uploaded
except the fixture audio (when the speech-to-text engine is Groq) and the provider pings.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from grace.doctor import (  # noqa: E402
    FAIL,
    NOT_CONFIGURED,
    PASS,
    WARN,
    Result,
    check_reachability,
    run_checks,
)

BUDGET_S = 60.0
FIXTURE = ROOT / "tests" / "fixtures" / "audio" / "one_command.wav"
EXPECTED_INTENT = ("apps.open", "notepad")

# CPU name fragment -> inference.threads (docs/PLAN.md section 2).
THREADS_FOR_CPU: tuple[tuple[str, int], ...] = (("i5-12450H", 4), ("Ryzen 5 5500U", 6))

QUIET_PEAK_DB = -30.0  # speech peaking below this is too quiet for reliable STT
SILENT_PEAK_DB = -45.0  # nothing reached the mic (muted, wrong device)
CLIP_PEAK_DB = -0.5  # at / near full scale: clipping


# --------------------------------------------------------------------------- pure judgements
def expected_threads(cpu: str) -> int | None:
    for fragment, threads in THREADS_FOR_CPU:
        if fragment.lower() in cpu.lower():
            return threads
    return None


def judge_threads(cpu: str, threads: int, logical: int | None) -> Result:
    name = "inference threads"
    if logical and threads >= logical:
        return Result(name, FAIL, f"{threads} = every logical CPU; never use that (PLAN 2)")
    want = expected_threads(cpu)
    if want is None:
        return Result(name, WARN, f"{threads} on an unlisted CPU ({cpu}): bench_threads.py")
    if threads != want:
        return Result(name, WARN, f"{threads}; set inference.threads: {want} for {cpu}")
    return Result(name, PASS, f"{threads} ({cpu})")


def judge_demo_mode(on: bool, forced: bool) -> Result:
    if on:
        how = "--demo given" if forced else "demo_mode: true"
        return Result("demo mode", PASS, how)
    return Result(
        "demo mode", WARN, "off: set demo_mode: true in settings.yaml or start with --demo"
    )


def judge_local_stt(names: list[str], local: frozenset[str]) -> Result:
    """``names``: the command-mode engines demo mode would try, in order."""
    if not names:
        return Result("local stt", FAIL, "no speech-to-text engine can run")
    if names[0] in local:
        return Result("local stt", PASS, f"{names[0]} first (works offline)")
    if any(n in local for n in names):
        return Result("local stt", WARN, f"{names[0]} first; local engine only as fallback")
    return Result(
        "local stt",
        WARN,
        "none installed: voice needs network (uv sync --extra stt-local; "
        "scripts/fetch_models.py --stt-local)",
    )


def judge_power(ac_online: bool | None) -> Result:
    if ac_online is None:
        return Result("power", NOT_CONFIGURED, "power status unknown")
    if ac_online:
        return Result("power", PASS, "on mains power")
    return Result("power", WARN, "on battery: plug in (inference slows down on battery)")


def level_db(samples: np.ndarray) -> tuple[float, float]:
    """(RMS, peak) in dBFS of float samples in [-1, 1]; -120 for silence."""
    x = np.asarray(samples, dtype=np.float32).reshape(-1)
    if x.size == 0:
        return -120.0, -120.0
    rms = float(np.sqrt(np.mean(np.square(x))))
    peak = float(np.max(np.abs(x)))

    def db(v: float) -> float:
        return max(-120.0, 20 * float(np.log10(v))) if v > 0 else -120.0

    return db(rms), db(peak)


def judge_mic(peak_db: float, speech_ms: float, device: str) -> Result:
    name = "mic level"
    where = f"peak {peak_db:.0f} dBFS, speech {speech_ms:.0f} ms on {device}"
    if peak_db <= SILENT_PEAK_DB:
        return Result(name, FAIL, f"nothing heard ({where}): mic muted or wrong input_device?")
    if speech_ms < 300:
        return Result(name, FAIL, f"no speech heard ({where}): speak during the 3 s")
    if peak_db >= CLIP_PEAK_DB:
        return Result(name, WARN, f"clipping ({where}): lower the mic boost")
    if peak_db < QUIET_PEAK_DB:
        return Result(name, WARN, f"quiet ({where}): move closer or raise the mic level")
    return Result(name, PASS, where)


def judge_stt(engine: str, text: str, intent: tuple[str, str] | None, ms: float) -> Result:
    name = "stt round trip"
    got = f"{engine}: '{text}' in {ms:.0f} ms"
    if intent is None:
        return Result(name, FAIL, f"{got}: the grammar found no command")
    if intent != EXPECTED_INTENT:
        return Result(name, FAIL, f"{got}: read as {intent[0]} {intent[1]}")
    return Result(name, PASS, f"{got} -> {intent[0]} {intent[1]}")


def judge_frames(frames: int, hands: int, seconds: float, camera: int) -> Result:
    name = "camera + gesture"
    if frames == 0:
        return Result(name, FAIL, f"camera {camera}: no frame in {seconds:.1f} s")
    hand = f"hand seen in {hands}" if hands else "no hand seen (fine; show it to be sure)"
    return Result(name, PASS, f"camera {camera}: {frames} frames in {seconds:.1f} s, {hand}")


def judge_budget(seconds: float, budget: float = BUDGET_S) -> Result:
    status = PASS if seconds <= budget else WARN
    return Result("time", status, f"{seconds:.0f} s (budget {budget:.0f} s)")


# --------------------------------------------------------------------------- hardware steps
def ac_power() -> bool | None:
    if sys.platform != "win32":
        return None
    import ctypes

    class _Status(ctypes.Structure):
        _fields_ = [  # noqa: RUF012 - ctypes layout
            ("ACLineStatus", ctypes.c_ubyte),
            ("BatteryFlag", ctypes.c_ubyte),
            ("BatteryLifePercent", ctypes.c_ubyte),
            ("SystemStatusFlag", ctypes.c_ubyte),
            ("BatteryLifeTime", ctypes.c_ulong),
            ("BatteryFullLifeTime", ctypes.c_ulong),
        ]

    status = _Status()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
        return None
    return {0: False, 1: True}.get(status.ACLineStatus)


def check_mic(settings: Any, seconds: float = 3.0, say: Callable[[str], None] = print) -> Result:
    from grace.input.audio import FRAME_S, MicSource, SileroVad
    from grace.models import MODELS_DIR, SILERO_VAD

    try:
        mic = MicSource(settings.audio.input_device).start()
    except Exception as exc:  # noqa: BLE001
        return Result("mic level", FAIL, f"could not open the mic: {exc}")
    say(f"  >> Say 'GRACE, open notepad' now ({seconds:.0f} s)...")
    got: list[np.ndarray] = []
    try:
        end = time.perf_counter() + seconds
        while time.perf_counter() < end:
            frame = mic.read(timeout=0.2)
            if frame is not None:
                got.append(frame)
    finally:
        mic.stop()
    if not got:
        return Result("mic level", FAIL, "the mic delivered no audio")
    _, peak = level_db(np.concatenate(got))
    speech_ms = 0.0
    vad_path = MODELS_DIR / SILERO_VAD
    if vad_path.is_file():
        vad = SileroVad(vad_path)
        threshold = settings.audio.vad_threshold
        speech_ms = sum(FRAME_S * 1000 for f in got if vad.prob(f) >= threshold)
    else:
        speech_ms = float("nan")
    device = str(settings.audio.input_device or "default mic")
    if speech_ms != speech_ms:  # no VAD model: judge by level only
        return Result("mic level", WARN, f"peak {peak:.0f} dBFS; VAD model missing (fetch_models)")
    return judge_mic(peak, speech_ms, device)


def check_camera_gesture(
    settings: Any, seconds: float = 4.0, say: Callable[[str], None] = print
) -> Result:
    from grace.input.gestures import open_mediapipe_tracker

    gs = settings.gestures
    say("  >> Show your hand to the camera...")
    started = time.perf_counter()
    try:
        tracker = open_mediapipe_tracker(gs)
    except Exception as exc:  # noqa: BLE001
        return Result("camera + gesture", FAIL, f"camera {gs.camera_index}: {exc}")
    frames = hands = 0
    try:
        while time.perf_counter() - started < seconds:
            frame = tracker.read()
            if frame is None:
                continue
            frames += 1
            hands += frame.hand is not None
            if hands >= 3:
                break
    finally:
        tracker.close()
    return judge_frames(frames, hands, time.perf_counter() - started, gs.camera_index)


def check_stt_round_trip(settings: Any) -> Result:
    from grace.input.audio import frames, load_wav
    from grace.input.stt import build_stt_router
    from grace.input.stt.base import transcribe
    from grace.intent.grammar import default_grammar

    router = build_stt_router(settings)
    engine = router.engine_for(dictation=False)
    if engine is None:
        return Result("stt round trip", FAIL, "; ".join(router.reasons()) or "no engine")
    started = time.perf_counter()
    try:
        final, _ = transcribe(engine, frames(load_wav(FIXTURE)))
    except Exception as exc:  # noqa: BLE001
        return Result("stt round trip", FAIL, f"{engine.name}: {type(exc).__name__}: {exc}")
    ms = (time.perf_counter() - started) * 1000
    intent = default_grammar().parse(final.text)
    key = None
    if intent is not None:
        key = (intent.name, str(next(iter(intent.args.values()), "")).lower())
    return judge_stt(final.engine, final.text.strip(), key, ms)


def local_stt_result(settings: Any) -> Result:
    from grace.input.stt import LOCAL_ENGINES, build_stt_router

    router = build_stt_router(settings)
    return judge_local_stt(router.names_for(dictation=False), LOCAL_ENGINES)


# --------------------------------------------------------------------------- main
def _step(results: list[Result], title: str, fn: Callable[[], Result | list[Result]]) -> None:
    print(f"- {title}")
    try:
        out = fn()
    except Exception as exc:  # noqa: BLE001 - a crashing check is a FAIL, not a crash
        out = Result(title, FAIL, f"check crashed: {type(exc).__name__}: {exc}")
    for r in out if isinstance(out, list) else [out]:
        results.append(r)
        print(f"    [{r.status:^14}] {r.name}: {r.detail}")


def doctor_summary(results: list[Result], verbose: bool) -> list[Result]:
    """The doctor's problems (or every line with ``verbose``) plus one summary line."""
    # Hardware is checked by this script's own steps: drop the doctor's "skipped" lines.
    results = [r for r in results if not r.detail.startswith("skipped (--no-hardware)")]
    shown = results if verbose else [r for r in results if r.status in (FAIL, WARN)]
    fails = sum(r.status == FAIL for r in results)
    warns = sum(r.status == WARN for r in results)
    passes = sum(r.status == PASS for r in results)
    status = FAIL if fails else PASS
    summary = Result("doctor", status, f"{passes} PASS, {warns} WARN, {fails} FAIL")
    return [*shown, summary]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--demo", action="store_true", help="judge as if demo_mode were on")
    parser.add_argument("--no-network", action="store_true", help="skip the provider pings")
    parser.add_argument("--mic-seconds", type=float, default=3.0)
    parser.add_argument("--verbose", action="store_true", help="show every doctor line")
    args = parser.parse_args(argv)

    from grace.config import ConfigError, apply_demo, load_settings
    from grace.metrics.log import machine_info

    started = time.perf_counter()
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"settings.yaml is invalid: {exc}")
        return 1
    if args.demo:
        settings = apply_demo(settings.model_copy(update={"demo_mode": True}))
    machine = machine_info()
    print(f"GRACE demo check on {machine['cpu']} ({machine['os']})\n")

    results: list[Result] = []
    threads = settings.inference.threads
    cpus = machine["logical_cpus"]

    def demo_settings() -> list[Result]:
        return [
            judge_demo_mode(settings.demo_mode, args.demo),
            judge_threads(machine["cpu"], threads, cpus),
            local_stt_result(settings),
        ]

    _step(results, "demo settings", demo_settings)
    _step(results, "power", lambda: judge_power(ac_power()))
    _step(results, "microphone", lambda: check_mic(settings, args.mic_seconds))
    _step(results, "camera and one gesture frame", lambda: check_camera_gesture(settings))
    _step(results, "speech to text round trip", lambda: check_stt_round_trip(settings))
    _step(
        results,
        "doctor (offline checks)",
        lambda: doctor_summary(run_checks(hardware=False, network=False), args.verbose),
    )
    if not args.no_network:
        _step(results, "providers (ping, no quota spent)", check_reachability)
    elapsed = time.perf_counter() - started
    results.append(judge_budget(elapsed))

    fails = [r for r in results if r.status == FAIL]
    warns = [r for r in results if r.status == WARN]
    print(f"\nTook {elapsed:.0f} s. ", end="")
    if fails:
        print(f"NOT READY: {len(fails)} FAIL, {len(warns)} WARN.")
        for r in fails:
            print(f"  FAIL {r.name}: {r.detail}")
        return 1
    print(f"GREEN: ready for the demo ({len(warns)} WARN).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
