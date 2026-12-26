"""`paid`: the money that a person paid each provider, from a file written by hand, and the list price of the logged use
per unit of it. An amount goes to stdout and nowhere else: no error repeats one. Sums are exact fractions, and each figure
is rounded once, when it is written."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from decimal import Context, Decimal, ROUND_CEILING, ROUND_FLOOR
from fractions import Fraction
from pathlib import Path
from typing import NamedTuple
import argparse
import json
import math
import re
import threading

from . import folder
from .acknowledgments import Acknowledgments
from .model import issue_touches
from .present import UNITS, clean, money
from .query import Selection, parse_zone, report
from .quota import DAMAGED, PATIENCE, aside, put, tell
from .status_words import CAUSES, causes, group_of
from .store import Store

SCHEMA = "workflow_auditor.payments.v1"
KEYS = ("provider", "name", "paid", "amount", "currency", "credits", "since", "until")
DAYS = 28  # Shown when no dates are given, today included.
LARGEST, PLACES = 10**12, 4  # Of a number in the file: below this, and with at most so many digits after the point.
# Codex names a log after its session, so a log that could not be read still tells which one it is.
SESSION = re.compile(r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl(?:\.zst)?$")
FOOTER = ("The amounts are those of your file; nothing was checked with a provider.",)
USE_FOOTER = ("The list price of the logged use is not money saved: without the plan you might have used less, or another model.",
              "A plan may also pay for chat and other machines, which are not in these logs.")
# Of status_words.CAUSES, those that can make the known list amount of some dates too high. For the others see _raises().
HIGHER = {"retained", "conflict", "reset", "fork"}
HELP = """The file, with invented amounts (write what you were charged, taxes included):
  {"schema": "workflow_auditor.payments.v1", "payments": [
    {"provider": "anthropic", "paid": "2026-11-10", "amount": 83.65, "currency": "EUR",
     "since": "2026-11-10", "until": "2026-12-10"},
    {"provider": "openai", "paid": "2026-11-20", "amount": 61.90, "currency": "EUR", "credits": 700}]}

since is the first day that a payment covers, and until the first day that it does not. Bought credits may leave
both out until they are used up. Write a refund as a negative amount, and days without a plan as an amount of 0.
Give each plan a "name" when you have two of one provider. Extra use on top of a plan is one more row, with the
name of that plan.

