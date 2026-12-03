"""Build docs/results/report.md from the metrics logs (S10 / M9): accuracy and latency.

    uv run python scripts/report.py                         # every session in logs/metrics/
    uv run python scripts/report.py --label rehearsal       # runs started with --label rehearsal-*
    uv run python scripts/report.py --since 2026-12-04      # sessions started on/after that day
    uv run python scripts/report.py --print                 # print it, don't write the file
    uv run python scripts/report.py logs/metrics/session-20261204-101500.jsonl ...

Input: the JSONL files ``python -m grace`` writes (grace/metrics/log.py). Each ``interaction``
row is one voice command, gesture activation or hotkey / button press; ``marked_wrong`` rows
(Ctrl+Alt+X) name the interaction that was wrong. An interaction is **correct** when it
succeeded and was not marked wrong; accuracy = correct / interactions that did something
(gesture activations that sent no action are counted apart, not as errors). Latencies are the
median and p90 (nearest rank) in milliseconds.

The tables go between ``<!-- report:start -->`` and ``<!-- report:end -->`` in report.md, so
notes written outside the markers survive a re-run. Dry runs (--dry-run) are left out unless
--include-dry-run.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from results_md import median, percentile, table, use_utf8_output, write_section  # noqa: E402

METRICS_DIR = ROOT / "logs" / "metrics"
REPORT = ROOT / "docs" / "results" / "report.md"
MODALITIES = ("voice", "gesture", "hotkey", "button")
VOICE_STAGES = ("vad_ms", "stt_ms", "intent_ms", "action_ms", "total_ms")
MAX_LISTED = 40  # rows in the "wrong or failed" list


# --------------------------------------------------------------------------- loading
@dataclass
class Session:
    path: Path
    rows: list[dict[str, Any]]

    @property
    def start(self) -> dict[str, Any]:
        for row in self.rows:
            if row.get("kind") == "session_start":
                return row
        return {}

    @property
    def label(self) -> str:
        return str(self.start.get("label") or "")

    @property
    def started(self) -> float:
        if self.start:
            return float(self.start.get("t", 0.0))
        return float(self.rows[0].get("t", 0.0)) if self.rows else 0.0

    @property
    def minutes(self) -> float:
        for row in reversed(self.rows):
            if row.get("kind") == "session_end" and row.get("minutes") is not None:
                return float(row["minutes"])
        if len(self.rows) < 2:
            return 0.0
        return (float(self.rows[-1].get("t", 0)) - float(self.rows[0].get("t", 0))) / 60

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [r for r in self.rows if r.get("kind") == kind]


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Rows of one metrics file; a line that is not JSON (a crash mid-write) is skipped."""
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def load_sessions(paths: Iterable[Path]) -> list[Session]:
    sessions = [Session(p, read_jsonl(p)) for p in sorted(paths)]
    return [s for s in sessions if s.rows]


def select(
    sessions: list[Session],
    *,
    label: str | None = None,
    since: datetime | None = None,
    include_dry_run: bool = False,
) -> list[Session]:
    """Sessions whose label starts with ``label`` (case-insensitive), started on/after
    ``since``; dry runs only with ``include_dry_run``. Logs from before S10 (no
    ``session_start`` row, no interaction rows) are left out."""
    out = []
    for s in sessions:
        if not s.start:
            continue
        if label is not None and not s.label.lower().startswith(label.lower()):
            continue
        if since is not None and s.started < since.timestamp():
            continue
        if s.start.get("dry_run") and not include_dry_run:
            continue
        out.append(s)
    return out


# --------------------------------------------------------------------------- aggregation
@dataclass
class Item:
    """One interaction row, with whether Ctrl+Alt+X marked it."""

    session: Session
    row: dict[str, Any]
    wrong: bool

    def get(self, key: str) -> Any:
        return self.row.get(key)

    @property
    def judged(self) -> bool:
        """Did something that can be right or wrong (ok is not null)."""
        return self.row.get("ok") is not None

    @property
    def correct(self) -> bool:
        return self.row.get("ok") is True and not self.wrong


def items(sessions: list[Session]) -> list[Item]:
    out = []
    for s in sessions:
        wrong = {r.get("interaction") for r in s.of("marked_wrong")}
        wrong.discard(None)
        out += [Item(s, r, r.get("id") in wrong) for r in s.of("interaction")]
    return out


def _values(group: list[Item], key: str) -> list[float]:
    return [float(v) for v in (i.get(key) for i in group) if isinstance(v, (int, float))]


def _ms(values: list[float], p: float | None = None) -> str:
    if not values:
        return "-"
    return f"{(percentile(values, p) if p is not None else median(values)):.0f}"


def _pct(n: int, d: int) -> str:
    return f"{100 * n / d:.0f} %" if d else "-"


