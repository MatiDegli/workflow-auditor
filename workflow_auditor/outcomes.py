"""`outcomes`: what each merged change took, in agent-hours and list price. The work is that of `report --group-by change,stage`;
the merges come from `git rev-list` in the folders that --git names, and nothing of them is stored."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import replace
from datetime import datetime, time, timezone
from itertools import chain
from pathlib import Path
from typing import NamedTuple
import argparse
import json
import math
import os
import re
import shutil
import subprocess
import tempfile

from .acknowledgments import Acknowledgments, match_acknowledgments
from .adapters import UNATTRIBUTED, local_path, looked_at, main_repository, repo_key, repo_name
from .labels import Labels
from .model import ORCHESTRATE, UNMARKED, timestamp
from .paid import _day
from .present import (UNKNOWN, acknowledged_count, clean, hours, plus_legend, price_units, prose, short_names, span,
                      status_text, table, tokens, unknown_usage, UNITS)
from .query import Quotes, Selection, _load, _view, excluded, has_times, last_time, marks_of, metrics, parse_zone, select, works
from .quota import put
from .status_words import SHOWN, explain
from .store import Store

STAGES = ("plan", "write", "review", "fix")
# The lines of "In these dates". Where two share an hour, it is in the first of them.
LINES = {"merged": "Changes merged", "merged_other_dates": "Changes merged in other dates",
         "merged_only_planned_or_reviewed": "Merged, only planned or reviewed", "merged_before_its_work": "Merged before its first marked work",
         "no_merge_seen": "Changes with no merge seen", "merges_not_read": "Changes",  # The last, without --git.
         ORCHESTRATE: "Orchestrate, shared by all", UNMARKED: "Unmarked"}
STATUSES = ("ready", "ready_with_missing_metrics", "partial")
INTO = re.compile(r"\sinto\s+(?:(?:the|branch)\s+)*[^\s:]+", re.I)
SERVER = re.compile(r"Merge pull request \S+ in \S+ from (\S+) to [^\s:]+")  # Of Bitbucket Server; what is after `in` is the repository.
OWNED = re.compile(r"Merge (?:pull request \S+ from|remote-tracking branch(?:es)?) ")  # The names after it start with an owner or a remote.
AROUND = "'\"`.,;!()<>{}]“”‘’«»…"


class Merge(NamedTuple):
    at: int
    names: frozenset[str]
    direct: bool  # On the main branch itself, not inside a branch that came with a later merge.


class Repository(NamedTuple):
    folder: str  # As it was typed.
    top: Path  # The folder that holds `.git`.
    into: str
    head: str
    shallow: bool
    merges: list[Merge]


def named(subject: str, into: str) -> frozenset[str]:
    """The words of a merge's subject that can be the branch that it merges."""
    subject = INTO.sub(" ", SERVER.sub(r"Merge '\1'", subject))
    head, _, rest = subject.partition(": ")
    words, after = ([w.strip(AROUND) for w in re.split(r"[\s:~^?*\[\\]+", part)] for part in (head, rest))
    if len(words) == 1:  # As in `merge: feature/login, the form`. The rest tells what was done: there `docs` is no branch, and a second one was not merged.
        words = [w for w in after if "/" in w][:1]
    elif any("/" in w for w in words):  # Then a common word is a branch only in quotes.
        words = [w for w in words if "/" in w] + re.findall(r"['\"`]([^\s'\"`]+)['\"`]", head)
    if OWNED.match(subject):
        words = [w.partition("/")[2] for w in words]
    return frozenset(words) - {"", into, into.partition("/")[2]}