This tool only reads the file. Keep it out of repositories and make it private (chmod 600 FILE). The output of this
command holds your amounts too; no other command reads the file.
"""


class Payment(NamedTuple):
    provider: str
    name: str | None
    paid: date
    amount: Decimal
    currency: str
    credits: Decimal | None
    since: date | None  # None, with `until`: bought credits that may not be used up.
    until: date | None

    def days(self, since: date, until: date) -> int:
        """How many of the dates it covers."""
        return max(0, (min(until, self.until) - max(since, self.since)).days) if self.since else 0

    def cost(self, since: date, until: date) -> tuple[Fraction, Fraction]:
        """The least and the most that these dates cost."""
        whole = Fraction(self.amount)
        if self.since is None:
            return Fraction(0), whole if self.paid < until else Fraction(0)
        part = whole * self.days(since, until) / (self.until - self.since).days
        return part, part


def _key(key: str) -> str:
    """A key for an error message. One with a digit may hold an amount."""
    return "one with a digit in it" if any(c.isdigit() for c in key) else repr(key)


def _pairs(pairs: list[tuple[str, object]]) -> dict:
    found: dict[str, object] = {}
    for key, value in pairs:
        if key in found:
            raise ValueError(f"duplicate JSON key: {_key(key)}")
        found[key] = value
    return found


def _known(row: dict, keys: Iterable[str], where: str) -> None:
    unknown = sorted(set(row) - set(keys))
    if unknown:
        raise ValueError(f"{where} has an unknown key: {_key(unknown[0])}")


def _day(value: object) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) and re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", value) else None
    except ValueError:
        return None


def _payment(row: object, where: str) -> Payment:
    if not isinstance(row, dict):
        raise ValueError(f"{where} must be an object")
    _known(row, KEYS, where)

    def need(good: object, words: str) -> None:
        if not good:
            raise ValueError(f"{where}: {words}")

    need(isinstance(row.get("provider"), str) and row["provider"], "write provider as report shows it, such as anthropic")
    need("name" not in row or isinstance(row["name"], str) and row["name"], "write name as text, or leave it out")
    for key, example in (("amount", "with a point and no quotes, such as 17.35"), ("credits", "without quotes, such as 700")):
        value = row.get(key)  # NaN and Infinity come as floats, which are no Decimal.
        if key == "amount" or key in row:
            need(isinstance(value, Decimal), f"write {key} as a number {example}")
            need(-LARGEST < value < LARGEST and value.as_tuple().exponent >= -PLACES,
                 f"{key} has too many digits: write at most 12, and {PLACES} more after the point")
    need(isinstance(row.get("currency"), str) and re.fullmatch("[A-Z]{3}", row["currency"]),
         "write currency as three capital letters, such as EUR")
    need("credits" not in row or row["credits"] > 0 and row["amount"] >= 0,
         "credits are how many were bought, above 0: write a refund as a row without them, with the days that it gives back")
    covers = "since" in row or "until" in row or "credits" not in row
    need(not covers or "since" in row and "until" in row, "write the days it covers, since and until")
    days = {key: _day(row[key]) for key in ("paid", "since", "until") if key in row}
    for key in ("paid", "since", "until") if covers else ("paid",):
        need(days.get(key), f"write {key} as a day, such as 2026-11-10")
    need(not covers or days["since"] < days["until"], "until must be after since")
    return Payment(row["provider"], row.get("name"), days["paid"], row["amount"], row["currency"], row.get("credits"),
                   days.get("since"), days.get("until"))


def read(path: Path) -> list[Payment]:
    """The payments of the file; anything wrong is one ValueError, which names the row and never an amount."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        if path.is_symlink():
            raise ValueError(f"{path} is a link to a file that is not there") from None
        raise ValueError(f"No payments at {path}. Write it by hand; paid --help shows an example") from None
    try:
        document = json.loads(raw, object_pairs_hook=_pairs, parse_float=Decimal, parse_int=Decimal)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"Payments file is not valid JSON: {exc}") from None
    except ArithmeticError:
        raise ValueError("Payments file has a number that is too long to read") from None
    if not isinstance(document, dict):
        raise ValueError("Payments file must be a JSON object")
    _known(document, ("schema", "payments"), "Payments file")
    if document.get("schema") != SCHEMA:
        raise ValueError(f"Payments file schema must be {SCHEMA}")
    if not isinstance(document.get("payments"), list):
        raise ValueError("Payments file needs a list under 'payments'")
    seen: dict[Payment, int] = {}
    for number, row in enumerate(document["payments"], 1):
        first = seen.setdefault(_payment(row, f"payment #{number}"), number)
        if first != number:
            raise ValueError(f"payments #{first} and #{number} are the same: delete one, or give each a name")
    return list(seen)


def number(value: Fraction, places: int) -> str:
    return f"{Decimal(round(value * 10**places)).scaleb(-places):f}"


class Cash(NamedTuple):
    """The money of one currency, exact."""
    currency: str
    paid: Fraction
    payments: int
    least: Fraction  # What the dates cost.
    most: Fraction
    places: int  # Digits after the point when it is written, so that no amount paid is rounded.

    def written(self) -> dict:
        return {"currency": self.currency, "paid_in_dates": number(self.paid, self.places), "payments": self.payments,
                "cost_of_dates_min": number(self.least, self.places), "cost_of_dates_max": number(self.most, self.places)}