@dataclass
class Group:
    name: str
    members: list[Item] = field(default_factory=list)

    @property
    def n(self) -> int:
        return len(self.members)

    @property
    def judged(self) -> list[Item]:
        return [i for i in self.members if i.judged]

    @property
    def correct(self) -> int:
        return sum(i.correct for i in self.members)

    @property
    def failed(self) -> int:
        return sum(i.get("ok") is False for i in self.members)

    @property
    def wrong(self) -> int:
        return sum(i.wrong for i in self.members)

    @property
    def no_action(self) -> int:
        return sum(not i.judged for i in self.members)

    @property
    def accuracy(self) -> str:
        return _pct(self.correct, len(self.judged))


def group_by(rows: list[Item], key: Callable[[Item], str | None]) -> list[Group]:
    groups: dict[str, Group] = {}
    for item in rows:
        name = key(item)
        if name is None:
            continue
        groups.setdefault(name, Group(name)).members.append(item)
    return sorted(groups.values(), key=lambda g: (-g.n, g.name))


def route_name(item: Item) -> str | None:
    route = item.get("route")
    if route is None:
        return None
    if route == "router":
        return f"router: {item.get('provider') or 'no provider answered'}"
    return str(route)


# --------------------------------------------------------------------------- tables
def runs_table(sessions: list[Session]) -> str:
    rows = []
    for s in sessions:
        st = s.start
        n = len(s.of("interaction"))
        rows.append(
            [
                s.label or "-",
                datetime.fromtimestamp(s.started).strftime("%Y-%m-%d %H:%M"),
                f"{s.minutes:.1f}",
                str(st.get("cpu") or "?"),
                str(st.get("inference_threads") or "?"),
                "yes" if st.get("demo_mode") else "no",
                str(n),
                str(len(s.of("marked_wrong"))),
            ]
        )
    headers = ["Run", "Started", "Min", "CPU", "Threads", "Demo", "Interactions", "Marked"]
    return table(headers, rows)


def modality_table(rows: list[Item], sessions: list[Session]) -> str:
    """Accuracy and end-to-end latency per modality. Hotkeys: key press -> change on screen
    (``toggle_latency`` rows) when the overlay measured it, else the handler time."""
    key_to_screen = [
        float(r["ms"])
        for s in sessions
        for r in s.of("toggle_latency")
        if isinstance(r.get("ms"), (int, float))
    ]
    out = []
    for g in group_by(rows, lambda i: i.get("modality")):
        lat = _values(g.members, "total_ms")
        note = ""
        if g.name == "hotkey" and key_to_screen:
            lat, note = key_to_screen, " (key to screen)"
        out.append(
            [
                g.name + note,
                str(g.n),
                str(g.correct),
                str(g.failed),
                str(g.wrong),
                str(g.no_action),
                g.accuracy,
                _ms(lat),
                _ms(lat, 90),
            ]
        )
    headers = ["Modality", "N", "Correct", "Failed", "Marked wrong", "No action", "Accuracy"]
    return table(headers + ["Median ms", "p90 ms"], out)


def voice_stage_table(rows: list[Item]) -> str:
    voice = [i for i in rows if i.get("modality") == "voice"]
    names = {
        "vad_ms": "VAD (silence before end of speech)",
        "stt_ms": "STT (end of speech -> text)",
        "intent_ms": "Intent (grammar / LLM)",
        "action_ms": "Action",
        "total_ms": "Total (last word -> done)",
    }
    out = []
    for stage in VOICE_STAGES:
        values = _values(voice, stage)
        out.append([names[stage], str(len(values)), _ms(values), _ms(values, 90)])
    return table(["Stage", "N", "Median ms", "p90 ms"], out)


def gesture_table(rows: list[Item]) -> str:
    gestures = [i for i in rows if i.get("modality") == "gesture"]
    out = []
    for g in group_by(gestures, lambda i: i.get("gesture") or i.get("raw")):
        lat = _values(g.members, "action_ms")
        actions = sum(int(i.get("actions") or 0) for i in g.members)
        out.append(
            [
                g.name,
                str(g.n),
                str(actions),
                str(g.correct),
                str(g.wrong),
                str(g.no_action),
                g.accuracy,
                _ms(lat),
                _ms(lat, 90),
            ]
        )
    headers = ["Gesture", "Activations", "Actions", "Correct", "Marked wrong", "No action"]
    return table(headers + ["Accuracy", "Action median ms", "p90 ms"], out)


def engine_table(rows: list[Item], sessions: list[Session]) -> str:
    voice = [i for i in rows if i.get("modality") == "voice"]
    fallbacks: dict[str, int] = defaultdict(int)
    for s in sessions:
        for r in s.of("stt"):
            if r.get("fallback_from"):
                fallbacks[str(r.get("engine"))] += 1
    out = []
    for g in group_by(voice, lambda i: i.get("engine") or "unknown"):
        lat = _values(g.members, "stt_ms")
        out.append(
            [
                g.name,
                str(g.n),
                g.accuracy,
                _ms(lat),
                _ms(lat, 90),
                str(fallbacks.get(g.name, 0)),
            ]
        )
    headers = ["STT engine", "Commands", "Accuracy", "STT median ms", "p90 ms", "Took over"]
    return table(headers, out)


