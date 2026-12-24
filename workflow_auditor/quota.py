"""How much of each limit is used and at what pace: the `quota` command. It only reads."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import argparse
import json
import math
import sqlite3
import sys

from .adapters import SHAPE_ERRORS, local_path, recorded_time
from .overview import started_as
from .quota_notes import PROVIDERS, noted
from .quota_readings import COPIED, MARGIN, QuotaReadings
from .store import Store

DAY, WEEK = 86400, 10080  # Seconds, and minutes as the providers give them.
FALL = 2  # Points: parallel sessions report up to 1 point late, so a smaller fall says nothing.
LEAST = 10  # Percent used below which a run-out date jumps too much to be shown.
NEAR = 3  # Points between the readings on both sides of a day ago: with more, the use of the last 24 hours is a guess.
TRIES = 50  # Sessions that --live opens to find a window of a day or more of Codex's own limit.
TIMES = {"as_of", "at", "starts", "resets", "fell_at", "window_average", "last_24_hours", "topped_up_at"}
NAMES = {"openai": "Codex", "anthropic": "Claude Code"}
# The sources that the reports choose. A fork repeats its parent's readings, dated at its own start: they would make
# an old percentage look new. The first condition is for speed: most sources are neither left out nor forks.
LEFT_OUT = "status='retired' OR :active<>'[]' AND registration NOT IN (SELECT value FROM json_each(:active))"
OWN = f"""(source_id NOT IN (SELECT id FROM sources WHERE {LEFT_OUT} OR json_extract(detail,'$.codex_copy.parent') IS NOT NULL
                            OR json_extract(detail,'$.codex_copy.fork'))
  OR source_id NOT IN (SELECT id FROM sources WHERE {LEFT_OUT})
     AND at>:copied+(SELECT at FROM quota WHERE source_id=q.source_id AND n=0))"""


def limits(rows: Iterable[tuple], now: float) -> list[dict]:
    """What is known at `now` of each limit, from the readings `(at, provider, limit, minutes, used, resets_at,
    balance, source)` of any provider. Times are epoch seconds; `source` may name its session after a colon.
    A limit is left out from one window after its reset."""
    groups: dict[tuple, list[tuple]] = {}
    for row in sorted((r for r in rows if r[0] <= now), key=lambda r: r[0]):  # Of one second, the last one given wins.
        name = row[2] or ("codex" if row[1] == "openai" else None)  # Older Codex versions do not name it.
        groups.setdefault((row[1], name, row[3]), []).append(row)
    return [_limit(key[1], groups[key], now) for key in sorted(groups, key=lambda k: (k[0], k[1] or "", -k[2]))
            if now < groups[key][-1][5] + key[2] * 60]


def _believed(own: list[tuple]) -> list[tuple]:
    """Without the typed readings that the next one, within a day, shows wrong: typed again within 10 minutes, or
    outside the readings before and after, which agree without it."""
    def wrong(before: tuple | None, row: tuple, after: tuple) -> bool:
        return row[7] == "typed" and after[0] <= row[0] + DAY and (
            after[7] == "typed" and after[0] <= row[0] + MARGIN
            or before is not None and after[4] >= before[4] - FALL and not before[4] - FALL <= row[4] <= after[4] + FALL)
    return [r for b, r, a in zip([None, *own], own, own[1:]) if not wrong(b, r, a)] + own[-1:]


def _used(own: list[tuple]) -> tuple[float, float | None, list[tuple]]:
    """Of one window: the highest value since its last fall, when it fell, and the highest value at each reading."""
    own, high, fell, points = _believed(own), 0.0, None, []
    for number, (at, provider, _, _, used, *_) in enumerate(own, 1):
        # An idle Claude Code session hands its status line an old value: within a day a reading goes back up.
        if high - used > FALL and not (provider == "anthropic" and any(r[4] >= high - FALL and r[0] <= at + DAY for r in own[number:])):
            fell, high = at, float(used)
        high = max(high, float(used))
        points.append((at, high))
    return high, fell, points


def _limit(name: str | None, group: list[tuple], now: float) -> dict:
    at, provider, _, minutes, _, resets, _, source = group[-1]
    length, start = minutes * 60, resets - minutes * 60
    own = [r for r in group if abs(r[5] - resets) <= MARGIN]  # The window in force: that of the newest reading.
    high, fell, points = _used(own)

    def gone(moment: float, end: float) -> float:
        return min(100.0, max(0.0, 100.0 * (moment - (end - length)) / length))

    others: list[dict] = []
    for when, *_, end, _, origin in reversed(group):
        if end > now and all(abs(end - known) > MARGIN for known in (resets, *(o["resets"] for o in others))):
            others.append({"used_percent": _used([r for r in group if abs(r[5] - end) <= MARGIN])[0], "at": when,
                           "resets": end, "elapsed_percent_now": gone(now, end), "source": origin.partition(":")[0]})
    state, before = "reset" if now >= resets else "used_up" if high >= 100 else "current", gone(at, resets)
    runs_out = None
    if state == "current" and fell is None and high >= LEAST and at - start >= DAY:
        runs_out = _runs_out([(start, 0.0), *((max(when, start), used) for when, used in points)], resets, now)
    if state == "reset" and provider == "anthropic" and minutes == WEEK:  # Documented as fixed in the week.
        start, resets = resets, resets + length
    return {"provider": provider, "limit": name, "window_minutes": minutes, "starts": start, "resets": resets, "state": state,
            "reading": {"at": at, "used_percent": high, "source": source.partition(":")[0]},
            "elapsed_percent_at_reading": before, "elapsed_percent_now": gone(now, resets) if now < resets else None,
            "points_over_even_pace": None if state == "reset" else high - before, "fell_at": fell, "runs_out": runs_out,
            "credits": _credits(own, fell),
            "other_windows": [o for o in others if o["used_percent"]]}  # One at 0% moves with each reading.


def _runs_out(points: list[tuple], resets: float, now: float) -> dict:
    """The date at each of two paces, always after `now`; without a date, `no_date` says why."""
    (start, _), (at, high) = points[0], points[-1]
    day = at - DAY
    (t0, u0), (t1, u1) = [p for p in points if p[0] <= day][-1], next(p for p in points if p[0] > day)
    last = high - (u0 + (u1 - u0) * (day - t0) / (t1 - t0)) if t0 == day or u1 - u0 <= NEAR else None
    found, why = {}, {}
    for scenario, used, seconds in (("window_average", high, at - start), ("last_24_hours", last, DAY)):
        end = None if used is None else at + (100 - high) * seconds / used if used > 0 else resets
        reason = "too_few_readings" if end is None else "lasts" if end >= resets else "already_used_up" if end <= now else None
        found[scenario] = None if reason else end
        if reason:
            why[scenario] = reason
    return {**found, "no_date": why}


def _credits(own: list[tuple], fell: float | None) -> dict | None:
    known = [(r[0], Decimal(r[6]), r[7]) for r in own if r[6] is not None]
    if not known:
        return None
    last, topped = {}, None
    for at, balance, session in known:  # Of each session on its own: another one's may be late.
        if balance > last.get(session, balance):
            topped = at
        last[session] = balance
    spent = known[0][1] - known[-1][1]
    return {"balance": format(known[-1][1], "f"), "at": known[-1][0], "topped_up_at": topped,
            "at_least_spent": format(spent, "f") if spent > 0 and topped is None and fell is None else None}


def stored(store: Store, now: float) -> list[tuple]:
    """Codex's readings in the database: of each limit, those that its newest window can hold."""
    try:
        if not store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='quota'").fetchone():
            raise ValueError("This database holds no readings of the limits: the version that wrote it did not store "
                             f"them. `{started_as()} ingest` adds them")
        active = json.dumps([s["name"] for s in store.config().get("sources", [])])
        rows, wanted = [], {"now": now, "active": active, "copied": COPIED}
        newest = f"SELECT limit_id,minutes,max(at) FROM quota q WHERE at<=:now AND {OWN} GROUP BY 1,2"
        for name, minutes, last in store.db.execute(newest, wanted).fetchall():
            rows += store.db.execute(
                "SELECT at,'openai',limit_id,minutes,used,resets_at,balance,'codex_log:'||source_id "
                "FROM quota q WHERE at BETWEEN :since AND :now AND minutes=:minutes AND limit_id IS :name "
                f"AND {OWN} ORDER BY at,source_id,n",
                {**wanted, "name": name, "minutes": minutes, "since": last - minutes * 60})
        return rows
    except sqlite3.DatabaseError as exc:
        raise ValueError(f"Cannot read the readings of the limits in this database: {exc}") from exc


