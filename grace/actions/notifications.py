"""Notification reader (M8): Windows notifications read aloud.

    source (Windows notification access, or OCR of the pop-up area)
      -> NotificationCenter thread: poll every ``poll_s``, dedupe by id
      -> verdict(): app allow / mute lists, "mute notifications", quiet hours, Focus, age
      -> hooks.announce(notice, "WhatsApp: Rahul says, are you coming?")   earcon + subtitle + TTS

Sources:
    WinsdkSource    winsdk ``UserNotificationListener``. Unpackaged apps get no change event
                    (``add_notification_changed`` fails with "Element not found"), so the
                    center polls ``get_notifications_async``. Access is requested once when
                    Windows has no answer yet; a "denied" is explained on the overlay.
    ToastOcrSource  fallback when access is denied: Tesseract (the existing ScreenReader code)
                    on the pop-up window ("New notification") while Windows shows one, once
                    the picture has settled.

Notifications already in Action Center when GRACE starts are history: "read my notifications"
reads them, but they are never announced.

Privacy: notification text is never logged, printed or written to metrics unless
``notifications.log_notification_text`` is true; logs carry the app name and the verdict only.
The voice agent also keeps the text out of the dialogue history that is sent to cloud LLMs.

Pure parts (parsing, wording, dedupe, filters, quiet hours, OCR line cleaning) test without
Windows; the sources take injected callables and have fakes in grace/actions/fakes.py.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from datetime import time as dt_time
from typing import Any, Literal, Protocol

from pydantic import Field

from grace.actions.registry import ActionArgs, ActionRegistry, ActionResult, NoArgs

log = logging.getLogger(__name__)

Access = Literal["allowed", "denied", "unspecified", "unavailable"]
Mode = Literal["auto", "listener", "ocr"]
Verdict = Literal["announce", "app_muted", "not_allowed", "stale", "muted", "quiet", "focus"]

# Apps whose toast title is the sender: "WhatsApp: Rahul says, are you coming?"
MESSAGING_APPS = frozenset(
    {
        "whatsapp",
        "telegram",
        "telegram desktop",
        "signal",
        "messenger",
        "microsoft teams",
        "teams",
        "discord",
        "slack",
        "skype",
        "instagram",
        "phone link",
    }
)
MAX_ANNOUNCE_AT_ONCE = 3  # a burst beyond this is summarised: "and 4 more notifications"

DENIED_HELP = (
    "Windows is not letting GRACE read notifications. To allow it, open Settings, Privacy and "
    "security, Notifications, and turn on 'Allow apps to access your notifications'."
)


# --------------------------------------------------------------------------- the notification
@dataclass(frozen=True)
class Notice:
    id: str
    app: str
    title: str = ""
    body: str = ""
    created: float = 0.0  # wall clock (time.time()); 0 = unknown
    app_id: str = ""  # AppUserModelID (listener only)
    source: str = "listener"


class SourceError(Exception):
    """A poll failed (timeout, Windows error). The center backs off and tries again."""


class AccessDenied(SourceError):
    """Notification access was withdrawn while GRACE was running."""


class NotificationSource(Protocol):
    name: str
    # True: fetch() returns everything currently in Action Center (dismissed ones disappear).
    # False: fetch() returns only what is new (OCR).
    snapshot: bool

    def access(self) -> Access:
        """Ask for access if Windows has no answer yet. Called on the center's thread."""
        ...

    def fetch(self) -> list[Notice]:
        """Oldest first. Raises SourceError / AccessDenied."""
        ...

    def focus_on(self) -> bool:
        """Windows Focus / do not disturb is on."""
        ...

    def close(self) -> None: ...


# --------------------------------------------------------------------------- parsing (pure)
_INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")
_WS = re.compile(r"\s+")


def clean_text(text: str | None) -> str:
    """Invisible marks (WhatsApp wraps names in them) removed, whitespace collapsed. Pure."""
    return _WS.sub(" ", _INVISIBLE.sub("", text or "")).strip()


def app_from_aumid(aumid: str) -> str:
    """Best-effort app name when Windows gives none.

    "5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App" -> "WhatsAppDesktop";
    "C:\\Tools\\thing.exe" -> "thing". Pure.
    """
    if not aumid:
        return ""
    head = aumid.split("!", 1)[0]
    if "_" in head and "." in head.split("_", 1)[0]:  # packaged: Publisher.Name_hash
        return head.split("_", 1)[0].split(".", 1)[1]
    tail = re.split(r"[\\/]", head)[-1]
    return re.sub(r"\.exe$", "", tail, flags=re.I)


