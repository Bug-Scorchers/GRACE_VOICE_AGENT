# GRACE demo script (M9)

The scripted demo, about 6 minutes, with what the overlay must show at each step. Rehearse it
three times on the base machine (see "Rehearsals" at the end). On demo day, run it on the demo
laptop.

Overlay reminder: the **subtitle** (bottom centre) shows `You: …` for what GRACE heard and
`GRACE: …` for the reply, and fades about 4 s after the last line. The **chip** (bottom right)
shows `● Mic on/off`, `● Wake armed/heard/off`, `● Gesture: <name>/off`, a mode
(`LISTENING`, `DICTATION`, `PUSH-TO-TALK`), a pending `CONFIRM …?` and the provider (`Local` or
`Cloud: groq`).

## T-30 minutes: setup

1. Plug the laptop in. Windows power mode: **Best performance**. Close Teams, OneDrive sync,
   browser tabs with sound.
2. `settings.yaml`:
   - `demo_mode: true`. Or start with `--demo`, which does the same.
   - `inference.threads`: **4** on the base machine (i5-12450H), **6** on the demo laptop
     (Ryzen 5 5500U).
   - `demo.cursor_speed`: the value the rehearsals settled on (`slow` / `medium` / `fast`).
   - `demo.notification_apps: ["Windows PowerShell"]`. Only the test toast gets announced, never
     a private WhatsApp or mail notification.
3. Local speech to text, once per machine:
   `uv sync --extra stt-local --extra tts-piper` and
   `uv run python scripts/fetch_models.py --stt-local`.
   With it, voice works with the network down.
4. Open a long web page or PDF in a browser window, for the scroll step.
5. `uv run python scripts/demo_check.py`. It must end with **GREEN**. The two WARNs that are
   acceptable on stage are a cloud provider being unreachable (offline-first still works) and
   "no hand seen".
6. Open a second terminal for the notification step and type the command now, without pressing
   Enter: `uv run python scripts/show_toast.py`.

## The run

Start: `uv run python -m grace --demo --label demo`, or `--label rehearsal-N` for a rehearsal.
Gestures start off. The camera is only open while they are on.

| # | Do | Say / show / press | Subtitle must show | Chip must show |
|---|---|---|---|---|
| 1 | Start GRACE | (wait for the voice) | `GRACE: GRACE is ready. Say listen, or hold Control Alt Space.` | `● Mic on ● Wake armed ● Gesture: off  Cloud: groq` |
| 2 | Open an app | "Listen, open notepad" | `You: open notepad` then `GRACE: Opening notepad.` | `Wake heard`, `LISTENING` while speaking; Notepad opens |
| 3 | Dictation | "dictate" | `GRACE: Starting dictation mode. Say 'stop dictation' when you're done.` | `DICTATION` |
| 4 | Type by voice | "Hello examiners, this is GRACE." | `You: Hello examiners, this is GRACE.` | the sentence appears in Notepad |
| 5 | Leave dictation | "stop dictation" | `GRACE: Dictation mode stopped` | `DICTATION` gone |
| 6 | Exact volume | "volume 40" | `GRACE: Volume set to 40 percent.` | |
| 7 | Follow-up | "a bit louder" | `GRACE: Volume 45 percent.` | |
| 8 | Undo | "undo that" | `GRACE: Volume 40 percent.` | |
| 9 | Brightness | "brightness 60" | `GRACE: Brightness set to 60 percent.` | |
| 10 | Gestures on | **Ctrl+Alt+G** (or the camera button) | | `Gesture: READY` (camera light on) |
| 11 | Cursor | index finger up, move the hand | | `Gesture: MOVE`; the cursor follows the finger |
| 12 | Click | thumb to index tip, release quickly (on the browser window) | | `Gesture: CLICK`; exactly one click |
| 13 | Scroll | index + middle up, hand above / below where it started | | `Gesture: SCROLL`; the page scrolls, faster further from the start |
| 14 | Voice + gesture together | keep scrolling and say "Listen, volume 30" | `GRACE: Volume set to 30 percent.` | `Gesture: SCROLL` the whole time |
| 15 | Volume by hand | thumb + index + middle up, hand up then down | | `Gesture: VOLUME`; the Windows volume flyout moves |
| 16 | Pause | fist held 1 s, then open palm; then fist 1 s + open palm again | | `Gesture: FIST`, then `Gesture: PAUSED` (nothing moves); the second fist resumes: `Gesture: READY` |
| 17 | Gestures off | **Ctrl+Alt+G** | | `Gesture: off` (camera light off) |
| 18 | Notification | teammate presses Enter in the second terminal | earcon, `GRACE: Windows PowerShell: GRACE test. This is a test notification.` (also spoken) | |
| 19 | Read it again | "Listen, read my notifications" | `GRACE:` reads the test notification | |
| 20 | Free question (cloud) | "Listen, what is the capital of Japan?" | `GRACE:` a one-line answer naming Tokyo | `Cloud: groq` (or `Cloud: gemini` after a fallback) |
| 21 | Risky action | "shut down the computer" | `GRACE: Confirm shutdown? Say yes or press Ctrl+Alt+Y.` | `CONFIRM SHUTDOWN? ctrl+alt+y` |
| 22 | Cancel it | "no" (**never "yes" on stage**) | `GRACE: Cancelled shutdown.` | `CONFIRM` gone |
| 23 | History | **Ctrl+Alt+H**, then again | a translucent panel with the last 10 turns, then it hides | |
| 24 | Panic stop | **Ctrl+Alt+Q** | `GRACE: Stopped. Mic and gestures are off.` | `● Mic off ● Wake off ● Gesture: off` |
| 25 | Back on | **Ctrl+Alt+M** | | `● Mic on ● Wake armed` |
| 26 | End | "Listen, exit" (or Ctrl+C in the console) | GRACE says goodbye and closes | |

