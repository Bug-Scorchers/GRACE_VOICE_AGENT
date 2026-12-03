# Notification reader results (M8 acceptance)

Gate (docs/PLAN.md section 8): a test toast and a real WhatsApp Desktop message are both
announced on the base machine.

## Measured during S09 (base machine, i5-12450H, Windows 11 build 26300, 2026-12-03)

| What | Result | How |
|---|---|---|
| Notification access, unpackaged `python -m grace` | **allowed** (asked once, 11 ms) | `UserNotificationListener.request_access_async` from the notification thread |
| Change event (`add_notification_changed`) | fails: "Element not found" | why GRACE polls |
| One poll, 36 notifications in Action Center | ~200 ms wall, ~95-100 ms CPU | 20 polls; cost is inside the WinRT call and grows with Action Center size |
| GRACE process CPU, idle, poll every 1 s | 10.5 % of one core, 0.9 % of the machine | `--dry-run --no-voice`, 45 notifications in Action Center |
| Test toast -> announced (listener) | within 1 poll; 1.8 s after launching `show_toast.py` (incl. ~1 s Python start) | `scripts/show_toast.py`, live center |
| Test toast -> announced (OCR fallback, `source: ocr`) | 4.2 s after launch; text exactly right | pop-up must settle for one poll before OCR |
| OCR card crop | 131 ms per pop-up (pure Python, once per pop-up) | `card_box` on a 594x228 window picture |
| Existing notifications at start | 45 found, none announced | baseline poll |
| Metrics row | `{"kind": "notification", "app": "Windows PowerShell", "verdict": "announce", "source": "listener", "chars": 15}` | no text without `log_notification_text` |
| Live hardware test | passed | `uv run pytest tests/test_notifications.py -m hardware` |

Not yet done: the real WhatsApp Desktop message (needs a second phone; see below). WhatsApp
Desktop notifications are visible to the listener on this machine (display name `WhatsApp`,
AUMID `5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App`); some of the ones already in Action Center
had one text element only, which GRACE reads as "WhatsApp: <that text>".

## Manual acceptance (base machine)

1. `uv run python -m grace doctor`: `notifications` is PASS ("access allowed"). If it says denied:
   Settings > Privacy & security > Notifications > "Allow apps to access your notifications".
2. `uv run python -m grace`, wait for "GRACE is ready".
3. `uv run python scripts/show_toast.py --title "Rahul" --body "are you coming?"` in a second
   console. Expected within ~1 s of the pop-up: chime, subtitle "Windows PowerShell: Rahul. are
   you coming?", spoken.
4. From a second phone, send a WhatsApp message to the account signed in to WhatsApp Desktop
   (WhatsApp Desktop closed or minimised, its notifications on). Expected: "WhatsApp: <sender>
   says, <message>". WhatsApp's own setting "Show previews" off means Windows only gets
   "WhatsApp: <sender>" or a summary, and GRACE reads what Windows gets.
5. Say "what was that": the last one again. "Read my notifications": the latest 5, newest first.
6. "Mute notifications for 2 minutes", repeat step 3: no announcement; "read my notifications"
   still includes it. "Unmute notifications", repeat step 3: announced again.
7. OCR fallback: set `notifications.source: ocr`, restart GRACE, repeat step 3: announced after
   ~3-4 s with the same text. Put `source` back to `auto`.
8. Privacy: open the newest `logs/metrics/session-*.jsonl` and the console: the app name and
   verdict appear, the message text does not.

Record the results (date, machine, met / not met) below.

| Date | Machine | Test toast | WhatsApp message | OCR fallback | Notes |
|---|---|---|---|---|---|
| 2026-12-03 | base (agent run) | met (listener and OCR) | not run | met | WhatsApp needs a second phone |
