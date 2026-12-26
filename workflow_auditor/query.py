from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from itertools import accumulate
from typing import NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import bisect
import json
import math
import re
import time

from .accounts import Accounts
from .labels import UNLABELED, Labels, Marks
from .acknowledgments import Acknowledgments, FIELDS, match_acknowledgments
from .model import INFORMATIONAL, MISMATCH, Event, TOKEN_FIELDS, issue_touches, merge_intervals, money
from .store import Store, Unread


MARK_GROUPS = {"change", "stage"}


@dataclass(frozen=True)
class Selection:
    since: float | None = None
    until: float | None = None
    repos: tuple[str, ...] = ()
    providers: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()
    agents: tuple[str, ...] = ()
    models: tuple[str, ...] = ()
    descendants: bool = False
    group_by: tuple[str, ...] = ("repo", "provider", "role")
    activity: str = "recorded"  # The one place that says the default.
    bucket_seconds: int = 600
    labels: Labels | None = None  # A per-user labels file; it only groups and filters.
    label: str | None = None  # Keep only events assigned this label name.

    def __post_init__(self) -> None:
        if self.since is not None and self.until is not None and self.since >= self.until:
            raise ValueError("since must be before until")
        if self.activity not in ("buckets", "observed", "recorded"):
            raise ValueError("Unsupported activity method")
        if type(self.bucket_seconds) is not int or not 1 <= self.bucket_seconds <= 3600:
            raise ValueError("Bucket length must be an integer from 1 to 3600 seconds")
        if any(x not in ("repo", "provider", "role", "agent", "model", "client", "run", "label", "account", *MARK_GROUPS) for x in self.group_by):
            raise ValueError("Unsupported grouping")
        if "label" in self.group_by and self.labels is None:
            raise ValueError("--group-by label requires --labels")
        if self.label is not None and self.labels is None:
            raise ValueError("--label requires --labels")
        if self.label is not None:
            if not self.label:
                raise ValueError("--label needs a label name from the file, or 'unlabeled'")
            if self.label != UNLABELED and self.label not in {l.name for l in self.labels.labels}:
                raise ValueError(f"--label names no label in the file: {self.label!r}")
        if self.descendants and not self.agents:
            raise ValueError("Descendant selection requires an agent")


def marks_of(loaded: _Loaded, selection: Selection) -> Marks | None:
    """For a report by change or stage only."""
    return None if MARK_GROUPS.isdisjoint(selection.group_by) else Marks(loaded.events, loaded.rest, loaded.sources, selection.labels)


def accounts_of(store: Store, loaded: _Loaded, selection: Selection) -> Accounts | None:
    """For a report by account only."""
    return Accounts(store, loaded.events, loaded.sources, time.time()) if "account" in selection.group_by else None


NO_MODEL = "<synthetic>"  # The model name in the records that Claude Code writes itself: notices of a limit, errors of the server.


def works(event: Event) -> bool:
    """Whether a model worked in this event. Where none did, there are no hours by any method and no missing activity;
    it is still an event, at cost 0. A real model that used no tokens did work."""
    return event.model != NO_MODEL


def has_times(event: Event) -> bool:
    """Whether an agent's event has recorded times of its own work, from the log's records or given by its source."""
    return works(event) and bool(event.agent) and event.activity_start is not None and event.activity_basis in ("native", "own")


def last_time(event: Event) -> float:
    """Until when an event with recorded times worked, slept in the shell or ran a tool."""
    return max(event.activity_end, event.shell_until or event.activity_end, event.unclear_until or event.activity_end)


def reaches(event: Event, selection: Selection) -> bool:
    """For the recorded hours: whether the times of an event dated outside are partly inside the dates."""
    if selection.activity != "recorded" or not has_times(event):
        return False
    low = event.activity_start if selection.since is None else max(event.activity_start, selection.since)
    return low < (last_time(event) if selection.until is None else min(last_time(event), selection.until))


def agent_matches(value: str | None, query: str) -> bool:
    return value is not None and (value == query or value.endswith(":" + query))


def hierarchy(events: list[Event | Unread]) -> tuple[dict[str, set[str]], list[dict]]:
    children: dict[str, set[str]] = defaultdict(set)
    parents: dict[str, str | None] = {}
    issues = []
    for e in events:
        if not e.agent:
            continue
        if e.agent in parents and parents[e.agent] != e.parent:
            issues.append({"code": "agent_parent_conflict", "agent": e.agent})
        parents[e.agent] = e.parent
        if e.parent:
            children[e.parent].add(e.agent)
    cyclic = set()
    for agent in parents:
        path: set[str] = set()
        cursor: str | None = agent
        while cursor:
            if cursor in path:
                cyclic.add(cursor)
                break
            path.add(cursor)
            cursor = parents.get(cursor)
    issues.extend({"code": "hierarchy_cycle", "agent": x} for x in sorted(cyclic))
    return children, issues


def resolve_agents(events: list[Event | Unread], children: dict[str, set[str]], selection: Selection) -> set[str]:
    agents: set[str] = set()
    if selection.agents:
        candidates = {e.agent for e in events if e.agent} | set(children)
        agents = {a for a in candidates if any(agent_matches(a, query) for query in selection.agents)}
        if selection.descendants:
            pending = list(agents)
            while pending:
                for child in children.get(pending.pop(), set()):
                    if child not in agents:
                        agents.add(child)
                        pending.append(child)
    return agents


def excluded(event: Event | Unread, selection: Selection, agents: set[str]) -> bool:
    return bool((selection.repos and event.repo not in selection.repos) or
                (selection.providers and event.provider not in selection.providers) or
                (selection.roles and event.role not in selection.roles) or
                (selection.models and event.model not in selection.models) or
                (selection.agents and event.agent not in agents))


def select(events: list[Event], selection: Selection, assignment=None, crossers=None, rest=Counter()) -> tuple[list[Event], dict, list[dict]]:
    children, issues = hierarchy([*events, *rest])
    agents = resolve_agents([*events, *rest], children, selection)
    if assignment is None and selection.labels is not None:
        assignment = selection.labels.assign(events)  # Once per event, on the deduplicated events.
    selected = []
    omitted = {"outside_window": 0, "unknown_time": 0, "aggregate_crosses_boundary": 0, "filters": 0}
    for e, n in rest.items():  # Of Store.rest: known to be outside.
        omitted["filters" if excluded(e, selection, agents) else "outside_window"] += n
    for e in events:
        if excluded(e, selection, agents) or (selection.label is not None and assignment.of(e) != selection.label):
            omitted["filters"] += 1
            continue
        if selection.since is not None or selection.until is not None:
            if e.time_kind == "point":
                if e.at is None:
                    omitted["unknown_time"] += 1
                    continue
                if (selection.since is not None and e.at < selection.since) or (selection.until is not None and e.at >= selection.until):
                    omitted["outside_window"] += 1
                    if crossers is not None and reaches(e, selection):
                        crossers.append(e)
                    continue
            else:
                if e.start is None or e.end is None:
                    omitted["unknown_time"] += 1
                    continue
                if (selection.since is not None and e.end <= selection.since) or (selection.until is not None and e.start >= selection.until):
                    omitted["outside_window"] += 1
                    continue
                if (selection.since is not None and e.start < selection.since) or (selection.until is not None and e.end > selection.until):
                    omitted["aggregate_crosses_boundary"] += 1
                    if crossers is not None:
                        crossers.append(e)
                    continue
        selected.append(e)
    return selected, omitted, issues


def agent_intervals(events: list[Event], selection: Selection) -> tuple[dict[str, list[tuple[float, float]]], set[str]]:
    """The merged activity intervals of each agent, clipped to the selection, and who has no activity evidence."""
    intervals: dict[str, list[tuple[float, float]]] = defaultdict(list)
    missing: set[str] = set()
    method, size = selection.activity, selection.bucket_seconds
    since, until = (-math.inf if selection.since is None else selection.since), (math.inf if selection.until is None else selection.until)
    for e in filter(works, events):
        if method == "recorded" and has_times(e) or (
                method == "observed" and e.agent and e.activity_basis == "own" and e.activity_start is not None):
            start, end = e.activity_start, e.activity_end
        elif method != "observed" and e.agent and e.time_kind == "point" and e.at is not None:
            start = math.floor(e.at / size) * size
            end = start + size
        else:
            missing.add(e.agent or "aggregate:" + e.run)
            continue
        if start < since:
            start = since
        if end > until:
            end = until
        if end > start:
            intervals[e.agent].append((start, end))
    return {a: merge_intervals(values) for a, values in intervals.items()}, missing


RECORDED_NOTE = ("Agent-hours run from each prompt or tool result to the end of the answer and of the tools it calls, by the times in the "
                 "logs. Time between turns, and waits for other agents or for the reply to a question, are not counted. A tool counts "
                 "for 10 minutes at most, any wait for approval included.")
