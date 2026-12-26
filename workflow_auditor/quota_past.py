"""`quota --past`: the weekly windows that ended, and how much of each was left at most. It only reads."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import nullcontext
from decimal import Decimal
from itertools import groupby, pairwise
import argparse
import json
import math
import re
import textwrap

from .accounts import NAMES, NOT_RECORDED
from .labels import Labels, read_labels
from .overview import started_as
from .query import reporter
from .quota import (DAMAGED, FALL, WEEK, _believed, _used, account_of, aside, by_limit, by_window, called, day, known, plain, put, shares_of,
                    shares_text, soon, span, tell)
from .quota_readings import MARGIN
from .store import Store

LENGTH = WEEK * 60  # Seconds.
LATELY = 28 * 86400  # Seconds: with older windows the load is of months.
FALLS = 20  # In JSON, of one window: the first ones and the last ones.


def windows(rows: Iterable[tuple], now: float, count: int, accounts: dict[str, int] | None = None) -> list[dict]:
    """The last `count` windows that ended of each weekly limit and account, the newest first, from what `limits`
    takes. One that was never read above 0% is left out: Codex's reset moves with each reading until the first use."""
    found = []
    for (_, name, minutes), group in by_limit(rows, now).items():
        if minutes != WEEK:
            continue
        used = {end: own for end, own in by_window(group).items() if any(high for _, high in _used(own)[2])}
        of = {end: account_of(own, accounts or {}) for end, own in used.items()}
        for number in sorted({*of.values()}, key=lambda n: (n is None, n)):
            ended = sorted((end for end in used if end <= now and of[end] == number), reverse=True)[:count]
            found += [_window(name, end, used, of) for end in ended]
    return found


