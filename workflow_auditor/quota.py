"""How much of each limit is used and at what pace: the `quota` command. It only reads."""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
import argparse
import json
import math
import os
import sqlite3
import sys
import threading

from .adapters import SHAPE_ERRORS, local_path, recorded_time
from .overview import say, started_as
from .present import clean, short_names, tokens
from .query import Selection, report
from .status_words import explain, missing
from .quota_notes import PROVIDERS, noted
from .quota_readings import COPIED, MARGIN, QuotaReadings
from .store import Store

DAY, WEEK = 86400, 10080  # Seconds, and minutes as the providers give them.
JITTER = 60  # Seconds: the reset of one window was seen to move by up to 6.
FALL = 2  # Points: parallel sessions report up to 1 point late, so a smaller fall says nothing.
LEAST = 10  # Percent used below which a run-out date jumps too much to be shown.
NEAR = 3  # Points between the readings on both sides of a day ago: with more, the use of the last 24 hours is a guess.
TRIES = 50  # Sessions that --live opens to find a window of a day or more of Codex's own limit.
SHOWN, UNPRICED = 5, 3  # Names in a line of the shares, and models without a price.
PATIENCE = 3  # Seconds of work before a word about it.
TIMES = {"as_of", "since", "until", "at", "starts", "resets", "fell_at", "window_average", "last_24_hours", "topped_up_at",
         "used_up_at", "other_window_from"}
NAMES = {"openai": "Codex", "anthropic": "Claude Code"}
# The sources that the reports choose. A fork repeats its parent's readings, dated at its own start: they would make
# an old percentage look new. For speed, most sources are neither left out nor forks, and only those with readings are looked at.
LEFT_OUT = "status='retired' OR :active<>'[]' AND registration NOT IN (SELECT value FROM json_each(:active))"
OWN = f"""(source_id NOT IN (SELECT id FROM sources WHERE id IN (SELECT source_id FROM quota) AND ({LEFT_OUT}
                            OR json_extract(detail,'$.codex_copy.parent') IS NOT NULL OR json_extract(detail,'$.codex_copy.fork')))
  OR source_id NOT IN (SELECT id FROM sources WHERE {LEFT_OUT})
     AND at>:copied+(SELECT at FROM quota WHERE source_id=q.source_id AND n=0))"""


def limits(rows: Iterable[tuple], now: float, accounts: dict[str, int] | None = None) -> list[dict]:
    """What is known at `now` of each limit, from the readings `(at, provider, limit, minutes, used, resets_at,
    balance, source)` of any provider. Times are epoch seconds; `source` may name its session after a colon.
    A limit is left out from one window after its reset. `accounts` gives the number of the account of a source, when
    there are several: then each one with an open window has its own entry."""
    found = []
    for (provider, name, minutes), group in by_limit(rows, now).items():
        for number, own, of in _by_account(group, accounts, now) if accounts and provider == "openai" else [(None, group, {})]:
            if now < own[-1][5] + minutes * 60:
                found.append((_limit(name, own, now), number, of))
    for limit, number, of in found if any(number for _, number, _ in found) else ():
        if of:
            limit["account"] = number
            for other in limit["other_windows"]:
                other["account"] = next((n for end, n in of.items() if abs(end - other["resets"]) <= MARGIN), None)
    return [limit for limit, _, _ in found]


def _by_account(group: list[tuple], accounts: dict[str, int], now: float) -> list[tuple]:
    """Of one limit: each account to show, its readings, and the account of every window by its reset. Those are the
    account of the newest reading, with the windows of no known account beside it, and any other with an open window."""
    windows = by_window(group)
    of = {end: account_of(own, accounts) for end, own in windows.items()}
    newest = next(of[end] for end, own in windows.items() if own[-1] is group[-1])
    shown = {newest} | {number for end, number in of.items() if number and end > now}
    result = []
    for number in sorted(shown, key=lambda n: (n is None, n)):
        rows = {id(r) for end, own in windows.items() if of[end] == number or number == newest and of[end] is None for r in own}
        result.append((number, [r for r in group if id(r) in rows], of))
    return result