def parse_notice(
    notice_id: str,
    app: str,
    texts: Iterable[str | None],
    created: float = 0.0,
    app_id: str = "",
    source: str = "listener",
) -> Notice:
    """Toast text elements -> Notice. The first element is the title, the rest the body.
    An element that only repeats the app name is dropped. Pure."""
    app = clean_text(app) or app_from_aumid(app_id) or "An app"
    parts = [t for t in (clean_text(x) for x in texts) if t and t.casefold() != app.casefold()]
    title = parts[0] if parts else ""
    body = join_sentences(parts[1:])
    return Notice(str(notice_id), app, title, body, created, app_id, source)


def join_sentences(parts: Sequence[str]) -> str:
    """["Hi", "are you there?"] -> "Hi. are you there?" (no doubled full stops). Pure."""
    out = ""
    for part in parts:
        if not out:
            out = part
        elif out[-1] in ".!?:;,":
            out = f"{out} {part}"
        else:
            out = f"{out}. {part}"
    return out


def shorten(text: str, limit: int) -> str:
    """Cut at a word boundary with "..." when longer than ``limit``. Pure."""
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0] if " " in text[:limit] else text[:limit]
    return cut.rstrip(" ,.;:") + "..."


def spoken(n: Notice, max_chars: int = 200) -> str:
    """What GRACE says and shows. Pure.

    WhatsApp, title "Rahul", body "are you coming?" -> "WhatsApp: Rahul says, are you coming?"
    Outlook, "Meeting moved", "Now at 3 pm"      -> "Outlook: Meeting moved. Now at 3 pm"
    """
    title = shorten(n.title, 80)
    body = shorten(n.body, max_chars)
    if not title and not body:
        return f"New notification from {n.app}."
    if title and body:
        if n.app.casefold() in MESSAGING_APPS:
            return f"{n.app}: {title} says, {body}"
        return f"{n.app}: {join_sentences([title, body])}"
    return f"{n.app}: {title or body}"


def summary_line(extra: int) -> str:
    return f"And {extra} more notification{'s' if extra != 1 else ''}."


# --------------------------------------------------------------------------- dedupe (pure)
class Deduper:
    """Remembers the last ``max_ids`` notification ids (Windows ids only grow, so the oldest
    can be forgotten safely)."""

    def __init__(self, max_ids: int = 2000) -> None:
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._max = max_ids

    def is_new(self, notice_id: str) -> bool:
        if notice_id in self._seen:
            self._seen.move_to_end(notice_id)
            return False
        self._seen[notice_id] = None
        while len(self._seen) > self._max:
            self._seen.popitem(last=False)
        return True

    def __len__(self) -> int:
        return len(self._seen)


# --------------------------------------------------------------------------- filters (pure)
def app_key(name: str) -> str:
    return " ".join(name.casefold().split())


def app_allowed(n: Notice, allow: frozenset[str], mute: frozenset[str]) -> bool | None:
    """True: allowed. False: on the mute list. None: not on a non-empty allow list.
    Names match whole (case-insensitive) on the display name or the AppUserModelID. Pure."""
    keys = {app_key(n.app), app_key(n.app_id)} - {""}
    if keys & mute:
        return False
    if allow and not keys & allow:
        return None
    return True


def in_quiet_hours(now: dt_time, start: dt_time, end: dt_time) -> bool:
    """[start, end) in local clock time; crosses midnight when start > end. Pure."""
    if start == end:
        return False
    if start < end:
        return start <= now < end
    return now >= start or now < end


@dataclass(frozen=True)
class Rules:
    allow: frozenset[str] = frozenset()
    mute_apps: frozenset[str] = frozenset()
    quiet: tuple[dt_time, dt_time] | None = None
    max_age_s: float = 120.0
    respect_focus: bool = True

    @classmethod
    def from_settings(cls, s: Any) -> Rules:
        q = s.quiet_hours
        return cls(
            allow=frozenset(app_key(a) for a in s.allow_apps if a.strip()),
            mute_apps=frozenset(app_key(a) for a in s.mute_apps if a.strip()),
            quiet=(q.start, q.end) if q is not None else None,
            max_age_s=s.max_age_s,
            respect_focus=s.respect_focus,
        )

    def listed(self, n: Notice) -> bool:
        """The app lists let GRACE handle this app at all (announce or read on request)."""
        return app_allowed(n, self.allow, self.mute_apps) is True


