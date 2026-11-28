# Overlay and feedback results (M7 acceptance)

Gate (docs/PLAN.md section 8): GRACE's state is always visible without any window; a 1-minute
screen capture shows voice and gesture feedback on the overlay.

## Measured during S08 (base machine, i5-12450H, 2026-11-29)

| What | Result | How |
|---|---|---|
| `speak_async` returns | 0.01 ms | SAPI worker, reply queued while another is spoken |
| Stop while speaking (SAPI, Zira) | 89 ms to silent | `stop()` 0.8 s into a long reply, until `is_speaking()` is false |
| Stop while speaking (Piper) | 262 ms to silent | same; the next sentence is being synthesised when the stop arrives |
| Piper voice load | 3.0–3.5 s (on the TTS thread, not at start-up) | `en_US-ljspeech-medium`, 4 intra-op threads |
| Piper synthesis | 235 ms for 1.5 s of audio; 360 ms for 4.1 s | real-time factor 0.09–0.16 |
| Queued reply after a stop | never spoken | generation counter (`tests/test_tts.py`) |
| Overlay walkthrough | every state rendered, dark and high contrast, bottom-right and top-left | `scripts/overlay_demo.py --snapshots` |

The volume was 0 for the speech timings (real SAPI / audio device, nothing audible).

## Rehearse first (no mic, no camera)

```bash
uv run python scripts/overlay_demo.py              # 60 s scripted walkthrough, settings.yaml look
uv run python scripts/overlay_demo.py --theme high_contrast --text-scale 1.5 --corner top_left
```

It shows every state the capture needs (wake pulse, partial/final/reply colours, paged long
reply, gesture names, push-to-talk, pending confirmation, history panel, dictation, camera
missing, mic off). Use it to check the look on the demo screen and to set up the recorder.

## The capture (real app)

1. Base machine, built-in mic and webcam, normal room light. Close windows with private content.
2. Start a screen recorder for the whole primary screen: Windows Snipping Tool > Record, or OBS
   (Display Capture). The overlay is a set of normal top-level windows, so both capture it. Game
   Bar (Win+Alt+R) records only one app, so it does not.
3. `uv run python -m grace`, then within one minute:
   - say the wake word (or "listen, ..."): tone + chip pulse; "Wake heard", LISTENING;
   - "open notepad": grey partial text while you speak, then white "You:", accent "GRACE:", done tone;
   - a question ("what is the capital of France and tell me about it"): `Cloud: groq` on the
     chip, the long answer pages through two lines at a time; press Ctrl+Alt+M during the answer:
     speech stops at once, chip shows `Mic off`; press it again;
   - Ctrl+Alt+G: gesture button turns green; show index up (`MOVE`), pinch (`CLICK`),
     two fingers (`SCROLL`), three fingers (`BRIGHTNESS`), thumb + two (`VOLUME`);
   - hold Ctrl+Alt+Space, say "shut down the computer", release: rising tone, chip shows
     `CONFIRM SHUTDOWN? Ctrl+Alt+Y`; say "no";
   - Ctrl+Alt+H: history panel with the last turns; Ctrl+Alt+H again.
4. Save the recording (not in the repo: it is large) and put its link in the table.

## Run 1

Date: ____  Tester: ____  Machine: ____  Recording: ____

| # | Check | Expected | Result | Notes |
|---|---|---|---|---|
| 1 | 1-minute capture | voice and gesture feedback visible on the overlay throughout | | |
| 2 | Partial / final / reply | grey italics while speaking, white when final, accent for GRACE | | |
| 3 | Subtitle size | never more than 2 lines; long answers page, nothing cut off | | |
| 4 | Subtitle fade | fades about 4 s after the last page | | |
| 5 | Wake word | listening tone + chip outline pulses twice; `Wake heard` | | |
| 6 | Status chip | mic, wake, gesture name, provider (`Local` / `Cloud: ...`) always correct | | |
| 7 | Mic hotkey during speech | speech stops within ~0.1 s; mic toggles as usual | | |
| 8 | Earcons | listening, done, not understood (say nonsense with the network off), confirm needed | | |
| 9 | History (Ctrl+Alt+H) | last 10 turns, small, translucent, never covers the subtitle | | |
| 10 | High contrast + text 1.5x (`ui:` in settings.yaml) | readable, buttons larger, white outlines | | |
| 11 | Chip corner top_left (`ui.chip_corner`) | chip and buttons top-left, history below, subtitle unchanged | | |
| 12 | Overlay never takes focus | typing in Notepad continues while subtitles update | | |
