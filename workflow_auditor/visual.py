"""The figures of the visual report, one view per period and tool. The page draws them and never adds them up.

Every figure is what `report`, `series` or `runs` say for the same dates and filter, computed by the functions
of `query.py`. A figure is a pair [value, state]; the state says what the value is:
"" the total; "+" at least, since part of it is unknown; "~" the known part of a total the report withholds;
"?" unknown, and then the value is null: there is use, and nothing of its amount is known. So 0 with "" is
said only of dates known to be empty."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import datetime, timedelta
from functools import cached_property
from operator import attrgetter
from typing import NamedTuple
import math
import re
import time

from .acknowledgments import match_acknowledgments
from .labels import UNLABELED
from .present import UNITS, acknowledged_count, clean, count, counted, earlier_words, hours, unknown_usage
from .query import (EARLIER, MIXED_TIMES, Quotes, Selection, _instants, _load, _settle, _view, _Windows, active_hours, agent_intervals,
                    earlier_method, has_times, metrics, mixed_times, parse_zone, reaches, recorded_activity, works)
from .model import merge_intervals
from .quota import DAY, LEAST, WEEK, credit_words, dates_of_use, fell_words, is_old, leading, other_words, shares_of, span, to_hour
from .status_words import README, causes, missing

PERIODS = (7, 28)
LARGEST = 8  # Runs with a timeline.
BUCKET = 600  # Seconds; the default length of the blocks of report.
LONG_GAP = 7200  # A pause of a run longer than this is drawn short.
DRAWN = 2000  # Steps in a timeline of recorded times. The widest screens show each in about a pixel.
NAME_LIMIT = 120
ROLES = ("lead", "implementer", "reviewer", "scout", "unknown")  # Not names: the same in every history.
UNATTRIBUTED = "unattributed"
# Provider -> (its only client, the tool's name, the name with other clients, its colour on the page).
TOOLS = {"anthropic": ("claude_code", "Claude Code", "Anthropic", "claude"),
         "openai": ("codex", "Codex", "OpenAI", "codex"),
         "z.ai": (None, "GLM", "GLM", "glm")}
EVEN = 5  # Points from an even pace that still count as even. From here up the icon is amber and the closed card warns.
LIMIT_WORDS = {"below": "below pace", "above": "above pace", "even": "even pace", "old": "old reading", "up": "used up", "reset": "not known"}
NO_DATE = {"lasts": "Lasts to the reset", "already_used_up": "May be used up by now", "too_few_readings": "Too few readings"}
# Other providers whose names say nothing about who uses them; --hide-names hides every other one.
PUBLIC = frozenset(("amazon-bedrock", "azure", "deepseek", "google", "groq", "kimi", "lmstudio", "mistral", "moonshot", "ollama",
                    "openrouter", "qwen", "xai"))
# A name that is a path, or holds one: from the root, a drive, a home, a variable, another computer or the present folder, with a backslash or two
# folders, or to a model's file. org/model is not one.
FOLDER = re.compile(r"^[^/]*@[^/]*:|(^|[:=/])(~[^/]*|\.+|[A-Za-z]:|\$[^/]*|%[^/]*%)?/|\\|/.*/|/[^/]*\.(gguf|ggml|safetensors|bin|ckpt|pth?|onnx|mlx)$", re.I)
# What to do about each sentence of `missing`, by the words that identify it.
MISSING_ACTIONS = (("no list price", "Their hours and tokens count. For their cost, use --prices with a price list that has them."),
                   ("no activity evidence", "The page says “at least” or “unknown” where their hours would be."),
                   ("date boundary", "They are counted in a report whose dates hold them whole."))
# What to do about a source issue, in words for someone who only opened the page: it takes no options.
_README = re.escape(README)
PAGE_ACTIONS = tuple((re.compile(pattern, re.I), text) for pattern, text in (
    (rf"(Nothing to fix; |Or )?acknowledge (it|them) to release the totals {_README}\.",
     "You can accept this gap and get totals; the README shows how."),
    (rf"Nothing to fix; (it|they) can be acknowledged {_README}, but that alone does not release the totals\.", "Nothing to fix."),
    (rf" ?(it|they) can be acknowledged {_README}, but that alone does not release the totals\.", ""),
    (r"; this cannot be acknowledged", ""),
    (r"This cannot be acknowledged\.", "It cannot be repaired, so these dates have no totals."),
    (r"Run report without --since and --until to include (it|them)\.", "No report with dates can include them."),
    (r"See coverage\.source_issues with --format json\.", "The report command lists them with --format json.")))


def page_action(text):
    for pattern, plain in PAGE_ACTIONS:
        text = pattern.sub(plain, text)
    return text


def figure(known, complete, more, trusted):
    """A known amount and its state. `more`: there is use whose amount is not in it."""
    if complete is not None:
        return [complete, ""]
    if not known and more:
        return [None, "?"]
    return [known, "+" if trusted else "~"]


class _Use:
    """What one tool, or one group of it, did between two moments, and the one rule for its hours: those that
    `report` knows, and unknown where all there is are totals that cross a date or runs that are withheld."""

    def __init__(self, selection, trust, rows=(), crossers=(), withheld=()):
        self.selection, self.trust = selection, trust
        self.rows, self.crossers, self.withheld = list(rows), list(crossers), list(withheld)

    @property
    def totals(self):
        """The totals that cross a date. The other crossers are answers dated outside: only their hours count here."""
        return [e for e in self.crossers if e.time_kind == "aggregate"]

    @cached_property
    def activity(self):
        return active_hours(self.rows + self.crossers, self.selection, self.trust)

    def hours(self, name="agent_hours"):
        return figure(self.activity["known_" + name], self.activity[name],
                      self.activity["agents_or_aggregates_missing_activity"] or any(map(works, self.withheld)), self.trust)

    def by(self, key, among=()):
        """The use of each group, in the order of the events; `among` are groups to give even without any."""
        found = {}
        for part in ("rows", "crossers", "withheld"):
            for e in getattr(self, part):
                k = key(e)
                if k not in found:
                    found[k] = _Use(self.selection, self.trust)
                getattr(found[k], part).append(e)
        if len(found) == 1:
            found = dict.fromkeys(found, self)  # Its hours are not counted twice.
        for k in among:
            found.setdefault(k, _Use(self.selection, self.trust))
        return found


def midnight(day, zone):
    return min(_instants(datetime(day.year, day.month, day.day), zone))


def _whole(percent):
    """To the nearest one; 100 only when it is all."""
    return round(percent) if percent >= 100 else min(99, round(percent))


def _short(name):
    """A name without its folders: an unregistered repository, or a model run from a file, is known by its path."""
    return re.split(r"[\\/]", name.rstrip("\\/"))[-1] if FOLDER.search(name) else name


class _Names:
    """The names of one kind, given to the page once and referred to by position."""

    def __init__(self, kind, hidden, standard=()):
        self.kind, self.hidden, self.standard = kind, hidden, standard
        self.index, self.shown, self.used = {}, [], Counter()

    def of(self, name):
        if name not in self.index:
            self.index[name] = len(self.shown)
            self.shown.append(self.text(name))
        return self.index[name]

    def text(self, name):
        if name in self.standard:
            return {"standard": name}
        if self.hidden:
            return {"name": f"{self.kind} {len(self.shown) + 1}"}
        text = clean(name if self.kind == "Task" else _short(name)).strip()  # A task's name is a title, never a path.
        if not any(c.isprintable() and not c.isspace() for c in text):
            text = "(blank)"
        if len(text) > NAME_LIMIT:
            text = text[:NAME_LIMIT - 1] + "…"
        self.used[text] += 1
        return {"name": text if self.used[text] == 1 else f"{text} ({self.used[text]})"}


class _Tool:
    """One value of the page's tool control: every event, or those of one provider."""

    def __init__(self, near, thin, provider, method):
        self.provider = provider
        chosen = Selection(providers=(provider,) if provider else (), group_by=(), activity="buckets")
        self.full = _Windows(near, chosen)  # For amounts, and the hours by blocks beside the recorded ones: every event.
        self.thin = _Windows(thin, replace(chosen, activity=method))  # For hours: what _thin() keeps.

    def window(self, source, start, end):
        crossers = []
        events, omitted = source.events(start, end, crossers)
        return replace(source.selection, since=start, until=end), events, omitted, crossers