def verdict(
    n: Notice,
    rules: Rules,
    now: datetime,
    muted_until: float | None = None,
    focus_on: bool = False,
) -> Verdict:
    """Whether a NEW notification is announced, and if not, why. ``now`` is local time. Pure."""
    allowed = app_allowed(n, rules.allow, rules.mute_apps)
    if allowed is False:
        return "app_muted"
    if allowed is None:
        return "not_allowed"
    t = now.timestamp()
    if n.created and t - n.created > rules.max_age_s:
        return "stale"
    if muted_until is not None and t < muted_until:
        return "muted"
    if rules.quiet is not None and in_quiet_hours(now.time(), *rules.quiet):
        return "quiet"
    if focus_on and rules.respect_focus:
        return "focus"
    return "announce"


def describe_minutes(minutes: int) -> str:
    """60 -> "an hour", 90 -> "1 hour 30 minutes", 1 -> "1 minute". Pure."""
    hours, mins = divmod(minutes, 60)
    parts = []
    if hours:
        parts.append("an hour" if hours == 1 and not mins else f"{hours} hour{'s' * (hours > 1)}")
    if mins:
        parts.append(f"{mins} minute{'s' * (mins > 1)}")
    return " ".join(parts)


def clock_label(t: float) -> str:
    """Wall-clock seconds -> "4:15 PM" (local time)."""
    return datetime.fromtimestamp(t).strftime("%I:%M %p").lstrip("0")


# --------------------------------------------------------------------------- OCR helpers (pure)
# GRACE's own status chip sits in the same corner as Windows pop-ups; never read it as one.
_OWN_WORDS = frozenset({"mic", "wake", "gesture", "push-to-talk", "listening", "dictation"})


def card_box(
    rgb: bytes, width: int, height: int, tolerance: int = 3, fill: float = 0.6
) -> tuple[int, int, int, int] | None:
    """(left, top, right, bottom) of the pop-up card inside the pop-up window's picture.

    The window is larger than the card (a transparent margin for the shadow shows whatever is
    behind it). The card is one flat colour (dark or light theme) that covers most of the
    middle of the picture: take the most common colour there, then the columns and rows mostly
    in exactly that colour (per channel; a dark app behind the card can be the same grey).
    ``rgb`` is row-major, 3 bytes per pixel. None if no card. Pure.
    """
    if width < 8 or height < 8 or len(rgb) != 3 * width * height:
        return None

    def px(x: int, y: int) -> tuple[int, int, int]:
        i = 3 * (y * width + x)
        return rgb[i], rgb[i + 1], rgb[i + 2]

    x0, x1, y0, y1 = width // 4, 3 * width // 4, height // 4, 3 * height // 4
    counts: dict[tuple[int, int, int], int] = {}
    for y in range(y0, y1, 2):
        for x in range(x0, x1, 2):
            c = px(x, y)
            counts[c] = counts.get(c, 0) + 1
    bg = max(counts, key=lambda k: counts[k])

    def near(x: int, y: int) -> bool:
        return all(abs(a - b) <= tolerance for a, b in zip(px(x, y), bg, strict=True))

    rows_mid = range(y0, y1, 2)
    cols = [x for x in range(width) if sum(near(x, y) for y in rows_mid) >= fill * len(rows_mid)]
    if not cols:
        return None
    left, right = cols[0], cols[-1] + 1
    span = range(left, right, 2)
    rows = [y for y in range(height) if sum(near(x, y) for x in span) >= fill * len(span)]
    if not rows:
        return None
    return (left, rows[0], right, rows[-1] + 1)


_BUTTON_NOISE = frozenset({"x", "X", "...", "..", "…", "ooo", "aa", "a", "e", "eee"})


def clean_app_line(line: str) -> str:
    """The pop-up header "<icon> WhatsApp ··· ✕" as OCR reads it ("B� WhatsApp aa x") ->
    "WhatsApp": icon garbage in front and button marks behind removed. Pure."""
    words = line.split()
    while words and (len(words[0]) == 1 or not words[0].isalnum()):
        words.pop(0)
    while words and (words[-1] in _BUTTON_NOISE or not any(c.isalnum() for c in words[-1])):
        words.pop()
    return " ".join(words) or line


def is_own_overlay_line(line: str) -> bool:
    words = set(re.findall(r"[a-z][a-z\-]*", line.casefold()))
    return len(words & _OWN_WORDS) >= 2