def cash(rows: list[Payment], since: date, until: date) -> list[Cash]:
    """Paid in the dates, and what the dates cost, for each currency: two are never added."""
    found = []
    for currency in sorted({p.currency for p in rows}):
        own = [p for p in rows if p.currency == currency]
        paid = [p for p in own if since <= p.paid < until and p.amount]
        if not paid and not any(p.days(since, until) or p.since is None and p.paid < until for p in own):
            continue
        least, most = map(sum, zip(*(p.cost(since, until) for p in own)))
        found.append(Cash(currency, sum((Fraction(p.amount) for p in paid), Fraction(0)), len(paid), least, most,
                          max(2, *(-p.amount.as_tuple().exponent for p in own))))
    return found


def uncovered(rows: list[Payment], since: date, until: date) -> list[tuple[date, date]]:
    """The days of the dates that no payment covers. A refund covers none; with bought credits only, all do from the first.
    A row with neither an amount nor credits is no purchase: it covers only its own days."""
    payments = [p for p in rows if p.amount >= 0]
    covered = [(p.since, p.until) for p in payments if p.since]
    bought = [p for p in payments if p.amount or p.credits]
    if bought and all(p.credits for p in bought):
        covered.append((min(p.paid for p in bought), date.max))
    found, day = [], since
    for start, end in sorted(covered):
        if start >= until or end <= day:
            continue
        if start > day:
            found.append((day, start))
        day = end
    return found + [(day, until)] * (day < until)


def ended(rows: list[Payment], since: date, until: date, gaps: list[tuple[date, date]]) -> list[date]:
    """The days of the dates when a plan ends without a later row of its name, and something else covers that day: a
    gap would say it otherwise. A last row with amount 0 says that the plan is over. A row without a name, whose days are
    all in one row of a named plan, is taken for extra use on top of that plan, which does not end."""
    plans = [p for p in rows if p.since and p.credits is None and p.amount >= 0]
    last: dict[str | None, tuple[date, bool]] = {}
    for p in plans:
        if p.name or not any(o.name and o.since <= p.since and p.until <= o.until for o in plans):
            last[p.name] = max(last.get(p.name, (date.min, False)), (p.until, p.amount > 0))
    return sorted({end for end, plan in last.values() if plan and since <= end < until and not any(a <= end < b for a, b in gaps)})


class _File(NamedTuple):
    kinds: set[str]
    runs: set[str]
    parents: set[str]  # The runs that its run was forked from.
    spans: dict[str, tuple[float, float]]  # By provider, its first and last use.

    def holds(self, provider: str, since: float, until: float) -> bool:
        low, high = self.spans.get(provider, (math.inf, -math.inf))
        return low < until and high >= since


class _Logs(NamedTuple):
    """What the files that count hold, by path."""
    files: dict[str, _File]
    using: dict[str, list[str]]  # By run, the files that hold it or a fork of it.
    sources: set[str]
    first: dict[str, float]  # Of each provider.
    newest: float | None  # Of any.


# An aggregate has a start and an end; a row that an earlier version stored is all in `more`.
TIMES = "coalesce(at,json_extract(more,'$.at'),json_extract(more,'$.start')) AS low, coalesce(at,json_extract(more,'$.at'),json_extract(more,'$.end')) AS high"
NAMED = ",".join(f"coalesce(json_extract(s.data,'$.{name}'),o.{name})" for name in ("provider", "run"))
WHOLE = ",".join(f"CASE WHEN scope IS NULL THEN json_extract(more,'$.{name}') END AS {name}" for name in ("provider", "run"))