MIXED_TIMES = "These periods do not use the same kind of times; compare them with --activity buckets."
# For two releases, reports by recorded times also give the hours of the method that was the default before. In the third release
# with `recorded` as the default, remove this name, earlier_method() and all that uses them.
EARLIER = "agent_hours_by_earlier_method"
RECORDED_FIGURES = ("recorded_agent_hours", "bucketed_agent_hours", "bucketed_events", "shell_wait_agent_hours", "unclear_agent_hours")


def recorded_activity(events: list[Event], selection: Selection, trustworthy: bool) -> dict:
    """The hours from recorded times. Each moment of an agent is in one figure only, the first that holds it: active by
    recorded times, active by the block of an event without them, waiting in the shell, unclear."""
    since, until = (-math.inf if selection.since is None else selection.since), (math.inf if selection.until is None else selection.until)
    timed: dict[str, tuple[list, list, list]] = defaultdict(lambda: ([], [], []))
    events, without = [e for e in events if works(e)], []  # So `recorded_events` leaves out the others too.
    for e in events:
        if not has_times(e):
            without.append(e)
            continue
        start = max(e.activity_start, since)
        for spans, end in zip(timed[e.agent], (e.activity_end, e.shell_until, e.unclear_until)):
            if end is not None:
                spans.append((start, min(end, until)))  # merge_intervals() drops those that end before they start.
    blocks, missing = agent_intervals(without, selection)
    seconds, everyone, working = [0, 0, 0, 0], [], 0
    for agent in timed.keys() | blocks.keys():
        active, shell, unclear = timed[agent] if agent in timed else ([], [], [])
        covered, known = [], 0
        for n, spans in enumerate((active, blocks.get(agent, []), shell, unclear)):
            if spans:
                covered = merge_intervals(covered + spans)
                total = sum(end - start for start, end in covered)
                seconds[n], known = seconds[n] + total - known, total
            if n == 1:
                everyone += covered
                working += bool(covered)
    recorded, bucketed, shell, unclear = (n / 3600 for n in seconds)
    agent_hours = (seconds[0] + seconds[1]) / 3600
    project = sum(end - start for start, end in merge_intervals(everyone)) / 3600
    complete = trustworthy and not missing
    count = sum(1 for e in without if e.agent and e.time_kind == "point" and e.at is not None)
    return {"method": "native_intervals_v1", "bucket_seconds": selection.bucket_seconds, "estimated": count > 0,
            "known_agent_hours": agent_hours, "agent_hours": agent_hours if complete else None,
            **dict(zip(RECORDED_FIGURES, (recorded, bucketed, count, shell, unclear))), "recorded_events": len(events) - len(without),
            "project_active_hours": project if complete else None,
            "known_project_active_hours": project, "agents_with_activity": working,
            "agents_or_aggregates_missing_activity": sorted(missing),
            "parallelism": agent_hours / project if project and complete else None}


def earlier_method(events: list[Event], crossers, selection: Selection, trustworthy: bool) -> dict:
    """The agent-hours that `--activity buckets` gives for these events. Of the crossers it counts the totals only: it gives an answer
    dated outside no hours."""
    hours = active_hours(events + [e for e in crossers if e.time_kind == "aggregate"], replace(selection, activity="buckets"), trustworthy)
    return {"method": "occupied_request_buckets_v1", "bucket_seconds": selection.bucket_seconds,
            "agent_hours": hours["agent_hours"], "known_agent_hours": hours["known_agent_hours"]}


def mixed_times(activities: list[dict]) -> bool:
    """Whether periods with recorded hours are of different kinds: over 5% of the hours of one are estimated, and not all of every one.
    By hours, not events: an answer that took no time adds none. One period alone has nothing to differ from."""
    return (len(activities) > 1 and any(a["bucketed_agent_hours"] > .05 * a["known_agent_hours"] + 1e-9 for a in activities)
            and any(a["recorded_agent_hours"] for a in activities))


def activity(events: list[Event], selection: Selection, trustworthy: bool = True) -> dict:
    if selection.activity == "recorded":
        return recorded_activity(events, selection, trustworthy)
    return {"method": "occupied_request_buckets_v1" if selection.activity == "buckets" else "observed_own_intervals_v1",
            "bucket_seconds": selection.bucket_seconds if selection.activity == "buckets" else None,
            "estimated": selection.activity == "buckets", **active_hours(events, selection, trustworthy)}


def active_hours(events: list[Event], selection: Selection, trustworthy: bool) -> dict:
    """The agent-hours by any method. For the recorded one, recorded_activity() also tells their parts and what they leave out."""
    # Totals need every event's activity and a trustworthy selection; known subtotals always show.
    merged, missing = agent_intervals(events, selection)
    seconds = {a: sum(end - start for start, end in values) for a, values in merged.items()}
    agent_hours = sum(seconds.values()) / 3600
    project = sum(b - a for a, b in merge_intervals([i for values in merged.values() for i in values])) / 3600
    complete = trustworthy and not missing
    return {"known_agent_hours": agent_hours,
            "agent_hours": agent_hours if complete else None,
            "project_active_hours": project if complete else None,
            "known_project_active_hours": project, "agents_with_activity": len(merged),
            "agents_or_aggregates_missing_activity": sorted(missing),
            "parallelism": agent_hours / project if project and complete else None}


# Why an event has no quote, in the order price checks them.
UNPRICED_REASONS = ("model_not_in_price_book", "missing_counter", "speed_geo_mismatch", "no_matching_tier")


class Reading(NamedTuple):
    """The rates of one tier, with one of the two that cache writes of unknown lifetime can have."""
    fresh: Decimal
    read: Decimal
    output: Decimal
    write_5m: Decimal
    write_1h: Decimal
    unknown: Decimal


class Quote(NamedTuple):
    unit: str
    low: Decimal
    high: Decimal
    cheapest: Reading  # The first reading whose total is low, and the first whose total is high.
    dearest: Reading


def readings(tier: dict) -> tuple[Reading, ...]:
    """The cheaper reading of a tier, then the dearer; one when both write rates are equal."""
    rates = [Decimal(money(rate)) for rate in (tier["input"], tier["read"], tier["output"],
                                               tier.get("write_5m", tier["input"]), tier.get("write_1h", tier["input"]))]
    low, high = min(rates[3:]), max(rates[3:])
    return (Reading(*rates, low),) if low == high else (Reading(*rates, low), Reading(*rates, high))


def service_factor(event: Event) -> Decimal:
    factor = Decimal(2 if event.speed == "fast" else 1) if event.client == "claude_code" else Decimal(1)
    return factor * Decimal("1.1") if event.client == "claude_code" and event.geo == "us" else factor


def price(event: Event, book: dict, prepared: dict) -> Quote | str:
    """The list estimate of an event, or the first of UNPRICED_REASONS that applies.
    `prepared` keeps the readings of the book's tiers, by model and position: each is converted when an event
    first needs it, so a wrong rate that no event uses is no error. It must not outlive a change of the book."""
    spec = book.get("models", {}).get(event.model)
    if spec is None:
        return "model_not_in_price_book"
    t = event.tokens
    fresh = t.fresh
    if fresh is None or t.output_total is None:
        return "missing_counter"
    if MISMATCH in (event.speed, event.geo):
        return "speed_geo_mismatch"
    tiers = spec["tiers"]
    if event.time_kind != "aggregate":
        tiers = [(i, p) for i, p in enumerate(tiers) if p.get("min_context", 0) <= t.input_total <= p.get("max_context", math.inf)]
    elif tiers:
        tiers = enumerate(tiers)
    if not tiers:
        return "no_matching_tier"
    w5, w1 = t.write_5m or 0, t.write_1h or 0
    unknown = t.cache_write - w5 - w1
    factor = service_factor(event)
    low = high = cheapest = dearest = None
    for position, tier in tiers:
        choices = prepared.get((event.model, position))
        if choices is None:
            choices = prepared[(event.model, position)] = readings(tier)
        rates = choices[0]
        # The 0 and the terms of 0 tokens stay: they decide how many decimals the sum is written with.
        base = (0 + fresh * rates.fresh + t.cache_read * rates.read + t.output_total * rates.output
                + w5 * rates.write_5m + w1 * rates.write_1h)
        for reading in choices if unknown else choices[:1]:  # Without such writes both have the same total.
            total = (base + unknown * reading.unknown) / 1000000 * factor
            if low is None or total < low:
                low, cheapest = total, reading
            if high is None or total > high:
                high, dearest = total, reading
    return Quote(spec["unit"], low, high, cheapest, dearest)


def value(event: Event, book: dict) -> tuple[str, Decimal, Decimal] | None:
    """The unit, minimum and maximum of one event's list estimate, outside a report."""
    quote = price(event, book, {})
    return None if isinstance(quote, str) else quote[:3]


