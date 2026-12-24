"""The words under a status: what is missing, when, and what to do. Read from a result, never stored.

No file path, run identifier or log text is printed; model names are, since reports print them."""
from datetime import datetime
import math
import re

from .model import issue_touches
from .query import SeriesResult, parse_zone

SHOWN = 3
README = '(README, "Acknowledging a source issue")'

# The one table of causes, in the order they are shown:
# group -> (what happened, effect, action, whether an acknowledgment releases it).
# {n} and {files} are counts; "(s)" and "|one|many|" follow the count before them.
CAUSES = {
    "ingest": ("The last ingest did not finish", "figures may be wrong either way", "Run ingest again.", False),
    "unavailable": ("{n} source(s) could not be read at the last ingest", "real use may be higher",
                    "Check that the registered folders and files are there and readable, then ingest again.", False),
    "empty": ("No file of {n} source(s) matched at the last ingest", "real use may be higher",
              "Add the files, or correct or remove the source, then ingest again.", False),
    "zstd": ("{n} compressed rollout(s) |was|were| not read (no zstd)", "real use may be higher",
             "Ingest with Python 3.14, or exclude *.zst.", False),
    "newer_zst": ("{files} file(s) |has|have| a newer compressed form that was not read (no zstd)",
                  "real use may be higher", "Ingest with Python 3.14, or exclude *.zst.", False),
    "bad_zst": ("The compressed form of {files} file(s) could not be read", "real use may be higher",
                "Repair or remove the damaged .zst, then ingest again.", False),
    "retained": ("The saved figures of {files} file(s) that |was|were| not read again cannot be verified",
                 "they may be wrong either way",
                 "Restore the original file(s), or undo the change of configuration, then ingest again.", False),
    "kind": ("{files} file(s) |does|do| not match the kind of source |it is|they are| registered as",
             "real use may be higher", "Correct the kind, roots or pattern of the source, then ingest again.", False),
    "unfinished": ("{files} stream log(s) |has|have| no final usage", "real use may be higher",
                   "If a run was still going, ingest again after it ends; this cannot be acknowledged.", False),
    "conflict": ("{n} record(s) |disagrees|disagree| between copies", "figures may be wrong either way",
                 "This cannot be acknowledged.", False),
    "overlap": ("{n} run(s) |has|have| both a run total and request records, which are both withheld",
                "real use may be higher",
                'If two sources hold them, set "accounting_role": "corroborating" on one, then ingest again.', False),
    "no_time": ("{n} event(s) |has|have| no time and cannot be placed within the dates", "real use may be higher",
                "Run report without --since and --until to include |it|them|.", False),
    "tree": ("The agent tree is inconsistent for {n} agent(s)", "--descendants may include or miss agents",
             "Run without --descendants.", False),
    "reset": ("A token counter went backwards at {n} place(s) in {files} file(s)",
              "use may be missing or counted twice", "This cannot be acknowledged.", False),
    "fork": ("{files} forked session(s) |has|have| no parent log", "copied usage may be counted twice and the parent's use may be missing",
             "If you still have the parent's log, add it to the sources and ingest again.", True),
    "base": ("{files} continued session(s) |has|have| no earlier log", "real use may be higher",
             "If you still have the earlier log, add it to the sources and ingest again.", True),
    "unreadable": ("{n} record(s) in {files} file(s) could not be read",
                   "some use may be missing, dated later or counted under another model", "", True),
    "identity": ("{n} record(s) in {files} file(s) could not be counted for want of an identifier or counter",
                 "some use may be missing or dated later than it happened", "", True),
    "other": ("{n} issue(s) of another kind |was|were| found", "figures may be wrong",
              "See coverage.source_issues with --format json.", False),
}