def _logs(store: Store) -> _Logs:
    held, first, files, sources, newest = defaultdict(list), {}, {}, set(), None
    for source, *row in store.db.execute(
            f"SELECT o.source_id,{NAMED},o.low,o.high,o.untimed FROM (SELECT source_id,scope,{WHOLE},min(low) AS low,max(high) AS high,"
            f"max(low IS NULL OR high IS NULL) AS untimed FROM (SELECT *,{TIMES} FROM observations) GROUP BY 1,2,3,4) o "
            "LEFT JOIN scopes s ON s.source_id=o.source_id AND s.n=o.scope"):
        held[source].append(row)
    kinds = {source["name"]: source.get("kind") for source in store.config().get("sources", [])}
    for source in store.sources():
        if not source.get("primary", True):
            continue
        sources.add(source["id"])
        file, copy = files.setdefault(source["path"], _File(set(), set(), set(), {})), source.get("codex_copy", {})
        file.kinds.add(source.get("kind") or kinds.get(source["registration"]))  # A file that was never read has none of its own.
        for key, those in (("run", file.runs), ("parent", file.parents)):
            those.update([copy[key]] if key in copy else [])
        for provider, run, low, high, untimed in held[source["id"]]:
            file.runs.add(run)
            if low is not None:
                first[provider] = min(low, first.get(provider, low))
            if high is not None:
                newest = max(high, newest or high)
            before, after = file.spans.get(provider, (math.inf, -math.inf))
            file.spans[provider] = (-math.inf, math.inf) if untimed else (min(before, low), max(after, high))
    using = defaultdict(list)
    for path, file in files.items():
        if "codex" in file.kinds and not file.runs and (named := SESSION.search(path)):
            file.runs.add(named[1])
    for path, file in files.items():
        for run in file.runs | file.parents:
            using[run].append(path)
    return _Logs(files, using, sources, first, newest)


def _raises(path: str | None, code: str, provider: str, since: float, until: float, logs: _Logs) -> bool:
    """Whether a source issue of this file can make the known list amount of the provider in the dates too high."""
    file = logs.files.get(path, _File(set(), set(), set(), {}))
    group, codex = group_of(code), "codex" in file.kinds
    if group == "other":
        return True
    # A record that a Codex log lost may have named the model of what follows, and the use of a lost counter goes to the next one,
    # at the price and the time of that one: a log that gave no use got none of it wrong. Of a file whose membership is not known,
    # nobody knows whether it still counts.
    if group in HIGHER or code == "membership_unverifiable" or codex and group in ("unreadable", "identity"):
        if file.holds(provider, since, until) or not file.spans and group not in ("unreadable", "identity"):
            return True
    # A fork repeats the use of the session it came from, and so can another log of one session. A repeated count is left out only when
    # the first one was read. With no known session, it can be that of any other log; but a folder, or a count of logs that need zstd,
    # names no log at all, and then only forks are looked at. An empty log has no use to repeat, and a fork without its parent was read whole.
    if file.runs:
        others = {other for run in file.runs for other in logs.using.get(run, ())}
    else:
        unnamed = code == "zstd_unavailable" or code.startswith("registered_root")
        others = [other for other, those in logs.files.items() if those.parents or not unnamed]
    return codex and group not in ("empty", "fork") and any(
        other != path and "codex" in logs.files[other].kinds and logs.files[other].holds(provider, since, until) for other in others)


def _in_conflict(store: Store, issue: dict, provider: str, since: float, until: float, sources: set[str]) -> bool:
    """Whether copies that disagree can be of the provider and the dates."""
    key, found = issue.get("event"), False
    if not isinstance(key, str):
        return True
    for source, stored, name, low, high in store.db.execute(
            f"SELECT o.source_id,coalesce(json_extract(o.more,'$.key'),o.event_key),coalesce(json_extract(s.data,'$.provider'),json_extract(o.more,'$.provider')),"
            f"o.low,o.high FROM (SELECT *,{TIMES} FROM observations WHERE event_key=? OR (event_key>? AND event_key<?)) o "
            "LEFT JOIN scopes s ON s.source_id=o.source_id AND s.n=o.scope", (key, key + ":", key + ";")):
        if source not in sources or stored != key:
            continue
        found = True
        # Copies inside one file left one row, which does not tell the provider of the others.
        if (name == provider or "source" in issue and issue["code"] == "identity_conflict") and (
                low is None or high is None or low < until and high >= since):
            return True
    return not found