class Quotes:
    """What a price book says of the events of one report, each priced once, when first asked for.
    Made for each report and dropped with it. Kept by event key: a load has one event of each."""

    def __init__(self, book: dict):
        self.book, self.prepared, self.known = book, {}, {}

    def of(self, event: Event) -> Quote | str | None:
        """Its quote, or why it has none; None for known zero usage, whose price is not looked up."""
        try:
            return self.known[event.key]
        except KeyError:
            pass
        quote = self.known[event.key] = None if known_zero_usage(event) else price(event, self.book, self.prepared)
        return quote


def _quotes(price_book: dict | None, config: dict) -> Quotes:
    """The book a caller gives, even an empty one, goes before the stored one."""
    return Quotes(price_book if price_book is not None else config.get("prices", {}))


def known_zero_usage(event: Event) -> bool:
    """Known zero usage costs 0 whatever the model: reasoning and TTL splits are bounded by these
    counters. Any unknown counter keeps the event unpriced."""
    t = event.tokens  # model.PRICED_FIELDS, written out because every event is asked.
    return t.input_total == 0 and t.cache_read == 0 and t.cache_write == 0 and t.output_total == 0


def metrics(events: list[Event], selection: Selection, quotes: Quotes, trustworthy: bool,
            crossers=(), boundary: bool = False, hours: dict | None = None) -> dict:
    consumption_complete = trustworthy and not boundary
    totals, known, missing_counts = {}, {}, {}
    for field_name in TOKEN_FIELDS:
        values = [getattr(e.tokens, field_name) for e in events]
        missing_counts[field_name] = values.count(None)
        known[field_name] = sum(v for v in values if v is not None) if missing_counts[field_name] else sum(values)
        totals[field_name] = known[field_name] if not missing_counts[field_name] and consumption_complete else None
    if hours is None:  # A caller that has counted them for the same events can give them.
        hours = activity(events + list(crossers), selection, trustworthy)
    denominator = hours["agent_hours"]
    prices: dict[str, list[Decimal]] = defaultdict(lambda: [Decimal(0), Decimal(0), Decimal(0)])
    zero, unpriced = 0, 0
    for e in events:
        # Such an event is counted once, in zero_usage_events, and in no unit's priced_events.
        quote = quotes.of(e)
        if quote is None:
            zero += 1
        elif isinstance(quote, str):
            unpriced += 1
        else:
            sums = prices[quote.unit]
            sums[0] += quote.low
            sums[1] += quote.high
            sums[2] += 1
    listed = [{"unit": unit, "known_min": str(values[0]), "known_max": str(values[1]),
               "priced_events": int(values[2]), "complete_for_selection": int(values[2]) + zero == len(events) and not unpriced and consumption_complete,
               "per_agent_hour_min": str(values[0] / Decimal(str(denominator))) if denominator and not unpriced and consumption_complete and len(prices) == 1 else None,
               "per_agent_hour_max": str(values[1] / Decimal(str(denominator))) if denominator and not unpriced and consumption_complete and len(prices) == 1 else None}
              for unit, values in sorted(prices.items())]
    cli = [Decimal(e.cli_usd) for e in events if e.cli_usd is not None]
    return {"events": len(events), "event_units": dict(Counter(e.unit for e in events)),
            "agents": len({e.agent for e in events if e.agent}),
            "runs": len({e.run for e in events}), "tokens": totals, "known_token_subtotals": known,
            "events_missing_token_fields": missing_counts, "activity": hours,
            "input_tokens_per_agent_hour": totals["input_total"] / denominator if totals["input_total"] is not None and denominator else None,
            "output_tokens_per_agent_hour": totals["output_total"] / denominator if totals["output_total"] is not None and denominator else None,
            "cache_read_fraction": totals["cache_read"] / totals["input_total"] if totals["cache_read"] is not None and totals["input_total"] else None,
            "list_estimates": listed, "unpriced_events": unpriced, "zero_usage_events": zero,
            "cli_recorded_usd_estimate": {"known_total": str(sum(cli)), "events": len(cli),
                                          "complete_for_selection": bool(events) and len(cli) == len(events) and consumption_complete},
            "billed_cash": None, "subscription_quota_deduction": None,
            "accepted_outcomes": None, "cost_per_accepted_outcome": None}


def unpriced_models(events: list[Event], quotes: Quotes) -> list[dict]:
    # The events behind metrics' unpriced_events, per provider and model, the most frequent first.
    # They come from the same quotes, so the counts sum to it.
    listed: dict[tuple[str, str], dict] = {}
    for e in events:
        reason = quotes.of(e)
        if not isinstance(reason, str):
            continue
        entry = listed.setdefault((e.provider, e.model), {"provider": e.provider, "model": e.model, "unpriced_events": 0,
                                                          "known_input_tokens": 0, "known_output_tokens": 0, "reasons": {}})
        entry["unpriced_events"] += 1
        entry["known_input_tokens"] += e.tokens.input_total or 0
        entry["known_output_tokens"] += e.tokens.output_total or 0
        entry["reasons"][reason] = entry["reasons"].get(reason, 0) + 1
    for entry in listed.values():
        entry["reasons"] = {r: entry["reasons"][r] for r in UNPRICED_REASONS if r in entry["reasons"]}
    return sorted(listed.values(), key=lambda entry: (-entry["unpriced_events"], entry["provider"], entry["model"]))


def report(store: Store, selection: Selection, price_book: dict | None = None,
           acknowledgments: Acknowledgments | None = None) -> dict:
    with store.read_snapshot():
        return _report(store, selection, price_book, acknowledgments=acknowledgments)


def _report(store: Store, selection: Selection, price_book: dict | None = None,
            acknowledgments: Acknowledgments | None = None, quotes: Quotes | None = None) -> dict:
    # quotes: those of another report on the same snapshot and book.
    loaded = _load(store, selection)
    dispositions, matched = match_acknowledgments(acknowledgments, loaded) if acknowledgments is not None else ([], set())
    quotes = quotes or _quotes(price_book, loaded.config)
    assignment = selection.labels.assign(loaded.events) if selection.labels is not None else None
    crossers = []
    selected, omitted, tree_issues = select(loaded.events, selection, assignment, crossers=crossers, rest=loaded.rest)
    result = _view(loaded, selection, quotes, selected, omitted, tree_issues,
                   revalued=price_book is not None, assignment=assignment, crossers=crossers,
                   acknowledgments=acknowledgments, dispositions=dispositions, matched=matched, marks=marks_of(loaded, selection),
                   accounts=accounts_of(store, loaded, selection))
    overlaps = {tuple(x) for x in result["coverage"]["aggregate_detail_overlaps"]}
    counted = [*selected, *(e for e in crossers if e.time_kind == "point")]
    if overlaps:
        counted = [e for e in counted if (e.provider, e.run, e.model) not in overlaps]
    folders = folder_cases(store, loaded.sources, counted, "repo" in selection.group_by or bool(selection.repos))
    if folders:
        result["coverage"]["folders"] = folders
    return result


def reporter(store: Store, since: float, until: float, group_by: tuple[str, ...], labels: Labels | None = None) -> Callable[..., tuple]:
    """For several reports of dates inside these, with one load: a function that gives each as `report` does, without `folders`,
    and the accounts that worked in it. With `account` the amounts are of that one alone; the status and what is withheld stay
    those of all. Only the account numbers that `quota` shows are those of `report`. The caller holds the snapshot."""
    chosen = Selection(since, until, group_by=group_by, labels=labels, activity="buckets")  # As in quota.used_by().
    loaded = _load(store, chosen)
    quotes, accounts = _quotes(None, loaded.config), Accounts(store, loaded.events, loaded.sources, time.time())
    assignment = labels.assign(loaded.events) if labels is not None else None

    def make(provider: str, start: float, end: float, account: str | None = None) -> tuple[dict, set[str]]:
        selection = replace(chosen, since=start, until=end, providers=(provider,))
        selected, omitted, tree_issues = select(loaded.events, selection, assignment, rest=loaded.rest)
        return (_view(loaded, selection, quotes, selected, omitted, tree_issues, assignment=assignment, accounts=accounts, only=account),
                {accounts.of(e) for e in selected})
    return make


