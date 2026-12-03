"""M8 notification reader: parsing, wording, dedupe, filters, quiet hours, the center's
announce / defer / mute behaviour, the OCR fallback's pure parts, actions and grammar.

Everything here uses fakes (grace/actions/fakes.py FakeNotificationSource); the live Windows
test at the bottom is marked hardware and runs only on Windows.
"""

from __future__ import annotations

import logging
import sys
import time
from datetime import datetime
from datetime import time as dt_time
from typing import Any

import pytest

from grace.actions import create_fake_registry
from grace.actions.fakes import FakeNotificationSource
from grace.actions.notifications import (
    DENIED_HELP,
    AccessDenied,
    CenterOptions,
    Deduper,
    Notice,
    NotificationCenter,
    NotificationHooks,
    Rules,
    SourceError,
    ToastOcrSource,
    app_allowed,
    app_from_aumid,
    card_box,
    clean_app_line,
    clean_ocr_lines,
    clean_text,
    describe_minutes,
    frames_differ,
    in_quiet_hours,
    is_own_overlay_line,
    join_sentences,
    notice_from_ocr,
    parse_notice,
    shorten,
    spoken,
    verdict,
)
from grace.config import ConfigError, NotificationSettings
from grace.intent.grammar import parse

NOW = datetime(2026, 12, 3, 14, 0, 0)  # local time used by the center tests
T = NOW.timestamp()


def notice(i: int, app: str = "WhatsApp", title: str = "Rahul", body: str = "hi", **kw: Any):
    return Notice(str(i), app, title, body, kw.pop("created", T), **kw)


# --------------------------------------------------------------------------- parsing
def test_clean_text_drops_invisible_marks_and_extra_spaces() -> None:
    assert clean_text("\u202aRahul\u202c  \n Sharma\u200b ") == "Rahul Sharma"
    assert clean_text(None) == ""


@pytest.mark.parametrize(
    ("aumid", "name"),
    [
        ("5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App", "WhatsAppDesktop"),
        ("C:\\Tools\\thing.exe", "thing"),
        ("Microsoft.Windows.Explorer", "Microsoft.Windows.Explorer"),
        ("", ""),
    ],
)
def test_app_from_aumid(aumid: str, name: str) -> None:
    assert app_from_aumid(aumid) == name


def test_parse_notice_title_and_body() -> None:
    n = parse_notice("7", "WhatsApp", ["Rahul", "are you coming?"], 1.0, "aumid")
    assert (n.id, n.app, n.title, n.body, n.created, n.app_id) == (
        "7", "WhatsApp", "Rahul", "are you coming?", 1.0, "aumid",
    )  # fmt: skip


def test_parse_notice_drops_a_line_repeating_the_app_name_and_joins_the_rest() -> None:
    n = parse_notice("1", "Outlook", ["Outlook", "Meeting moved", "Now at 3 pm", "Room 4"])
    assert (n.title, n.body) == ("Meeting moved", "Now at 3 pm. Room 4")


def test_parse_notice_without_text_or_app_name() -> None:
    n = parse_notice("1", "", [None, " "], app_id="5319275A.WhatsAppDesktop_x!App")
    assert (n.app, n.title, n.body) == ("WhatsAppDesktop", "", "")
    assert parse_notice("2", "", []).app == "An app"


def test_join_sentences_does_not_double_punctuation() -> None:
    assert join_sentences(["Hi", "are you there?", "ok."]) == "Hi. are you there? ok."
    assert join_sentences([]) == ""


def test_shorten_cuts_on_a_word() -> None:
    assert shorten("short", 10) == "short"
    assert shorten("one two three four", 12) == "one two..."
    assert shorten("abcdefghijkl", 5) == "abcde..."


def test_spoken_messaging_app_names_the_sender() -> None:
    n = notice(1, "WhatsApp", "Rahul", "are you coming?")
    assert spoken(n) == "WhatsApp: Rahul says, are you coming?"