def _use(store: Store, result: dict, provider: str, tz: str, logs: _Logs) -> dict:
    """What a report of one provider says: its list prices; without any, why (`none`); why they can be too low (`why`) or too
    high (`doubt`, in the words of `report`)."""
    summary, coverage, selection = result["summary"], result["coverage"], result["selection"]
    dates = selection["since_utc_epoch"], selection["until_exclusive_utc_epoch"]
    accepted = {d["source_issue_index"] for d in coverage.get("acknowledgments", {}).get("dispositions", ()) if d["disposition"] == "matched"}
    touching = [n for n, issue in enumerate(coverage["source_issues"]) if issue_touches(issue, *dates, False)]
    issues, conflicts = [coverage["source_issues"][n] for n in touching if n not in accepted], coverage["conflicts"]
    issues, conflicts = ([issue for issue in those if group_of(issue.get("code")) != "conflict" or _in_conflict(store, issue, provider, *dates, logs.sources)]
                         for those in (issues, conflicts))
    unfinished, no_time = coverage["import_state"]["state"] != "complete", coverage["omitted"]["unknown_time"]
    why, doubt = [], None
    count = (len({tuple(issue.get(key) for key in ("source", "code", "line", "event")) for issue in issues + conflicts})
             + max(0, coverage["unavailable_primary_sources"] - len({issue.get("source") for issue in coverage["source_issues"]}))
             + len(coverage["aggregate_detail_overlaps"]) + no_time + unfinished)
    if count:
        why.append(f"incomplete logs: {count:,} problem{'s' * (count != 1)} in these dates")
    place = lambda issue: (issue.get("source"), str(issue.get("code")))
    raising = {at for at in set(map(place, issues)) if _raises(*at, provider, *dates, logs)}
    high = [issue for issue in issues if place(issue) in raising]
    if high or conflicts or unfinished:
        found = causes({**coverage, "source_issues": high, "conflicts": conflicts, "acknowledgments": None, "unavailable_primary_sources": 0,
                        "aggregate_detail_overlaps": [], "omitted": {**coverage["omitted"], "unknown_time": 0}}, selection, tz)
        doubt = " ".join(filter(None, found[0])) + f" And {len(found) - 1} more: see report." * (len(found) > 1)
        if any(group_of(issue.get("code")) == "identity" or CAUSES[group_of(issue.get("code"))][1] == "real use may be higher" for issue in high):
            doubt += " The use that was read may also look higher than it was."  # The words of report tell only what is missing.
    models = list(dict.fromkeys(entry["model"] for entry in coverage.get("unpriced_models", ())))
    unpriced = ("no list price for " + ", ".join(models[:3]) + f" and {len(models) - 3} more" * (len(models) > 3) if models
                else "the database has no list prices") if summary["unpriced_events"] else None
    crossing = coverage["omitted"]["aggregate_crosses_boundary"]
    why += [f"{crossing:,} run total{'s' * (crossing != 1)} not counted, only in part inside these dates"] * bool(crossing)
    none = "; ".join([unpriced or "no logged use in these dates", *why])
    why += [unpriced] * bool(unpriced)
    # Of a provider with two units, the report calls neither complete.
    return {"listed": [{"unit": q["unit"], "known_min": q["known_min"], "known_max": q["known_max"], "complete": not why}
                       for q in summary["list_estimates"]], "none": none, "why": why, "doubt": doubt, "accepted": len(accepted.intersection(touching))}