def clean_ocr_lines(text: str) -> list[str]:
    """Tesseract output -> text lines of the pop-up: blank / icon noise and GRACE's own chip
    removed. Pure."""
    lines = []
    for raw in (text or "").splitlines():
        line = clean_text(raw).strip(" |~_-—=*•·")
        if sum(ch.isalnum() for ch in line) < 2 or is_own_overlay_line(line):  # keeps "hi", "ok"
            continue
        lines.append(line)
    return lines


def notice_from_ocr(lines: Sequence[str], created: float, serial: int = 0) -> Notice | None:
    """Windows 11 pop-up: app name, then title, then the message. Pure."""
    if not lines:
        return None
    digest = hashlib.sha1("\n".join(lines).casefold().encode()).hexdigest()[:12]
    title = lines[1] if len(lines) > 1 else ""
    body = " ".join(lines[2:])
    app = clean_app_line(lines[0])
    return Notice(f"ocr-{digest}-{serial}", app, title, body, created, source="ocr")


def frames_differ(a: bytes, b: bytes, threshold: float = 6.0) -> bool:
    """Mean absolute difference of two same-size grey thumbnails above ``threshold``. Pure."""
    if len(a) != len(b) or not a:
        return True
    return sum(abs(x - y) for x, y in zip(a, b, strict=True)) / len(a) > threshold


# --------------------------------------------------------------------------- winsdk source
class WinsdkSource:
    """Windows notification access through winsdk's UserNotificationListener.

    Every call happens on the center's thread: it joins the multithreaded apartment and runs
    its own asyncio loop for the WinRT async operations (each with a timeout).
    """

    name = "listener"
    snapshot = True

    def __init__(self, timeout_s: float = 5.0) -> None:
        self._timeout_s = timeout_s
        self._listener: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cache: dict[int, Notice] = {}

    def _setup(self) -> Any:
        if self._listener is None:
            from winsdk import _winrt
            from winsdk.windows.ui.notifications.management import UserNotificationListener

            try:
                _winrt.init_apartment(_winrt.MTA)
            except OSError:  # this thread already joined an apartment
                pass
            self._loop = asyncio.new_event_loop()
            self._listener = UserNotificationListener.current
        return self._listener

    def _await(self, operation: Any) -> Any:
        assert self._loop is not None

        async def wait() -> Any:
            return await operation

        try:
            return self._loop.run_until_complete(asyncio.wait_for(wait(), self._timeout_s))
        except TimeoutError as exc:
            try:
                operation.cancel()
            except Exception:  # noqa: BLE001
                pass
            raise SourceError(f"no answer from Windows within {self._timeout_s:.0f} s") from exc

    def access(self) -> Access:
        try:
            listener = self._setup()
        except ImportError:
            return "unavailable"
        status = int(listener.get_access_status())
        if status == 0:  # UNSPECIFIED: Windows has no answer yet, so ask (first run)
            try:
                status = int(self._await(listener.request_access_async()))
            except (OSError, SourceError) as exc:
                log.warning("notification access request failed: %s", exc)
                return "unspecified"
        return {1: "allowed", 2: "denied"}.get(status, "unspecified")  # type: ignore[return-value]

    def fetch(self) -> list[Notice]:
        from winsdk.windows.ui.notifications import NotificationKinds

        listener = self._setup()
        try:
            items = list(self._await(listener.get_notifications_async(NotificationKinds.TOAST)))
        except OSError as exc:
            if int(listener.get_access_status()) == 2:
                raise AccessDenied(str(exc)) from exc
            raise SourceError(str(exc)) from exc
        current: dict[int, Notice] = {}
        for item in items:
            try:
                key = int(item.id)
                notice = self._cache.get(key) or self._parse(item)
            except Exception:  # noqa: BLE001 - one odd notification must not stop the poll
                log.debug("unreadable notification skipped", exc_info=True)
                continue
            current[key] = notice
        self._cache = current
        return list(current.values())

    @staticmethod
    def _parse(item: Any) -> Notice:
        from winsdk.windows.ui.notifications import KnownNotificationBindings

        info = item.app_info
        name = info.display_info.display_name if info is not None and info.display_info else ""
        aumid = info.app_user_model_id if info is not None else ""
        texts: list[str] = []
        visual = item.notification.visual if item.notification is not None else None
        binding = visual.get_binding(KnownNotificationBindings.toast_generic) if visual else None
        if binding is not None:
            elements = binding.get_text_elements()
            texts = [e.text for e in elements] if elements is not None else []
        created = item.creation_time.timestamp()
        return parse_notice(str(item.id), name, texts, created, aumid)

    def focus_on(self) -> bool:
        try:
            from winsdk.windows.ui.notifications import ToastNotificationManager

            manager = ToastNotificationManager.get_default()
            return manager is not None and int(manager.notification_mode) != 0
        except Exception:  # noqa: BLE001 - unknown: don't block announcements
            return False

    def close(self) -> None:
        # No uninit_apartment(): WinRT objects still referenced anywhere would then crash the
        # process when released (access violation). The apartment ends with the thread.
        self._cache.clear()
        self._listener = None
        if self._loop is not None:
            self._loop.close()
            self._loop = None