def _environment(top: Path) -> dict[str, str]:
    """That of this process without what could lead git elsewhere, and with nothing written, asked or fetched."""
    return {**{key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}, "LC_ALL": "C",
            "GIT_CEILING_DIRECTORIES": str(top.parent),  # So git reads this `.git` or none.
            "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "none", "GIT_TERMINAL_PROMPT": "0"}


def _commits(lines: Iterable[bytes]) -> Iterator[tuple[list[str], list[str]]]:
    """Hash, date and parents of each commit, and the lines of its message, which cannot hold the byte 0 that begins a commit."""
    header, message = None, []
    for line in chain(lines, [b"\0"]):
        if not line.startswith(b"\0"):
            message.append(line.decode("utf-8", "replace").strip("\r\n"))
            continue
        if header:
            yield header, message
        header, message = line[1:].decode("ascii", "replace").split(), []


def read_repository(folder: str, into: str | None) -> Repository:
    """The merges of a repository, and the commits with a line `Change: X`, reachable from its main branch. `rev-list` runs no
    program that the repository's settings name, as `log` does for signatures."""
    start = Path(os.path.abspath(local_path(folder)))
    try:
        top = next((at for at in (start, *start.parents) if looked_at(at / ".git")), None)
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot reach {folder}: {getattr(exc, 'strerror', None) or exc}") from None
    if top is None:
        raise ValueError(f"No Git repository at {folder}: there is no .git in it or above it")
    if into and re.search(r"[\s~^:?*\[\\]|\.\.|@\{", into):  # To git, `a..b` is a range and `a^` another commit.
        raise ValueError("--into takes the name of a branch")
    for ref in [f"refs/{kind}/{into}" for kind in ("heads", "remotes")] if into else ["refs/heads/main", "refs/heads/master"]:
        merges, head, line = [], None, None
        with tempfile.TemporaryFile() as trouble:
            try:
                git = subprocess.Popen(["git", "--no-pager", "-C", str(top), "rev-list", "--topo-order", "--encoding=UTF-8", "--format=%x00%H %ct %P%n%B", ref, "--"],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=trouble, env=_environment(top))
            except FileNotFoundError:
                raise ValueError("--git needs the program git, which is not installed or not in PATH") from None
            with git:
                for (commit, *rest), message in _commits(git.stdout):
                    head = head or commit
                    direct = commit == (line or commit)  # The first parents from the head are the main branch itself.
                    at, parents = int(rest[0]) if rest and rest[0].isdigit() else -1, rest[1:]
                    line = (parents[0] if parents else "none") if direct else line
                    text = "\n".join(message).strip()
                    names = {found[1] for found in map(re.compile(r"Change:\s*(\S+)\s*").fullmatch, text.split("\n")) if found}
                    if len(parents) > 1:
                        names |= named(" ".join(re.split(r"\n\s*\n", text)[0].split()), ref.split("/", 2)[2])
                    if (names or len(parents) > 1) and 0 <= at < 253402214400:  # A year that a date can hold.
                        merges.append(Merge(at, frozenset(names), direct))
            trouble.seek(0)
            said = trouble.read(4096).decode("utf-8", "replace").strip().partition("\n")[0].removeprefix("fatal: ")
        if not git.returncode and head:
            main = main_repository(top)
            shallow = looked_at((main / ".git" if looked_at(main / ".git") else main) / "shallow")  # The second, of a bare one with worktrees.
            return Repository(folder, top, ref.split("/", 2)[2], head, bool(shallow), merges)
        if not said.startswith("bad revision"):
            raise ValueError(f"Git cannot read {folder}: {clean(said) or f'exit {git.returncode}'}")
    raise ValueError(f"{folder} has no branch {into}" if into else f"{folder} has no branch main or master: name the main one with --into")


def repositories(folders: list[str], into: str | None) -> list[Repository]:
    """Each one once, also when a worktree of it is named too."""
    read = [read_repository(folder, into) for folder in folders]
    return list({repo_key(one.top.resolve()): one for one in read}.values())


def names_of(repository: Repository, config: dict, sources: list[dict]) -> list[str]:
    """How `report` names the work in this repository, the name of its own folder first: what `ingest` would say today of the folder
    and of its main repository, and what it stored of every folder of it, also of deleted worktrees."""
    folders = [f for top in dict.fromkeys((repository.top, repository.top.resolve())) for f in (main_repository(top), top)]
    mains = {repo_key(folder) for folder in folders}
    names = dict.fromkeys(repo_name(str(folder), {}, config, repo_key(folder)) for folder in folders)
    names.update(dict.fromkeys(sorted({pair["result"]["repo"] for source in sources for pair in (source.get("receipt") or {}).get("attribution", ())
                                       if pair["inputs"]["fallback"] in mains})))
    names.pop(UNATTRIBUTED, None)
    return list(names)


class _Dates:
    """What `report` counts in some dates, by repository, change and stage. `names`: the one name of a repository that has several."""

    def __init__(self, loaded, names: dict[str, str], selection: Selection, quotes: Quotes, marks, assignment, acknowledgments):
        crossers: list = []
        selected, omitted, tree = select(loaded.events, selection, assignment, crossers=crossers, rest=loaded.rest)
        dispositions, matched = match_acknowledgments(acknowledgments, loaded) if acknowledgments is not None else ([], set())
        self.view = _view(loaded, replace(selection, group_by=()), quotes, selected, omitted, tree, assignment=assignment, crossers=crossers,
                          acknowledgments=acknowledgments, dispositions=dispositions, matched=matched)
        self.selection, self.quotes, self.boundary = selection, quotes, bool(omitted["aggregate_crosses_boundary"])
        self.trust = self.view["status"] != "partial"
        overlaps = {tuple(x) for x in self.view["coverage"]["aggregate_detail_overlaps"]}
        self.groups: dict[tuple, tuple[list, list]] = defaultdict(lambda: ([], []))
        for n, events in enumerate((selected, crossers)):
            for e in events:
                if (e.provider, e.run, e.model) not in overlaps or n and e.time_kind == "aggregate":
                    mark = marks.of(e)
                    self.groups[names.get(e.repo, e.repo), mark["change"], mark["stage"]][n].append(e)

    def of(self, keys: Iterable[tuple]) -> dict:
        """The metrics of `report` for these groups together."""
        events, crossers = ([e for key in keys for e in self.groups[key][n]] for n in (0, 1))
        return metrics(events, self.selection, self.quotes, self.trust, crossers=crossers, boundary=self.boundary)


def _figures(row: dict) -> dict:
    return {"agent_hours": row["activity"]["agent_hours"], "known_agent_hours": row["activity"]["known_agent_hours"],
            "list_estimates": [{"unit": q["unit"], "known_min": q["known_min"], "known_max": q["known_max"], "complete": q["complete_for_selection"]}
                               for q in row["list_estimates"]],
            "unpriced_events": row["unpriced_events"], "known_tokens": sum(row["known_token_subtotals"][k] for k in ("input_total", "output_total"))}


def _worked(row: dict) -> bool:
    return bool(row["known_agent_hours"] or row["known_tokens"] or row["agent_hours"] is None and row["list_estimates"])


def _utc(moment: float | None) -> str | None:
    return None if moment is None else datetime.fromtimestamp(moment, timezone.utc).isoformat().replace("+00:00", "Z")


def outcomes(store: Store, selection: Selection, gits: list[Repository], tz: str = "UTC", acknowledgments: Acknowledgments | None = None) -> dict:
    """`selection`: dates, repositories and labels."""
    selection = replace(selection, group_by=("repo", "change", "stage"))
    with store.read_snapshot():
        loaded = _load(store, replace(selection, since=None, until=None))
    quotes, marks = Quotes(loaded.config.get("prices", {})), marks_of(loaded, selection)
    assignment = selection.labels.assign(loaded.events) if selection.labels is not None else None
    since, until = (-math.inf if selection.since is None else selection.since), (math.inf if selection.until is None else selection.until)

    notes, read, names = [], [], {}
    owned = [names_of(git, loaded.config, loaded.sources) for git in gits]
    for git, own in zip(gits, owned):
        for name in own:
            names.setdefault(name, own[0])
        read.append({"repo": own[0] if own else None, **({"other_names": own[1:]} if own[1:] else {}), "into": git.into, "head": git.head,
                     "shallow": git.shallow, "merges_read": len(git.merges)})
        if {e.repo for e in loaded.events}.isdisjoint(own):
            notes.append(f"No logged work is of {git.folder}" + (f", whose work is named {_some(list(short_names(own).values()))}" if own else "") +
                         ": its merges are tied to nothing. See the names with report --group-by repo; repo_aliases in sources.json can give a folder another one.")
        if git.shallow:
            notes.append(f"{git.folder} is a shallow clone: some merges cannot be seen.")
    if gits:
        chosen = tuple(name for name in names if not selection.repos or name in selection.repos)
        notes += ["--repo names none of the repositories of --git."] if names and not chosen else []
        selection = replace(selection, repos=chosen or ("",))  # The last names no work.

    work: dict[tuple[str, str], tuple[float, float]] = {}  # Of each change, its first and last moment.
    written, unmarked = set(), False
    for e in loaded.events:
        low, high = (e.at, e.at) if e.time_kind == "point" else (e.start, e.end)
        change, stage = (marks.of(e)[key] for key in ("change", "stage"))
        if excluded(e, selection, set()) or not works(e) or change == ORCHESTRATE:
            continue
        unmarked |= change == UNMARKED
        if change != UNMARKED and low is not None and high is not None:
            if has_times(e):
                low, high = min(low, e.activity_start), max(high, last_time(e))
            pair = names.get(e.repo, e.repo), change
            first, last = work.get(pair, (low, high))
            work[pair] = min(first, low), max(last, high)
            written |= {pair} if stage in ("write", "fix") else set()

    inside = lambda at: since <= at < until
    direct, nested, early, others = defaultdict(set), defaultdict(set), defaultdict(set), 0
    for git, own in zip(gits, owned):
        for merge in git.merges:
            tied = {(names[name], change) for name in own for change in merge.names} & work.keys()
            for pair in tied:
                (early if merge.at < int(work[pair][0]) else direct if merge.direct else nested)[pair].add(merge.at)
            others += not tied and merge.direct and inside(merge.at) and not set(own).isdisjoint(selection.repos)
    merged = {**nested, **direct}  # Into the main branch itself, else into a branch that came with a later merge.
    # The first one, so that a change counts in one period only and later merges do not alter a past one.
    at = {pair: min(times) for pair, times in merged.items()}
    dated = wide = _Dates(loaded, names, selection, quotes, marks, assignment, acknowledgments)
    changes = sorted({key[:2] for key in dated.groups if key[:2] in work} | {pair for some in (merged, early) for pair, times in some.items() if any(map(inside, times))},
                     key=lambda pair: (at.get(pair, math.inf), pair))
    # A row holds the work of any date. Its status is that of the dates with all that work, not of all the history.
    edge = selection.bucket_seconds
    low, high = (min(work[pair][0] for pair in changes), max(work[pair][1] for pair in changes)) if changes else (math.inf, -math.inf)
    if low < since or high >= until:
        wide = _Dates(loaded, names, replace(selection, since=low - edge if low < since else selection.since, until=high + edge if high >= until else selection.until),
                      quotes, marks, assignment, acknowledgments)
    worst = max((wide.view, dated.view), key=lambda view: STATUSES.index(view["status"]))
    dated.trust = wide.trust = worst["status"] != "partial"

    def line_of(key: tuple) -> str:
        if key[1] in (ORCHESTRATE, UNMARKED):
            return key[1]
        if not gits:
            return "merges_not_read"
        if (pair := key[:2]) not in at:
            return "merged_before_its_work" if pair in early else "no_merge_seen"
        return "merged_only_planned_or_reviewed" if pair not in written else "merged" if inside(at[pair]) else "merged_other_dates"

    rows = []
    for repo, change in changes:
        keys = {stage: (repo, change, stage) for stage in STAGES if (repo, change, stage) in wide.groups}
        # The agents with a mark of their own; those below them only take it.
        runs = {stage: len({e.agent or e.run for e in wide.groups[key][0] if works(e) and (e.key in marks.labeled or e.agent in marks.marks)})
                for stage, key in keys.items()}
        every, part = wide.of(keys.values()), dated.of([key for key in dated.groups if key[:2] == (repo, change)])
        times = merged.get((repo, change), ())
        rows.append({"repo": repo, "change": change, "merge": line_of((repo, change)), "merged_at": _utc(at.get((repo, change))),
                     "merged_again_at": _utc(max(times)) if len(times) > 1 else None, "merged_before_its_work_at": _utc(max(early.get((repo, change), ()), default=None)),
                     **_figures(every),
                     "stages": {stage: wide.of([keys[stage]])["activity"]["known_agent_hours"] if stage in keys else None for stage in STAGES},
                     "review_runs": runs.get("review", 0), "fix_runs": runs.get("fix", 0),
                     "known_hours_in_dates": part["activity"]["known_agent_hours"], "has_work_of_other_dates": every["events"] != part["events"]})

    total, by_line = dated.of(dated.groups), {line: [key for key in dated.groups if line_of(key) == line] for line in LINES}
    lines = {line: _figures(dated.of(keys)) for line, keys in by_line.items()}
    if not math.isclose(sum(one["known_agent_hours"] for one in lines.values()), total["activity"]["known_agent_hours"], abs_tol=1e-9):
        keys, before = [], 0  # Labels, or blocks, can put one hour of an agent in two lines.
        for line, one in lines.items():
            keys += by_line[line]
            known = dated.of(keys)["activity"]["known_agent_hours"]
            one["known_agent_hours"], before = known - before, known
            one["agent_hours"] = None if one["agent_hours"] is None else one["known_agent_hours"]
        notes.append("Two lines of these dates share some hours: each hour is in the first of them only.")
    whole = _figures(total)
    done = [row for row in rows if row["merge"] == "merged"]
    own = sum(row["agent_hours"] for row in done) / len(done) if done and all(row["agent_hours"] is not None for row in done) else None
    no_merges = list(LINES)[:5] if not gits else ()
    result = {
        "schema": "workflow_auditor.outcomes.v1", "status": worst["status"], "since_utc": _utc(selection.since), "until_exclusive_utc": _utc(selection.until),
        "tz": tz, "repos": list(filter(None, selection.repos)), "git": read, "changes": rows,
        "period": {"merged": len(done) if gits else None, **{f"{line}_hours": None if line in no_merges else one["agent_hours"] for line, one in lines.items()},
                   "agent_hours": whole["agent_hours"], "events": total["events"], "estimated_hours": total["activity"].get("bucketed_agent_hours", 0),
                   "merges_not_tied": others if gits else None,
                   "lines": {line: None if line in no_merges else {key: value for key, value in one.items() if key != "agent_hours"}  # It is above.
                             for line, one in {**lines, "total": whole}.items()}},
        "per_merged_change": {"own_hours": own, "own_is_lower_bound": None if own is None else unmarked,
                              "all_in_hours": whole["agent_hours"] / len(done) if done and whole["agent_hours"] is not None else None}}
    accepted = acknowledged_count(worst["coverage"])
    # `report` has the coverage that these words send to.
    explained = [" ".join(filter(None, pair)).replace("--format json", "report --format json") for pair in explain(worst)]
    explained += [f"Source issues acknowledged: {accepted}; {unknown_usage(worst['coverage'], worst['selection'])}."] if accepted else []
    return {**result, "explanation": explained, "notes": notes}


def _some(names: list[str]) -> str:
    return ", ".join(names[:SHOWN]) + f" and {len(names) - SHOWN} more" * (len(names) > SHOWN)


def text(result: dict, width: int = 100) -> str:
    rows, period, per = result["changes"], result["period"], result["per_merged_change"]
    lines = {line: one and {**one, "agent_hours": period["agent_hours" if line == "total" else f"{line}_hours"]} for line, one in period["lines"].items()}
    zone, git = parse_zone(result["tz"]), bool(result["git"])
    local = lambda utc: datetime.fromisoformat(utc.replace("Z", "+00:00")).astimezone(zone)
    day = lambda utc: f"{local(utc):%Y-%m-%d}" + (f" {local(utc):%H:%M}" if local(utc).time() != time() else "")
    since, until = result["since_utc"], result["until_exclusive_utc"]
    units = price_units([row for row in (*rows, *lines.values()) if row])
    repos = short_names({row["repo"] for row in rows})
    name = lambda row: f"{repos[row['repo']]}: " * (len(repos) > 1) + row["change"]
    shown = [row for row in rows if row["merge"] == "merged"] if git else rows
    several = len({row["repo"] for row in shown}) > 1
    years = since is None or len({local(since).year} | {local(row[key]).year for row in rows for key in ("merged_at", "merged_again_at", "merged_before_its_work_at") if row[key]}) > 1
    when = lambda utc: f"{local(utc):%b %d{' %Y' * years}}" if utc else UNKNOWN

    def amounts(row: dict) -> list[str]:
        listed = {q["unit"]: q for q in row["list_estimates"]}
        if not listed and row["unpriced_events"]:
            return [f"{tokens(row['known_tokens'])} tokens"] + [UNKNOWN] * (len(units) - 1)
        return [span(q["known_min"], q["known_max"]) + "+" * (not q["complete"]) if (q := listed.get(unit)) else UNKNOWN for unit in units or [None]]

    known = lambda row: hours(row["known_agent_hours"]) + "+" * (row["agent_hours"] is None)
    dates = " ".join(filter(None, (since and f"from {day(since)}", until and f"until {day(until)}, not included"))) or "all dates"
    out: list[str] = [f"{'Changes merged' if git else 'Changes with work'}, {dates} ({result['tz']})"]
    if result["status"] != "ready":
        out.append(f"Status: {status_text(result['status'])}")
    say = lambda words: prose(out, words, width, False, True)
    if git and result["repos"]:
        say(f"Only work of {_some(list(short_names(result['repos']).values()))}; other work: report --group-by repo")
    for words in result["explanation"]:
        say(words)
    prices, money = ["List " + UNITS.get(unit, clean(unit)) for unit in units] or ["List price"], ["money"] * max(1, len(units))
    if shown:
        kinds = ["name"] * several + ["name", "text"] + ["number"] * 5 + money + ["number"] * 2
        head = ["Repository"] * several + ["Change", "Merged", "Agent-h", *(stage.title() for stage in STAGES), *prices, "Reviews", "Fixes"]
        cells = [[repos[row["repo"]]] * several + [row["change"], when(row["merged_at"]), known(row),
                  *(hours(row["stages"][stage]) for stage in STAGES), *amounts(row), str(row["review_runs"]), str(row["fix_runs"])] for row in shown]
        out += ["", *table(head, cells, [kind in ("number", "money") for kind in kinds], width, kinds=kinds)]

    def about(line: str) -> tuple[str, str]:
        """The words before and after the figures of a line of the dates."""
        if line in (ORCHESTRATE, UNMARKED):
            part, all_hours = lines[line]["known_agent_hours"], lines["total"]["known_agent_hours"]
            return LINES[line], (f"{part / (all_hours or 1):.0%} of the hours: " * bool(all_hours) + "not tied to any change") * (line == UNMARKED)
        own = [row for row in rows if row["merge"] == line]
        written = [row for row in own if line not in ("no_merge_seen", "merges_not_read") or row["stages"]["write"] is not None or row["stages"]["fix"] is not None]
        rest = [name(row) for row in own if row not in written]
        notes = [_some([name(row) for row in written])] * bool(written and line != "merged" and git)
        return f"{LINES[line]} ({len(written)})", "; ".join(notes + [f"only planned or reviewed: {_some(rest)}"] * bool(rest))

    block = []
    for line in LINES:
        if lines[line] and (_worked(lines[line]) or line == "merged" or any(row["merge"] == line for row in rows)):
            words, after = about(line)
            block.append([words, known(lines[line]), *amounts(lines[line]), after])
    block.append(["Total", known(lines["total"]), *amounts(lines["total"]), ""])
    kinds = ["text", "number", *money, "text"]
    out += ["", *table(["In these dates", "Agent-h", *prices, ""], block, [kind in ("number", "money") for kind in kinds], width, kinds=kinds), ""]

    if not git:
        say("No merges were read. Add --git FOLDER, the folder of the repository, to see what was merged and the hours for each merged change.")
    elif not shown:
        say("No merged change is counted in these dates, so no hours for each merged change are given.")
    else:
        why = "" if not per["own_is_lower_bound"] else f" (at least: some work{'' if _worked(lines[UNMARKED]) else ' of other dates'} is unmarked)"
        own, everything = ("not given, some hours are not known" if per[key] is None else f"{hours(per[key])} h" for key in ("own_hours", "all_in_hours"))
        say("Per merged change: not given, the totals are withheld." if result["status"] == "partial" else
            f"Per merged change: {own} of its own agents{why}; {everything} with everything in these dates divided by {len(shown)}.")
    apart = sum(row["known_agent_hours"] - row["known_hours_in_dates"] for row in shown)
    if any(row["has_work_of_other_dates"] for row in shown) or hours(apart) != hours(0):
        say(f"Each row holds all the work of its change, of any date. Of that work, {hours(apart)} h are not in these dates.")
    if again := [f"{name(row)} (first {when(row['merged_at'])}, last {when(row['merged_again_at'])})" for row in rows if row["merged_again_at"]]:
        say(f"Merged more than once: {_some(again)}. All the work of a change is in the row of its first merge.")
    if before := [f"{name(row)} ({when(row['merged_before_its_work_at'])})" for row in rows if row["merged_before_its_work_at"]]:
        say(f"Merged before its first marked work, so not tied to it: {_some(before)}.")
    more = period["merges_not_tied"]
    if more:
        say(f"{more} other merge{'s' * (more != 1)} in these dates {'is' if more == 1 else 'are'} tied to no work counted here.")
    if period["estimated_hours"]:
        say(f"{hours(period['estimated_hours'])} h in these dates are estimated from blocks of 10 minutes: that work has no recorded times.")
    for words in result["notes"]:
        say(words)
    if any("+" in "".join([known(row), *amounts(row)]) for row in (*shown, *filter(None, lines.values()))):
        say(plus_legend(units))
    say("List prices are estimates, not what you paid. Every figure: --format json")
    return "\n".join(line.rstrip() for line in out) + "\n"


def options(command: argparse.ArgumentParser, db_help: str) -> None:
    command.add_argument("--git", action="append", metavar="FOLDER", help="Read the merges of this repository; repeat it for more. Without it nothing tells what was merged")
    command.add_argument("--into", metavar="BRANCH", help="The branch that changes are merged into (default: main, else master)")
    command.add_argument("--since", help="First day, such as 2026-12-01, or an inclusive ISO timestamp with its UTC offset (default: all dates)")
    command.add_argument("--until", help="First day after the dates, or an exclusive ISO timestamp with its UTC offset")
    command.add_argument("--tz", default="UTC", help="Zone of the days: IANA name or fixed offset; write a negative offset attached: --tz=-03:00")
    command.add_argument("--repo", action="append", help="Only the work of this repository, as report names it; repeat it for more")
    command.add_argument("--labels", type=Path, help="Per-user task labels file; a label whose name is a mark marks its work")
    command.add_argument("--acknowledgments", type=Path, help="Explicit source-issue acknowledgments file, as for report")
    command.add_argument("--db", type=Path, help=db_help)
    command.add_argument("--format", choices=("text", "json"), default="text")


def run(args: argparse.Namespace, store: Store, labels: Labels | None, acknowledgments: Acknowledgments | None) -> dict:
    zone = parse_zone(args.tz)

    def instant(value: str | None) -> float | None:
        day = _day(value)
        return datetime.combine(day, time(), zone).timestamp() if day else timestamp(value)

    if args.into and not args.git:
        raise ValueError("--into goes with --git")
    selection = Selection(instant(args.since), instant(args.until), tuple(args.repo or ()), labels=labels)
    result = outcomes(store, selection, repositories(args.git or [], args.into), args.tz or "UTC", acknowledgments)
    put(json.dumps(result, indent=2) + "\n" if args.format == "json" else text(result, shutil.get_terminal_size(fallback=(100, 24)).columns))
    return result