def route_table(rows: list[Item]) -> str:
    voice = [i for i in rows if i.get("modality") == "voice"]
    out = []
    for g in group_by(voice, route_name):
        lat = _values(g.members, "intent_ms")
        total = _values(g.members, "total_ms")
        out.append(
            [g.name, str(g.n), g.accuracy, _ms(lat), _ms(lat, 90), _ms(total), _ms(total, 90)]
        )
    headers = ["Route / LLM provider", "Commands", "Accuracy", "Intent median ms", "p90 ms"]
    return table(headers + ["Total median ms", "p90 ms"], out)


def problems_table(rows: list[Item]) -> str:
    bad = [i for i in rows if i.wrong or i.get("ok") is False]
    out = []
    for i in bad[:MAX_LISTED]:
        said = i.get("raw")
        if said is None:
            said = f"({i.get('raw_withheld') or 'not logged'})"
        out.append(
            [
                i.session.label or i.session.path.stem,
                str(i.get("modality")),
                str(said).replace("|", "/"),
                str(i.get("intent") or "-"),
                "marked wrong" if i.wrong else "failed",
            ]
        )
    if not out:
        return "_None._"
    more = f"\n\n_{len(bad) - MAX_LISTED} more not listed._" if len(bad) > MAX_LISTED else ""
    return table(["Run", "Modality", "Heard / gesture", "Intent", "Why"], out) + more


def machines(sessions: list[Session]) -> list[str]:
    seen: dict[tuple[str, str, str], None] = {}
    for s in sessions:
        st = s.start
        cpu, threads = str(st.get("cpu") or "?"), str(st.get("inference_threads") or "?")
        seen[(cpu, threads, str(st.get("os") or "?"))] = None
    return [f"{cpu}, inference.threads = {threads}, {os}" for cpu, threads, os in seen]


def render(sessions: list[Session], *, generated: datetime | None = None) -> str:
    rows = items(sessions)
    when = (generated or datetime.now()).strftime("%Y-%m-%d %H:%M")
    machine_lines = "\n".join(f"- {m}" for m in machines(sessions)) or "- unknown"
    total_min = sum(s.minutes for s in sessions)
    return f"""Generated {when} by `scripts/report.py` from {len(sessions)} run(s),
{total_min:.0f} minutes, {len(rows)} interactions.

Machine(s):
{machine_lines}

Correct = succeeded and not marked wrong with Ctrl+Alt+X. Accuracy = correct / interactions that
did something ("No action": a gesture held without sending an action). Latency: median and p90
(nearest rank).

### Runs

{runs_table(sessions)}

### Accuracy and latency per modality

{modality_table(rows, sessions)}

### Voice latency per stage

{voice_stage_table(rows)}

### Per gesture

{gesture_table(rows)}

### Per speech-to-text engine

{engine_table(rows, sessions)}

### Per intent route (fixed grammar, follow-up, LLM provider)

{route_table(rows)}

### Marked wrong or failed

{problems_table(rows)}"""


# --------------------------------------------------------------------------- main
def _parse_day(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d")


def main(argv: list[str] | None = None) -> int:
    use_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("files", nargs="*", type=Path, help="metrics files (default: all)")
    parser.add_argument("--metrics-dir", type=Path, default=METRICS_DIR)
    parser.add_argument("--label", help="only runs whose --label starts with this")
    parser.add_argument("--since", type=_parse_day, help="only runs started on/after YYYY-MM-DD")
    parser.add_argument("--include-dry-run", action="store_true")
    parser.add_argument("--out", type=Path, default=REPORT)
    parser.add_argument("--print", action="store_true", help="print only; don't write --out")
    args = parser.parse_args(argv)

    paths = args.files or sorted(args.metrics_dir.glob("session-*.jsonl"))
    sessions = select(
        load_sessions(paths),
        label=args.label,
        since=args.since,
        include_dry_run=args.include_dry_run,
    )
    if not sessions:
        print("No matching metrics sessions (run python -m grace first; see --label / --since).")
        return 1
    body = render(sessions)
    if args.print:
        print(body)
        return 0
    if not args.out.exists():
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            "# GRACE results: accuracy and latency (M9)\n\n"
            "Rehearsals: `uv run python -m grace --demo --label rehearsal-N`, then\n"
            "`uv run python scripts/report.py --label rehearsal`. Everything between the\n"
            "markers below is regenerated; write notes outside them.\n",
            encoding="utf-8",
        )
    write_section(args.out, "report", body)
    print(f"Wrote {args.out} ({len(sessions)} runs, {len(items(sessions))} interactions)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