def test_spoken_other_apps_and_partial_notifications() -> None:
    assert spoken(notice(1, "Outlook", "Meeting moved", "Now at 3 pm")) == (
        "Outlook: Meeting moved. Now at 3 pm"
    )
    assert spoken(notice(1, "Outlook", "Meeting moved", "")) == "Outlook: Meeting moved"
    assert spoken(notice(1, "Outlook", "", "Body only")) == "Outlook: Body only"
    assert spoken(notice(1, "Teams", "", "")) == "New notification from Teams."


def test_spoken_long_message_is_cut() -> None:
    text = spoken(notice(1, body="word " * 100), max_chars=40)
    assert text.endswith("...") and len(text) < 80


# --------------------------------------------------------------------------- dedupe
def test_deduper_reports_each_id_once_and_forgets_the_oldest() -> None:
    d = Deduper(max_ids=3)
    assert [d.is_new(i) for i in "abca"] == [True, True, True, False]
    assert d.is_new("d")  # evicts "b" (a was refreshed)
    assert d.is_new("b") and not d.is_new("a") and len(d) == 3


# --------------------------------------------------------------------------- filters
def test_allow_and_mute_lists_match_whole_names_any_case() -> None:
    wa = notice(1, "WhatsApp", app_id="5319275A.WhatsAppDesktop_x!App")
    assert app_allowed(wa, frozenset(), frozenset()) is True
    assert app_allowed(wa, frozenset({"whatsapp"}), frozenset()) is True
    assert app_allowed(wa, frozenset({"what"}), frozenset()) is None  # no substring matching
    assert app_allowed(wa, frozenset(), frozenset({"whatsapp"})) is False
    assert app_allowed(wa, frozenset({"whatsapp"}), frozenset({"whatsapp"})) is False  # mute wins
    by_id = frozenset({"5319275a.whatsappdesktop_x!app"})
    assert app_allowed(wa, by_id, frozenset()) is True


def test_rules_from_settings() -> None:
    s = NotificationSettings(
        allow_apps=[" WhatsApp ", ""],
        mute_apps=["Lenovo  Vantage"],
        quiet_hours={"start": "22:00", "end": "07:00"},
    )
    rules = Rules.from_settings(s)
    assert rules.allow == frozenset({"whatsapp"})
    assert rules.mute_apps == frozenset({"lenovo vantage"})
    assert rules.quiet == (dt_time(22, 0), dt_time(7, 0))


@pytest.mark.parametrize(
    ("now", "start", "end", "quiet"),
    [
        ("23:30", "22:00", "07:00", True),  # overnight window
        ("03:00", "22:00", "07:00", True),
        ("07:00", "22:00", "07:00", False),  # end is exclusive
        ("22:00", "22:00", "07:00", True),  # start is inclusive
        ("12:00", "22:00", "07:00", False),
        ("13:00", "12:30", "14:00", True),  # same-day window
        ("14:00", "12:30", "14:00", False),
        ("12:00", "09:00", "09:00", False),  # start == end: never quiet
    ],
)
def test_quiet_hours(now: str, start: str, end: str, quiet: bool) -> None:
    def t(s: str) -> dt_time:
        return dt_time.fromisoformat(s)

    assert in_quiet_hours(t(now), t(start), t(end)) is quiet


def test_quiet_hours_must_be_quoted_in_yaml() -> None:
    with pytest.raises(ValueError, match="in quotes"):
        NotificationSettings(quiet_hours={"start": 1320, "end": "07:00"})  # YAML read 22:00


def test_unquoted_quiet_hours_in_settings_file_fail_with_a_hint(tmp_path) -> None:  # noqa: ANN001
    from grace.config import load_settings

    path = tmp_path / "settings.yaml"
    path.write_text("notifications:\n  quiet_hours: {start: 22:00, end: '07:00'}\n")
    with pytest.raises(ConfigError, match="in quotes"):
        load_settings(path, tmp_path / ".env", environ={})