def by_window(group: list[tuple]) -> dict[float, list[tuple]]:
    """The readings of one limit, given by time, under the newest reset read of each window."""
    ends: dict[float, float] = {}  # The window that each reset read belongs to.
    own: dict[float, list[tuple]] = {}
    for row in reversed(group):
        if row[5] not in ends:
            ends[row[5]] = next((end for end in own if abs(row[5] - end) <= MARGIN), row[5])
        own.setdefault(ends[row[5]], []).append(row)
    return {part[-1][5]: part for those in own.values() for part in _apart(those[::-1])}


def _apart(own: list[tuple]) -> list[list[tuple]]:
    """Windows can end within MARGIN of each other. They are two when the readings go from one reset to the other,
    back, and again to the other; the reset of one window can drift, but does not go back. Each part is looked at
    again, for a third one: it has fewer resets than the whole, so this ends."""
    logged = [r for r in own if r[7] != "typed"]
    gap, middle = max(((b - a, (a + b) / 2) for a, b in pairwise(sorted({r[5] for r in logged}))), default=(0, 0))
    if gap <= JITTER or sum(a != b for a, b in pairwise(r[5] > middle for r in logged)) < 3:
        return [own]
    low, high = [r for r in own if r[5] <= middle], [r for r in own if r[5] > middle]
    return [part for half in (low, high) for part in _apart(half)]


def account_of(own: list[tuple], accounts: dict[str, int]) -> int | None:
    """The account of most of a window's readings above 0%. Some can be of another: a session goes on after the person
    changes the account, and only the one that created it is known."""
    votes = Counter(accounts[r[7]] for r in own if r[4] > 0 and r[7] in accounts).most_common(2)
    return votes[0][0] if votes and (len(votes) == 1 or votes[0][1] > votes[1][1]) else None


def by_limit(rows: Iterable[tuple], now: float) -> dict[tuple, list[tuple]]:
    """The readings until `now` by `(provider, limit, minutes)`, in the order to show them; each limit's by time."""
    groups: dict[tuple, list[tuple]] = {}
    for row in sorted((r for r in rows if r[0] <= now), key=lambda r: r[0]):  # Of one second, the last one given wins.
        name = row[2] or ("codex" if row[1] == "openai" else None)  # Older Codex versions do not name it.
        groups.setdefault((row[1], name, row[3]), []).append(row)
    return {key: groups[key] for key in sorted(groups, key=lambda k: (k[0], k[1] or "", -k[2]))}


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


def stored(store: Store, now: float, past: bool = False) -> tuple[list[tuple], dict[str, int]]:
    """Codex's readings in the database: of each limit, those that its newest window can hold; with `past`, all those
    of the weekly limits. And the number of the account of each source, by its first reading, when several are known."""
    try:
        if not store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='quota'").fetchone():
            raise ValueError("This database holds no readings of the limits: the version that wrote it did not store "
                             f"them. `{started_as()} ingest` adds them")
        active = json.dumps([s["name"] for s in store.config().get("sources", [])])
        rows, wanted = [], {"now": now, "active": active, "copied": COPIED}
        newest = f"SELECT limit_id,minutes,max(at) FROM quota q WHERE at<=:now AND {OWN} GROUP BY 1,2"
        for name, minutes, last in store.db.execute(newest, wanted).fetchall():
            if past and minutes != WEEK:
                continue
            rows += store.db.execute(
                "SELECT at,'openai',limit_id,minutes,used,resets_at,balance,'codex_log:'||source_id "
                "FROM quota q WHERE at BETWEEN :since AND :now AND minutes=:minutes AND limit_id IS :name "
                f"AND {OWN} ORDER BY at,source_id,n",
                {**wanted, "name": name, "minutes": minutes, "since": 0 if past else last - minutes * 60})
        known = store.db.execute(
            "SELECT first,json_extract(detail,'$.account') account,'codex_log:'||id FROM sources JOIN (SELECT source_id,min(at) first "
            f"FROM quota q WHERE at<=:now AND {OWN} GROUP BY 1) ON id=source_id WHERE account IS NOT NULL ORDER BY 1,2", wanted).fetchall()
        numbers = {account: n for n, account in enumerate(dict.fromkeys(account for _, account, _ in known), 1)}
        return rows, {source: numbers[account] for _, account, source in known} if len(numbers) > 1 else {}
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