def rollout(path: Path) -> list[tuple]:
    """The readings of one session file, kept as `ingest` keeps them."""
    quota, fork = QuotaReadings(), None
    with path.open("rb") as stream:
        for number, line in enumerate(stream, 1):
            if b'"rate_limits"' not in line and (fork is not None or b'"session_meta"' not in line):
                continue  # Most lines: they are not parsed.
            try:
                record = json.loads(line)
                payload = record["payload"]
                if record.get("type") == "session_meta" and fork is None:
                    fork = isinstance(payload.get("forked_from_id"), str) and payload["forked_from_id"] != payload.get("id")
                elif payload.get("type") == "token_count":
                    quota.add(number, recorded_time(record.get("timestamp")), payload)
            except (*SHAPE_ERRORS, ArithmeticError, RecursionError):
                continue
    rows = quota.rows()
    return [(at, "openai", *rest, f"codex_log:{path.name}") for at, *rest in rows
            if not fork or at > rows[0][0] + COPIED]


def last_sessions(folder: Path, now: float) -> list[tuple]:
    """The readings of the sessions written last: back to the first file older than the newest reading of a window
    of a day or more of the limit `codex`. A session may have used only a model with a limit of its own."""
    if not folder.is_dir():
        raise ValueError(f"There is no folder of Codex sessions at {folder}")
    files = sorted(((p.stat().st_mtime, p.name, p) for p in folder.rglob("rollout-*.jsonl")), reverse=True)
    rows: list[tuple] = []
    for tried, (modified, _, path) in enumerate(files):
        main = [r[0] for r in rows if r[2] in (None, "codex") and r[3] * 60 >= DAY]
        if modified < max(main) if main else tried == TRIES:
            break
        rows += [r for r in rollout(path) if r[0] <= now]
    return rows