def folder_cases(store: Store, sources: list[dict], events: list[Event], named: bool) -> dict:
    """The log files that hold some of these events, the report's, and whose folder does not confirm their repository, by what
    the last ingest stored: no folder is looked at. `gone`, `other` and `guessed` are of Folders.marks(); `unattributed`,
    a folder without any repository so far. Repositories are named only when `named`: when the report shows them anyway."""
    counted = {(e.repo, e.run, e.agent) for e in events}
    held: dict[str, dict[int, tuple[str, str]]] = defaultdict(dict)  # By file, its scopes that can hold one of them.
    for source_id, n, data in store.db.execute("SELECT source_id,n,data FROM scopes WHERE json_extract(data,'$.run') IN "
                                               "(SELECT value FROM json_each(?))", (json.dumps(list({run for _, run, _ in counted})),)):
        scope = json.loads(data)
        if (scope["repo"], scope["run"], scope["agent"]) in counted:
            held[source_id][n] = scope["repo"], f":{scope['run']}"
    keys = {e.key for e in events}
    cases: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))  # Paths: two registrations can hold one file.
    for s in sources:
        if s["id"] not in held or s["status"] != "imported" or not s.get("primary", True):
            continue
        try:
            found = {(kind, repo) for kind in ("gone", "other", "guessed") for repo in s.get("folders", {}).get(kind, ())}
            found.update(("unattributed", "unattributed") for pair in s.get("receipt", {}).get("attribution", ())
                         if pair["inputs"]["cwd"] and pair["result"]["repo"] == "unattributed")
        except (TypeError, KeyError, AttributeError):  # A damaged row has nothing to say here.
            continue
        scopes, wanted = held[s["id"]], {repo for _, repo in found}
        missing = {repo for repo, _ in scopes.values()} & wanted
        # Another file of the same run can hold the events: a session that was continued in a second log.
        for key, n in store.db.execute("SELECT event_key,scope FROM observations WHERE source_id=?", (s["id"],)) if missing else ():
            repo, run = scopes.get(n, (None, None))
            if repo in missing and (key in keys or key.removesuffix(run) in keys):  # Stored under "key" or "key:run".
                missing.discard(repo)
                for kind in (kind for kind, name in found if name == repo):
                    cases[kind][repo].add(s["path"])
                if not missing:
                    break
    return {kind: {"files": len(set().union(*repos.values())),
                   **({"repos": {repo: len(repos[repo]) for repo in sorted(repos, key=lambda r: (-len(repos[r]), r))}}
                      if named and kind != "unattributed" else {})}
            for kind, repos in sorted(cases.items())}


@dataclass(frozen=True)
class _Loaded:
    """Everything a report reads from the store, loaded once and shared by every period."""
    events: list
    conflicts: list
    reattributed: set
    mismatched: dict
    config: dict
    sources: list
    source_issues: list
    bad_sources: list
    import_state: dict
    excluded_history: list
    rotated: dict
    inactive_history: list
    source_issue_origins: list[str] = field(default_factory=list)
    codex_history: dict = field(default_factory=dict)  # Coverage entries, only the non-empty ones.
    rest: Counter[Unread] = field(default_factory=Counter)  # Events outside the dates, only counted.


def _load(store: Store, selection: Selection = Selection()) -> _Loaded:
    """What a report of this selection needs. A report that looks at an event outside its dates, for more than what
    Store.events() says, must load without them. With --label the events left out are counted by their label, so all are read;
    also with labels by change or stage, since one outside the dates can mark an agent whose session orchestrates inside; and
    by account, whose numbers go by first use."""
    whole = (selection.label is not None or "account" in selection.group_by
             or selection.labels is not None and not MARK_GROUPS.isdisjoint(selection.group_by))
    events, issues = store.events(*(None, None) if whole else (selection.since, selection.until))
    conflicts = [i for i in issues if i["code"] not in INFORMATIONAL]
    reattributed = {i["event"] for i in issues if i["code"] == "copied_response_reattributed"}
    mismatched: dict[str, set[str]] = defaultdict(set)  # Response key -> its source files.
    for i in issues:
        if i["code"] == "speed_geo_mismatch":
            mismatched[i["event"]].update(i.get("sources", []))
    every = store.sources(include_retired=True, widened=True)
    sources = [s for s in every if s["status"] != "retired"]
    primary = [s for s in sources if s.get("primary", True)]
    from .retention import snapshot_problem
    config = store.config()
    registrations = {s["name"]: s for s in config.get("sources", [])}
    problems, counts = {}, {}
    for s in sources:
        if s["status"] != "imported" and ("receipt" in s or s["status"] == "rotated" or s.get("retention")):
            counts[s["id"]] = store.db.execute("SELECT count(*) FROM observations WHERE source_id=?", (s["id"],)).fetchone()[0]
            problem = snapshot_problem(s, registrations[s["registration"]], config, counts[s["id"]])
            if problem:
                problems[s["id"]] = problem
    rotated = [s for s in sources if s["status"] == "rotated"]
    rotation = dict(files=len(rotated), primary_files=sum(s.get("primary", True) for s in rotated),
                    observations=sum(counts[s["id"]] for s in rotated), reason="source_disappeared_after_snapshot",
                    attribution_mismatches=sum(p == "attribution_mismatch" for p in problems.values()),
                    adapter_version_mismatches=sum(p == "adapter_version_mismatch" for p in problems.values()),
                    unverified_receipts=sum(p not in ("attribution_mismatch", "adapter_version_mismatch") for p in problems.values()))
    excluded = [{"registration": s["registration"], "source_id": s["id"],
                 "reason": s.get("membership_exclusion", {}).get("reason", "unknown_legacy_retirement"),
                 **({"restore_refused": s["membership_exclusion"]["restore_refused"]}
                    if s.get("membership_exclusion", {}).get("restore_refused") else {}),
                 "observations": store.db.execute("SELECT count(*) FROM observations WHERE source_id=?", (s["id"],)).fetchone()[0]}
                for s in every if s["status"] == "retired" and s["sha256"] is not None and s.get("primary", True)]
    source_issues, origins = [], []
    for s in primary:
        for issue in s.get("issues", []) + s.get("collection_issues", []) + ([{"code": problems[s["id"]]}] if s["id"] in problems else []):
            source_issues.append({"source": s["path"], **issue})
            origins.append(s["id"])
    for sid, path, issue in store.codex_history["issues"]:
        source_issues.append({"source": path, **issue})
        origins.append(sid)
    return _Loaded(events, conflicts, reattributed, mismatched, store.config(), sources, source_issues,
                   [s for s in primary if s["status"] != "imported" and not (s["status"] == "rotated"
                    and s["id"] not in problems and not s.get("collection_issues"))], store.import_state(),
                   sorted(excluded, key=lambda s: (s["registration"], s["source_id"])), rotation if rotated or problems else {},
                   store.inactive_registrations(), origins, store.codex_history["coverage"], store.rest)


class _Settled(NamedTuple):
    """What a selection may count, and whether its totals can be trusted."""
    selected: list  # Without the withheld overlaps.
    withheld: list
    overlap: set  # (provider, run, model)
    touching: set  # Indexes of the source issues that can affect the selection.
    effective_issues: set
    acknowledged: set
    trust: bool
    boundary: bool


def _settle(loaded: _Loaded, selection: Selection, selected: list[Event], omitted: dict, tree_issues: list[dict],
            matched=frozenset()) -> _Settled:
    # A run aggregate and its detailed requests are different views, not additive costs.
    # Without a verified join, withhold the ambiguous run rather than choosing a cheaper view.
    granularity: dict[tuple, set[str]] = defaultdict(set)
    for e in selected:
        granularity[(e.provider, e.run, e.model)].add(e.time_kind)
    overlap = {key for key, kinds in granularity.items() if kinds == {"point", "aggregate"}}
    withheld = []
    if overlap:
        withheld = [e for e in selected if (e.provider, e.run, e.model) in overlap]
        selected = [e for e in selected if (e.provider, e.run, e.model) not in overlap]
    touching = {index for index, issue in enumerate(loaded.source_issues)
                if issue_touches(issue, selection.since, selection.until, selection.descendants)}
    effective_issues, acknowledged = touching - matched, touching & matched
    trust = not (loaded.conflicts or effective_issues or loaded.bad_sources or omitted["unknown_time"] or
                 (selection.descendants and tree_issues) or
                 loaded.import_state["state"] != "complete" or overlap)
    return _Settled(selected, withheld, overlap, touching, effective_issues, acknowledged, trust,
                    bool(omitted["aggregate_crosses_boundary"]))