def used_by(store: Store, provider: str, since: float, until: float) -> dict | None:
    """The shares of the provider's logged use, by the list price that `report` gives as its share; None without use."""
    return shares_of(report(store, Selection(since, until, providers=(provider,), group_by=("repo", "model", "role"))), since, until)


def shares_of(result: dict, since: float, until: float, keys: tuple = ("repo", "model", "role")) -> dict | None:
    """`used_by` from a report of those dates that is grouped by `keys`."""
    summary, coverage = result["summary"], result["coverage"]
    prices, unpriced = summary["list_estimates"], coverage.get("unpriced_models", [])
    notes = [sentence for sentence, _ in explain(result)] if result["status"] == "partial" else []
    if coverage["omitted"]["aggregate_crosses_boundary"]:
        notes += missing(result)[-1:]
    if summary["unpriced_events"] and not unpriced:  # Without a price book no model is named.
        notes += missing(result)[:1]
    if len(prices) > 1:
        notes.append("This use has prices in more than one unit, so there are no shares.")
    whole = Decimal(prices[0]["known_max"]) if len(prices) == 1 else 0
    if not summary["events"] or not (whole or unpriced or notes):
        return None
    shares: dict[str, Counter] = {key: Counter() for key in keys}
    for group in result["groups"] if whole else ():
        for key, names in shares.items():
            names[group["group"][key]] += sum(Decimal(price["known_max"]) for price in group["list_estimates"])
    return {"basis": "list_estimate", "status": result["status"], "since": since, "until": until,
            **{key: [{"name": name, "share": float(amount / whole)} for name, amount in names.most_common() if amount]
               for key, names in shares.items()},
            "unpriced_models": unpriced, "notes": notes}


def dates_of_use(limit: dict) -> tuple[int, int] | None:
    """For the shares of a weekly limit: from the start of the window in force, or its last fall, to its reading."""
    since, until = int(limit["fell_at"] or limit["starts"]), int(limit["reading"]["at"]) + 1  # The record of the reading holds use too.
    # A reset given late by some seconds, or rounded up, can put the start after the reading.
    return (since, until) if limit["window_minutes"] == WEEK and limit["state"] != "reset" and since < until else None


def add_shares(store: Store, found: list[dict]) -> None:
    """`used_by` for each weekly limit."""
    windows: dict[tuple, list[dict]] = {}
    for limit in found:
        dates = dates_of_use(limit)
        if dates:
            windows.setdefault((limit["provider"], *dates), []).append(limit)
    slow = threading.Timer(PATIENCE, aside, ["Reading the logged use, to show what used each weekly limit."])
    slow.start()
    try:
        with store.read_snapshot():  # One load for all the limits.
            for (provider, *dates), those in windows.items():
                try:
                    shares = used_by(store, provider, *dates)
                except (ValueError, KeyError, TypeError, sqlite3.Error) as exc:  # A damaged database gives any of them.
                    aside(f"What used {NAMES.get(provider, provider)} is not shown: {exc}")
                    continue
                for limit in those if shares else ():
                    limit["used_by"] = shares
    finally:
        slow.cancel()


def aside(words: str) -> None:
    """Say it on stderr. One that is full or cut does no harm to what goes to stdout, now or at exit."""
    try:
        say(words)
    except OSError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stderr.fileno())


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
    return round(value, 4 if key == "share" else 1) if isinstance(value, float) else value


def span(seconds: float) -> str:
    size, unit = next((s, u) for s, u in ((DAY, "days"), (3600, "h"), (60, "min")) if seconds >= 2 * s or s == 60)
    return f"{seconds / size:.0f} {unit}"


def is_old(limit: dict, now: float) -> bool:
    """A reading from more than a tenth of the window ago: old enough to mislead."""
    return now - limit["reading"]["at"] > limit["window_minutes"] * 6


def day(moment: float) -> str:
    local = datetime.fromtimestamp(moment).astimezone()
    return f"{local:%a} {local.day} {local:%b %H:%M}"