def logged(store: Store, payments: list[Payment], since: date, until: date, tz: str, today: date, provider: str | None = None,
           acknowledgments: Acknowledgments | None = None) -> tuple[dict[str, dict], list[str]]:
    """_use() of each provider of the file, and the providers with logged use that are not in it."""
    zone = parse_zone(tz)
    start, end = (datetime.combine(day, time(), zone).timestamp() for day in (since, until))

    def ask(name: str) -> dict:  # No hours are shown: blocks are the quickest, as in quota.used_by().
        return report(store, Selection(start, end, providers=(name,), group_by=(), activity="buckets"), acknowledgments=acknowledgments)

    names, others = {provider} if provider else {p.provider for p in payments}, []
    slow = threading.Timer(PATIENCE, aside, ["Reading the logged use, to compare it with the cost."])
    slow.start()
    try:
        with store.read_snapshot():  # One load for all.
            logs = _logs(store)
            found = {name: _use(store, ask(name), name, tz, logs) for name in sorted(names)}
            if not provider:  # "unknown" is what the tool writes when a log names none.
                others = [name for name in sorted(set(logs.first) - names - {"unknown"}) if any(ask(name)["summary"]["known_token_subtotals"].values())]
    finally:
        slow.cancel()
    begins = {name: datetime.fromtimestamp(at, zone).date() for name, at in logs.first.items() if name in found}
    # The database does not hold the time of its last ingest.
    newest = datetime.fromtimestamp(logs.newest, zone).date() if logs.newest is not None else None
    for name, use in found.items():
        begin = begins.get(name)
        use["begin"] = begin and str(begin)
        if begin and begin > since:
            use["why"].append(f"the logs begin on {_date(begin, begin.year != until.year)}")
        if until > today:
            use["why"].append("these dates are not over")
        if newest and newest < min(until, today) - timedelta(1):
            use["why"].append(f"the newest logged use is of {_date(newest, newest.year != until.year)} (ingest again if you worked later)")
    return found, others


def _digits(value: Fraction, rounding: str) -> str:
    """With three significant digits."""
    short = Context(prec=3, rounding=rounding).divide(Decimal(value.numerator), Decimal(value.denominator))
    return f"{short.quantize(Decimal(1).scaleb(short.adjusted() - 2)):f}"


def per_unit(use: dict | None, costs: list[Cash], gaps: list) -> dict:
    """The list price of the logged use, and how much of it there is for each unit of the cost, or why that is not given."""
    if use is None:
        return {"list_estimates": None, "logs_begin": None, "list_per_unit_paid": None, "withheld": "the logged use was not read", "problems_acknowledged": None}
    listed, figure = use["listed"], None
    withheld = (use["none"] if not listed else
                "the cost of some days is not known; write that payment, or choose dates that your payments cover" if gaps else
                "you paid in more than one currency" if len(costs) > 1 else
                "the cost of these dates is not above 0" if not costs or costs[0].most <= 0 else
                "the list prices are in more than one unit" if len(listed) > 1 else use["doubt"])
    if withheld is None:
        [cost], [price] = costs, listed
        why = use["why"] + ["the credits may not be used up"] * (cost.least <= 0)
        figure = {"min": _digits(Fraction(price["known_min"]) / cost.most, ROUND_FLOOR),
                  "max": None if why else _digits(Fraction(price["known_max"]) / cost.least, ROUND_CEILING), "why_no_max": "; ".join(why) or None}
    return {"list_estimates": listed, "logs_begin": use["begin"], "list_per_unit_paid": figure, "withheld": withheld, "problems_acknowledged": use["accepted"]}


def figures(payments: list[Payment], since: date, until: date, tz: str, provider: str | None = None,
            use: tuple[dict[str, dict], list[str]] | None = None) -> dict:
    """`use`: what logged() gives, or None when the logs were not read."""
    result = {"schema": "workflow_auditor.paid.v1", "since": str(since), "until": str(until), "tz": tz, "providers": []}
    for name in [provider] if provider else sorted({p.provider for p in payments}):
        rows = [p for p in payments if p.provider == name]
        gaps, costs = uncovered(rows, since, until), cash(rows, since, until)
        bought = number(sum((Fraction(p.credits) for p in rows if p.credits and since <= p.paid < until), Fraction(0)), PLACES)
        result["providers"].append({
            "provider": name, "billed_cash": [c.written() for c in costs], "credits_bought": bought.rstrip("0").rstrip(".") or "0",
            "days_without_payment": [{"since": str(a), "until": str(b)} for a, b in gaps],
            "plans_ended": [str(end) for end in ended(rows, since, until, gaps)], **per_unit(use and use[0][name], costs, gaps)})
    result["no_payment_written"] = use and use[1]
    # Added up before they are rounded, so it can differ by a cent from the sum of what is written above.
    result["billed_cash"] = [c.written() for c in cash([p for p in payments if provider in (None, p.provider)], since, until)]
    return result