def exceeds(used: float, elapsed: float, margin: float) -> bool:
    return used >= 100 or used > elapsed + margin


def over(found: list[dict], margin: float) -> bool:
    """Whether some window of a day or more is used up or, now, more than `margin` points above an even pace. Now, and
    not at the reading: without a run there is no new reading, and a gate that closed would never open."""
    for limit in found:
        current = [(limit["reading"]["used_percent"], limit["elapsed_percent_now"])] if limit["state"] != "reset" else []
        others = [(other["used_percent"], other["elapsed_percent_now"]) for other in limit["other_windows"]]
        if limit["window_minutes"] >= 1440 and any(exceeds(*window, margin) for window in current + others):
            return True
    return False


def plain(value: object, key: str = "") -> object:
    """For JSON: times in UTC, percentages and points with one decimal."""
    if isinstance(value, dict):
        return {k: plain(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v) for v in value]
    if key in TIMES and isinstance(value, (int, float)):
        return f"{datetime.fromtimestamp(int(value), timezone.utc):%Y-%m-%dT%H:%M:%SZ}"
    return round(value, 1) if isinstance(value, float) else value


def span(seconds: float) -> str:
    size, unit = next((s, u) for s, u in ((DAY, "days"), (3600, "h"), (60, "min")) if seconds >= 2 * s or s == 60)
    return f"{seconds / size:.0f} {unit}"