def _thin(events, selection, edges):
    """One event for each block of activity, since hours need no more; events without a point in time all stay. For the
    recorded hours, those with times are joined instead: by what they are grouped by and the dates that hold them."""
    seen, kept, timed = set(), [], defaultdict(list)
    for e in events:
        if e.time_kind == "point" and e.at is not None:
            joins = selection.activity == "recorded" and has_times(e)
            if not selection.since <= e.at < selection.until and not (joins and reaches(e, selection)):
                continue
            key = (e.agent, e.provider, e.repo, e.role, e.model, e.run, None if joins else e.at // BUCKET, bisect_right(edges, e.at))
            if joins:
                timed[key].append(e)
                continue
            if key in seen:
                continue
            seen.add(key)
        kept.append(e)
    return kept + [stretch for key, group in timed.items() for stretch in _joined(key[:6], group)]


class _Stretch(NamedTuple):
    """Joined events of one agent. It has only what hours and their groups read of an Event, and costs a tenth of one."""
    agent: str
    provider: str
    repo: str
    role: str
    model: str
    run: str
    client: str
    parent: str | None
    at: float
    activity_start: float
    activity_end: float
    shell_until: float | None
    unclear_until: float | None
    activity_basis: str = "native"
    time_kind: str = "point"


def _joined(key, group):
    """As few stretches as give the same hours: one for each time of work without a pause, with the latest end of the waiting
    in the shell and of the unclear time that start in it. What those cover before the work ends counts as work anyway."""
    parts, latest = [], -math.inf
    for e in sorted(group, key=attrgetter("activity_start")):
        if e.activity_start > latest:
            part = [e.activity_start, e.activity_end, None, None]
            parts.append(part)
            latest = e.activity_end
        elif e.activity_end > latest:
            part[1] = latest = e.activity_end
        for n, until in ((2, e.shell_until), (3, e.unclear_until)):
            if until is not None and (part[n] is None or until > part[n]):
                part[n] = until
    # One of no length says only that the group was there. It stays, since the hours of a group can be 0.
    return [_Stretch(*key, group[0].client, group[0].parent, group[0].at, *part) for part in parts]


def _worth(events, key, selection):
    """How much of the events each value has: blocks, or seconds of work by the recorded times. One without work stays, with 0."""
    found = Counter()
    for e in events:
        found[key(e)] += 0 if not works(e) else e.activity_end - e.activity_start if selection.activity == "recorded" and has_times(e) else BUCKET
    return found


def _bars(active, after, step, spans):
    """The times of an agent as the timeline draws them: as one where less than a step is between them, and in whole seconds."""
    bars = []
    for low, high in active:
        if bars and low - bars[-1][1] < step:
            bars[-1][1] = high
        else:
            bars.append([low, high])
    for bar in bars:
        low, high = after(bar[0]), after(bar[1])
        a, b = spans[bisect_right(spans, [low, math.inf]) - 1]  # The stretch of the run that holds it.
        bar[:] = max(math.floor(low), a), min(math.ceil(high), b)
    return bars


def _curve(at_once, step, spans):
    """How many agents at once, as the timeline draws it: the most in each step, so that the curve still reaches the peak."""
    most = {}
    for (low, working), (high, _) in zip(at_once, at_once[1:]):
        for n in range(int(low // step), math.ceil(high / step)) if working else ():
            most[n] = max(working, most.get(n, 0))
    curve, ends = [], [b for _, b in spans]
    for n in sorted(most):
        a, b = spans[bisect_left(ends, n * step)]  # Steps are shorter than the pauses between stretches: none is in two.
        if not curve or curve[-1][1] != most[n]:
            curve.append([max(n * step, a), most[n]])
        if n + 1 not in most:
            curve.append([min((n + 1) * step, b), 0])
    return curve


def _recorded_note(summary):
    """What recorded hours count and leave out, in fewer words than recorded_words()."""
    found, earlier = summary["activity"], earlier_words([summary])
    known = "known " if found["agent_hours"] is None else ""  # Where the total is withheld, each figure is a part of it.
    active, blocks, shell, unclear = (found[k] for k in ("known_agent_hours", "bucketed_agent_hours", "shell_wait_agent_hours", "unclear_agent_hours"))
    how = "They count answers and the tools they call, each tool for 10 minutes at most, and no time between turns."
    if found["bucketed_events"]:
        how += (f" {'All' if blocks == active else hours(blocks)} of these {known}hours are estimates, from the 10-minute blocks of "
                f"{counted(found['bucketed_events'], 'events')} without times.")
    apart = ([f"{hours(shell)} {known}h waiting in the shell"] if shell else []) + ([f"{hours(unclear)} {known}h unclear, in slow or unanswered tools"] if unclear else [])
    return ["Hours come from the times in the logs.", how + (f" Not counted: {'; '.join(apart)}." if apart else "") + (" " + earlier if earlier else "")]


class _Report:
    def __init__(self, loaded, book, zone, zone_name, until, assignment, dispositions, matched, acknowledgments, hidden, method):
        self.method = method
        self.loaded, self.quotes, self.zone, self.zone_name = loaded, Quotes(book), zone, zone_name
        self.assignment, self.dispositions, self.matched = assignment, dispositions, matched
        self.acknowledgments, self.hidden = acknowledgments, hidden
        self.repos = _Names("Repository", hidden, (UNATTRIBUTED,))
        self.roles = _Names("Role", hidden, ROLES)
        self.labels, self.models = _Names("Task", hidden), _Names("Model", False, ("unknown",))
        self.limit_names = _Names("Limit", hidden)
        self.last_day, self.windows, self.day_starts = _dates(until, zone)
        longest, first = self.windows[max(PERIODS)]
        edges = sorted({t for pair in self.windows.values() for w in pair for t in w} | set(self.day_starts))
        self.starts = {}  # When the history of each tool starts.
        for e in loaded.events:
            at = e.at if e.at is not None else e.start
            if at is not None:
                self.starts[e.provider] = min(at, self.starts.get(e.provider, at))
        near = [e for e in loaded.events if e.time_kind != "point" or e.at is None or longest[0] <= e.at < until]
        thin = _thin(loaded.events, Selection(first[0], until, activity=method), edges)
        everything = _Tool(replace(loaded, events=near), replace(loaded, events=thin), None, method)
        crossers, self.clients = [], defaultdict(set)
        there = everything.thin.events(*longest, crossers)[0] + crossers
        # Claude Code's own records can be without a provider: they alone do not make an "Unknown tool" beside the others.
        present = _worth([e for e in there if works(e)] or there, lambda e: e.provider, everything.thin.selection)
        for e in there:
            self.clients[e.provider].add(e.client)
        self.providers = sorted(present, key=lambda p: (list(TOOLS).index(p) if p in TOOLS else len(TOOLS), p == "unknown", -present[p]))
        self.tools = [everything]
        if len(self.providers) > 1:
            self.tools += [_Tool(*(replace(loaded, events=[e for e in events if e.provider == p]) for events in (near, thin)), p, method)
                           for p in self.providers]

    def described_tools(self):
        result, spare, names = [], "other", {hidden: _Names("Tool", hidden) for hidden in (True, False)}
        for p in self.providers:
            if p in TOOLS:
                client, alone, mixed, colour = TOOLS[p]
                name = alone if client is None or self.clients[p] == {client} else mixed
            elif p == "unknown":
                name, colour = "Unknown tool", "rest"
            else:
                own = names[self.hidden and p not in PUBLIC]
                name, colour, spare = own.shown[own.of(p)]["name"], spare, "rest"
            result.append({"name": name, "colour": colour})
        return result

    def use(self, tool, start, end):
        selection, events, omitted, crossers = tool.window(tool.thin, start, end)
        settled = _settle(self.loaded, selection, events, omitted, tool.thin.tree_issues, self.matched)
        outside = [e for e in crossers if e.time_kind == "point" and (e.provider, e.run, e.model) in settled.overlap]
        if outside:  # Their run is withheld, and they with it.
            crossers = [e for e in crossers if e.time_kind != "point" or (e.provider, e.run, e.model) not in settled.overlap]
        return _Use(selection, settled.trust, settled.selected, crossers, settled.withheld + outside), settled.overlap

    def days(self, tool):
        """What `series --every day` says, by day and tool, with each day's repositories. A day is a date: one whose
        midnight comes twice, which `series` gives in two periods, is one day here."""
        result = []
        for start, end in zip(self.day_starts, self.day_starts[1:] + [self.windows[max(PERIODS)][0][1]]):
            use, _ = self.use(tool, start, end)
            result.append((start, {"d": datetime.fromtimestamp(start, self.zone).date().isoformat(),
                                   "h": use.hours(), "c": use.hours("project_active_hours"), "t": self.by_tool(use)},
                           {repo: [part.hours(), self.by_tool(part)] for repo, part in use.by(lambda e: e.repo).items()}))
        return result

    def by_tool(self, use):
        tools = use.by(lambda e: e.provider, self.providers)
        return [tools[p].hours() for p in self.providers]

    def groups(self, key, names, use):
        """Groups, those with most hours first, and equal ones in the order of the events: one by name would tell
        the order of the names that are hidden. `over`: an agent's block can count in two groups, and then they
        add up to more than the total."""
        found = sorted(((k, part.hours(), part) for k, part in use.by(key).items()), key=lambda g: -(g[1][0] or 0))
        total = use.hours()[0]
        return {"over": sum(h[0] or 0 for _, h, _ in found) > (total or 0) + 1e-9,
                "list": [{"i": names.of(k), "h": h, "s": h[0] / total if h[0] is not None and total else None,
                          "t": self.by_tool(part)} for k, h, part in found]}, [k for k, _, _ in found]

    def costs(self, summary, use, tool=None):
        """List estimates in their own units; dollars and credits are never added. Usage known to be zero costs
        nothing in any unit, even without a price."""
        more = use.totals or use.withheld
        state = "~" if not use.trust else "+" if summary["unpriced_events"] or more else ""
        found = [{"unit": clean(UNITS.get(q["unit"], q["unit"])), "min": float(q["known_min"]), "max": float(q["known_max"]),
                  "s": state} for q in summary["list_estimates"]]
        if not found and summary["unpriced_events"]:
            found = [{"unit": None, "s": "?"}]
        elif not found and not more and (summary["zero_usage_events"] or tool is None and use.crossers):  # Or a run with answers dated outside only.
            found = [{"unit": "", "min": 0, "max": 0, "s": state}]
        return [{"tool": tool, **c} for c in sorted(found, key=lambda c: (c["unit"] != "USD", c["unit"] or ""))]

    def offsets(self, start, end):
        """The zone's UTC offsets from `start` on, so the page can write local times."""
        result, moment = [], start
        while moment < end:
            offset = datetime.fromtimestamp(moment, self.zone).utcoffset().total_seconds()
            if not result or result[-1][1] != offset:
                result.append([moment - start, offset])
            moment += BUCKET - (moment % BUCKET if self.method == "recorded" else 0)  # Blocks start on one; clocks change on one.
        return result

    def largest(self, use, overlap, full):
        """The runs with most agent-hours, as `report --group-by run` counts them, and their agents' intervals.
        `full`: every event of the dates, for the amounts."""
        runs = use.by(lambda e: e.run)
        ranked = sorted((run for run in runs if runs[run].hours()[0]), key=lambda run: -runs[run].hours()[0])[:LARGEST]
        events = {run: [] for run in ranked}
        for e in full:
            if e.run in events and (e.provider, e.run, e.model) not in overlap:
                events[e.run].append(e)
        return [self.run(runs[run], events[run]) for run in ranked], sum(part.hours()[0] is None for part in runs.values())

    def run(self, use, events):
        rows, trust = use.rows + use.crossers, use.trust
        measured = metrics(events, use.selection, self.quotes, trust, hours=use.activity)
        intervals, silent = agent_intervals(rows, use.selection)
        busy = merge_intervals([i for values in intervals.values() for i in values])
        start, end = busy[0][0], busy[-1][1]
        spans = [list(busy[0])]
        for low, high in busy[1:]:
            if low - spans[-1][1] > LONG_GAP:
                spans.append([low, high])
            else:
                spans[-1][1] = high

        def after(moment):  # The difference of two recorded times has digits that no log has: they would fill the file.
            return round(moment - start, 6) if self.method == "recorded" else moment - start

        spans = [[after(a), after(b)] for a, b in spans]
        # Recorded times can be tens of thousands in a run: the page gets what a timeline can show. Figures come from all of them.
        step = max(1, math.ceil(sum(b - a for a, b in spans) / DRAWN)) if self.method == "recorded" else None
        steps = Counter()  # Agents that start less those that stop, at each moment something changes.
        for values in intervals.values():
            for low, high in values:
                steps[low] += 1
                steps[high] -= 1
        at_once, working = [], 0
        for moment in sorted(steps):
            working += steps[moment]
            if steps[moment]:
                at_once.append([after(moment), working])
        of_agent = defaultdict(list)
        for e in rows:
            of_agent[e.agent or "aggregate:" + e.run].append(e)

        def most(own, key):
            values = {key(e) for e in own}
            return values.pop() if len(values) == 1 else _worth(own, key, use.selection).most_common(1)[0][0]

        agents = []
        for agent in sorted(of_agent, key=lambda a: (a not in intervals, all(e.parent or not e.agent for e in of_agent[a]),
                                                     intervals.get(a, [(0, 0)])[0])):
            own, active = of_agent[agent], intervals.get(agent, [])
            if not active and agent not in silent:
                continue  # It only slept, or gave answers of no length: the page would call its hours unknown.
            seconds = sum(high - low for low, high in active)
            agents.append({"r": self.roles.of(most(own, attrgetter("role"))),
                           "t": self.providers.index(most(own, attrgetter("provider"))),
                           "m": [self.models.of(m) for m in sorted({e.model for e in own})],
                           "whole": own[0].agent is None,  # A run's total, with no agent and no times.
                           "h": figure(seconds / 3600, seconds / 3600 if trust and agent not in silent else None,
                                       agent in silent, trust),
                           "iv": _bars(active, after, step, spans) if step else [[after(low), after(high)] for low, high in active]})
        inside = {e.agent for e in use.rows if e.agent}
        # Why the rows are not as many as the agents: those with answers dated outside only, and those that never worked.
        apart = [len({e.agent for e in use.crossers if e.agent in intervals or e.agent in silent} - inside), len(inside - intervals.keys() - silent)]
        names = Counter(self.assignment.of(e) for e in events) if self.assignment is not None else Counter()
        del names[UNLABELED]
        if self.method != "recorded":  # By blocks, an agent is without hours only when no model worked in its events.
            apart = [0, apart[1]] if apart[1] else None
        return {"repos": [self.repos.of(r) for r, _ in _worth(rows, lambda e: e.repo, use.selection).most_common()],
                "labels": [self.labels.of(n) for n, _ in names.most_common()],
                "at": start, "tz": self.offsets(start, end), "h": use.hours(),
                "c": use.hours("project_active_hours"), "n": measured["agents"],
                "peak": max(n for _, n in at_once), "once": _curve(at_once, step, spans) if step else at_once, "spans": spans,
                "agents": agents, "cost": self.costs(measured, use), **({"apart": apart} if apart else {})}

    def notes(self, view, nameless, mixed):
        """`nameless`: events whose provider the logs do not tell. `mixed`: the change from the days before is of different kinds of times."""
        partial, coverage = view["status"] == "partial", view["coverage"]
        lines = [(what, page_action(action)) for what, action in causes(coverage, view["selection"], self.zone_name)] if partial else []
        for sentence in missing(view, lambda model: clean(_short(model))):
            lines.append((sentence, next((action for words, action in MISSING_ACTIONS if words in sentence), "")))
        if nameless:
            lines.append((f"{counted(nameless, 'events')} {'does' if nameless == 1 else 'do'} not say which tool made {'it' if nameless == 1 else 'them'}.",
                          "The page calls it “Unknown tool”. Its hours and tokens count in the totals."))
        acknowledged = acknowledged_count(coverage)
        if acknowledged:
            lines.append((f"Source issues acknowledged: {count(acknowledged)}; {unknown_usage(coverage, view['selection'])}.",
                          "" if partial else "Released totals use unchanged recorded amounts."))
        said = ["Hours are estimates.", "They come from the ten-minute blocks in which each agent was active, not from a clock."]
        if self.method == "recorded":
            said = _recorded_note(view["summary"])
        lines += [("The change from the days before can mislead.", MIXED_TIMES)] if mixed else []
        return [list(line) for line in lines] + [said]

    def change(self, tool, days, now, use):
        """Against as many days before. One tool whose history starts after they do would read as growth."""
        since, until = self.windows[days][1]
        before = use.hours()
        if before == [0, ""]:
            return {"before": before, "why": "none"}
        if now[1] or before[1]:
            return {"before": before, "why": "unknown"}
        end = self.windows[days][0][1]
        if any(since + 86400 <= at < end for p, at in self.starts.items() if tool.provider in (None, p)):
            return {"before": before, "why": "start"}
        return {"before": before, "percent": (now[0] / before[0] - 1) * 100, "why": ""}

    def view(self, tool, days, by_day, amounts):
        since = self.windows[days][0][0]
        use, overlap, report, full = amounts[(tool.provider, days)]
        summary, trust = report["summary"], use.trust
        known, clock, tools = use.hours(), use.hours("project_active_hours"), self.by_tool(use)
        shown = [(d, repos) for start, d, repos in by_day if start >= since]
        runs = {e.run for e in use.totals + use.withheld} - {e.run for e in use.rows}  # Of these the report counts none.

        def average(pair):
            return [pair[0] / len(shown) if pair[0] is not None else None, pair[1]]

        def grouped(key, names):
            return self.groups(key, names, use)

        repos, keys = grouped(lambda e: e.repo, self.repos)
        for repo, entry in zip(keys, repos["list"]):
            entry["d"] = [[i, *day[repo]] for i, (_, day) in enumerate(shown)
                          if repo in day and day[repo][0][0] != 0]  # 0 h, with events: the page says "no hours".
        earlier = self.use(tool, *self.windows[days][1])[0]  # The days before.
        change = self.change(tool, days, known, earlier)
        mixed = self.method == "recorded" and "percent" in change and mixed_times(
            [summary["activity"], recorded_activity(earlier.rows + earlier.crossers, earlier.selection, earlier.trust)])
        largest, without = self.largest(use, overlap, full)
        tokens, known_tokens = summary["tokens"]["input_total"], summary["known_token_subtotals"]["input_total"]
        nameless = 0
        if "unknown" in self.providers and tool.provider in (None, "unknown"):
            nameless = (amounts[("unknown", days)][2] if ("unknown", days) in amounts else report)["summary"]["events"]
        costs = []
        for i, p in enumerate(self.providers):
            if tool.provider in (None, p):
                part, _, amount, _ = amounts.get((p, days)) or amounts[(tool.provider, days)]
                costs += self.costs(amount["summary"], part, i)
        return {"status": report["status"], "events": summary["events"], "h": known, "c": clock,
                "parallel": summary["activity"]["parallelism"], "average": {"h": average(known), "c": average(clock), "t": [average(t) for t in tools]},
                "t": tools, "change": change, "days": [d for d, _ in shown], "costs": costs,
                "input": figure(known_tokens, tokens,
                                summary["events_missing_token_fields"]["input_total"] or use.totals or use.withheld, trust),
                "cached": summary["cache_read_fraction"], "repos": repos,
                "runs": figure(summary["runs"], summary["runs"] if trust and not runs else None, runs, trust),
                "roles": grouped(lambda e: e.role, self.roles)[0],
                "models": grouped(lambda e: e.model, self.models)[0],
                "largest": largest, "runs_without_hours": without, "notes": self.notes(report, nameless, mixed)}

    def amounts(self, tool, days):
        """The use of a tool in a period, the overlaps withheld from it, its report and its events."""
        use, overlap = self.use(tool, *self.windows[days][0])
        selection, events, omitted, crossers = tool.window(tool.full, *self.windows[days][0])
        hours = use.activity
        if self.method == "recorded":  # With what the notes tell. Joined events do not give the number of events without times.
            blocks = [e for e in events if works(e) and e.time_kind == "point" and e.agent and not has_times(e) and (e.provider, e.run, e.model) not in overlap]
            hours = {**recorded_activity(use.rows + use.crossers, use.selection, use.trust), "bucketed_events": len(blocks)}
        view = _view(self.loaded, selection, self.quotes, events, omitted, tool.full.tree_issues, crossers=crossers,
                     acknowledgments=self.acknowledgments, dispositions=self.dispositions, matched=self.matched, hours=hours)
        if self.method == "recorded":  # Of every event: a stretch has the time of one of those it joins, and so one block.
            whole = [e for e in events if (e.provider, e.run, e.model) not in overlap] if overlap else events
            view["summary"][EARLIER] = earlier_method(whole, crossers, selection, use.trust)
        return use, overlap, view, events

    def day(self, moment):
        local = datetime.fromtimestamp(moment, self.zone)
        return f"{local:%a, %b} {local.day}"

    def moment(self, moment):
        return f"{self.day(moment)}, {datetime.fromtimestamp(moment, self.zone):%H:%M}"

    def whose(self, found):
        provider, name = found["provider"], found["limit"]
        return {"name": TOOLS[provider][1], "tool": self.providers.index(provider) if provider in self.providers else None,
                **({} if name in (None, "codex") else {"label": self.limit_names.of(name)})}

    def limit(self, found, now):
        """One limit of quota.limits() for its card: the same figures, in the words of the page."""
        minutes, reading, state, points = found["window_minutes"], found["reading"], found["state"], found["points_over_even_pace"] or 0
        used, read = _whole(reading["used_percent"]), f"{span(now - reading['at'])} before this report"
        old, resets, result = is_old(found, now), self.moment(found["resets"]), self.whose(found)
        if minutes != WEEK:  # One line; after its reset there is nothing to say of it.
            size, unit = next((minutes / n, u) for n, u in ((1440, "day"), (60, "hour"), (1, "minute")) if minutes % n == 0 or n == 1)
            return None if state == "reset" else {**result, "line": f"{size:g}-{unit} limit: {used}% used{' ' + read if old else ''}, resets {resets}."}
        even, above = abs(points) < EVEN, points >= EVEN
        kind = {"reset": "reset", "used_up": "up"}.get(state) or ("old" if old else "above" if above else "even" if even else "below")
        size = int(abs(points)) if even else round(abs(points))  # Never "even, 5 points above".
        side = f"{size} point{'s' * (size != 1)} {'above' if points > 0 else 'below'}"
        said = {"reset": "Not known since the reset", "up": "Used up",
                "old": "Old reading, " + ("on an even pace then" if even else f"{side} then"),
                "even": "On an even pace" + (f", {side}" if size else "")}.get(kind, f"{side} an even pace")
        gone = found["elapsed_percent_now" if state == "reset" else "elapsed_percent_at_reading"]
        facts, lines, due = [["Resets" if found["resets"] > now else "Reset", resets]], [], None
        if found["runs_out"]:
            ends, why = found["runs_out"], found["runs_out"]["no_date"]
            for label, key in (("This week’s pace", "window_average"), ("Last 24 hours’ pace", "last_24_hours")):
                weekday, _, rest = self.moment(to_hour(ends[key])).partition(" ") if ends[key] else ("", "", "")
                facts.append([label, "Runs out ", weekday + " ", rest] if rest else [label, NO_DATE[why[key]]])
            dates = [to_hour(ends[key]) for key in ("window_average", "last_24_hours") if ends[key]]
            if above:  # The earlier of the two paces.
                due = "may be used up by now" if "already_used_up" in why.values() else f"runs out {self.day(min(dates))}" if dates else None
        elif state == "current" and found["fell_at"] is None:
            lines.append(f"Too early for a run-out date: it takes {LEAST}% used and {DAY // 3600} hours of the week.")
        if kind == "up":
            due = f"used up until {self.day(found['resets'])}"
        facts.append(["Last reading", f"{used}%, before the reset"] if state == "reset" else ["Read", read])
        if found["fell_at"] is not None and state != "reset":
            lines.insert(0, f"The percentage fell {self.moment(found['fell_at'])}: {fell_words(found)}.")
        if found["credits"]:
            lines.append(f"Credits: {credit_words(found, now, self.moment, 'before this report')}.")
        lines += [f"Also seen: {other_words(found, {**other, 'used_percent': _whole(other['used_percent'])}, self.moment)}." for other in found["other_windows"]]
        return {**result, "colour": TOOLS[found["provider"]][3], "kind": kind, "used": None if state == "reset" else used, "gone": gone,
                "week": None if gone is None else f"{_whole(gone)}% of the week gone{' then' * (old and state != 'reset')}",
                "word": LIMIT_WORDS[kind], "due": due, "state": said, "facts": facts, "lines": lines}

    def shares(self, limits):
        """What used each weekly limit, as `quota` counts it, by repository; once for those of one provider and dates, under
        the name of the first."""
        result, tools, windows = [], {tool.provider: tool for tool in self.tools}, {}
        for limit in limits:
            if limit["provider"] in self.providers and dates_of_use(limit):
                windows.setdefault((limit["provider"], dates_of_use(limit)), limit)
        for (provider, dates), limit in windows.items():
            tool = tools.get(provider, self.tools[0])
            selection, events, omitted, crossers = tool.window(tool.full, *dates)
            view = _view(self.loaded, replace(selection, group_by=("repo",)), self.quotes, events, omitted, tool.full.tree_issues, crossers=crossers,
                         acknowledgments=self.acknowledgments, dispositions=self.dispositions, matched=self.matched)
            used = shares_of(view, *dates, ("repo",))
            if not used:
                continue
            first, others = leading([(row["name"], row["share"]) for row in used["repo"]])
            notes = ["Some of this use could not be read: these are shares of the known part."] if used["status"] == "partial" else used["notes"]
            if used["unpriced_models"]:
                notes = [*notes, missing(view, lambda model: clean(_short(model)))[0]]
            result.append({**self.whose(limit), "since": f", since {self.moment(limit['fell_at'])}" if limit["fell_at"] else "",
                           "by": [[self.repos.of(name), share] for name, share in first] + ([[None, others]] if others else []), "notes": notes})
        return result

    def card(self, limits):
        """The limits of the accounts, for a page that shows today; nothing without a weekly one."""
        pairs = limits(self.limit) if limits else []
        shown = [words for _, words in pairs if words]
        if not any("kind" in limit for limit in shown):
            return {}
        return {"limits": {"week": [l for l in shown if "kind" in l], "lines": [l for l in shown if "line" in l],
                           "shares": self.shares([limit for limit, _ in pairs]), "names": self.limit_names.shown}}

    def data(self, now, hidden, limits):
        book = self.quotes.book
        amounts = {(tool.provider, n): self.amounts(tool, n) for n in PERIODS for tool in self.tools}
        by_day = [self.days(tool) for tool in self.tools]
        # The longest period first, so names are numbered by their hours in it.
        periods = {n: [self.view(tool, n, days, amounts) for tool, days in zip(self.tools, by_day)]
                   for n in sorted(PERIODS, reverse=True)}
        card = self.card(limits)  # Last, so that it numbers no name before the views do.
        return {**({"activity": self.method} if self.method != "buckets" else {}),  # For document().
                "zone": self.zone_name, "made": datetime.fromtimestamp(now, self.zone).date().isoformat(),
                "until": self.last_day.isoformat(), "hidden": hidden, "tools": self.described_tools(),
                "prices": {"any": bool(book.get("models")), "as_of": book.get("as_of") if isinstance(book.get("as_of"), str) else None},
                "periods": [{"n": n, "since": datetime.fromtimestamp(self.windows[n][0][0], self.zone).date().isoformat(),
                             "views": periods[n]} for n in PERIODS],
                "repos": self.repos.shown, "roles": self.roles.shown, "labels": self.labels.shown, "models": self.models.shown, **card}


def _dates(until, zone):
    """The last day, and for each period its two windows: its days, and as many before them, to the same time of day;
    then the start of each day of the longest one."""
    try:
        last = datetime.fromtimestamp(until, zone)
        last_day = last.date()
        if until == midnight(last_day, zone):
            last_day -= timedelta(days=1)

        def start(days):
            return midnight(last_day - timedelta(days=days - 1), zone)

        windows = {n: ((start(n), until), (start(2 * n), min(_instants(last.replace(tzinfo=None) - timedelta(days=n), zone))))
                   for n in PERIODS}
        days = sorted({start(n) for n in range(1, max(PERIODS) + 1)})  # A date the zone skipped has no start of its own.
        return last_day, windows, days
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"--until needs {2 * max(PERIODS)} days before it that a calendar can hold") from exc


def default_until(events, zone, now):
    """The end of the last day with an event, and never later than the end of today."""
    today = datetime.fromtimestamp(now, zone).date()
    times = [t for e in events for t in ((e.at,) if e.time_kind == "point" else (e.end,)) if t is not None]
    last = min(datetime.fromtimestamp(max(times), zone).date(), today) if times else today
    return midnight(last + timedelta(days=1), zone)


def figures(store, until=None, tz=None, prices=None, labels=None, acknowledgments=None, hide_names=False, now=None, method=Selection.activity, limits=None) -> dict:
    """Everything the page shows, read once and in one snapshot. `limits`: gives those of the card, with the words asked for."""
    zone, now = parse_zone(tz), time.time() if now is None else now
    with store.read_snapshot():
        loaded = _load(store)
        dispositions, matched = match_acknowledgments(acknowledgments, loaded) if acknowledgments is not None else ([], set())
        book = prices if prices is not None else loaded.config.get("prices", {})
        assignment = labels.assign(loaded.events) if labels is not None else None
        until = default_until(loaded.events, zone, now) if until is None else until
        return _Report(loaded, book, zone, tz or "UTC", until, assignment, dispositions, matched,
                       acknowledgments, hide_names, method).data(now, hide_names, limits)