def called(limit: dict, accounts: bool) -> str:
    """`accounts`: whether the account of some limit shown is known."""
    number = limit["account"] if accounts and limit["provider"] == "openai" else None
    return (NAMES.get(limit["provider"], limit["provider"]) + (f" ({limit['limit']})" if limit["limit"] not in (None, "codex") else "")
            + (f", account {number}" if number else ", account not recorded" if accounts and limit["provider"] == "openai" else ""))


def to_hour(moment: float) -> float:
    return (moment + 1800) // 3600 * 3600


def fell_words(limit: dict) -> str:
    return ("a reset given early, or another account with the same reset"
            + {"status_line": ", or an old value from an idle session", "typed": ", or a percentage typed wrong"}.get(limit["reading"]["source"], "")
            + ("; so no run-out date" if limit["window_minutes"] >= 1440 else ""))


def credit_words(limit: dict, now: float, day: Callable[[float], str], ago: str = "ago") -> str:
    c, week = limit["credits"], "week" if limit["window_minutes"] == WEEK else "window"
    return (f"balance {c['balance']}, read {span(now - c['at'])} {ago}"
            + (f"; at least {c['at_least_spent']} spent this {week}" if c["at_least_spent"] else "")
            + (f"; topped up {day(c['topped_up_at'])}" if c["topped_up_at"] else ""))


def other_words(limit: dict, other: dict, day: Callable[[float], str]) -> str:
    return (f"{other['used_percent']:.0f}%, resets {day(other['resets'])}; "
            + ("probably reset early: sessions of the same account" if limit.get("account") and other["account"] == limit["account"]
               else "another account, or a limit that was reset early")
            + (", or a reset typed wrong" if "typed" in (limit["reading"]["source"], other["source"]) else ""))


def leading(rows: list[tuple]) -> tuple[list[tuple], float]:
    """The `(name, share)` that a short list shows, and the share of the others."""
    first = [row for n, row in enumerate(rows) if n < SHOWN - (len(rows) > SHOWN) or row[0] in ("unattributed", "unknown")]
    return first, sum(share for _, share in rows) - sum(share for _, share in first) if len(first) < len(rows) else 0


def shares_text(used: dict) -> list[tuple[str, str]]:
    """The lines of `used_by`: a label and its words. The roles are in JSON alone."""
    lines, paths = [], short_names([row["name"] for row in used["repo"]])
    for key, label in (("repo", "repository"), ("model", "model")):
        rows = [(paths.get(row["name"], row["name"]) if key == "repo" else row["name"], row["share"]) for row in used[key]]
        first, others = leading(rows)
        if len(first) < len(rows):
            first.append(("others", others))
        if rows:
            lines.append((label, "   ".join(f"{clean(name)} " + ("<1%" if share < 0.005 else f"{share:.0%}") for name, share in first)))
    if used["unpriced_models"]:
        more = len(used["unpriced_models"]) - UNPRICED
        lines.append(("without a price", "; ".join(
            f"{clean(m['model'])} ({m['unpriced_events']:,} event{'s' * (m['unpriced_events'] != 1)}, "
            f"{tokens(m['known_input_tokens'] + m['known_output_tokens'])} tokens)" for m in used["unpriced_models"][:UNPRICED])
            + (f" and {more} more" if more > 0 else "")))
    return lines + [("partial" if used["status"] == "partial" else "not in the shares", note) for note in used["notes"]]