def test_verdict_reasons_in_order() -> None:
    rules = Rules(
        allow=frozenset({"whatsapp", "outlook"}),
        mute_apps=frozenset({"outlook"}),
        quiet=(dt_time(13, 0), dt_time(15, 0)),
    )
    fresh = notice(1)
    assert verdict(notice(1, "Outlook"), rules, NOW) == "app_muted"
    assert verdict(notice(1, "Teams"), rules, NOW) == "not_allowed"
    assert verdict(notice(1, created=T - 500), rules, NOW) == "stale"
    assert verdict(fresh, rules, NOW, muted_until=T + 60) == "muted"
    assert verdict(fresh, rules, NOW) == "quiet"
    open_rules = Rules()
    assert verdict(fresh, open_rules, NOW, muted_until=T - 1) == "announce"  # mute expired
    assert verdict(fresh, open_rules, NOW, focus_on=True) == "focus"
    assert verdict(fresh, Rules(respect_focus=False), NOW, focus_on=True) == "announce"
    assert verdict(notice(1, created=0.0), open_rules, NOW) == "announce"  # unknown age


@pytest.mark.parametrize(
    ("minutes", "text"),
    [(60, "an hour"), (1, "1 minute"), (30, "30 minutes"), (120, "2 hours"),
     (90, "1 hour 30 minutes")],
)  # fmt: skip
def test_describe_minutes(minutes: int, text: str) -> None:
    assert describe_minutes(minutes) == text


# --------------------------------------------------------------------------- the center
class Recorder:
    def __init__(self) -> None:
        self.announced: list[str] = []
        self.explained: list[str] = []
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.busy = False

    def hooks(self) -> NotificationHooks:
        return NotificationHooks(
            announce=lambda n, text: self.announced.append(text),
            explain=self.explained.append,
            busy=lambda: self.busy,
            event=lambda kind, **f: self.events.append((kind, f)),
        )


class Clock:
    def __init__(self) -> None:
        self.mono = 100.0
        self.wall = T
        self.local = NOW


def make_center(
    source: FakeNotificationSource | None = None,
    fallback: FakeNotificationSource | None = None,
    **options: Any,
) -> tuple[NotificationCenter, FakeNotificationSource, Recorder, Clock]:
    src = source if source is not None else FakeNotificationSource()
    rec, clock = Recorder(), Clock()
    center = NotificationCenter(
        src,
        fallback,
        CenterOptions(**options),
        rec.hooks(),
        wall=lambda: clock.wall,
        mono=lambda: clock.mono,
        local_now=lambda: clock.local,
    )
    return center, src, rec, clock


def started(**options: Any) -> tuple[NotificationCenter, FakeNotificationSource, Recorder, Clock]:
    center, src, rec, clock = make_center(**options)
    assert center.choose_source() is src
    return center, src, rec, clock


def test_existing_notifications_are_history_not_news() -> None:
    center, src, rec, _ = started()
    src.items = [notice(1), notice(2, "Outlook", "Old", "")]
    assert center.poll_once() == []
    assert rec.announced == []
    assert [n.id for n in center.recent()] == ["2", "1"]  # newest first


def test_a_new_notification_is_announced_once() -> None:
    center, src, rec, _ = started()
    src.items = [notice(1)]
    center.poll_once()
    src.items = [notice(1), notice(2, "WhatsApp", "Rahul", "are you coming?")]
    assert [n.id for n in center.poll_once()] == ["2"]
    center.poll_once()  # same snapshot again: dedupe by id
    assert rec.announced == ["WhatsApp: Rahul says, are you coming?"]
    assert center.last() is not None and center.last().id == "2"


def test_dismissed_notifications_leave_recent() -> None:
    center, src, _, _ = started()
    src.items = [notice(1), notice(2)]
    center.poll_once()
    src.items = [notice(2)]
    center.poll_once()
    assert [n.id for n in center.recent()] == ["2"]


def test_filters_apply_to_announcements_and_reading() -> None:
    rules = Rules(mute_apps=frozenset({"lenovo vantage"}))
    center, src, rec, _ = started(rules=rules)
    center.poll_once()
    src.items = [notice(1, "Lenovo Vantage", "Update", "x"), notice(2)]
    center.poll_once()
    assert rec.announced == ["WhatsApp: Rahul says, hi"]
    assert [n.id for n in center.recent()] == ["2"]
    assert ("notification", {"app": "Lenovo Vantage", "verdict": "app_muted", "source":
            "listener", "chars": 1}) in rec.events  # fmt: skip