def text(found: list[dict], now: float, margin: float | None = None) -> str:
    """In the time zone of the machine."""
    def day(moment: float) -> str:
        local = datetime.fromtimestamp(moment).astimezone()
        return f"{local:%a} {local.day} {local:%b %H:%M}"

    def pace(points: float) -> str:
        size = f"{abs(points):.0f}"
        return "on an even pace" if size == "0" else f"{size} point{'s' * (size != '1')} {'above' if points > 0 else 'below'} an even pace"

    def gate(percent: float, elapsed: float) -> str:
        return (f"now {elapsed:.1f}% of it gone, " + ("used up, so over any margin" if percent >= 100 else
                ("" if exceeds(percent, elapsed, margin) else "not ") + f"over the margin of {margin:g}"))

    lines = []

    def line(label: str, words: str) -> None:
        lines.append(f"{label:<23}  {words}")

    for limit in found:
        minutes, reading, resets = limit["window_minutes"], limit["reading"], limit["resets"]
        judged = margin is not None and minutes >= 1440
        age, week = now - reading["at"], "week" if minutes == WEEK else "window"
        used = f"{reading['used_percent']:.0f}% used"
        dated = used + (f" {span(age)} ago" if age > minutes * 6 else "")  # A tenth of the window: old enough to mislead.
        size, unit = next((minutes / n, u) for n, u in ((1440, "day"), (60, "hour"), (1, "minute")) if minutes % n == 0 or n == 1)
        name = NAMES.get(limit["provider"], limit["provider"])
        name += f" ({limit['limit']})" if limit["limit"] not in (None, "codex") else ""
        head = f"{name}, " + ("weekly limit" if minutes == WEEK else f"{size:g} {unit}{'s' * (size != 1)}")
        read, window = f"  read {span(age)} ago", f"window {day(limit['starts'])} to {day(resets)}"
        if limit["state"] == "reset":
            line(head, f"reset {day(limit['starts'] if resets > now else resets)}; used since: unknown")
            line(read, f"{used} of the window that ended" + (f"; now {window}" if resets > now else ""))
        elif limit["state"] == "used_up":
            line(head, f"{dated}: used up; resets {day(resets)}")
            line(read, window)
        elif minutes < 1440:
            line(head, f"{dated}, resets {day(resets)}")
            lines.append(read)
        else:
            line(head, f"{dated}, {limit['elapsed_percent_at_reading']:.0f}% of the {week} gone: {pace(limit['points_over_even_pace'])}")
            line(read, window)
        if limit["fell_at"] is not None and limit["state"] != "reset":
            line("  fell", f"{day(limit['fell_at'])}: a reset given early, or another account with the same reset"
                 + {"status_line": ", or an old value from an idle session", "typed": ", or a percentage typed wrong"}.get(reading["source"], "")
                 + ("; so no run-out date" if minutes >= 1440 else ""))
        if limit.get("runs_out"):
            why, words = limit["runs_out"]["no_date"], {"lasts": "it lasts", "already_used_up": "already used up", "too_few_readings": "too few readings"}
            ends = [f"{which} " + (words[why[key]] if key in why else f"about {day((end + 1800) // 3600 * 3600)}, {span(resets - end)} before the reset")
                    for which, key, end in ((f"at this {week}'s average,", "window_average", limit["runs_out"]["window_average"]),
                                            ("at the pace of the last 24 hours,", "last_24_hours", limit["runs_out"]["last_24_hours"]))]
            both = list(why.values()) == ["lasts", "lasts"]
            line("  runs out", "it lasts at either pace" if both else f"{ends[0]};")
            if not both:
                line("", ends[1])
        if limit["credits"] and minutes >= 1440:
            c = limit["credits"]
            line("  credits", f"balance {c['balance']}, read {span(now - c['at'])} ago"
                 + (f"; at least {c['at_least_spent']} spent this {week}" if c["at_least_spent"] else "")
                 + (f"; topped up {day(c['topped_up_at'])}" if c["topped_up_at"] else ""))
        for other in limit["other_windows"]:
            line("  also seen", f"{other['used_percent']:.0f}%, resets {day(other['resets'])}; another account, or a limit that was reset early"
                 + (", or a reset typed wrong" if "typed" in (reading["source"], other["source"]) else "")
                 + ("; " + gate(other["used_percent"], other["elapsed_percent_now"]) if judged else ""))
        if judged:
            line("  margin", "the window that was read has ended, so it closes nothing" if limit["state"] == "reset"
                 else f"the {week}: " + gate(reading["used_percent"], limit["elapsed_percent_now"]))
    if not found:
        lines.append("Every window that was read ended long ago; used since: unknown.")
    return "\n".join([*lines, "A percentage covers the whole account, other machines and chat included.", ""])