# Every code a source issue, a conflict or a hierarchy issue can carry.
CODES = {code: group for group, codes in {
    "unavailable": ("source_import_failed", "registered_root_missing", "registered_root_unreadable",
                    "registered_root_unavailable", "membership_unverifiable",
                    "source_omitted_by_discovery", "known_path_stat_failed", "source_disappeared_after_snapshot"),
    "empty": ("no_matching_files",),
    "zstd": ("zstd_unavailable",),
    "newer_zst": ("newer_compressed_form_unread",),
    "bad_zst": ("compressed_form_unreadable",),
    "retained": ("attribution_mismatch", "adapter_version_mismatch", "invalid_receipt", "unreplayable_input",
                 "count_mismatch"),
    "kind": ("not_an_attempt_report", "stream_requires_claude_stream_adapter"),
    "unfinished": ("final_model_usage_missing", "final_result_missing"),
    "conflict": ("identity_conflict", "non_cumulative_usage_conflict", "attribution_conflict"),
    "tree": ("agent_parent_conflict", "hierarchy_cycle"),
    "reset": ("counter_reset_unresolved",),
    "fork": ("fork_parent_missing",),
    "base": ("counter_base_missing",),
    "unreadable": ("invalid_json", "json_record_not_object", "invalid_accounting_record"),
    "identity": ("missing_response_identity", "missing_counter_identity", "router_request_id_missing"),
}.items() for code in codes}


def group_of(code):
    return CODES.get(str(code).split(":", 1)[0], "other")


def phrase(text, n, files=0):
    count, parts = n or files, []
    for part in re.split(r"(\{n\}|\{files\})", text):
        if part in ("{n}", "{files}"):
            count = n if part == "{n}" else files
            part = f"{count:,}"
        else:
            part = re.sub(r"\|(.*?)\|(.*?)\|", lambda m: m[1 if count == 1 else 2], part)
            part = part.replace("(s)", "" if count == 1 else "s")
        parts.append(part)
    return "".join(parts)


def dates(issues, zone_name):
    """The smallest start and the largest end of some issues, open sides said in words; empty
    when both are open."""
    windows = [issue.get("when") or (None, None) for issue in issues]
    zone = parse_zone(zone_name)

    def side(index, pick, outwards):  # To the minute, outwards: the printed window loses no second.
        values = [w[index] for w in windows]
        if None in values:
            return None
        try:
            moment = datetime.fromtimestamp(outwards(pick(values) / 60) * 60, zone)
        except (ValueError, OverflowError, OSError):
            return None  # A date that cannot be printed is an open side: JSON still has it.
        return f"{moment:%b %d} {moment.year:04d} {moment:%H:%M}"

    start, end = side(0, min, math.floor), side(1, max, math.ceil)
    if start is None:
        return f"up to {end} {zone_name}" if end else ""
    if end is None:
        return f"since {start} {zone_name}"
    return f"at {start} {zone_name}" if start == end else f"{start} to {end} {zone_name}"


def causes(coverage, selection, zone_name="UTC", series=None):
    """(what happened and its effect, what to do) for each thing that withholds the totals."""
    since, until = selection["since_utc_epoch"], selection["until_exclusive_utc_epoch"]
    descendants = selection["include_descendants"]
    matched = {d["source_issue_index"] for d in (coverage.get("acknowledgments") or {}).get("dispositions", [])
               if d["disposition"] == "matched"}
    found = {}
    for index, issue in enumerate(coverage["source_issues"]):
        if index not in matched and issue_touches(issue, since, until, descendants):
            found.setdefault(group_of(issue.get("code")), []).append(issue)
    conflicts = found.get("conflict", []) + coverage["conflicts"]
    if conflicts:
        found["conflict"] = conflicts
    # Rows of unavailable_primary_sources that a cause already shows. Those without a path are one each,
    # and so are removed files, which two registrations can hold.
    explained = {i.get("source") or id(i) for g in ("unavailable", "empty", "zstd") for i in found.get(g, [])}
    explained.update(id(i) for i in found.get("retained", []))
    overlaps = coverage["aggregate_detail_overlaps"] if series is None else series.overlapping
    counts = {"ingest": int(coverage["import_state"]["state"] != "complete"),
              "overlap": len({tuple(o[:2]) for o in overlaps}),
              "no_time": coverage["omitted"]["unknown_time"],
              "tree": len({i["agent"] for i in coverage["hierarchy_issues"]}) if descendants else 0,
              "unavailable": max(0, coverage["unavailable_primary_sources"] - len(explained))}
    # No acknowledgment matches an issue of a source that was not read, or whose saved figures do not verify.
    unread = {issue.get("source") for group in ("unavailable", "empty", "retained") for issue in found.get(group, [])}
    groups = [group for group in CAUSES if group in found or counts.get(group)]
    releasable = [CAUSES[g][3] and not any(i.get("source") in unread for i in found[g]) for g in groups]
    result = []
    for group, can in zip(groups, releasable):
        what, effect, action, _ = CAUSES[group]
        issues = found.get(group, [])
        files = len({i.get("source") for i in issues})
        if group == "conflict":
            n = len({i.get("event") for i in issues})
        elif group == "zstd":
            n = sum(i.get("files", 0) for i in issues)
        elif group == "unavailable":
            n = files + counts[group]
        elif group == "empty":
            n = len(issues)
        elif issues:
            n = len({(i.get("source"), i.get("line")) for i in issues})
        else:
            n = counts[group]
        what, action = phrase(what, n, files), phrase(action, n, files)
        when = dates(issues, zone_name) if issues and group != "conflict" else ""
        if when:
            what += f" ({when})"
        if can:
            it, they = ("it", "it") if len(issues) == 1 else ("them", "they")
            release = (f"acknowledge {it} to release the totals {README}." if all(releasable) else
                       f"{they} can be acknowledged {README}, but that alone does not release "
                       f"{'the totals' if series is None else 'every total'}.")
            if action and all(releasable):
                action += f" Or {release}"
            else:
                action = f"{action} {release[0].upper()}{release[1:]}" if action else f"Nothing to fix; {release}"
        elif when and not descendants:
            action = f"{action} Reports of other dates are not affected by {'it' if n == 1 else 'them'}.".lstrip()
        result.append((f"{what}, so {effect}.", action))
    return result or [("The totals are withheld.", "See coverage with --format json.")]