def test_mute_then_unmute() -> None:
    center, src, rec, clock = started()
    center.poll_once()
    until = center.mute(30)
    assert until == T + 1800 and center.muted_until() == until
    src.items = [notice(1)]
    center.poll_once()
    assert rec.announced == []  # muted, but still readable
    assert [n.id for n in center.recent()] == ["1"]
    assert center.unmute() is True and center.muted_until() is None
    src.items = [notice(1), notice(2)]
    center.poll_once()
    assert len(rec.announced) == 1
    center.mute()  # default length
    clock.wall += 3601
    assert center.muted_until() is None  # expired


def test_quiet_hours_and_focus_silence_announcements() -> None:
    center, src, rec, clock = started(rules=Rules(quiet=(dt_time(13, 0), dt_time(15, 0))))
    center.poll_once()
    src.items = [notice(1)]
    center.poll_once()
    assert rec.announced == []
    clock.local = datetime(2026, 12, 3, 16, 0)
    clock.wall = clock.local.timestamp()
    src.focus = True
    src.items = [notice(1), notice(2, created=clock.wall)]
    center.poll_once()
    assert rec.announced == []  # Focus is on
    src.focus = False
    src.items = [notice(1), notice(2), notice(3, created=clock.wall)]
    center.poll_once()
    assert len(rec.announced) == 1


def test_announce_off_means_only_on_request() -> None:
    center, src, rec, _ = started(announce=False)
    center.poll_once()
    src.items = [notice(1)]
    center.poll_once()
    assert rec.announced == [] and len(center.recent()) == 1


def test_stale_notifications_are_not_announced() -> None:
    center, src, rec, _ = started()
    center.poll_once()
    src.items = [notice(1, created=T - 3600)]  # arrived while the PC slept
    center.poll_once()
    assert rec.announced == []


def test_held_while_the_user_talks_then_announced() -> None:
    center, src, rec, clock = started(defer_max_s=15.0)
    center.poll_once()
    rec.busy = True
    src.items = [notice(1)]
    assert center.poll_once() == []
    clock.mono += 5
    center.poll_once()
    assert rec.announced == []
    rec.busy = False
    center.poll_once()
    assert len(rec.announced) == 1


def test_held_announcement_is_not_held_forever() -> None:
    center, src, rec, clock = started(defer_max_s=15.0)
    center.poll_once()
    rec.busy = True
    src.items = [notice(1)]
    center.poll_once()
    clock.mono += 16
    center.poll_once()
    assert len(rec.announced) == 1


def test_a_burst_is_summarised() -> None:
    center, src, rec, _ = started()
    center.poll_once()
    src.items = [notice(i, title=f"P{i}") for i in range(1, 7)]
    assert len(center.poll_once()) == 6
    assert len(rec.announced) == 3
    assert rec.announced[0].startswith("WhatsApp: P4 says")
    assert rec.announced[-1].endswith("And 3 more notifications.")
    assert center.last().id == "6"


def test_poll_errors_back_off_and_recover() -> None:
    center, src, _, _ = started(poll_s=1.0)
    src.error = SourceError("timeout")
    assert center.poll_once() == [] and center.interval() == 2.0
    src.error = SourceError("timeout")
    center.poll_once()
    assert center.interval() == 4.0
    center.poll_once()
    assert center.interval() == 1.0


def test_backoff_is_capped() -> None:
    center, _, _, _ = started(poll_s=1.0)
    center._failures = 20
    assert center.interval() == NotificationCenter.MAX_BACKOFF_S


def test_denied_access_is_explained_and_ocr_takes_over() -> None:
    listener = FakeNotificationSource(access_result="denied")
    ocr = FakeNotificationSource(name="ocr", snapshot=False)
    center, _, rec, _ = make_center(listener, ocr)
    assert center.choose_source() is ocr and center.status == "ocr"
    assert rec.explained and rec.explained[0].startswith(DENIED_HELP)
    assert "pop-ups from the screen" in rec.explained[0]


def test_denied_without_fallback_turns_reading_off() -> None:
    listener = FakeNotificationSource(access_result="denied")
    center, _, rec, _ = make_center(listener, mode="listener")
    assert center.choose_source() is None
    assert center.status.startswith("off") and rec.explained == [DENIED_HELP]