# --------------------------------------------------------------------------- OCR source
TOAST_WINDOW_CLASS = "Windows.UI.Core.CoreWindow"


def toast_window_rect(title: str = "New notification") -> tuple[int, int, int, int] | None:
    """Screen rectangle (physical pixels) of the pop-up Windows is showing, or None.

    Windows 10/11 draw pop-ups in one shell window titled "New notification" (in the Windows
    display language). EnumWindows doesn't list it, FindWindow does. Between pop-ups it is
    cloaked (DWM) and has no height.
    """
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    try:  # physical pixels, like Pillow's ImageGrab
        user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    except AttributeError:
        pass
    hwnd = user32.FindWindowW(TOAST_WINDOW_CLASS, title)
    if not hwnd or not user32.IsWindowVisible(hwnd):
        return None
    cloaked = ctypes.c_int(0)
    ctypes.windll.dwmapi.DwmGetWindowAttribute(  # type: ignore[attr-defined]
        wintypes.HWND(hwnd),
        14,
        ctypes.byref(cloaked),
        ctypes.sizeof(cloaked),  # DWMWA_CLOAKED
    )
    if cloaked.value:
        return None
    rect = wintypes.RECT()
    user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect))
    if rect.right - rect.left < 40 or rect.bottom - rect.top < 40:
        return None
    return (rect.left, rect.top, rect.right, rect.bottom)


def _thumbnail(image: Any) -> bytes:
    data: bytes = image.convert("L").resize((48, 32)).tobytes()
    return data


class ToastOcrSource:
    """Fallback: read pop-ups from the screen with Tesseract.

    ``grab()`` returns a picture of the pop-up while Windows shows one, else None. A pop-up
    slides in, so a picture is read only once it is the same on two polls in a row, and only
    once per picture. The same text seen again within ``repeat_s`` is not new.
    """

    name = "ocr"
    snapshot = False

    def __init__(
        self,
        grab: Callable[[], Any],
        ocr: Callable[[Any], str],
        available: Callable[[], bool] = lambda: True,
        clock: Callable[[], float] = time.time,
        thumbnail: Callable[[Any], bytes] = _thumbnail,
        repeat_s: float = 60.0,
    ) -> None:
        self._grab = grab
        self._ocr = ocr
        self._available = available
        self._clock = clock
        self._thumbnail = thumbnail
        self._repeat_s = repeat_s
        self._prev: bytes | None = None
        self._read: bytes | None = None
        self._recent: dict[str, float] = {}  # text digest -> when read
        self._serial = 0

    def access(self) -> Access:
        try:
            return "allowed" if self._available() else "unavailable"
        except Exception:  # noqa: BLE001
            return "unavailable"

    def fetch(self) -> list[Notice]:
        try:
            image = self._grab()
        except Exception as exc:  # noqa: BLE001 - locked screen, no display
            raise SourceError(f"screen capture failed: {exc}") from exc
        if image is None:  # no pop-up: the next one is read even if it looks the same
            self._prev = self._read = None
            return []
        thumb = self._thumbnail(image)
        prev, self._prev = self._prev, thumb
        if prev is None or frames_differ(prev, thumb):
            return []  # first picture, or still moving
        if self._read is not None and not frames_differ(self._read, thumb):
            return []  # already read this picture
        self._read = thumb
        text = self._ocr(image)
        if text.startswith("Error:"):  # ScreenReader reports failures as text
            raise SourceError("OCR failed")
        lines = clean_ocr_lines(text)
        now = self._clock()
        self._recent = {k: t for k, t in self._recent.items() if now - t < self._repeat_s}
        key = hashlib.sha1("\n".join(lines).casefold().encode()).hexdigest()
        if not lines or key in self._recent:
            return []
        self._recent[key] = now
        self._serial += 1
        notice = notice_from_ocr(lines, now, self._serial)
        return [notice] if notice is not None else []

    def focus_on(self) -> bool:
        return False  # no pop-ups appear in Focus mode anyway

    def close(self) -> None:
        pass