def _window(name: str | None, resets: float, used: dict[float, list[tuple]], of: dict[float, int | None]) -> dict:
    """The one of `used` that ends at `resets`; `of` gives the account of each."""
    starts, own, mine = resets - LENGTH, used[resets], of[resets]
    # When another window of the limit began, if that was before this one's reset: one that may have cut it short, or
    # else one of another account.
    began = sorted((end - LENGTH, of[end]) for end in used if starts + MARGIN < end - LENGTH < resets - MARGIN)
    other, whose = next((b for b in began if None in (mine, b[1]) or b[1] == mine), began[0] if began else (None, None))
    foreign = None not in (mine, whose) and mine != whose
    closed = resets if other is None or foreign else other
    inside, points = [r for r in own if r[0] <= closed], _used(own)[2]
    high, _, before = _used(inside)
    top = max((value for _, value in before), default=0)
    rose = None
    if other is not None and inside:  # An answer under way when the other began may still tell of this one.
        early, late = (max((value for at, value in points if (at <= other + MARGIN) == first), default=0) for first in (True, False))
        rose = late >= early + 1  # Less is a matter of how each source rounds.
    kept = inside[:]
    for row in (r for r in own if r[0] > closed):  # A session that comes late repeats an old value, which is no fall.
        if row[4] == high or row[4] > top:
            kept.append(row)
            high, top = row[4], max(top, row[4])
    high, fell, points = _used(kept)
    back = _jumped(kept, high)
    at, provider, *_, source = kept[-1]
    falls = [{"at": when, "from_percent": before, "to_percent": after} for (_, before), (when, after) in pairwise(points) if after < before]
    # The other account's window did not cut this one, but what was used of this one then has to be read.
    unknown = back is not None or other is not None and not (foreign and (high >= 100 or at > other + MARGIN))
    origins = own + (used[other + LENGTH] if other is not None else [])
    return {"provider": provider, "limit": name, "account": mine, "window_minutes": WEEK, "starts": starts, "resets": resets,
            "reading": {"at": at, "used_percent": high, "source": source.partition(":")[0]},
            "hours_unread": max(0.0, (resets - at) / 3600),
            "left_percent_at_most": max(0.0, 100.0 - high) if not unknown else None,
            "used_up_at": next((when for when, value in points if value >= 100 and (fell or 0) <= when <= resets and back is None), None),
            "falls": falls if len(falls) <= FALLS else falls[:FALLS // 2] + falls[-FALLS // 2:], "falls_count": len(falls),
            "jumped_to": back, "other_window_from": other, "other_window_account": whose, "rose_after_other": rose,
            "sources": sorted({r[7].partition(":")[0] for r in origins})}


def _jumped(own: list[tuple], high: float) -> float | None:
    """The value reached in one step after a fall, not above the use before it: new use, or an old value of an idle
    Claude Code session. It is settled by a small step up from it, a reading above all, or a lower `high`. The rows can be
    a day apart (`quota_notes` cuts them), so neither the time of the step nor the values before the fall settle it."""
    own, top, peak, back = _believed(own), 0.0, None, None
    for last, row in pairwise(own):
        top = max(top, last[4])
        if row[4] >= top + 1:
            peak = back = None
        elif last[4] - row[4] > FALL:
            peak = last[4]
        elif (row[4] - last[4] > FALL and peak is not None and row[7] != "typed"
              and (row[1] == "anthropic" or row[4] >= peak - FALL)):  # Codex has no idle values: only another account's.
            back = row[4]
        elif back is not None and (row[4] > back or row[7] == "typed"):
            back = None
    return back if back is not None and high >= back else None


def add_shares(store: Store, found: list[dict], now: float, several: bool, labels: Labels | None = None) -> None:
    """`used_by` and `logged_after_reading`, for the newest window of each provider and account that ended lately and in which
    no other began: a session resumed after a change of account keeps the first one, so whose use it is would not be known.
    `several`: whether the readings are of more than one known account."""
    newest: dict[tuple, dict] = {}
    for window in found:  # A limit with a name can be of one model, and the shares are of all the provider's use.
        if window["other_window_from"] is None and window["limit"] in (None, "codex") and window["resets"] >= now - LATELY:
            newest.setdefault((window["provider"], window["account"]), window)
    keys, make, slow = ("repo", "model", "role", *(["label"] if labels else [])), None, soon()
    try:
        for window in newest.values():
            try:
                make = make or reporter(store, min(int(w["starts"]) for w in newest.values()), max(int(w["resets"]) for w in newest.values()), keys, labels)
                window.update(_shares(make, window, several, keys))
            except DAMAGED as exc:
                aside(f"What used {NAMES.get(window['provider'], window['provider'])} is not shown: {exc}")
    finally:
        slow.cancel()


def _shares(make: Callable, window: dict, several: bool, keys: tuple) -> dict:
    """The two fields of a window, for its account alone when that is known. None without use, or when that of a known
    account would pass for the use of a window that names none."""
    provider, number, since, until = window["provider"], window["account"], int(window["starts"]), int(window["resets"])
    account = called(window, True) if number else None  # The name that the reports give it.
    result, worked = make(provider, since, until, account)
    used, known, note, after = shares_of(result, since, until, keys), len(worked - {NOT_RECORDED}), None, None
    if not used or provider == "openai" and not number and known > (0 if several else 1):
        return {}
    if number and NOT_RECORDED in worked:
        note = "Use with no account recorded is left out: some of it may be of this account."
    elif not number and known > 1:
        note = f"Of {known} accounts together: the readings of {NAMES[provider]} name none."
    if not (note or used["notes"] or used["unpriced_models"]):  # Else a part would pass for all of the use.
        late = max(since, int(window["reading"]["at"]) + 1)  # The record of the reading holds use too.
        later = make(provider, late, until, account)[0] if late < until else None
        if not later:
            after = 0.0
        elif not later["coverage"]["omitted"]["aggregate_crosses_boundary"]:
            amounts = [sum(Decimal(price["known_max"]) for price in r["summary"]["list_estimates"]) for r in (later, result)]
            after = float(amounts[0] / amounts[1])
    return {"used_by": {**used, "accounts_note": note}, "logged_after_reading": after}


def _whole(used: float) -> str:
    """Rounded down, so that what was left is rounded up and "at most" stays true."""
    return f"{math.floor(used)}%"


def text(found: list[dict], logged: bool = False) -> str:
    """In the time zone of the machine, at most 80 columns wide. `logged`: whether there is a database to ask for the use."""
    lines, cut, early, away, named = [], [], [], [], any(w["account"] for w in found)

    def line(starts: float, resets: float, words: str) -> None:
        lines.append(f"  {f'{day(starts)} to {day(resets)}':<36}  {words}")

    def more(label: str, words: str) -> None:
        for number, part in enumerate(textwrap.wrap(words, 55, break_on_hyphens=False)):
            lines.append(f"{'' if number else '    ' + label:<23}  {part}".replace("\xa0", " "))

    def ahead(window: dict, at: float) -> str:
        return f"{span(window['resets'] - at)} before the reset" if window["resets"] - at >= 60 else ""

    for name, those in groupby(found, lambda window: called(window, named)):
        lines += textwrap.wrap(f"{name}, weekly windows that ended", 80, subsequent_indent="  ", break_on_hyphens=False)
        newer = None
        for window in those:
            starts, resets, left, at = window["starts"], window["resets"], window["left_percent_at_most"], window["reading"]["at"]
            mine, whose, back = window["account"], window["other_window_account"], window["jumped_to"]
            foreign = None not in (mine, whose) and mine != whose
            if newer is not None and newer - resets >= LENGTH - MARGIN:
                if mine:
                    line(resets, newer, f"no use of account {mine} read: left unknown")
                elif not (named and window["provider"] == "openai"):  # The use can be under the name of an account.
                    line(resets, newer, "no use read: what was left is unknown")
            falls, high = window["falls"], window["reading"]["used_percent"]
            newer, used = starts, _whole(high)
            if left is None and window["other_window_from"] is not None and not (foreign and back is not None):
                same = mine and whose == mine and not window["rose_after_other"]
                (away if foreign else early if same else cut).append(window)
                what = f"account {whose} began" if foreign else "probably reset" if same else "another began"
                line(starts, resets, f"read {used}; {what} {day(window['other_window_from']).partition(' ')[2]}")
                if window["rose_after_other"]:
                    more("rose after that", "so this window was still in use")
            elif left is None:
                line(starts, resets, f"read {used}: what was left is unknown")
                more("jumped", f"to {_whole(back)} after a fall: new use, or an old value")
            elif left:
                # With no rise since the last fall, the value can be an old one of an idle session: the bound still holds.
                verb = f"read {used}" if falls and high == falls[-1]["to_percent"] else f"{used} used"
                line(starts, resets, f"{verb}: at most {100 - math.floor(high)}% was left")
                more("last read", ahead(window, at) or "until the reset")
                after = window.get("logged_after_reading")
                if after is not None and ahead(window, at):
                    part = "none" if not after else "<1%" if after < 0.005 else ">99%" if 0.995 <= after < 1 else f"{after:.0%}"
                    whose = f"account {mine}'s" if mine else "the"
                    more("", f"{part} of {whose} logged use came after it")
            else:
                line(starts, resets, f"{used} used: nothing was left")
                up = window["used_up_at"]
                more("used up", ", ".join(filter(None, (f"by {day(up)}", ahead(window, up)))) if up else "first read after the reset")
            if len(falls) == 1:
                more("fell", f"from {_whole(falls[0]['from_percent'])} to {_whole(falls[0]['to_percent'])} on {day(falls[0]['at'])}")
            elif falls:
                more("fell", f"{window['falls_count']} times, {day(falls[0]['at'])} to {day(falls[-1]['at'])}")
            if used_by := window.get("used_by"):
                name = NAMES.get(window["provider"], window["provider"])
                lines.append(f"    account {mine}'s logged use, by list price (an estimate)" if mine else
                             f"    what used {name}, by list price (an estimate, of the logged use)")
                if used_by["status"] == "partial":  # Its notes can take nine lines.
                    used_by = {**used_by, "notes": ["some records could not be read or counted; `report` says which"]}
                for label, words in shares_text(used_by):  # A name stays beside its share.
                    more("  " + label, re.sub("(?<! ) (?! )", "\xa0", words) if label in ("repository", "model", "label") else words)
                if used_by["accounts_note"]:
                    more("  accounts", used_by["accounts_note"])
    notes = []

    def means(what: str, those: list[dict], *more: tuple[str, str]) -> str:
        sources = {source for window in those for source in window["sources"]}
        causes = ["a reset given early", "another account", *(cause for source, cause in (("typed", "a value typed wrong"), *more) if source in sources)]
        return f"{what} means {', '.join(causes[:-1])} or {causes[-1]}"

    fallen = [w for w in found if w["falls"]]
    if early:
        notes.append("Probably reset: sessions of the same account began another window before the reset, so what was left is "
                     "unknown.")
    if away:
        notes.append("Where sessions of another account began a window and this one was not read again, what was left is unknown.")
    if cut:
        notes.append(means("Another window before the reset", cut) + ": what was left is then unknown.")
    if fallen:
        notes.append(means("A fall", fallen, ("status_line", "an old value from an idle session")) + ". The use before it is not in the percentage"
                     + ("; the shares cover the whole week." if any("used_by" in w for w in fallen) else "."))
    if any(w["left_percent_at_most"] is not None and w["hours_unread"] for w in found):
        notes.append("If a reset came early after the last reading, more was left.")
    notes.append("A percentage covers the whole account, other machines and chat included.")
    if any("used_by" in w for w in found):
        notes.append("The shares cover only the logs read here.")
    if logged and any("used_by" not in w for w in found):
        notes += ["What used a week is shown only for the newest one that ended in the last 28 days and in which no other window began.",
                  f"Any other: `report --provider P --group-by {'account,' * named}repo --since S --until U`; --format json has them as "
                  "provider, starts and resets."]
    return "\n".join([*lines, *(textwrap.fill(note, 80) for note in notes), ""])


def recorded(args: argparse.Namespace, store: Store | None, trouble: list[str], now: float) -> int:
    if args.past < 1:
        raise ValueError("Write --past with how many windows to show, 1 or more")
    labels, several = read_labels(args.labels) if args.labels else None, {}
    with store.read_snapshot() if store else nullcontext():  # An ingest between the two could change the numbers of the accounts.
        found = known(args, store, trouble, now, lambda rows, now, accounts: several.update(accounts) or windows(rows, now, args.past, accounts))
        if store:
            add_shares(store, found, now, bool(several), labels)
    if args.format == "json":
        print(json.dumps(plain({"schema": "workflow_auditor.quota_past.v1", "as_of": now, "windows": found}), indent=2))
    elif found:
        put(text(found, store is not None))
    else:
        print(f"No reading of a weekly window that ended{' of ' + args.provider if args.provider else ''} here. Codex's come from its "
              f"logs, through `{started_as()} ingest`; of any other, `{started_as()} note-quota` keeps them from its first use on.")
    tell(trouble)
    return 0