def _view(loaded: _Loaded, selection: Selection, quotes: Quotes, selected: list[Event],
          omitted: dict, tree_issues: list[dict], revalued: bool = False, assignment=None, crossers=(),
          acknowledgments: Acknowledgments | None = None, dispositions=(), matched=frozenset(), hours=None, marks=None, accounts=None,
          only: str | None = None) -> dict:
    book = quotes.book
    labels_entry = ({"file_sha256": selection.labels.sha256, "labels": len(selection.labels.labels),
                     **assignment.counts(selected)} if selection.labels is not None else None)
    selected, withheld, overlap, touching, effective_issues, acknowledged, trust, boundary = _settle(
        loaded, selection, selected, omitted, tree_issues, matched)
    if only:  # An account.
        selected = [e for e in selected if accounts.of(e) == only]
    outside = len(loaded.source_issues) - len(touching)

    def group_key(e):
        return tuple(assignment.of(e) if key == "label" else marks.of(e)[key] if key in MARK_GROUPS else
                     accounts.of(e) if key == "account" else getattr(e, key) for key in selection.group_by)

    grouped: dict[tuple, list[Event]] = defaultdict(list)
    crossing_groups: dict[tuple, list[Event]] = defaultdict(list)
    for e in selected:
        grouped[group_key(e)].append(e)
    crossers = [e for e in crossers if e.time_kind == "aggregate" or (e.provider, e.run, e.model) not in overlap]
    for e in crossers:
        crossing_groups[group_key(e)].append(e)
        if e.time_kind == "point":  # It worked inside the dates: its group has a row, though it may have no event.
            grouped[group_key(e)]
    summary = metrics(selected, selection, quotes, trust, crossers=crossers, boundary=boundary, hours=hours)
    groups = [{"group": dict(zip(selection.group_by, key)),  # Without a dimension the one group is the summary.
               **(metrics(rows, selection, quotes, trust, crossers=crossing_groups[key], boundary=boundary)
                  if selection.group_by else summary)}
              for key, rows in sorted(grouped.items(), key=lambda pair: str(pair[0]))]
    if selection.activity == "recorded":  # After the groups, which do not have it.
        summary = {**summary, EARLIER: earlier_method(selected, crossers, selection, trust)}
    roots = [s for s in loaded.config.get("sources", [])]
    # A price book with no model looked nothing up, so no model is named; unpriced_events still counts.
    unpriced = unpriced_models(selected, quotes) if book.get("models") else []
    metric_limits = boundary or summary["activity"]["agent_hours"] is None or bool(summary["unpriced_events"])
    acknowledgment_entry = None
    if acknowledgments is not None and acknowledgments.entries:
        acknowledgment_entry = {"file_sha256": acknowledgments.sha256,
                               "entries": {state: sum(d["disposition"] == state for d in dispositions)
                                           for state in ("matched", "lapsed", "unmatched")},
                               "source_issue_counts": {"total": len(loaded.source_issues), "acknowledged": len(acknowledged),
                                                       "effective_blockers": len(effective_issues)},
                               "release_basis": "unchanged_recorded_amounts", "unknown_usage_accepted": bool(acknowledged),
                               "dispositions": [{**{key: getattr(entry, key) for key in FIELDS}, **disposition}
                                                for entry, disposition in zip(acknowledgments.entries, dispositions)]}
    return {"schema": "workflow_auditor.report.v1", "status": ("ready_with_missing_metrics" if metric_limits else "ready") if trust else "partial",
            "selection": {"since_utc_epoch": selection.since, "until_exclusive_utc_epoch": selection.until,
                          "since_utc": datetime.fromtimestamp(selection.since, timezone.utc).isoformat() if selection.since is not None else None,
                          "until_exclusive_utc": datetime.fromtimestamp(selection.until, timezone.utc).isoformat() if selection.until is not None else None,
                          "repos": selection.repos, "providers": selection.providers, "roles": selection.roles,
                          "agents": selection.agents, "models": selection.models, "include_descendants": selection.descendants,
                          **({"label": selection.label} if selection.labels is not None else {})},
            "coverage": {"scope": "registered source roots only; not a global provider census", "registrations": len(roots),
                         "source_files": len(loaded.sources), "unavailable_primary_sources": len(loaded.bad_sources),
                         "corroborating_sources_excluded_from_sums": sum(not s.get("primary", True) for s in loaded.sources),
                         "omitted": omitted,
                         **({"unpriced_models": unpriced} if unpriced else {}),
                         **({"retained_history_excluded": loaded.excluded_history} if loaded.excluded_history else {}),
                         **({"rotated_sources": loaded.rotated} if loaded.rotated else {}),
                         **({"inactive_registrations": loaded.inactive_history} if loaded.inactive_history else {}),
                         **loaded.codex_history,
                         **({"labels": labels_entry} if labels_entry is not None else {}),
                         **({"acknowledgments": acknowledgment_entry} if acknowledgment_entry is not None else {}),
                         "conflicts": loaded.conflicts, "source_issues": loaded.source_issues,
                         **({"source_issues_outside_selection": outside} if outside else {}),
                         "copied_responses_reattributed": sum(e.key in loaded.reattributed for e in selected),
                         "speed_geo_mismatches": [{"event": k, "sources": sorted(loaded.mismatched[k])}
                                                  for k in sorted({e.key for e in selected} & loaded.mismatched.keys())],
                         "hierarchy_issues": tree_issues, "import_state": loaded.import_state,
                         "aggregate_detail_overlaps": [list(x) for x in sorted(overlap)],
                         "withheld_overlap_events": len(withheld),
                         "rate_denominators_complete": trust and summary["activity"]["agent_hours"] is not None,
                         "unclassified_role_events": sum(e.role == "unknown" for e in selected),
                         "unattributed_repo_events": sum(e.repo == "unattributed" for e in selected)},
            "price_basis": {"as_of": book.get("as_of"), "source": book.get("source"),
                            "revaluation_override": revalued,
                            "is_billing": False},
            "summary": summary, "groups": groups,
            "group_activity_totals_are_additive": trust and summary["activity"]["agent_hours"] is not None and all(g["activity"]["agent_hours"] is not None for g in groups) and
                math.isclose(sum(g["activity"]["known_agent_hours"] for g in groups), summary["activity"]["known_agent_hours"], abs_tol=1e-9),
            "provider_attribution": sorted({(e.provider, e.provider_basis) for e in selected}),
            "notes": ["Parallel agents add to agent-hours; each agent's overlapping intervals are merged.",
                      "Parent-inclusive wall durations are never imported as own active work.",
                      "Request buckets estimate activity, not human work or measured CPU time.",
                      "Activity breakdowns may overlap within one agent bucket (models, providers, roles or repos); use the recomputed global summary.",
                      "Aggregates crossing a date boundary are withheld, never prorated.",
                      "List estimates, CLI estimates, cash and subscription quota are separate measures.",
                      *([RECORDED_NOTE] if selection.activity == "recorded" else [])]}


RUNS_INTERPRETATION = ("Runs ranked by known list estimate. List estimates are not billing; "
                       "a run with unpriced events is ranked by a lower bound.")


def run_ranking(store: Store, selection: Selection, price_book: dict | None = None, top: int = 10) -> dict:
    if type(top) is not int or top < 0:
        raise ValueError("--top must be a non-negative integer")
    with store.read_snapshot():
        return _run_ranking(store, selection, price_book, top)