def test_no_winsdk_and_no_tesseract() -> None:
    listener = FakeNotificationSource(access_result="unavailable")
    ocr = FakeNotificationSource(name="ocr", access_result="unavailable")
    center, _, rec, _ = make_center(listener, ocr)
    assert center.choose_source() is None
    assert "winsdk" in center.status and "Tesseract" in center.status


def test_source_whose_access_check_crashes_counts_as_unavailable() -> None:
    class Broken(FakeNotificationSource):
        def access(self) -> str:
            raise OSError("boom")

    ocr = FakeNotificationSource(name="ocr", snapshot=False)
    center, _, _, _ = make_center(Broken(), ocr)
    assert center.choose_source() is ocr


def test_forced_ocr_mode_skips_the_listener() -> None:
    listener = FakeNotificationSource()
    ocr = FakeNotificationSource(name="ocr", snapshot=False)
    center, _, rec, _ = make_center(listener, ocr, mode="ocr")
    assert center.choose_source() is ocr and rec.explained == []


def test_access_withdrawn_while_running_switches_to_ocr() -> None:
    ocr = FakeNotificationSource(name="ocr", snapshot=False)
    center, src, rec, _ = make_center(fallback=ocr)
    center.choose_source()
    center.poll_once()
    src.error = AccessDenied("E_ACCESSDENIED")
    center.poll_once()
    assert center.source is ocr and rec.explained
    center.poll_once()  # OCR baseline
    ocr.items = [notice(9, source="ocr")]
    center.poll_once()
    assert len(rec.announced) == 1


def test_ocr_source_keeps_its_own_history() -> None:
    ocr = FakeNotificationSource(name="ocr", snapshot=False)
    center, _, _, _ = make_center(FakeNotificationSource(access_result="denied"), ocr)
    center.choose_source()
    center.poll_once()
    ocr.items = [notice(1)]
    center.poll_once()
    center.poll_once()  # nothing new: history stays
    assert [n.id for n in center.recent()] == ["1"]


def test_notification_text_is_not_logged_by_default(caplog: pytest.LogCaptureFixture) -> None:
    center, src, rec, _ = started()
    center.poll_once()
    src.items = [notice(1, title="Rahul", body="secret plans")]
    with caplog.at_level(logging.INFO, logger="grace.actions.notifications"):
        center.poll_once()
    assert "WhatsApp" in caplog.text
    assert "secret" not in caplog.text and "Rahul" not in caplog.text
    assert "secret plans" not in repr(rec.events)


def test_notification_text_is_logged_when_asked(caplog: pytest.LogCaptureFixture) -> None:
    center, src, rec, _ = started(log_text=True)
    center.poll_once()
    src.items = [notice(1, title="Rahul", body="secret plans")]
    with caplog.at_level(logging.INFO, logger="grace.actions.notifications"):
        center.poll_once()
    assert "secret plans" in caplog.text and "secret plans" in repr(rec.events)


def test_center_thread_polls_and_stops() -> None:
    src = FakeNotificationSource()
    rec = Recorder()
    center = NotificationCenter(src, options=CenterOptions(poll_s=0.01), hooks=rec.hooks())
    center.start()
    deadline = time.monotonic() + 2
    while src.fetches < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    src.items = [notice(1, created=time.time())]
    while not rec.announced and time.monotonic() < deadline:
        time.sleep(0.01)
    center.stop()
    assert rec.announced == ["WhatsApp: Rahul says, hi"]
    assert src.closed


def test_center_thread_ends_when_there_is_no_source() -> None:
    src = FakeNotificationSource(access_result="denied")
    center = NotificationCenter(src, options=CenterOptions(mode="listener"))
    center.start()
    center._thread.join(2)  # type: ignore[union-attr]
    assert not center._thread.is_alive() and center.status.startswith("off")  # type: ignore[union-attr]
    center.stop()


# --------------------------------------------------------------------------- OCR fallback
def test_clean_ocr_lines_drops_noise_and_grace_own_chip() -> None:
    text = "B\ufffd Windows PowerShell aa x\n\n|.\nRahul\nok\nMic on  Wake armed  Gesture: off\n"
    assert clean_ocr_lines(text) == ["B\ufffd Windows PowerShell aa x", "Rahul", "ok"]
    assert is_own_overlay_line("Mic on   Gesture: SCROLL   groq")
    assert not is_own_overlay_line("Mic check at 5 pm")