def build_ocr_source(
    window_title: str = "New notification", screen_reader: Any = None
) -> ToastOcrSource:
    """ToastOcrSource on the real screen, with the existing ScreenReader Tesseract code."""

    def reader() -> Any:
        nonlocal screen_reader
        if screen_reader is None:
            from screen_reader import ScreenReader

            screen_reader = ScreenReader(gemini_api_key=None)
        return screen_reader

    def grab() -> Any:
        rect = toast_window_rect(window_title)
        if rect is None:
            return None
        from PIL import ImageGrab

        image = ImageGrab.grab(bbox=rect).convert("RGB")
        box = card_box(image.tobytes(), image.width, image.height)
        return image.crop(box) if box is not None else image

    def available() -> bool:
        import pytesseract

        reader()  # finds tesseract.exe in the usual places
        try:
            pytesseract.get_tesseract_version()
        except Exception:  # noqa: BLE001 - TesseractNotFoundError and friends
            return False
        return True

    return ToastOcrSource(grab, lambda image: reader().extract_text_from_image(image), available)


# --------------------------------------------------------------------------- the center
def _noop(*_: Any, **__: Any) -> None:
    pass


@dataclass
class NotificationHooks:
    """How the app presents things. All may be called from the center's thread."""

    announce: Callable[[Notice, str], None] = _noop  # earcon + subtitle + TTS
    explain: Callable[[str], None] = _noop  # overlay-only message (access denied, ...)
    busy: Callable[[], bool] = lambda: False  # the user is talking: hold announcements
    event: Callable[..., None] = _noop  # metrics row: event(kind, **fields)


def _safe_access(source: NotificationSource) -> Access:
    try:
        return source.access()
    except Exception as exc:  # noqa: BLE001 - a broken source means "not available"
        log.warning("notifications: %s source unavailable: %s", source.name, exc)
        return "unavailable"


@dataclass
class _Pending:
    notice: Notice
    since: float  # monotonic


@dataclass
class CenterOptions:
    mode: Mode = "auto"
    poll_s: float = 1.0
    announce: bool = True
    read_count: int = 5
    mute_minutes: int = 60
    max_chars: int = 200
    defer_max_s: float = 15.0
    log_text: bool = False
    rules: Rules = field(default_factory=Rules)

    @classmethod
    def from_settings(cls, s: Any) -> CenterOptions:
        return cls(
            mode=s.source,
            poll_s=s.poll_s,
            announce=s.announce,
            read_count=s.read_count,
            mute_minutes=s.mute_minutes,
            max_chars=s.max_chars,
            defer_max_s=s.defer_max_s,
            log_text=s.log_notification_text,
            rules=Rules.from_settings(s),
        )