def options(command: argparse.ArgumentParser, db_help: str) -> None:
    command.add_argument("--provider", choices=PROVIDERS, help="Only the limits of this one: openai is Codex, anthropic is Claude Code")
    command.add_argument("--format", choices=("text", "json"), default="text")
    command.add_argument("--db", type=Path, help=db_help + ". Only Codex's readings come from it: those of note-quota "
                         "are yours, and are read from the tool's folder whichever database this names")
    command.add_argument("--live", action="store_true", help="Read Codex's newest session files, not the database; without a reading, exit 2")
    command.add_argument("--sessions", type=Path, help="With --live: where the session files are (default: $CODEX_HOME/sessions, or ~/.codex/sessions)")
    command.add_argument("--margin", type=float, help="With --live: exit 1 when a window of a day or more is used up, or now "
                                                      "more than this many points above an even pace")


def show(args: argparse.Namespace, found: list[dict], now: float) -> None:
    if args.format == "json":
        print(json.dumps(plain({"schema": "workflow_auditor.quota.v1", "as_of": now, "limits": found}), indent=2))
    else:
        print(text(found, now, args.margin), end="")


def recorded(args: argparse.Namespace, store: Store | None, trouble: list[str], now: float) -> int:
    """The limits of the database and those of `note-quota`, together. `trouble` holds what could not be read so far:
    it is said on stderr, and is an error only when no limit is left to show."""
    rows, notes = [], []
    if store and args.provider in (None, "openai"):
        try:
            rows = stored(store, now)
        except ValueError as exc:
            trouble.append(str(exc))
    codex = len(trouble)
    try:
        notes, damaged = noted()
        if damaged:
            trouble.append(f"Skipped {damaged} damaged row{'s' * (damaged != 1)} of quota.jsonl, which note-quota writes")
        elif trouble and not notes:
            trouble.append(f"to record a limit yourself, see `{started_as()} note-quota --help`")
    except (OSError, ValueError) as exc:
        trouble.append(f"Cannot read what note-quota recorded: {exc}")
    found = limits([r for r in rows + notes if args.provider in (None, r[1])], now)
    if trouble and not found:
        raise ValueError("; ".join(trouble))
    trouble[:codex] = [f"Codex's limits are not shown: {words}" for words in trouble[:codex]]
    if found or args.format == "json":
        show(args, found, now)
    else:
        print(f"No reading of a current limit{' of ' + args.provider if args.provider else ''} here. Codex writes its own in its logs as it "
              f"works on a ChatGPT plan, and `{started_as()} ingest` reads the new logs; `{started_as()} note-quota --help` shows how to "
              "record any other.")
    if sys.stderr:  # None when it is closed, and print would then use stdout.
        print(*trouble, sep="\n", end="\n" * bool(trouble), file=sys.stderr)
    return 0


def live(args: argparse.Namespace, usual: str, now: float) -> int:
    if not args.live:
        raise ValueError("--sessions and --margin go with --live")
    if args.db or args.provider not in (None, "openai"):
        raise ValueError("--live reads the sessions of Codex: leave out --db and --provider")
    if args.margin is not None and not math.isfinite(args.margin):
        raise ValueError("--margin must be a number of points")
    folder = local_path(str(args.sessions or usual))
    rows = last_sessions(folder, now)
    if not rows:
        raise ValueError(f"No reading of the limits in the newest Codex sessions under {folder}")
    if args.margin is not None and not any(r[3] * 60 >= DAY for r in rows):
        raise ValueError(f"The newest Codex sessions under {folder} tell of no window of a day or more: nothing to hold against the margin")
    found = limits(rows, now)
    for limit in found:
        del limit["runs_out"]  # The sessions not opened may hold a fall, or most of the last 24 hours.
    show(args, found, now)
    return int(args.margin is not None and over(found, args.margin))