def _run_ranking(store: Store, selection: Selection, price_book: dict | None, top: int) -> dict:
    loaded = _load(store, selection)
    quotes = _quotes(price_book, loaded.config)
    crossers = []
    selected, omitted, tree_issues = select(loaded.events, selection, None, crossers=crossers, rest=loaded.rest)

    by_run = _view(loaded, replace(selection, group_by=("run",)), quotes, selected, omitted, tree_issues,
                   revalued=price_book is not None, crossers=crossers)
    overlaps = {tuple(x) for x in by_run["coverage"]["aggregate_detail_overlaps"]}
    touched: dict = defaultdict(lambda: (set(), set(), set()))  # run -> repos, providers, models
    for e in selected:
        if (e.provider, e.run, e.model) not in overlaps:
            for values, name in zip(touched[e.run], (e.repo, e.provider, e.model)):
                values.add(name)
    per_unit: dict[str, list] = defaultdict(list)  # unit -> [(run group, its estimate entry)]
    for g in by_run["groups"]:
        for entry in g["list_estimates"]:
            per_unit[entry["unit"]].append((g, entry))

    def percentile(values: list[Decimal], p: int) -> Decimal:
        return sorted(values)[-(-p * len(values) // 100) - 1]

    # Whether the known amounts are the whole selection, the same in every ranking.
    complete = (by_run["status"] != "partial" and by_run["summary"]["unpriced_events"] == 0
                and not by_run["coverage"]["omitted"]["aggregate_crosses_boundary"])
    rankings = []
    for unit in sorted(per_unit):
        rows = [(g, entry, Decimal(entry["known_min"]), Decimal(entry["known_max"])) for g, entry in per_unit[unit]]
        rows.sort(key=lambda r: (-r[3], -r[2], str(r[0]["group"]["run"])))
        mins, maxes = [r[2] for r in rows], [r[3] for r in rows]
        n = len(rows)
        quote = next(q for q in by_run["summary"]["list_estimates"] if q["unit"] == unit)
        total_min, total_max = Decimal(quote["known_min"]), Decimal(quote["known_max"])  # The report's own totals.
        k = -(-n // 10)
        tenth_min = sum(sorted(mins, reverse=True)[:k], Decimal(0))
        tenth_max = sum(sorted(maxes, reverse=True)[:k], Decimal(0))
        unpriced_runs = sum(1 for r in rows if r[0]["unpriced_events"] > 0)
        listed = []
        for rank, (g, entry, low, high) in enumerate(rows[:top], 1):
            run = g["group"]["run"]
            repos, providers, models = map(sorted, touched[run])
            listed.append({"rank": rank, "run": run, "repos": repos, "providers": providers, "models": models,
                           "events": g["events"], "priced_events": entry["priced_events"],
                           "unpriced_events": g["unpriced_events"], "agent_hours": g["activity"]["agent_hours"],
                           **{name: g["activity"][name] for name in RECORDED_FIGURES if name in g["activity"]},
                           "known_min": str(low), "known_max": str(high)})
        rankings.append({
            "unit": unit, "ranked_runs": n, "runs_with_unpriced_events": unpriced_runs,
            "complete": complete,
            "total": {"known_min": quote["known_min"], "known_max": quote["known_max"]},
            "percentiles": {f"p{p}": {"known_min": str(percentile(mins, p)), "known_max": str(percentile(maxes, p))}
                            for p in (50, 90, 99)},
            "costliest_tenth": {"runs": k, "known_min": str(tenth_min), "known_max": str(tenth_max),
                                "share_min": str(tenth_min / total_max) if total_max else None,
                                "share_max": str(min(Decimal(1), tenth_max / total_min)) if total_min else None},
            "top": listed})
    return {"schema": "workflow_auditor.runs.v1", "status": by_run["status"], "selection": by_run["selection"],
            "price_basis": by_run["price_basis"], "runs": sum(1 for g in by_run["groups"] if g["events"]),
            "runs_without_priced_events": sum(1 for g in by_run["groups"] if g["events"] and not g["list_estimates"]),
            **({name: by_run["summary"][name] for name in ("activity", EARLIER)} if selection.activity == "recorded" else {}),
            "unpriced_events": by_run["summary"]["unpriced_events"], "omitted": by_run["coverage"]["omitted"],
            "rankings": rankings, "interpretation": RUNS_INTERPRETATION}


CONTEXT_INTERPRETATION = ("A request is the word for a sized event: a selected point event with a known input size, kept apart by "
                          "size_basis, the unit of its event.",
                          "size_basis counter_delta (Codex) is the difference between two readings of a cumulative counter: the first "
                          "reading of a file carries everything before it, except in forks and continued sessions, whose copied counters are "
                          "not counted; equal readings are skipped, and a lost reading merges two requests.",
                          "size_basis response (Claude) is one response; a response whose usage is reported only per iteration is sized as "
                          "the sum of its iterations.",
                          "size_basis router_request (Router) takes its size from billedInputTokens, or from inputTokens when the row has "
                          "no billedInputTokens.",
                          "The percentiles, the maximum and the counts above the threshold of a counter_delta group describe counter "
                          "differences, which are requests only if the client wrote one reading per request.",
                          "A request is above the threshold when its input size is greater than the threshold.",
                          "The events of the runs listed in aggregate_detail_overlaps, where an aggregate sits beside the requests of one "
                          "provider, run and model, are in neither the sizes nor the totals. Selected aggregates and point events of "
                          "unknown input size, and the events of those runs, are excluded and counted.",
                          "Amounts are known list estimates, not invoices.",
                          "When complete is false the amounts above the threshold are known amounts only: "
                          "the shares are lower bounds of what is known, not bounds of the truth.")


def context_sizes(store: Store, selection: Selection, price_book: dict | None = None,
                  threshold: int = 200000) -> dict:
    if type(threshold) is not int or threshold < 0:
        raise ValueError("--threshold must be a non-negative integer of tokens")
    with store.read_snapshot():
        return _context_sizes(store, selection, price_book, threshold)


def _context_sizes(store: Store, selection: Selection, price_book: dict | None, threshold: int) -> dict:
    loaded = _load(store, selection)
    quotes = _quotes(price_book, loaded.config)
    crossers = []
    selected, omitted, tree_issues = select(loaded.events, selection, None, crossers=crossers, rest=loaded.rest)
    view = _view(loaded, replace(selection, group_by=()), quotes, selected, omitted, tree_issues,
                 revalued=price_book is not None, crossers=crossers)
    # A run held back as an aggregate beside its detailed requests is in none of the view's amounts, so in none here; its events, of either time kind, are counted.
    overlaps = {tuple(x) for x in view["coverage"]["aggregate_detail_overlaps"]}
    kept = [e for e in selected if (e.provider, e.run, e.model) not in overlaps]
    points = [e for e in kept if e.time_kind == "point"]
    requests = [e for e in points if e.tokens.input_total is not None]
    left_out = {"aggregate_events": len(kept) - len(points), "unknown_input_events": len(points) - len(requests),
                "aggregate_detail_overlap_events": len(selected) - len(kept)}
    sizes: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    # (provider, model, event unit) and price unit -> [known min, known max, above min, above max], summed as metrics sums its prices.
    amounts: dict = defaultdict(lambda: defaultdict(lambda: [Decimal(0)] * 4))
    above: dict[str, list[Decimal]] = defaultdict(lambda: [Decimal(0), Decimal(0)])  # Unit -> amounts above the threshold.
    for e in requests:
        sizes[(e.provider, e.model, e.unit)].append(e.tokens.input_total)
        quote = quotes.of(e)
        if not isinstance(quote, Quote):
            continue  # Known zero usage and an event without a price: sized here, and in no unit's estimates.
        unit, low, high = quote[:3]
        group = amounts[(e.provider, e.model, e.unit)][unit]
        group[0], group[1] = group[0] + low, group[1] + high
        if e.tokens.input_total > threshold:
            group[2], group[3] = group[2] + low, group[3] + high
            above[unit] = [above[unit][0] + low, above[unit][1] + high]

    def percentile(values: list[int], p: int) -> int:
        return sorted(values)[-(-p * len(values) // 100) - 1]

    groups = []
    for (provider, model, basis), values in sizes.items():
        over = sum(v > threshold for v in values)
        groups.append({"provider": provider, "model": model, "size_basis": basis, "requests": len(values),
                       "percentiles": {f"p{p}": percentile(values, p) for p in (50, 90, 99)},
                       "max": max(values),
                       "above_threshold": {"requests": over, "share_of_requests": str(Decimal(over) / Decimal(len(values)))},
                       "estimates": [{"unit": unit, "known_min": str(a[0]), "known_max": str(a[1]),
                                      "above": {"known_min": str(a[2]), "known_max": str(a[3])}}
                                     for unit, a in sorted(amounts[(provider, model, basis)].items())]})
    groups.sort(key=lambda g: (-g["above_threshold"]["requests"], -g["percentiles"]["p99"], g["provider"], g["model"], g["size_basis"]))
    # Whether the known amounts are the whole selection, as in the runs ranking, and every kept event is a request.
    complete = (view["status"] != "partial" and view["summary"]["unpriced_events"] == 0
                and not view["coverage"]["omitted"]["aggregate_crosses_boundary"] and not any(left_out.values()))
    totals = []
    for quote in view["summary"]["list_estimates"]:
        low, high = above[quote["unit"]]
        total_min, total_max = Decimal(quote["known_min"]), Decimal(quote["known_max"])  # The report's own totals.
        totals.append({"unit": quote["unit"], "total": {"known_min": quote["known_min"], "known_max": quote["known_max"]},
                       "above": {"known_min": str(low), "known_max": str(high)},
                       "share_min": str(low / total_max) if total_max else None,
                       "share_max": str(min(Decimal(1), high / total_min)) if total_min else None,
                       "complete": complete})
    return {"schema": "workflow_auditor.context.v1", "status": view["status"], "selection": view["selection"],
            "price_basis": view["price_basis"], "threshold": threshold, "requests": len(requests), "excluded": left_out,
            "unpriced_events": view["summary"]["unpriced_events"], "omitted": view["coverage"]["omitted"],
            "complete": complete, "groups": groups, "totals": totals, "interpretation": list(CONTEXT_INTERPRETATION)}


CATEGORIES = ("fresh_input", "cache_read", "cache_write", "output")


def category_split(event: Event, reading: Reading) -> dict[str, Decimal]:
    """The four categories of an event's total in one of its readings, each with the division and the factor of the total."""
    t = event.tokens
    w5, w1 = t.write_5m or 0, t.write_1h or 0
    writes = w5 * reading.write_5m + w1 * reading.write_1h + (t.cache_write - w5 - w1) * reading.unknown
    factor = service_factor(event)
    return {name: raw / 1000000 * factor for name, raw in zip(CATEGORIES, (
        t.fresh * reading.fresh, t.cache_read * reading.read, writes, t.output_total * reading.output))}


BREAKDOWN_INTERPRETATION = ("Amounts are list estimates, not invoices.",
                            "A range comes from price tiers the record cannot choose between and from cache writes of unknown lifetime.",
                            "at_min is the split in the cheapest reading of each event and at_max the split in the dearest, so the four "
                            "categories add up to the total at each end, and a category's at_min can exceed its at_max.",
                            "A share is a fraction from 0 to 1 of the total at the same end (share_at_min of known_min, share_at_max of "
                            "known_max), not a bound on the true share; it is null when that total is 0.",
                            "Fresh input tokens are the input total less cache reads and cache writes; cache write tokens include every "
                            "lifetime; output tokens are the output total as recorded.",
                            "Service multipliers (fast, geo us) are inside each category and apply only to events of the claude_code "
                            "client: fast doubles the amount, geo us multiplies it by 1.1.",
                            "The sums are exact within Decimal's 28 significant digits; rates given as long binary floats with very large "
                            "token counts can differ in the last digit.",
                            "When complete is false the amounts are known amounts only.")


def category_breakdown(store: Store, selection: Selection, price_book: dict | None = None) -> dict:
    with store.read_snapshot():
        loaded = _load(store, selection)
        quotes = _quotes(price_book, loaded.config)
        crossers = []
        selected, omitted, tree_issues = select(loaded.events, selection, None, crossers=crossers, rest=loaded.rest)
        view = _view(loaded, replace(selection, group_by=()), quotes, selected, omitted, tree_issues,
                     revalued=price_book is not None, crossers=crossers)
        overlaps = {tuple(x) for x in view["coverage"]["aggregate_detail_overlaps"]}
        # (provider, model) -> unit -> [priced events, known min, known max, tokens by category, at_min by category, at_max by category].
        cells: dict = defaultdict(dict)
        for e in selected:
            if (e.provider, e.run, e.model) in overlaps:
                continue
            quote = quotes.of(e)
            if not isinstance(quote, Quote):
                continue
            unit, low, high = quote[:3]
            at_min = at_max = category_split(e, quote.cheapest)
            if quote.dearest is not quote.cheapest:
                at_max = category_split(e, quote.dearest)
            t = e.tokens
            cell = cells[(e.provider, e.model)].setdefault(
                unit, [0, Decimal(0), Decimal(0), dict.fromkeys(CATEGORIES, 0), dict.fromkeys(CATEGORIES, Decimal(0)),
                       dict.fromkeys(CATEGORIES, Decimal(0))])
            cell[0] += 1
            cell[1] += low
            cell[2] += high
            for name, n in zip(CATEGORIES, (t.fresh, t.cache_read or 0, t.cache_write or 0, t.output_total)):
                cell[3][name] += n
                cell[4][name] += at_min[name]
                cell[5][name] += at_max[name]

    def categories(tokens, mins, maxes, low, high):
        return {name: {"tokens": tokens[name], "at_min": str(mins[name]), "at_max": str(maxes[name]),
                       "share_at_min": str(mins[name] / low) if low else None,
                       "share_at_max": str(maxes[name] / high) if high else None} for name in CATEGORIES}

    merged: dict[str, list] = {}
    for key in sorted(cells):
        for unit, cell in cells[key].items():
            total = merged.setdefault(unit, [0, dict.fromkeys(CATEGORIES, 0), dict.fromkeys(CATEGORIES, Decimal(0)),
                                             dict.fromkeys(CATEGORIES, Decimal(0))])
            total[0] += cell[0]
            for name in CATEGORIES:
                total[1][name] += cell[3][name]
                total[2][name] += cell[4][name]
                total[3][name] += cell[5][name]
    totals = []
    for quote in view["summary"]["list_estimates"]:
        n, tokens, mins, maxes = merged.get(quote["unit"], (0, dict.fromkeys(CATEGORIES, 0), dict.fromkeys(CATEGORIES, Decimal(0)),
                                                           dict.fromkeys(CATEGORIES, Decimal(0))))
        totals.append({"unit": quote["unit"], "total": {"known_min": quote["known_min"], "known_max": quote["known_max"]},
                       "priced_events": n,
                       "categories": categories(tokens, mins, maxes, Decimal(quote["known_min"]), Decimal(quote["known_max"]))})
    groups = [{"provider": provider, "model": model,
               "estimates": [{"unit": unit, "priced_events": c[0], "known_min": str(c[1]), "known_max": str(c[2]),
                              "categories": categories(c[3], c[4], c[5], c[1], c[2])} for unit, c in sorted(cells[(provider, model)].items())]}
              for provider, model in sorted(cells)]
    complete = (view["status"] != "partial" and view["summary"]["unpriced_events"] == 0
                and not view["coverage"]["omitted"]["aggregate_crosses_boundary"])
    return {"schema": "workflow_auditor.categories.v1", "status": view["status"], "selection": view["selection"],
            "price_basis": view["price_basis"], "unpriced_events": view["summary"]["unpriced_events"],
            "omitted": view["coverage"]["omitted"], "complete": complete, "totals": totals, "groups": groups,
            "interpretation": list(BREAKDOWN_INTERPRETATION)}


MAX_PERIODS = 10000


def parse_every(spec: str | None) -> tuple[str, int]:
    if spec in ("day", "week", "month"):
        return (spec, 1)
    for pattern, unit, limit in ((r"([0-9]+)min", "min", 60), (r"([0-9]+)h", "hour", 24)):
        match = re.fullmatch(pattern, spec or "")
        if match and int(match.group(1)) and limit % int(match.group(1)) == 0:
            return (unit, int(match.group(1)))
    raise ValueError(f"Unsupported period unit: {spec}")


def parse_zone(name: str | None):
    if not name or name == "UTC":
        return timezone.utc
    match = re.fullmatch(r"([+-])(\d{2}):(\d{2})", name)
    if match:
        offset = timedelta(hours=int(match.group(2)), minutes=int(match.group(3)))
        if offset >= timedelta(days=1) or int(match.group(3)) >= 60:
            raise ValueError(f"Unknown time zone: {name}")
        return timezone(offset if match.group(1) == "+" else -offset)
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:  # Also on systems without a time-zone database.
        raise ValueError(f"Unknown time zone: {name}") from exc


def _instants(wall: datetime, zone) -> set[float]:
    """The boundary instants of a local wall time: fold=0 always, plus fold=1 when that instant
    maps back to the same wall time, the only case where the wall time really occurs twice."""
    instants = {wall.replace(tzinfo=zone, fold=0).timestamp()}
    repeated = wall.replace(tzinfo=zone, fold=1).timestamp()
    if datetime.fromtimestamp(repeated, zone).replace(tzinfo=None) == wall:
        instants.add(repeated)
    return instants


def period_windows(kind: str, step: int, zone, since: float, until: float) -> list[tuple[float, float, bool]]:
    """Half-open local periods [b_i, b_{i+1}) over [since, until), clipped and flagged at the range edges.

    A repeated local hour makes two boundaries, so it is two periods. A wall time skipped at a
    spring-forward transition resolves to the transition's instant, where the next real boundary
    also lands, so it yields no period of its own; a gap of another length still leaves the day
    boundaries on midnights (Santiago's skipped midnight starts the day at 01:00)."""
    try:
        start_local = datetime.fromtimestamp(since, zone).replace(tzinfo=None)
        if kind == "min":
            first = start_local.replace(second=0, microsecond=0) - timedelta(minutes=start_local.minute % step)
        elif kind == "hour":
            first = start_local.replace(minute=0, second=0, microsecond=0) - timedelta(hours=start_local.hour % step)
        elif kind == "week":
            first = start_local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=start_local.weekday())
        else:  # day, month
            first = start_local.replace(day=1 if kind == "month" else start_local.day, hour=0, minute=0, second=0, microsecond=0)
        wall = {"min": timedelta(minutes=step), "hour": timedelta(hours=step),
                "day": timedelta(days=step), "week": timedelta(weeks=step)}.get(kind)
        cursor, walls = first, [first]
        while min(_instants(cursor, zone)) < until:
            if kind == "month":
                cursor = cursor.replace(year=cursor.year + cursor.month // 12, month=cursor.month % 12 + 1)
            else:
                cursor += wall
            walls.append(cursor)
            if len(walls) > 2 * MAX_PERIODS:
                break  # Enough boundaries to decide; the exact check on periods is below.
    except (OverflowError, ValueError) as exc:
        raise ValueError("Range too large for this unit") from exc
    boundaries = sorted({t for w in walls for t in _instants(w, zone)})
    windows = [(b0, b1) for b0, b1 in zip(boundaries, boundaries[1:]) if b1 > since and b0 < until]
    if len(windows) > MAX_PERIODS:
        raise ValueError(f"More than {MAX_PERIODS} periods; choose a coarser --every")
    return [(max(b0, since), min(b1, until), b0 < since or b1 > until) for b0, b1 in windows]


class _Windows:
    """The events of one selection, ready to be cut into many periods."""

    def __init__(self, loaded: _Loaded, selection: Selection, assignment=None):
        children, self.tree_issues = hierarchy([*loaded.events, *loaded.rest])
        agents = resolve_agents([*loaded.events, *loaded.rest], children, selection)
        # Period-independent filters run once; per period, point events come from one binary search
        # and only aggregates and untimed events are scanned. Labels are assigned once, then each
        # period groups within itself.
        passing, self.omitted_filters = [], sum(n for e, n in loaded.rest.items() if excluded(e, selection, agents))
        self.outside = sum(loaded.rest.values()) - self.omitted_filters  # Of every period.
        for position, e in enumerate(loaded.events):
            if excluded(e, selection, agents) or (selection.label is not None and assignment.of(e) != selection.label):
                self.omitted_filters += 1
            else:
                passing.append((position, e))
        self.timed = sorted(((p, e) for p, e in passing if e.time_kind == "point" and e.at is not None), key=lambda pair: pair[1].at)
        self.times = [e.at for _, e in self.timed]
        self.rest = [(p, e) for p, e in passing if not (e.time_kind == "point" and e.at is not None)]
        self.unknown = sum(1 for _, e in self.rest
                           if (e.at is None if e.time_kind == "point" else e.start is None or e.end is None))
        # For the recorded hours: the timed events by the start of their work, and the latest end of any up to each. Those
        # over an hour are apart, so that one long sleep does not make each later period look at all the others since.
        self.selection, short, long = selection, [], []
        for e in sorted((e for _, e in self.timed if has_times(e)), key=lambda e: e.activity_start) if selection.activity == "recorded" else []:
            (long if last_time(e) - e.activity_start > 3600 else short).append(e)
        self.worked = [(part, [e.activity_start for e in part], list(accumulate(map(last_time, part), max))) for part in (short, long) if part]

    def events(self, start: float, end: float, crossers=None) -> tuple[list[Event], dict]:
        lo, hi = bisect.bisect_left(self.times, start), bisect.bisect_left(self.times, end)
        chosen = list(self.timed[lo:hi])
        omitted = {"outside_window": self.outside + len(self.timed) - (hi - lo), "unknown_time": self.unknown,
                   "aggregate_crosses_boundary": 0, "filters": self.omitted_filters}
        for position, e in self.rest:
            if e.time_kind == "point":
                continue  # Untimed point events are counted above, once for every period.
            if e.start is None or e.end is None:
                continue  # Aggregates without a full interval are the unknown_time counted above.
            if e.end <= start or e.start >= end:
                omitted["outside_window"] += 1
            elif e.start < start or e.end > end:
                omitted["aggregate_crosses_boundary"] += 1
                if crossers is not None:
                    crossers.append(e)
            else:
                chosen.append((position, e))
        for worked, starts, ends in self.worked if crossers is not None else ():
            period, n = replace(self.selection, since=start, until=end), bisect.bisect_left(starts, end)
            while n and ends[n - 1] > start:  # Before that, none ends inside.
                n -= 1
                e = worked[n]
                if not start <= e.at < end and reaches(e, period):
                    crossers.append(e)
        chosen.sort(key=lambda pair: pair[0])
        return [e for _, e in chosen], omitted


class SeriesResult(dict):
    """A series result, with what its periods withheld, for the words; never serialized."""
    overlapping: set  # (provider, run)
    crossing: set  # event keys


def series(store: Store, selection: Selection, every: str, tz: str | None, price_book: dict | None = None,
           acknowledgments: Acknowledgments | None = None) -> dict:
    with store.read_snapshot():
        return _series(store, selection, every, tz, price_book, acknowledgments=acknowledgments)


def _series(store: Store, selection: Selection, every: str, tz: str | None, price_book: dict | None = None,
            acknowledgments: Acknowledgments | None = None) -> dict:
    if selection.since is None or selection.until is None:
        raise ValueError("--since and --until are required for series")
    kind, step = parse_every(every)
    zone = parse_zone(tz)
    windows = period_windows(kind, step, zone, selection.since, selection.until)
    loaded = _load(store, selection)
    dispositions, matched = match_acknowledgments(acknowledgments, loaded) if acknowledgments is not None else ([], set())
    quotes = _quotes(price_book, loaded.config)
    assignment = selection.labels.assign(loaded.events) if selection.labels is not None else None
    in_window = _Windows(loaded, selection, assignment)
    overlapping, crossing, marks, accounts = set(), set(), marks_of(loaded, selection), accounts_of(store, loaded, selection)

    def period_view(start: float, end: float, crossers: list) -> dict:
        events, omitted = in_window.events(start, end, crossers=crossers)
        return _view(loaded, replace(selection, since=start, until=end), quotes, events, omitted, in_window.tree_issues,
                     revalued=price_book is not None, assignment=assignment, crossers=crossers,
                     acknowledgments=acknowledgments, dispositions=dispositions, matched=matched, marks=marks, accounts=accounts)

    coverage = period_view(selection.since, selection.until, [])
    periods = []
    for start, end, clipped in windows:
        crossers = []
        view = period_view(start, end, crossers)
        crossing.update(e.key for e in crossers if e.time_kind == "aggregate")
        overlapping.update((provider, run) for provider, run, _ in view["coverage"]["aggregate_detail_overlaps"])
        period = {"start_utc": datetime.fromtimestamp(start, timezone.utc).isoformat(),
                  "end_utc": datetime.fromtimestamp(end, timezone.utc).isoformat(),
                  "start_local": datetime.fromtimestamp(start, zone).isoformat(),
                  "end_local": datetime.fromtimestamp(end, zone).isoformat(),
                  "clipped": clipped, "status": view["status"], "summary": view["summary"]}
        if selection.group_by:
            period["groups"] = view["groups"]
        period["omitted"] = view["coverage"]["omitted"]
        if "source_issues_outside_selection" in view["coverage"]:
            period["source_issues_outside_selection"] = view["coverage"]["source_issues_outside_selection"]
        if "acknowledgments" in view["coverage"]:
            period["acknowledgments"] = {key: view["coverage"]["acknowledgments"][key]
                                         for key in ("entries", "source_issue_counts")}
        periods.append(period)
    result = SeriesResult({"schema": "workflow_auditor.series.v1", "every": every, "tz": tz or "UTC",
            "since_utc": coverage["selection"]["since_utc"],
            "until_exclusive_utc": coverage["selection"]["until_exclusive_utc"],
            "selection": coverage["selection"], "price_basis": coverage["price_basis"],
            "coverage": coverage["coverage"], "periods": periods,
            **_warning(selection, [p["summary"] for p in periods])})
    result.overlapping, result.crossing = overlapping, crossing
    return result


def _warning(selection: Selection, summaries: list[dict]) -> dict:
    """For a comparison of periods by recorded hours: the warning, or None."""
    return {"activity_warning": MIXED_TIMES if mixed_times([s["activity"] for s in summaries]) else None} if selection.activity == "recorded" else {}


def compare_periods(store: Store, before: Selection, after: Selection, price_book: dict | None = None) -> dict:
    with store.read_snapshot():
        return _compare_periods(store, before, after, price_book)


def _compare_periods(store: Store, before: Selection, after: Selection, price_book: dict | None = None) -> dict:
    if (before.activity, before.bucket_seconds) != (after.activity, after.bucket_seconds):
        raise ValueError("Comparison activity definitions must match")
    if not {"account", *MARK_GROUPS}.isdisjoint(before.group_by + after.group_by):
        raise ValueError("compare does not group by account, change or stage; report and series do")
    quotes = _quotes(price_book, store.config())
    left, right = (_report(store, side, price_book, quotes=quotes) for side in (before, after))
    changes = {}
    for key in ("input_tokens_per_agent_hour", "output_tokens_per_agent_hour"):
        a, b = left["summary"][key], right["summary"][key]
        changes[key] = {"before": a, "after": b, "change_percent": (b / a - 1) * 100 if a and b is not None else None}
    for key in ("input_total", "output_total", "cache_read"):
        a, b = left["summary"]["tokens"][key], right["summary"]["tokens"][key]
        changes[key] = {"before": a, "after": b, "change_percent": (b / a - 1) * 100 if a and b is not None else None}
    before_quotes = {q["unit"]: q for q in left["summary"]["list_estimates"]}
    after_quotes = {q["unit"]: q for q in right["summary"]["list_estimates"]}
    for unit in sorted(set(before_quotes) | set(after_quotes)):
        a = before_quotes.get(unit, {}).get("per_agent_hour_min")
        b = after_quotes.get(unit, {}).get("per_agent_hour_min")
        changes["list_cost_per_agent_hour:" + unit] = {
            "before_min": a, "after_min": b,
            "before_max": before_quotes.get(unit, {}).get("per_agent_hour_max"),
            "after_max": after_quotes.get(unit, {}).get("per_agent_hour_max"),
            "change_percent_of_minima": float((Decimal(b) / Decimal(a) - 1) * 100) if a and Decimal(a) and b is not None else None}
    return {"schema": "workflow_auditor.compare.v1", "before": left, "after": right,
            "changes": changes, **_warning(before, [left["summary"], right["summary"]]), "interpretation": "Activity-normalized consumption; outcome efficiency requires accepted-result evidence."}