def text(found: list[dict], now: float, margin: float | None = None) -> str:
    """In the time zone of the machine."""
    def pace(points: float) -> str:
        size = f"{abs(points):.0f}"
        return "on an even pace" if size == "0" else f"{size} point{'s' * (size != '1')} {'above' if points > 0 else 'below'} an even pace"

    def gate(percent: float, elapsed: float) -> str:
        return (f"now {elapsed:.1f}% of it gone, " + ("used up, so over any margin" if percent >= 100 else
                ("" if exceeds(percent, elapsed, margin) else "not ") + f"over the margin of {margin:g}"))

    lines, shown = [], []

    def line(label: str, words: str) -> None:
        lines.append(f"{label:<23}  {words}")

    for limit in found:
        minutes, reading, resets = limit["window_minutes"], limit["reading"], limit["resets"]
        judged = margin is not None and minutes >= 1440
        age, week = now - reading["at"], "week" if minutes == WEEK else "window"
        used = f"{reading['used_percent']:.0f}% used"
        dated = used + (f" {span(age)} ago" if is_old(limit, now) else "")
        size, unit = next((minutes / n, u) for n, u in ((1440, "day"), (60, "hour"), (1, "minute")) if minutes % n == 0 or n == 1)
        head = f"{called(limit, "account" in limit)}, " + ("weekly limit" if minutes == WEEK else f"{size:g} {unit}{'s' * (size != 1)}")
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
            line("  fell", f"{day(limit['fell_at'])}: {fell_words(limit)}")
        if limit.get("runs_out"):
            why, words = limit["runs_out"]["no_date"], {"lasts": "it lasts", "already_used_up": "already used up", "too_few_readings": "too few readings"}
            ends = [f"{which} " + (words[why[key]] if key in why else f"about {day(to_hour(end))}, {span(resets - end)} before the reset")
                    for which, key, end in ((f"at this {week}'s average,", "window_average", limit["runs_out"]["window_average"]),
                                            ("at the pace of the last 24 hours,", "last_24_hours", limit["runs_out"]["last_24_hours"]))]
            both = list(why.values()) == ["lasts", "lasts"]
            line("  runs out", "it lasts at either pace" if both else f"{ends[0]};")
            if not both:
                line("", ends[1])
        if limit["credits"] and minutes >= 1440:
            line("  credits", credit_words(limit, now, day))
        for other in limit["other_windows"]:
            line("  also seen", other_words(limit, other, day)
                 + ("; " + gate(other["used_percent"], other["elapsed_percent_now"]) if judged else ""))
        if judged:
            line("  margin", "the window that was read has ended, so it closes nothing" if limit["state"] == "reset"
                 else f"the {week}: " + gate(reading["used_percent"], limit["elapsed_percent_now"]))
        shares = limit.get("used_by")
        if shares and id(shares) not in shown:  # Limits of one provider and window have the same shares: said once.
            shown.append(id(shares))
            lines.append(f"  what used {NAMES.get(limit['provider'], limit['provider'])}"
                         + (f" since {day(shares['since'])}" if limit["fell_at"] else "") + ", by list price (an estimate, of the logged use)")
            for label, words in shares_text(shares):
                line("    " + label, words)
    if not found:
        lines.append("Every window that was read ended long ago; used since: unknown.")
    logged = "; the shares cover only the logs read here" if shown else ""
    if any("account" in limit and limit.get("used_by") for limit in found):
        logged += ", of all accounts"
    return "\n".join([*lines, f"A percentage covers the whole account, other machines and chat included{logged}.", ""])


def options(command: argparse.ArgumentParser, db_help: str) -> None:
    command.add_argument("--provider", choices=PROVIDERS, help="Only the limits of this one: openai is Codex, anthropic is Claude Code")
    command.add_argument("--p", dest="provider", choices=PROVIDERS, help=argparse.SUPPRESS)  # As before --past, which also begins so.
    command.add_argument("--format", choices=("text", "json"), default="text")
    command.add_argument("--db", type=Path, help=db_help + ". Only Codex's readings come from it: those of note-quota "
                         "are yours, and are read from the tool's folder whichever database this names")
    command.add_argument("--past", type=int, nargs="?", const=4, metavar="N", help="Instead, the last N windows of each "
                         "weekly limit that ended (4 when N is left out), and how much was left at most")
    command.add_argument("--live", action="store_true", help="Read Codex's newest session files, not the database; without a reading, exit 2")
    command.add_argument("--sessions", type=Path, help="With --live: where the session files are (default: $CODEX_HOME/sessions, or ~/.codex/sessions)")
    command.add_argument("--margin", type=float, help="With --live: exit 1 when a window of a day or more is used up, or now "
                                                      "more than this many points above an even pace")


def show(args: argparse.Namespace, found: list[dict], now: float) -> None:
    if args.format == "json":
        print(json.dumps(plain({"schema": "workflow_auditor.quota.v1", "as_of": now, "limits": found}), indent=2))
    else:
        words, encoding = text(found, now, args.margin), getattr(sys.stdout, "encoding", None) or "utf-8"  # A name may not fit it.
        print(words.encode(encoding, "backslashreplace").decode(encoding), end="")