class NotificationCenter:
    """Polls a source on its own thread, announces new notifications, keeps recent ones for
    "read my notifications" / "what was that", and owns the "mute notifications" timer.

    ``poll_once`` and ``choose_source`` run without a thread in tests.
    """

    MAX_BACKOFF_S = 30.0
    RECENT = 50

    def __init__(
        self,
        listener: NotificationSource | None = None,
        fallback: NotificationSource | None = None,
        options: CenterOptions | None = None,
        hooks: NotificationHooks | None = None,
        *,
        wall: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
        local_now: Callable[[], datetime] = datetime.now,
    ) -> None:
        self.listener = listener
        self.fallback = fallback
        self.options = options or CenterOptions()
        self.hooks = hooks or NotificationHooks()
        self._wall = wall
        self._mono = mono
        self._local_now = local_now
        self._lock = threading.Lock()
        self._dedupe = Deduper()
        self._recent: deque[Notice] = deque(maxlen=self.RECENT)  # oldest first
        self._pending: deque[_Pending] = deque()
        self._last: Notice | None = None
        self._muted_until: float | None = None
        self._baselined = False
        self._failures = 0
        self.source: NotificationSource | None = None
        self.status = "not started"  # listener | ocr | off: <why>
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------ source choice
    def choose_source(self) -> NotificationSource | None:
        """Pick the source per ``options.mode``; explain on the overlay when access is denied."""
        mode = self.options.mode
        why = ""
        if mode in ("auto", "listener") and self.listener is not None:
            access = _safe_access(self.listener)
            if access == "allowed":
                return self._use(self.listener)
            if access == "unavailable":
                why = "Windows notification access needs the winsdk package on Windows."
            else:
                why = DENIED_HELP
        if mode in ("auto", "ocr") and self.fallback is not None:
            if _safe_access(self.fallback) == "allowed":
                if why:
                    self.hooks.explain(f"{why} Meanwhile I'll read the pop-ups from the screen.")
                return self._use(self.fallback)
            why = (why + " " if why else "") + "Reading pop-ups from the screen needs Tesseract."
        self.status = "off: " + (why or "no notification source")
        if why:
            self.hooks.explain(why)
        log.warning("notifications %s", self.status)
        return None

    def _use(self, source: NotificationSource) -> NotificationSource:
        self.source = source
        self.status = source.name
        self._baselined = False
        log.info("notifications: reading them with the %s source", source.name)
        self.hooks.event("notifications_source", source=source.name)
        return source

    # ------------------------------------------------------------------ polling
    def poll_once(self) -> list[Notice]:
        """One poll: returns the notices announced now."""
        source = self.source
        if source is None:
            return []
        try:
            notices = source.fetch()
        except AccessDenied:
            self._access_lost(source)
            return []
        except SourceError as exc:
            self._failures += 1
            log.warning("notifications: poll failed (%d in a row): %s", self._failures, exc)
            return []
        self._failures = 0
        new = [n for n in notices if self._dedupe.is_new(n.id)]
        with self._lock:
            if source.snapshot:  # dismissed notifications leave Action Center
                self._recent = deque(notices[-self.RECENT :], maxlen=self.RECENT)
            else:
                self._recent.extend(new)
        if not self._baselined:  # what was there before GRACE started is history
            self._baselined = True
            log.info("notifications: %d already in Action Center (not announced)", len(new))
            return []
        if new:
            self._triage(new, source)
        return self._deliver()

    def _triage(self, new: list[Notice], source: NotificationSource) -> None:
        now = self._local_now()
        with self._lock:
            muted_until = self._muted_until
        focus = source.focus_on() if self.options.rules.respect_focus else False
        for n in new:
            v = verdict(n, self.options.rules, now, muted_until, focus)
            if v == "announce" and not self.options.announce:
                v = "muted"
            self._log(n, v)
            if v == "announce":
                with self._lock:
                    self._pending.append(_Pending(n, self._mono()))

    def _log(self, n: Notice, v: str) -> None:
        if self.options.log_text:
            log.info("notification from %s (%s): %s | %s", n.app, v, n.title, n.body)
            self.hooks.event("notification", app=n.app, verdict=v, title=n.title, body=n.body)
        else:  # privacy: app name and verdict only
            log.info("notification from %s (%s)", n.app, v)
            self.hooks.event(
                "notification", app=n.app, verdict=v, source=n.source, chars=len(n.body)
            )

    def _deliver(self) -> list[Notice]:
        with self._lock:
            if not self._pending:
                return []
            waited = self._mono() - self._pending[0].since
            if self.hooks.busy() and waited < self.options.defer_max_s:
                return []  # the user is talking; try again next poll
            batch = [p.notice for p in self._pending]
            self._pending.clear()
            self._last = batch[-1]
        shown = batch[-MAX_ANNOUNCE_AT_ONCE:]
        for i, n in enumerate(shown):
            text = spoken(n, self.options.max_chars)
            extra = len(batch) - len(shown)
            if extra and i == len(shown) - 1:
                text = f"{text} {summary_line(extra)}"
            self.hooks.announce(n, text)
        return batch

    def _access_lost(self, source: NotificationSource) -> None:
        log.warning("notifications: access was withdrawn")
        self.source = None
        if source is self.listener and self.options.mode == "auto" and self.fallback is not None:
            if _safe_access(self.fallback) == "allowed":
                self.hooks.explain(
                    f"{DENIED_HELP} Meanwhile I'll read the pop-ups from the screen."
                )
                self._use(self.fallback)
                return
        self.status = "off: access withdrawn"
        self.hooks.explain(DENIED_HELP)

    def interval(self) -> float:
        """Seconds to the next poll: ``poll_s``, doubling after each failure (max 30 s)."""
        if not self._failures:
            return self.options.poll_s
        return min(self.options.poll_s * 2**self._failures, self.MAX_BACKOFF_S)

    # ------------------------------------------------------------------ thread
    def start(self) -> NotificationCenter:
        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, name="grace-notifications", daemon=True
            )
            self._thread.start()
        return self

    def _run(self) -> None:
        try:
            if self.choose_source() is None:
                return
            while True:
                try:
                    self.poll_once()
                except Exception:  # noqa: BLE001 - never let the watcher die silently
                    log.exception("notifications: poll crashed")
                    self._failures += 1
                if self._stop.wait(self.interval()):
                    return
        finally:
            for s in (self.listener, self.fallback):
                if s is not None:
                    try:
                        s.close()  # on this thread: it joined the WinRT apartment here
                    except Exception:  # noqa: BLE001
                        log.debug("closing %s failed", s.name, exc_info=True)

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    # ------------------------------------------------------------------ used by the actions
    def recent(self, count: int | None = None) -> list[Notice]:
        """Newest first, only apps the allow / mute lists let through."""
        with self._lock:
            items = [n for n in reversed(self._recent) if self.options.rules.listed(n)]
        return items[: count or self.options.read_count]

    def total(self) -> int:
        with self._lock:
            return sum(1 for n in self._recent if self.options.rules.listed(n))

    def last(self) -> Notice | None:
        with self._lock:
            return self._last

    def mute(self, minutes: int | None = None) -> float:
        until = self._wall() + 60 * (minutes or self.options.mute_minutes)
        with self._lock:
            self._muted_until = until
        log.info("notifications muted until %s", clock_label(until))
        return until

    def unmute(self) -> bool:
        with self._lock:
            was = self._muted_until is not None and self._wall() < self._muted_until
            self._muted_until = None
        return was

    def muted_until(self) -> float | None:
        with self._lock:
            until = self._muted_until
        return until if until is not None and self._wall() < until else None