def _date(day: date, year: bool) -> str:
    return f"{day.day} {day:%b}" + f" {day.year}" * year


def _span(first: date, last: date, year: bool) -> str:
    """Both days are part of it."""
    if first == last:
        return _date(last, year)
    return f"{first.day if (first.year, first.month) == (last.year, last.month) else _date(first, year)} to {_date(last, year)}"


def _cost(row: dict) -> str:
    least, most = (f"{Decimal(row[key]):,}" for key in ("cost_of_dates_min", "cost_of_dates_max"))
    return f"{least if least == most else f'{least} to {most}'} {row['currency']}"


def _use_lines(one: dict) -> list[tuple[str, list[str]]]:
    """The label and the values of the two lines about the logged use."""
    listed, figure, costs = one["list_estimates"], one["list_per_unit_paid"], one["billed_cash"]
    if not listed:
        return [("  logged use", [clean(one["withheld"])])]
    units = [UNITS.get(price["unit"], clean(price["unit"])) for price in listed]
    lines = [("  logged use", [" to ".join(dict.fromkeys(money(price[key]) for key in ("known_min", "known_max"))) + f" {unit}, by list price"
                               + " (not complete)" * (not price["complete"]) for price, unit in zip(listed, units)])]
    words = f"not given: {clean(one['withheld'])}"
    if figure:
        ends = [f"{Decimal(end):,f}" for end in dict.fromkeys((figure["min"], figure["max"])) if end]
        words = "at least " * (figure["max"] is None) + f"{' to '.join(ends)} {units[0]} of list price"
        words += f"; {clean(figure['why_no_max'])}" * bool(figure["why_no_max"])
        accepted = one["problems_acknowledged"]
        words += f"; {accepted:,} problem{'s' * (accepted != 1)} acknowledged" * bool(accepted)
    return lines + [(f"  per 1 {costs[0]['currency']} of the cost" if len(costs) == 1 else "  per unit of the cost", [words])]


def text(result: dict) -> str:
    since, until = (date.fromisoformat(result[key]) for key in ("since", "until"))
    length, years = (until - since).days, since.year != until.year
    lines = [f"Money paid, {_date(since, years)} to {_date(until, True)} ({length} day{'s' * (length != 1)}, {result['tz']})"]

    def put_all(label: str, values: list[str]) -> None:
        lines.extend(f"{label if not n else '':<26}{value}" for n, value in enumerate(values))

    for one in result["providers"]:
        gaps = [(date.fromisoformat(gap["since"]), date.fromisoformat(gap["until"])) for gap in one["days_without_payment"]]
        open_days = sum((b - a).days for a, b in gaps)
        used = _use_lines(one) if one["list_estimates"] is not None else []
        lines.append(clean(one["provider"]))
        if open_days == length and not one["billed_cash"]:
            lines.append("  no payment written for these dates")
            for label, values in used[:1]:
                put_all(label, values)
            continue
        paid = [f"{Decimal(row['paid_in_dates']):,} {row['currency']}, {row['payments']} payment{'s' * (row['payments'] != 1)}"
                for row in one["billed_cash"] if row["payments"]] or ["nothing"]
        put_all("  paid in these dates", paid)
        if one["credits_bought"] != "0":
            put_all("  credits bought", [f"{Decimal(one['credits_bought']):,}"])
        costs = []
        for row in one["billed_cash"]:
            unused = row["cost_of_dates_min"] != row["cost_of_dates_max"]
            by_days = "" if unused and not Decimal(row["cost_of_dates_min"]) else ", by days"  # Else all of it is credits.
            costs.append(f"{_cost(row)}{by_days} (an estimate)" + f", for {length - open_days} of the {length} days" * bool(gaps)
                         + "; the credits may not be used up" * unused)
        put_all("  cost of these dates", costs or ["nothing"])
        if gaps:
            lines.append(f"  no payment covers {', '.join(_span(a, b - timedelta(1), years) for a, b in gaps)}: write it, or a row "
                         "with amount 0 for days without a plan")
        lines += [f"  a plan ends on {_date(date.fromisoformat(end), years)} and has no later row: ended, or not written?"
                  for end in one["plans_ended"]]
        for label, values in used:
            put_all(label, values)
    lines += [f"no payment written for {clean(name)}, which has logged use in these dates" for name in result["no_payment_written"] or ()]
    if not result["providers"]:
        return "\n".join([*lines, "The file has no payments yet.", ""])
    if len(result["providers"]) > 1:
        rest = ", without the days that no payment covers" * any(one["days_without_payment"] for one in result["providers"])
        put_all("All of them", [f"{Decimal(row['paid_in_dates']):,} {row['currency']} paid; cost {_cost(row)}{rest}" for row in result["billed_cash"]])
    return "\n".join([*lines, *FOOTER, *USE_FOOTER * (result["no_payment_written"] is not None), ""])