def recorded_notes(trouble: list[str]) -> list[tuple]:
    try:
        notes, damaged = noted()
    except (OSError, ValueError) as exc:
        trouble.append(f"Cannot read what note-quota recorded: {exc}")
        return []
    if damaged:
        trouble.append(f"Skipped {damaged} damaged row{'s' * (damaged != 1)} of quota.jsonl, which note-quota writes")
    return notes


def readable(store: Store, now: float, by_account: bool) -> tuple[list[dict], bool]:
    """The limits of the database and of `note-quota`, for a report that shows them beside its own figures, and whether
    all the notes were read. Whatever fails is a line on stderr: the report is what was asked for."""
    rows, accounts, trouble = [], {}, []
    try:
        rows, accounts = stored(store, now)
    except ValueError as exc:
        aside(f"Codex's limits are not shown: {exc}")
    notes = recorded_notes(trouble)
    for words in trouble:
        aside(words)
    return limits(rows + notes, now, accounts if by_account else None), not trouble


def for_page(store: Store, now: float, words: Callable[[dict, float], dict | None]) -> list[tuple]:
    """The same for `html`, each with its `words`. No reading may stop the page: its other figures do not need them."""
    try:
        found = readable(store, now, by_account=False)[0]  # Its cards do not tell accounts apart.
        json.dumps(plain(found), allow_nan=False)  # What `quota` could not print, the page cannot show.
        return [(limit, words(limit, now)) for limit in found]
    except (*SHAPE_ERRORS, ArithmeticError, OSError, sqlite3.Error) as exc:
        aside(f"The limits are not shown: {exc or type(exc).__name__}")
        return []


def weekly_lines(store: Store, claude: bool, now: float) -> list[str]:
    """For the command without arguments: a line for each weekly limit, and how to record Claude's when it has use and
    no reading."""
    found, whole = readable(store, now, by_account=True)
    lines = [text([limit], now).partition("\n")[0] for limit in found if limit["window_minutes"] == WEEK]
    if claude and whole and not any(l["provider"] == "anthropic" for l in found):
        lines.append(f"Claude Code does not log its percentage; `{started_as()} note-quota --help` shows how to record it")
    return lines


def known(args: argparse.Namespace, store: Store | None, trouble: list[str], now: float, find: Callable) -> list[dict]:
    """What `find` makes of the readings of the database and those of `note-quota`, together. `trouble` holds what could
    not be read so far: it is an error only when nothing is left to show."""
    rows, accounts = [], {}
    if store and args.provider in (None, "openai"):
        try:
            rows, accounts = stored(store, now, args.past is not None)
        except ValueError as exc:
            trouble.append(str(exc))
    codex = len(trouble)
    notes = recorded_notes(trouble)
    if trouble and len(trouble) == codex and not notes:
        trouble.append(f"to record a limit yourself, see `{started_as()} note-quota --help`")
    found = find([r for r in rows + notes if args.provider in (None, r[1])], now, accounts)
    if trouble and not found:
        raise ValueError("; ".join(trouble))
    trouble[:codex] = [f"Codex's limits are not shown: {words}" for words in trouble[:codex]]
    return found


def tell(trouble: list[str]) -> None:
    if sys.stderr:  # None when it is closed, and print would then use stdout.
        print(*trouble, sep="\n", end="\n" * bool(trouble), file=sys.stderr)


def recorded(args: argparse.Namespace, store: Store | None, trouble: list[str], now: float) -> int:
    found = known(args, store, trouble, now, limits)
    if store:
        add_shares(store, found)
    if found or args.format == "json":
        show(args, found, now)
    else:
        print(f"No reading of a current limit{' of ' + args.provider if args.provider else ''} here. Codex writes its own in its logs as it "
              f"works on a ChatGPT plan, and `{started_as()} ingest` reads the new logs; `{started_as()} note-quota --help` shows how to "
              "record any other.")
    tell(trouble)
    return 0


def live(args: argparse.Namespace, usual: str, now: float) -> int:
    if args.past is not None:
        raise ValueError("--past reads the database and what note-quota recorded: leave out --live, --sessions and --margin")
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