@pytest.mark.parametrize(
    ("line", "app"),
    [
        ("B\ufffd Windows PowerShell aa x", "Windows PowerShell"),
        ("© WhatsApp ... X", "WhatsApp"),
        ("Microsoft To Do", "Microsoft To Do"),
        ("x", "x"),  # nothing left: keep what OCR read
    ],
)
def test_clean_app_line(line: str, app: str) -> None:
    assert clean_app_line(line) == app


def test_notice_from_ocr() -> None:
    n = notice_from_ocr(["B\ufffd WhatsApp aa x", "Rahul", "are you", "coming?"], 5.0, 2)
    assert n is not None and (n.app, n.title, n.body, n.source) == (
        "WhatsApp", "Rahul", "are you coming?", "ocr",
    )  # fmt: skip
    assert n.id.startswith("ocr-") and n.id.endswith("-2")
    assert notice_from_ocr([], 0) is None


def _picture(width: int, height: int, card: tuple[int, int, int, int], bg=(5, 27, 41)) -> bytes:
    """Window picture: ``bg`` around a flat (28, 28, 28) card with some 'text' on it."""
    out = bytearray()
    left, top, right, bottom = card
    for y in range(height):
        for x in range(width):
            if left <= x < right and top <= y < bottom:
                text = (y - top) % 12 == 5 and left + 10 <= x < left + 60
                out += bytes((230, 230, 230) if text else (28, 28, 28))
            else:
                out += bytes(bg)
    return bytes(out)


def test_card_box_finds_the_card_even_on_a_dark_background() -> None:
    assert card_box(_picture(120, 60, (10, 12, 110, 52)), 120, 60) == (10, 12, 110, 52)
    light = _picture(100, 50, (6, 8, 94, 44), bg=(250, 250, 250))
    assert card_box(light, 100, 50) == (6, 8, 94, 44)
    assert card_box(b"", 0, 0) is None
    assert card_box(b"\x00" * 10, 5, 5) is None  # wrong size


def test_frames_differ() -> None:
    assert not frames_differ(bytes([10] * 8), bytes([12] * 8))
    assert frames_differ(bytes([10] * 8), bytes([60] * 8))
    assert frames_differ(b"", b"") and frames_differ(b"a", b"ab")


class Screen:
    """Fake pop-up window: each grab returns the next picture (None = no pop-up)."""

    def __init__(self, pictures: list[str | None]) -> None:
        self.pictures = pictures
        self.read: list[str] = []

    def grab(self) -> str | None:
        return self.pictures.pop(0) if self.pictures else None

    def ocr(self, picture: str) -> str:
        self.read.append(picture)
        return {"A": "WhatsApp\nRahul\nhi", "B": "Outlook\nMeeting"}.get(picture, "")


def ocr_source(screen: Screen, clock: list[float]) -> ToastOcrSource:
    def thumb(picture: str) -> bytes:
        return bytes([(ord(picture[0]) - 64) * 50] * 4)  # "A" 50, "B" 100: clearly different

    return ToastOcrSource(screen.grab, screen.ocr, clock=lambda: clock[0], thumbnail=thumb)


def test_ocr_reads_a_pop_up_once_after_it_settles() -> None:
    clock = [1000.0]
    screen = Screen(["A", "A", "A", "A", None])
    src = ocr_source(screen, clock)
    got = [src.fetch() for _ in range(5)]
    assert [len(g) for g in got] == [0, 1, 0, 0, 0]  # first frame may still be sliding in
    assert screen.read == ["A"]
    assert (got[1][0].app, got[1][0].title, got[1][0].body) == ("WhatsApp", "Rahul", "hi")


def test_ocr_same_text_again_soon_is_not_new_but_later_it_is() -> None:
    clock = [1000.0]
    screen = Screen(["A", "A", None, "A", "A"])
    src = ocr_source(screen, clock)
    assert sum(len(src.fetch()) for _ in range(5)) == 1  # repeated within 60 s
    clock[0] += 61
    screen.pictures = ["A", None, "A", "A"]  # still showing: not re-read; gone, back: read
    assert sum(len(src.fetch()) for _ in range(4)) == 1