def missing(result, escape=str):
    """What a ready report or series still lacks, one sentence each."""
    coverage = result["coverage"]
    views = result.get("periods") or [result]
    summaries = [view["summary"] for view in views]
    entries = coverage.get("unpriced_models", [])
    unpriced = sum(e["unpriced_events"] for e in entries) or sum(s["unpriced_events"] for s in summaries)
    lines = []
    if unpriced:
        models = list(dict.fromkeys(escape(e["model"]) for e in entries))
        named = ", ".join(models[:SHOWN]) + (f" and {len(models) - SHOWN} more" if len(models) > SHOWN else "")
        lines.append(phrase("{n} event(s) |has|have| no list price", unpriced) + (f" ({named})." if named else "."))
    silent = len({a for s in summaries for a in s["activity"]["agents_or_aggregates_missing_activity"]})
    if silent:
        lines.append(phrase("{n} agent(s) or aggregate(s) |has|have| no activity evidence, so agent-hours are blank.", silent))
    # In a series, the aggregates some period withholds; the range as a whole withholds fewer.
    crossing = (len(result.crossing) if isinstance(result, SeriesResult)
                else coverage["omitted"]["aggregate_crosses_boundary"])
    if crossing:
        lines.append(phrase("{n} aggregate(s) |crosses|cross| a date boundary and |is|are| withheld.", crossing))
    return lines


def explain(result, escape=str):
    """(sentence, action) lines to print under the status of a report or a series; none when it is ready."""
    statuses = [view["status"] for view in result.get("periods") or [result]]
    if "partial" in statuses:
        found = causes(result["coverage"], result["selection"], result.get("tz", "UTC"),
                       result if isinstance(result, SeriesResult) else None)
        more = len(found) - SHOWN
        return found[:SHOWN] + ([(f"and {more} more; --format json lists every issue.", "")] if more > 0 else [])
    if "ready_with_missing_metrics" in statuses:
        return [(line, "") for line in missing(result, escape)]
    return []


def series_status(periods):
    """The worst status among the periods and how many have it, or None when all are ready."""
    for status in ("partial", "ready_with_missing_metrics"):
        n = sum(p["status"] == status for p in periods)
        if n:
            return status, f"{n} of {len(periods)} period{'' if len(periods) == 1 else 's'}"
    return None


def report_pointer(options):
    """For runs, context and categories, which carry no coverage. The database is a path, so no command
    is written back: the options are named."""
    if not options:
        return "To see why, run report."
    return f"To see why, run report with the same {', '.join(options)} option{'' if len(options) == 1 else 's'}."