# --------------------------------------------------------------------------- registry actions
class ReadArgs(ActionArgs):
    count: int | None = Field(None, ge=1, le=20, description="How many, newest first.")


class MuteArgs(ActionArgs):
    minutes: int | None = Field(None, ge=1, le=1440, description="How long. Default one hour.")


def register_notification_actions(registry: ActionRegistry, center: NotificationCenter) -> None:
    """notifications.read / last / mute / unmute. They only read the center's memory (the
    polling thread does the Windows calls), so they return at once on the executor thread."""

    @registry.register("notifications.read", ReadArgs, description="Read the latest "
                       "Windows notifications aloud, newest first.")  # fmt: skip
    def read(args: ReadArgs) -> ActionResult:
        items = center.recent(args.count)
        if not items:
            if center.status.startswith("off"):
                return ActionResult(False, "I can't read notifications: " + center.status[5:])
            return ActionResult(True, "You have no notifications.", {"count": 0})
        total = center.total()
        n = len(items)
        if total > n:
            head = f"Here are the latest {n} of {total} notifications."
        else:
            head = f"You have {n} notification{'s' * (n > 1)}."
        text = " ".join([head, *(spoken(i, center.options.max_chars) for i in items)])
        return ActionResult(True, text, {"count": n})

    @registry.register("notifications.last", NoArgs, description="Repeat the last "
                       "notification GRACE announced.")  # fmt: skip
    def last(_: NoArgs) -> ActionResult:
        n = center.last()
        if n is None:
            return ActionResult(True, "I haven't announced any notifications yet.")
        return ActionResult(True, spoken(n, center.options.max_chars))

    @registry.register("notifications.mute", MuteArgs, description="Stop announcing "
                       "notifications for a while.")  # fmt: skip
    def mute(args: MuteArgs) -> ActionResult:
        minutes = args.minutes or center.options.mute_minutes
        until = center.mute(minutes)
        return ActionResult(
            True,
            f"Notifications muted for {describe_minutes(minutes)}, until {clock_label(until)}.",
            {"minutes": minutes},
        )

    @registry.register("notifications.unmute", NoArgs, description="Announce notifications "
                       "again.")  # fmt: skip
    def unmute(_: NoArgs) -> ActionResult:
        center.unmute()
        return ActionResult(True, "Notifications are on again.")


def build_center(
    settings: Any, hooks: NotificationHooks | None = None, screen_reader: Any = None
) -> NotificationCenter:
    """The app's center from settings.yaml ``notifications:`` (not started)."""
    s = settings.notifications
    return NotificationCenter(
        listener=WinsdkSource(),
        fallback=build_ocr_source(s.ocr_window_title, screen_reader),
        options=CenterOptions.from_settings(s),
        hooks=hooks,
    )