def test_ocr_a_different_pop_up_is_read() -> None:
    clock = [1000.0]
    screen = Screen(["A", "A", "B", "B"])
    src = ocr_source(screen, clock)
    found = [n.app for _ in range(4) for n in src.fetch()]
    assert found == ["WhatsApp", "Outlook"]


def test_ocr_failure_and_capture_failure_are_source_errors() -> None:
    src = ToastOcrSource(
        lambda: "A", lambda p: "Error: Could not extract text", thumbnail=lambda p: b"aaaa"
    )
    src.fetch()
    with pytest.raises(SourceError):
        src.fetch()

    def broken() -> None:
        raise OSError("screen locked")

    with pytest.raises(SourceError):
        ToastOcrSource(broken, lambda p: "").fetch()


def test_ocr_access_depends_on_tesseract() -> None:
    assert ToastOcrSource(lambda: None, str, available=lambda: True).access() == "allowed"
    assert ToastOcrSource(lambda: None, str, available=lambda: False).access() == "unavailable"

    def crash() -> bool:
        raise RuntimeError

    assert ToastOcrSource(lambda: None, str, available=crash).access() == "unavailable"


# --------------------------------------------------------------------------- registry actions
@pytest.fixture
def actions():
    center, src, rec, clock = started(read_count=2)
    registry, _ = create_fake_registry(notifications=center)
    return registry, center, src, clock


def test_read_with_nothing_there(actions) -> None:
    registry, *_ = actions
    result = registry.execute("notifications.read")
    assert result.ok and result.message == "You have no notifications."


def test_read_newest_first_with_count(actions) -> None:
    registry, center, src, _ = actions
    src.items = [notice(1, title="A"), notice(2, title="B"), notice(3, title="C")]
    center.poll_once()
    result = registry.execute("notifications.read")
    assert result.message == (
        "Here are the latest 2 of 3 notifications. WhatsApp: C says, hi WhatsApp: B says, hi"
    )
    assert registry.execute("notifications.read", {"count": 5}).message.startswith(
        "You have 3 notifications."
    )
    assert not registry.execute("notifications.read", {"count": 0}).ok  # validated


def test_read_when_reading_is_off(actions) -> None:
    registry, center, *_ = actions
    center.status = "off: Windows blocked it"
    result = registry.execute("notifications.read")
    assert not result.ok and "Windows blocked it" in result.message


def test_what_was_that(actions) -> None:
    registry, center, src, _ = actions
    assert registry.execute("notifications.last").message == (
        "I haven't announced any notifications yet."
    )
    center.poll_once()
    src.items = [notice(1, "WhatsApp", "Rahul", "are you coming?")]
    center.poll_once()
    assert registry.execute("notifications.last").message == (
        "WhatsApp: Rahul says, are you coming?"
    )


def test_mute_and_unmute_actions(actions) -> None:
    registry, center, _, _ = actions
    result = registry.execute("notifications.mute", {"minutes": 60})
    assert result.ok and result.message.startswith("Notifications muted for an hour, until ")
    assert center.muted_until() == T + 3600
    assert registry.execute("notifications.mute").data == {"minutes": 60}  # default
    assert not registry.execute("notifications.mute", {"minutes": 5000}).ok
    assert registry.execute("notifications.unmute").message == "Notifications are on again."
    assert center.muted_until() is None


def test_notification_actions_are_safe_and_offered_to_the_router() -> None:
    from grace.intent.tools import build_toolset

    registry, _ = create_fake_registry()
    names = [n for n in registry.names() if n.startswith("notifications.")]
    assert names == [
        "notifications.last", "notifications.mute", "notifications.read", "notifications.unmute",
    ]  # fmt: skip
    assert not any(registry.is_risky(n) for n in names)
    toolset = build_toolset(registry)
    assert "notifications" in toolset.names
    assert {"notifications.read", "notifications.mute"} <= toolset.intents()