def options(command: argparse.ArgumentParser, db_help: str) -> None:
    command.add_argument("--since", metavar="DAY", help=f"First day, such as 2026-11-01 (default: {DAYS} days before --until)")
    command.add_argument("--until", metavar="DAY", help="First day after the dates (default: tomorrow, so that today is included)")
    command.add_argument("--tz", default="UTC", help="Zone that says which day is today: IANA name or fixed offset; write a "
                         "negative offset attached: --tz=-03:00")
    command.add_argument("--provider", help="Only this one, as the file names it")
    command.add_argument("--file", type=Path, help="Your payments (default: payments.json of the tool's folder, ~/.workflow-auditor)")
    command.add_argument("--db", type=Path, help=db_help + ". Only the logged use comes from it")
    command.add_argument("--acknowledgments", type=Path, help="Explicit source-issue acknowledgments file, as for report")
    command.add_argument("--format", choices=("text", "json"), default="text")


def run(args: argparse.Namespace, now: datetime, store: Store | None = None, trouble: str = "",
        acknowledgments: Acknowledgments | None = None) -> int:
    """`trouble`: why there is no store. The money needs none."""
    zone = parse_zone(args.tz)
    given = {name: _day(getattr(args, name)) for name in ("since", "until") if getattr(args, name) is not None}
    for name, day in given.items():
        if day is None:
            raise ValueError(f"Write --{name} as a day, such as 2026-11-01: payments have no time of day")
    today = now.astimezone(zone).date()
    if "until" not in given and "since" in given and given["since"] > today:
        raise ValueError(f"--since is after today, {today}: give --until too")
    until = given.get("until") or today + timedelta(1)
    since = given.get("since") or date.fromordinal(max(1, until.toordinal() - DAYS))
    if since >= until:
        raise ValueError("--until must be after --since: it is the first day after the dates")
    payments, use, tz = read(args.file or folder.folder() / "payments.json"), None, args.tz or "UTC"
    try:
        use = store and logged(store, payments, since, until, tz, today, args.provider, acknowledgments)
    except (*DAMAGED, ArithmeticError, AttributeError) as exc:  # The last two: a date or a stored setting that cannot be.
        if args.db:  # Named by hand, so its use was asked for.
            raise ValueError(f"Cannot read the logged use in this database: {exc}") from exc
        trouble = str(exc)
    result = figures(payments, since, until, tz, args.provider, use)
    if args.format == "json":
        print(json.dumps(result, indent=2))
    else:
        put(text(result))
    tell([f"The logged use is not shown: {trouble}"] * bool(trouble))
    return 0