What each step proves: 2-9 fixed commands with no LLM and no network (with the local STT
engine). 11-16 gestures. 14 both at once, in one process. 18-19 the notification reader with
the demo filter. 20 the cloud router. 21-22 exact phrasing plus confirmation for risky actions.
23-25 hotkeys as the primary control.

### If something goes wrong on stage

| Problem | Do this |
|---|---|
| The wake word is not heard | Hold **Ctrl+Alt+Space** and say the command (push-to-talk needs no wake word) |
| Anything runs away (cursor, scroll) | **Ctrl+Alt+Q**, then turn mic / gestures back on with Ctrl+Alt+M / Ctrl+Alt+G |
| Step 20 says `I can't reach an assistant right now. Fixed commands still work.` | Say so: that is offline-first working. Carry on with step 21 |
| A wrong action ran | Rehearsal: press **Ctrl+Alt+X** at once (it is logged). Demo: "undo that" if it was volume / brightness |
| Camera shows `Gesture: NO CAMERA` | Another app holds the camera: close it; GRACE retries every 2 s |

## Rehearsals (acceptance: three, logged, on the base machine)

1. Run the whole table above with `uv run python -m grace --demo --label rehearsal-1`. Then
   `rehearsal-2` and `rehearsal-3`.
2. During a rehearsal, press **Ctrl+Alt+X** straight after every action that did the wrong
   thing: a wrong command, a misheard word, an extra click, a scroll that went the wrong way.
   That marks the last voice command or gesture as wrong in the log, and the overlay confirms
   with `Marked <what> as wrong.` Commands that failed outright are counted without it.
3. After the third: `uv run python scripts/report.py --label rehearsal`. That writes
   docs/results/report.md: accuracy and latency (median, p90) per modality, per gesture, per
   speech-to-text engine and per LLM provider, and the machine and thread count for each run.
4. Commit report.md. The JSONL logs stay in `logs/metrics/`, which is git-ignored.

Privacy: the log keeps what was said for each command, so the report can list the failures.
Dictated text and "type …" commands are never logged, and notification text is never logged.
`runtime.metrics_text: false` keeps every transcript out of the log.