# --------------------------------------------------------------------------- grammar
@pytest.mark.parametrize(
    ("text", "intent", "args"),
    [
        ("read my notifications", "notifications.read", {}),
        ("Read my new notifications.", "notifications.read", {}),
        ("check my notifications", "notifications.read", {}),
        ("any notifications", "notifications.read", {}),
        ("do i have any new notifications", "notifications.read", {}),
        ("what was that", "notifications.last", {}),
        ("What was that?", "notifications.last", {}),
        ("repeat the last notification", "notifications.last", {}),
        ("mute notifications for an hour", "notifications.mute", {"minutes": 60}),
        ("mute notifications for 30 minutes", "notifications.mute", {"minutes": 30}),
        ("mute notifications for two hours", "notifications.mute", {"minutes": 120}),
        ("silence notifications for half an hour", "notifications.mute", {"minutes": 30}),
        ("mute my notifications", "notifications.mute", {}),
        ("turn off notifications", "notifications.mute", {}),
        ("turn notifications off for 1 hour", "notifications.mute", {"minutes": 60}),
        ("unmute notifications", "notifications.unmute", {}),
        ("turn notifications back on", "notifications.unmute", {}),
    ],
)
def test_notification_phrases(text: str, intent: str, args: dict[str, Any]) -> None:
    got = parse(text)
    assert got is not None and (got.name, got.args) == (intent, args)


@pytest.mark.parametrize(
    "text",
    [
        "what was that sound",
        "I read my notifications yesterday",
        "read notifications from whatsapp",  # not a fixed phrase: the router handles it
        "mute notifications forever",
    ],
)
def test_notification_negatives(text: str) -> None:
    got = parse(text)
    assert got is None or not got.name.startswith("notifications.")


def test_mute_still_means_the_volume() -> None:
    assert parse("mute").name == "volume.mute"  # type: ignore[union-attr]
    assert parse("unmute").name == "volume.mute"  # type: ignore[union-attr]


# --------------------------------------------------------------------------- privacy in dialogue
def test_notification_text_never_enters_the_llm_dialogue() -> None:
    from grace import legacy_voice
    from grace.intent.dialogue import Dialogue

    center, src, _, _ = started()
    registry, _ = create_fake_registry(notifications=center)
    center.poll_once()
    src.items = [notice(1, "WhatsApp", "Rahul", "secret plans")]
    center.poll_once()

    spoken_text: list[str] = []

    class TTS:
        def speak_async(self, text: str) -> None:
            spoken_text.append(text)

        speak = speak_async

    dialogue = Dialogue()
    agent = legacy_voice.GraceVoiceAgent(
        registry=registry, tts=TTS(), screen_reader=object(), dialogue=dialogue
    )
    agent.handle_utterance("read my notifications")
    agent.handle_utterance("what was that")
    assert any("secret plans" in s for s in spoken_text)  # the user hears it
    assert "secret plans" not in repr(dialogue.messages())  # the cloud LLM never sees it
    assert legacy_voice.PRIVATE_REPLY in repr(dialogue.messages())


def test_notification_earcon_exists() -> None:
    from grace.feedback.earcons import TONES, FakeEarcons

    FakeEarcons().play("notification")
    assert all(ms <= 250 for _, ms in TONES["notification"])


# --------------------------------------------------------------------------- test toast helper
def test_test_toast_xml_escapes_text() -> None:
    from scripts.show_toast import toast_xml

    xml = toast_xml("A & B", "<b>hi</b>")
    assert "A &amp; B" in xml and "&lt;b&gt;hi&lt;/b&gt;" in xml


# --------------------------------------------------------------------------- live (manual)
@pytest.mark.hardware
@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windows notification access")
def test_live_listener_sees_a_test_toast() -> None:
    """Base machine: needs 'Allow apps to access your notifications' on."""
    from grace.actions.notifications import WinsdkSource
    from scripts.show_toast import show

    rec = Recorder()
    center = NotificationCenter(
        WinsdkSource(), options=CenterOptions(poll_s=0.5), hooks=rec.hooks()
    ).start()
    try:
        time.sleep(2.0)  # baseline
        show("GRACE live test", "listener check")
        deadline = time.monotonic() + 5
        while not rec.announced and time.monotonic() < deadline:
            time.sleep(0.1)
    finally:
        center.stop()
    assert any("GRACE live test" in a for a in rec.announced)
