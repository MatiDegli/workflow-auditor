from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from functools import partial
from pathlib import Path
import argparse
import gc
import json
import os
import re
import shutil
import sqlite3
import sys
import time

from .adapters import UNATTRIBUTED, ingest, local_path, path_key, validate_config
from . import __url__, __version__, folder, outcomes, paid, progress, quota, quota_notes, quota_past
from .acknowledgments import Acknowledgments, parse_acknowledgments
from .labels import read_labels
from .model import UNMARKED, timestamp
from .overview import may_hold_logs, missing_line, not_read, not_registered, one_at_a_time, say, started_as, week
from .present import (acknowledged_count, clean, folder_words, period_rows, recorded_words, revalued_words, text_compare,
                      text_report, text_series, unknown_usage, zstd_note)
from .status_words import explain, report_pointer, series_status
from .query import UNPRICED_REASONS, Selection, category_breakdown, compare_periods, context_sizes, report, run_ranking, series
from .store import Store
from .visual import figures
from .visual_page import check_output, document, write

UNPRICED_WORDS = {"model_not_in_price_book": "not in the price book", "missing_counter": "missing counter",
                  "speed_geo_mismatch": "speed or geo mismatch", "no_matching_tier": "no matching tier"}
DB_HELP = "Default: history.sqlite of the tool's folder, ~/.tokens-and-hours"
# What a command reports as one JSON line with exit 2.
FAILURES = (ValueError, OSError, TypeError, KeyError, sqlite3.OperationalError)


def load(path: Path) -> dict:
    result = json.loads(path.read_text())
    if not isinstance(result, dict):
        raise ValueError("JSON document must be an object")
    return result


def selection(args: argparse.Namespace) -> Selection:
    groups = ("run",) if args.command == "runs" else () if args.command in ("context", "categories") or args.command == "series" and args.group_by == "" else tuple(args.group_by.split(","))
    labels = read_labels(args.labels) if getattr(args, "labels", None) else None
    return Selection(timestamp(args.since), timestamp(args.until), tuple(args.repo or []), tuple(args.provider or []),
                     tuple(args.role or []), tuple(args.agent or []), tuple(args.model or []), args.descendants,
                     groups, args.activity, args.bucket_seconds, labels, getattr(args, "label", None))


def acknowledgment_text(value) -> str:
    text = str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    for char in "\\|`*_[]{}()#+-!.~$":
        text = text.replace(char, "\\" + char)
    return text.replace("\r", "&#13;").replace("\n", "&#10;")


def markdown(result: dict, options: tuple[str, ...] = ("--db",), explained: bool = True) -> str:
    def display(value):
        return "unknown" if value is None else f"{Decimal(str(value)):.6f}"

    def cell(value):
        # Run, repo and model values come from logs: a pipe or a line break must not leave the cell.
        return str(value).replace("\\", "\\\\").replace("|", "\\|").replace("\r", "&#13;").replace("\n", "&#10;")

    def amount(low, high):
        if low is not None and high is not None and Decimal(str(low)) == Decimal(str(high)):
            return display(low)
        return f"{display(low)}–{display(high)}"  # A null share shows as unknown.

    def costs(row, hourly=False):
        lo, hi = ("per_agent_hour_min", "per_agent_hour_max") if hourly else ("known_min", "known_max")
        zero = "no events" if not row["events"] else "0 (zero usage)" if row["zero_usage_events"] and not row["unpriced_events"] else "unpriced"
        return "; ".join(f"{q['unit']} {display(q[lo])}–{display(q[hi])}" for q in row['list_estimates']) or zero

    def status_bullets():
        # Model names come from the logs, so they are escaped; the other words are ours.
        return [f"- {sentence} {action}".rstrip() for sentence, action in explain(result, acknowledgment_text)]

    def recorded(summaries, rows=()):
        words = recorded_words(summaries, rows, display)
        return ["", *(f"- {line}" for line in words)] if words else []

    pointer = report_pointer(options) if result.get("status") == "partial" else ""

    boundary_note = "- Crossing aggregates are withheld from tokens and prices, never prorated; agent-hours stay blank unless they carry their own activity evidence."
    acknowledgment = result.get("coverage", {}).get("acknowledgments")
    acknowledged = acknowledged_count(result.get("coverage", {}))
    accepted = f"Source issues acknowledged: {acknowledged}; {unknown_usage(result.get('coverage', {}), result.get('selection'))}."
    qualification = accepted + " Released totals use unchanged recorded amounts."

    def disclosure():
        if acknowledgment is None:
            return []
        lines = ["", "## Source issue acknowledgments", "",
                 f"File SHA-256: {acknowledgment['file_sha256']}.",
                 "; ".join(f"{state}: {count}" for state, count in acknowledgment["entries"].items()) + "."]
        if not acknowledgment["entries"]["matched"]:
            lines.append("No acknowledgment applied.")
        elif not acknowledged:
            lines.append("No acknowledged source issue is inside the dates.")
        keys = ("registration", "path", "sha256", "code", "line", "disposition", "explanation",
                "stored_registration", "stored_sha256")
        lines += ["", "| " + " | ".join(keys) + " |", "| " + " | ".join("---" for _ in keys) + " |"]
        for entry in acknowledgment["dispositions"]:
            lines.append("| " + " | ".join(acknowledgment_text(entry.get(key, "")) for key in keys) + " |")
        return lines

    def history(coverage):
        lines = []
        if zstd_note(coverage):
            lines.append(f"- {zstd_note(coverage)}.")
        rotation = coverage.get("rotated_sources", {})
        if rotation.get("files"):
            lines.append(f"- Retained rotation: {rotation['files']} files ({rotation['primary_files']} primary); {rotation['observations']} stored observations before deduplication.")
        if any(rotation.get(k) for k in ("attribution_mismatches", "adapter_version_mismatches", "unverified_receipts")):
            lines.append(f"- Retained provenance problems: {rotation['attribution_mismatches']} attribution mismatches; {rotation['adapter_version_mismatches']} adapter-version mismatches; {rotation['unverified_receipts']} unverified receipts.")
        excluded = coverage.get("retained_history_excluded", [])
        if excluded:
            lines.append(f"- Membership exclusions: {len(excluded)} captured files; {sum(s['observations'] for s in excluded)} stored observations excluded from active totals.")
        copies, continued = coverage.get("copied_codex_history"), coverage.get("continued_codex_sessions")
        if copies:
            lines.append(f"- Copied Codex history, not counted (whole database): {copies['files']} files; {copies['events']} events; {copies['input_tokens']} input tokens.")
        if continued:
            lines.append(f"- Continued Codex sessions, counted from their first request (whole database): {continued['files']} files.")
        inactive = coverage.get("inactive_registrations", [])
        if inactive:
            lines.append(f"- Inactive registrations: {len(inactive)}; {sum(s['captured_files'] for s in inactive)} captured files; {sum(s['observations'] for s in inactive)} stored observations excluded from active totals.")
        return lines

    def unpriced_models(coverage):
        entries = coverage.get("unpriced_models", [])
        if not entries:
            return []
        names = []
        for entry in entries:
            reason = max(UNPRICED_REASONS, key=lambda r: entry["reasons"].get(r, 0))  # A tie keeps the listed order.
            names.append(f"{entry['model']} ({entry['provider']}, {entry['unpriced_events']} "
                         f"{'event' if entry['unpriced_events'] == 1 else 'events'}, {UNPRICED_WORDS[reason]})")
        # Model and provider names come from the logs: a pipe or a line break in one must not break out of the bullet.
        return ["- Models with unpriced events: " + cell("; ".join(names)) + "."]

    if result.get("schema") == "workflow_auditor.runs.v1":
        lines = ["# Runs ranked by list estimate", "", f"Status: {result['status']}. Registered sources only; estimates are not billing.", "",
                 f"UTC window: [{result['selection']['since_utc']}, {result['selection']['until_exclusive_utc']}). Unbounded endpoints are null.", ""]
        if pointer:
            lines[3:3] = ["", pointer]
        for ranking in result["rankings"]:
            tenth, pct = ranking["costliest_tenth"], ranking["percentiles"]
            lines += [f"## {cell(ranking['unit'])}", "",
                      f"Ranked runs: {ranking['ranked_runs']}; runs with unpriced events: {ranking['runs_with_unpriced_events']}; "
                      f"total: {amount(ranking['total']['known_min'], ranking['total']['known_max'])}; "
                      + "; ".join(f"{name}: {amount(pct[name]['known_min'], pct[name]['known_max'])}" for name in ("p50", "p90", "p99"))
                      + f"; costliest tenth: {tenth['runs']} {'run' if tenth['runs'] == 1 else 'runs'}, share "
                      + ("unknown" if tenth["share_min"] is None and tenth["share_max"] is None
                         else amount(tenth["share_min"], tenth["share_max"]))
                      + ("; complete: yes." if ranking["complete"] else "; complete: no (known amounts only: lower bounds)."), "",
                      "| Rank | Run | Repos | Models | Events | Agent-hours | List estimate |",
                      "| ---: | --- | --- | --- | ---: | ---: | --- |"]
            for row in ranking["top"]:
                lines.append(f"| {row['rank']} | {cell(row['run'])} | {cell(', '.join(row['repos']))} | {cell(', '.join(row['models']))} | "
                             f"{row['events']} | {display(row['agent_hours'])} | {amount(row['known_min'], row['known_max'])} |")
            lines.append("")
        if not result["rankings"]:
            lines += ["No priced run in this selection.", ""]
        return "\n".join(lines + [result["interpretation"], *recorded([result])]) + "\n"
    if result.get("schema") == "workflow_auditor.context.v1":
        def count(n, thing):
            return f"{n} {thing}{'' if n == 1 else 's'}"

        left = result["excluded"]
        lines = ["# Context size per request", "",
                 f"Threshold: {result['threshold']} tokens; requests: {result['requests']}; above the threshold: "
                 f"{sum(g['above_threshold']['requests'] for g in result['groups'])}; excluded: "
                 f"{count(left['aggregate_events'], 'aggregate event')}, "
                 f"{count(left['unknown_input_events'], 'event')} of unknown input size, "
                 f"{count(left['aggregate_detail_overlap_events'], 'event')} of runs listed in aggregate_detail_overlaps; "
                 f"unpriced events: {result['unpriced_events']}.", ""]
        if pointer:
            lines[2:2] = [f"Status: partial. {pointer}", ""]
        for t in result["totals"]:
            lines.append(f"- {cell(t['unit'])}: total {amount(t['total']['known_min'], t['total']['known_max'])}; "
                         f"above the threshold: {amount(t['above']['known_min'], t['above']['known_max'])}; share "
                         + ("unknown" if t["share_min"] is None and t["share_max"] is None else amount(t["share_min"], t["share_max"]))
                         + ("; complete: yes." if t["complete"] else "; complete: no (known amounts only: lower bounds)."))
        if result["totals"]:
            lines.append("")
        if not result["requests"]:
            lines.append("No request with a known input size in this selection.")
        else:
            lines += ["| Provider | Model | Basis | Requests | p50 | p90 | p99 | Max | Above | Share above |",
                      "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
            for g in result["groups"]:
                p = g["percentiles"]
                lines.append(f"| {cell(g['provider'])} | {cell(g['model'])} | {cell(g['size_basis'])} | {g['requests']} | {p['p50']} | {p['p90']} | {p['p99']} | "
                             f"{g['max']} | {g['above_threshold']['requests']} | {display(g['above_threshold']['share_of_requests'])} |")
        return "\n".join(lines) + "\n"
    if result.get("schema") == "workflow_auditor.categories.v1":
        names = {"fresh_input": "Fresh input", "cache_read": "Cache read", "cache_write": "Cache write", "output": "Output"}

        def same(low, high):
            return Decimal(low) == Decimal(high)

        def reading(low, high):
            return display(low) if same(low, high) else f"{display(low)} at min, {display(high)} at max"

        def share(value):
            return "-" if value is None else display(value)

        ranged = any(not same(t["total"]["known_min"], t["total"]["known_max"]) for t in result["totals"]) or any(
            not same(q["categories"][n]["at_min"], q["categories"][n]["at_max"])
            for g in result["groups"] for q in g["estimates"] for n in names)
        lines = ["# List estimate by token category", "",
                 f"Status: {result['status']}; unpriced events: {result['unpriced_events']}"
                 + ("; complete: yes." if result["complete"] else "; complete: no (known amounts only).")]
        if ranged:
            lines += ["", "Two readings, not a range: the first amount is the split in the cheapest reading of each event and the "
                      "second in the dearest; a share is taken within its own reading, so it is not a bound."]
        if pointer:
            lines += ["", pointer]
        for t in result["totals"]:
            c = t["categories"]
            lines += ["", f"## {cell(t['unit'])}", ""]
            total = t["total"]
            tokens = sum(v["tokens"] for v in c.values())
            if same(total["known_min"], total["known_max"]):
                lines += ["| Category | Tokens | List estimate | Share |", "| --- | ---: | --- | --- |"]
                for name in names:
                    lines.append(f"| {names[name]} | {c[name]['tokens']} | {amount(c[name]['at_min'], c[name]['at_max'])} | {share(c[name]['share_at_min'])} |")
                lines.append(f"| Total | {tokens} | {display(total['known_min'])} | - |")
            else:
                lines += ["| Category | Tokens | At minimum | Share | At maximum | Share |", "| --- | ---: | --- | --- | --- | --- |"]
                for name in names:
                    lines.append(f"| {names[name]} | {c[name]['tokens']} | {display(c[name]['at_min'])} | {share(c[name]['share_at_min'])} | "
                                 f"{display(c[name]['at_max'])} | {share(c[name]['share_at_max'])} |")
                lines.append(f"| Total | {tokens} | {display(total['known_min'])} | - | {display(total['known_max'])} | - |")
        if not result["totals"]:
            lines += ["", "No priced event in this selection."]
        else:
            lines += ["", "| Provider | Model | Unit | Fresh input | Cache read | Cache write | Output | Total |",
                      "| --- | --- | --- | --- | --- | --- | --- | --- |"]
            for g in result["groups"]:
                for q in g["estimates"]:
                    lines.append(f"| {cell(g['provider'])} | {cell(g['model'])} | {cell(q['unit'])} | "
                                 + " | ".join(reading(q["categories"][n]["at_min"], q["categories"][n]["at_max"]) for n in names)
                                 + f" | {reading(q['known_min'], q['known_max'])} |")
        return "\n".join(lines) + "\n"
    if result.get("schema") == "workflow_auditor.compare.v1":
        before, after = (markdown(result[side], explained=False) for side in ("before", "after"))
        warning = result["activity_warning"] + "\n\n" if result.get("activity_warning") else ""
        return "# Period comparison\n\n" + warning + "## Before\n\n" + before + "\n## After\n\n" + after + "\n" + result["interpretation"] + "\n"
    if result.get("schema") == "workflow_auditor.series.v1":
        grouped = bool(result["periods"]) and "groups" in result["periods"][0]
        head = (["Group"] if grouped else []) + ["Local start", "Status", "Events", "Agent-hours",
                                                "Input tokens", "Output tokens", "List estimate"]
        lines = ["# Workflow accounting by period", "",
                 f"Zone: {result['tz']}; every {result['every']}. Registered sources only; estimates are not billing.", "",
                 f"UTC range: [{result['since_utc']}, {result['until_exclusive_utc']}). Each period is the report over that window; edge periods are clipped to the range.", "",
                 "| " + " | ".join(head) + " |",
                 "| " + " | ".join("---:" if column in ("Events", "Agent-hours", "Input tokens", "Output tokens") else "---"
                                   for column in head) + " |"]
        for period in result["periods"]:
            # Group entries carry their metrics inline; a period with no group keeps one row, with
            # an empty group column, so its status still shows.
            for row in (period["groups"] or [None]) if grouped else [None]:
                summary = row if row is not None else period["summary"]
                cells = ([cell(", ".join(f"{k}={v}" for k, v in row["group"].items())) if row is not None else ""]
                         if grouped else []) + [
                    period["start_local"] + ("*" if period["clipped"] else ""),
                    period["status"] + (" (source issues acknowledged)" if acknowledged_count(period) else ""), str(summary["events"]),
                    display(summary["activity"]["agent_hours"]), str(summary["tokens"]["input_total"]),
                    str(summary["tokens"]["output_total"]), costs(summary)]
                lines.append("| " + " | ".join(cells) + " |")
        worst = series_status(result["periods"])
        outside = result["coverage"].get("source_issues_outside_selection", 0)
        if outside:
            lines[4:4] = [f"Source issues outside the dates: {outside}.", ""]
        if worst:
            lines[4:4] = [f"Status: {worst[0]}, in {worst[1]}.", "", *status_bullets(), ""]
        lines += recorded([p["summary"] for p in result["periods"]], period_rows(result["periods"]))
        lines += ["", result["activity_warning"]] if result.get("activity_warning") else []
        lines += ["", "`*` marks a period clipped to the range.",
                  "For field-level coverage and provenance, use the JSON series report."]
        if acknowledged:
            # The warning sits beside the table only when some period actually releases totals.
            sentence = qualification if any(p["status"] != "partial" and acknowledged_count(p) for p in result["periods"]) else accepted
            lines.insert(next(i for i, line in enumerate(lines) if line.startswith("| ")), sentence + "\n")
        if result["coverage"]["omitted"]["aggregate_crosses_boundary"] or any(p["omitted"]["aggregate_crosses_boundary"] for p in result["periods"]):
            lines.append(boundary_note)
        lines += history(result["coverage"])
        lines += disclosure()
        return "\n".join(lines) + "\n"
    if "summary" not in result:
        return "```json\n" + json.dumps(result, indent=2) + "\n```\n"
    summary = result["summary"]
    hours = summary["activity"]
    outside = result["coverage"].get("source_issues_outside_selection", 0)
    outside = f" ({outside} outside the dates)" if outside else ""
    lines = ["# Workflow accounting", "", f"Status: {result['status']}. Registered sources only; estimates are not billing.", "",
             f"UTC window: [{result['selection']['since_utc']}, {result['selection']['until_exclusive_utc']}). Unbounded endpoints are null.", "",
             f"Activity method: {hours['method']}. Parallel agents add to agent-hours.",
             f"Agent-hours: {display(hours['agent_hours'])}; known subtotal: {hours['known_agent_hours']:.6f}.",
             f"Project activity hours: {display(hours['project_active_hours'])}; parallelism: {display(hours['parallelism'])}.",
             *recorded([summary], result["groups"]), "",
             "| Group | Events | Agent-hours | Input tokens | Output tokens | List estimate | List estimate / agent-hour |",
             "| --- | ---: | ---: | ---: | ---: | --- | --- |"]
    if acknowledged:
        lines[2] += " " + (accepted if result["status"] == "partial" else qualification)
    bullets = status_bullets() if explained else []
    if bullets:
        lines[3:3] = ["", *bullets]
    for row in result["groups"]:
        label = cell(", ".join(f"{k}={v}" for k, v in row["group"].items()))
        lines.append(f"| {label} | {row['events']} | {display(row['activity']['agent_hours'])} | {row['tokens']['input_total']} | {row['tokens']['output_total']} | {costs(row)} | {costs(row, True)} |")
    lines += ["", "List estimates:", ""]
    for estimate in summary["list_estimates"]:
        lines.append(f"- {estimate['unit']}: {display(estimate['known_min'])}–{display(estimate['known_max'])}; per agent-hour: {display(estimate['per_agent_hour_min'])}–{display(estimate['per_agent_hour_max'])}.")
    if not summary["list_estimates"]:
        lines.append(f"- {costs(summary)}.")
    lines += [f"- Unpriced events: {summary['unpriced_events']}; zero-usage events priced at 0: {summary['zero_usage_events']}.",
              *unpriced_models(result["coverage"]),
              f"- Aggregates/agents without activity evidence: {len(hours['agents_or_aggregates_missing_activity'])}.",
              f"- Omitted by time/boundary/filter: {json.dumps(result['coverage']['omitted'])}.",
              f"- Unavailable primary sources: {result['coverage']['unavailable_primary_sources']}; source issues: {len(result['coverage']['source_issues'])}{outside}; conflicts: {len(result['coverage']['conflicts'])}; copied responses reattributed: {result['coverage']['copied_responses_reattributed']}.",
              f"- Copies that disagree on speed or geo, unpriced: {len(result['coverage']['speed_geo_mismatches'])}.",
              f"- Group activity totals additive for this selection: {result['group_activity_totals_are_additive']}. Use the global summary when false."]
    lines += [f"- {line}" for line in folder_words(result["coverage"], acknowledgment_text)]
    labels = result["coverage"].get("labels")
    if labels is not None:
        lines.append(f"- Labels: {labels['unlabeled_events']} unlabeled "
                     f"{'event' if labels['unlabeled_events'] == 1 else 'events'}; "
                     f"{labels['overlapping_events']} matched more than one label.")
    if result["coverage"]["omitted"]["aggregate_crosses_boundary"]:
        lines.append(boundary_note)
    lines += history(result["coverage"])
    lines += ["", "For field-level coverage and provenance, use the JSON report."]
    lines += disclosure()
    return "\n".join(lines) + "\n"


def given_options(args: argparse.Namespace) -> tuple[str, ...]:
    """The options of this run that report takes too, by name only: their values can be paths or identifiers. Of the methods, only
    `buckets` is written out: it was the default, so its name alone could be taken for the new one."""
    given = [name for name in ("since", "until", "repo", "provider", "role", "agent", "model", "descendants", "prices")
             if getattr(args, name, None)]
    given += {"buckets": ["activity buckets"], "observed": ["activity"]}.get(getattr(args, "activity", None), [])
    given += ["bucket_seconds"] if getattr(args, "bucket_seconds", 600) != 600 else []
    return (*(["--db"] if args.db else []), *("--" + name.replace("_", "-") for name in given))


PRICE_BOOK_NAME = re.compile(r"prices-[0-9]{8}\.json")
PRICES = Path(__file__).resolve().parent / "prices"  # package data: an installed copy has them too


def price_book_in_force(root: Path | None = None) -> Path:
    """The price book `PRICE_BOOK` names, in the package's `prices` folder (`root` is a test seam).

    The pointer is input: at most 256 bytes of a regular file that is not a symlink, read without newline
    translation. Its single line, ended by LF or by the CRLF a Windows checkout may write, is matched in full
    against the name pattern before any book is opened."""
    root = PRICES if root is None else root
    pointer = root / "PRICE_BOOK"
    data = b""
    try:
        if pointer.is_file() and not pointer.is_symlink():
            with open(pointer, "rb") as handle:
                data = handle.read(256)
    except OSError:
        data = b""
    try:
        name = data[:-2 if data.endswith(b"\r\n") else -1].decode("ascii") if data.endswith(b"\n") else ""
    except UnicodeDecodeError:
        name = ""
    if not PRICE_BOOK_NAME.fullmatch(name):
        raise ValueError(f"PRICE_BOOK in {root} is missing, is not a regular file, or is not one line "
                         "naming a book (prices-YYYYMMDD.json)")
    book = root / name
    if book.is_symlink() or not book.is_file():
        raise ValueError(f"PRICE_BOOK in {root} names {name}, which is missing or is not a regular file")
    return book


def resolve_price_book(value: str, path: Path) -> Path:
    """The file meant by the configuration's `price_book` or by `--prices`: `value` as written, `path`
    where that value leads as a path. `in-force`, then the bare name of a shipped book when no file is
    there, then the path."""
    if value == "in-force":
        return price_book_in_force()
    try:
        path.lstat()  # a dead symlink is there too: the person named it
        return path
    except FileNotFoundError:
        pass
    except OSError:
        return path  # left to fail when read, with its own reason
    shipped = PRICES / path.name
    if not (PRICE_BOOK_NAME.fullmatch(path.name) and shipped.is_file() and not shipped.is_symlink()):
        return path
    if value == path.name:
        return shipped
    raise ValueError(f'No price book at {value}: write "in-force" or "{path.name}", without a folder, '
                     "to use the one shipped with this tool")


def usual_folders() -> list[tuple[str, str, str]]:
    """Kind, default folder and folder in force of the clients whose logs have a usual place."""
    found = []
    for name, env, leaf in (("claude", "CLAUDE_CONFIG_DIR", "projects"), ("codex", "CODEX_HOME", "sessions")):
        default = f"~/.{name}/{leaf}"
        home = os.environ.get(env, "")
        root = str(Path(home) / leaf) if home else default
        if home and not root.startswith("~") and not os.path.isabs(root):
            root = os.path.abspath(root)
        found.append((name, default, root))
    return found


def initial_config(keep=None) -> tuple[dict, list[str], list[str]]:
    """Sources for the usual folders, the configuration and what was not found. `keep(kind, root)`, when
    given, says which of the folders there are to register."""
    defaults, sources, registered, not_found, empty = [], [], [], [], []
    for name, default, root in usual_folders():
        defaults.append({"name": name, "kind": name, "roots": [default]})
        try:
            found = local_path(root).is_dir()
        except OSError:
            # An unreadable parent makes is_dir raise; the folder counts as absent, not fatal.
            found = False
        if found and keep is not None and not keep(name, root):
            empty.append(root)
        elif found:
            registered.append(root)
            sources.append({"name": name, "kind": name, "roots": [root]})
        else:
            not_found.append(root)
    notes = (f"Found: {', '.join(registered) or 'no usual folder'}. "
             f"Not found: {', '.join(not_found) or 'none'}. "
             f"{'With no log yet, not registered: ' + ', '.join(empty) + '. ' if empty else ''}"
             f"{'The default folders are registered anyway. ' if not registered else ''}"
             "Add explicit Windows roots and GLM report/router sources. Unclassified roles stay unknown.")
    config = {"sources": sources or defaults, "repo_aliases": {}, "agent_roles": {}, "type_roles": {},
              "price_book": "in-force",
              "notes": notes}
    return config, registered, not_found


def write_new(path: Path, text: str) -> None:
    """Write a file that must not be there: a file or a symlink of that name is neither replaced nor followed."""
    data, made = text.encode("utf-8"), False
    try:
        with open(path, "xb") as handle:
            made = True
            handle.write(data)
    except FileExistsError:
        raise ValueError(f"Configuration already exists: {path}") from None
    except OSError as exc:
        if made:  # Half a configuration would stop the next init-config and break ingest.
            path.unlink(missing_ok=True)
        raise ValueError(f"Cannot write {path}: {exc.strerror}") from None


def default_database() -> Path:
    first = "ingest" if os.path.lexists(folder.sources_file()) else "init-config, then ingest,"
    return folder.present(folder.database(), "database", first)


def name_database(path: Path | None) -> None:
    """Say on stderr which database was read, when --db did not say it."""
    if path and sys.stderr:  # None when it is closed, and print would then use stdout.
        print(f"Database: {path}", file=sys.stderr)


def counted_as(store: Store, repos: tuple[str, ...]) -> str | None:
    """For a --repo that gave no events: the repository that has the work of that folder, by what was stored."""
    folders, names = {path_key(repo) for repo in repos}, set()
    try:
        for pair in (pair for row in store.sources(include_retired=True) for pair in row.get("receipt", {}).get("attribution", ())):
            cwd = path_key(pair["inputs"]["cwd"] or "")
            if any(cwd == folder or cwd.startswith(folder + "/") for folder in folders):
                names.add(pair["result"]["repo"])
    except (TypeError, KeyError, AttributeError):  # A damaged row: the report tells of it.
        return None
    names -= {UNATTRIBUTED, *repos}
    return (f"No events for that --repo: the work in that folder counts as {clean(names.pop())}. A worktree counts as its "
            "main repository.") if len(names) == 1 else None


HOW_TO_MARK = ("Nothing here has a mark. Put one in the description of each agent, as [write feature/login] (plan, write, review or "
               "fix, and the branch), then run ingest. For other work, use a label with such a name (`--labels`).")


def how_to_mark(result: dict) -> str | None:
    """For a report or series by change or stage where nothing has a mark."""
    rows = [row["group"] for part in result.get("periods", [result]) for row in part.get("groups", ())]
    found = {row[key] for row in rows for key in ("change", "stage") if key in row}
    return HOW_TO_MARK if found == {UNMARKED} else None


def ingest_config(path: Path) -> dict:
    """The configuration of an ingest, checked, with its price book read."""
    config = load(path)
    book = config.get("price_book")
    if book:
        written = Path(os.path.expanduser(book))  # Without a home, "~" stays as written.
        config["prices"] = load(resolve_price_book(book, written if written.is_absolute() else path.parent / written))
    validate_config(config)
    return config


def read_acknowledgments(path: Path | None) -> Acknowledgments | None:
    if path is None:
        return None
    try:
        raw = path.read_bytes()
    except OSError:
        raise ValueError("acknowledgments file cannot be read") from None
    return parse_acknowledgments(raw)


def import_logs(db: Path, config: dict, full: bool = False) -> dict:
    store = Store(db, say=say)
    try:
        with progress.on_terminal(config["sources"]) as shown:
            return ingest(store, config, shown, full)
    finally:
        store.close()


def with_book(text: str, book: tuple | None) -> str:
    """The Markdown with the line that `--prices` adds under its title."""
    if book is None:
        return text
    title, rest = text.split("\n\n", 1)
    line = revalued_words(book, lambda value: "`" + clean(value).replace("`", "'") + "`")  # As code: a name can hold Markdown.
    return "\n\n".join((title, line, rest))


def as_text(command: str, result: dict, terminal: bool, output: Path | None, **extra) -> str:
    color = terminal and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"
    unicode = bool(output) or (sys.stdout.encoding or "").lower().replace("-", "").replace("_", "") == "utf8"
    render = {"report": text_report, "series": text_series, "compare": text_compare}[command]
    return render(result, shutil.get_terminal_size(fallback=(100, 24)).columns, color, unicode, **extra)


def with_notes(text: str, exc: BaseException) -> str:
    notes = getattr(exc, "__notes__", ())  # What else failed on the way out.
    return ". ".join([text.rstrip("."), *notes]) if notes else text


def error_line(exc: Exception) -> str:
    return json.dumps({"error": type(exc).__name__, "message": with_notes(str(exc), exc)})


def config_text(config: dict) -> str:
    return json.dumps(config, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def overview() -> int:
    """The command without arguments: make the sources if there are none, ingest them, and print the last
    7 days."""
    command, sources, db = started_as(), folder.sources_file(), folder.database()
    first = not os.path.lexists(sources)
    other = folder.unused()
    if other:
        say(other + ".")
    hidden = not_read(usual_folders())
    if hidden:
        say(f"Not read, no permission or not reachable: {', '.join(hidden)}.")
    if first:
        config, registered, _ = initial_config(keep=may_hold_logs)
        if not registered:
            say(f"No Claude Code or Codex log found in {' or '.join(root for *_, root in usual_folders())}. "
                f"To read logs kept elsewhere, run `{command} init-config`, then edit {sources}.")
            return 1
    folder.make()
    with one_at_a_time(folder.folder()):
        if first and not os.path.lexists(sources):  # Another run may have made it while this one waited.
            write_new(sources, config_text(config))
            say(f"First run: wrote {sources}, which reads {' and '.join(registered)}. "
                "All the history is read, so this can take long.")
        config = ingest_config(folder.present(sources, "sources", "init-config"))
        failed = False
        try:
            import_logs(db, config)
        except FAILURES as exc:
            if not db.is_file():
                raise
            say(error_line(exc))
            failed = True
        missing = not_registered(config["sources"], usual_folders())
        if missing:
            say(missing_line(sources, missing))
        store = Store(db, readonly=True)
        if failed:
            say("This ingest failed; the report shows what the database already holds.")
        since, until = week(datetime.now(timezone.utc))
        try:
            result = report(store, Selection(since, until))
            weekly = quota.weekly_lines(store, any(g["group"]["provider"] == "anthropic" for g in result["groups"]), time.time())
        finally:
            store.close()
    # On the page too: the status knows neither, and a page kept in a file has no stderr beside it.
    notice = (["This run's ingest failed: these figures may be incomplete or from an earlier one."] if failed else []) + (
        [f"Not read, in whole or in part, so some use may be missing here: {', '.join(hidden)}."] if hidden else [])
    page = as_text("report", result, sys.stdout.isatty(), None, notice=" ".join(notice))
    # `--format json` alone is a usage error here: name the command that gives these figures.
    window = " ".join(f"{option} {datetime.fromtimestamp(value, timezone.utc):%Y-%m-%dT%H:%M:%SZ}"
                      for option, value in (("--since", since), ("--until", until)))
    page = page.removesuffix("--format json\n") + f"{command} report {window} --format json\n"
    if not result["summary"]["events"]:
        page += f"\nNo events in these 7 days. For all the history: {command} report\n"
    page += (f"\nData: {folder.folder()}\n"
             f"Visual page: {command} html --output tokens-and-hours.html\n"
             f"All history, by model: {command} report --group-by repo,model\n")
    if weekly:
        page += "\n" + "\n".join(weekly) + "\n"
    encoding = sys.stdout.encoding or "utf-8"  # A folder's name may not fit the locale's.
    page = page.encode(encoding, "backslashreplace").decode(encoding)
    try:
        sys.stdout.write(page)
        sys.stdout.flush()
    except BrokenPipeError:  # The reader had enough, as `head` does; nothing is left to flush at exit.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["note-quota"]:
        return quota_notes.main(argv[1:])
    parser = argparse.ArgumentParser(description="Offline multi-provider workflow accounting. No provider calls. "
                                     "Without a command: import the logs and print the last 7 days.")
    parser.add_argument("--version", action="version", version=f"tokens-and-hours {__version__} {__url__}")
    commands = parser.add_subparsers(dest="command")  # Without one: overview().
    imp = commands.add_parser("ingest", help="Import registered local sources as accounting metadata")
    imp.add_argument("--config", type=Path, help="Give it with --db, or neither: sources.json of the tool's folder")
    imp.add_argument("--db", type=Path, help="Give it with --config, or neither: history.sqlite of the tool's folder")
    imp.add_argument("--full", action="store_true", help="Read every file again, not only those that changed")
    init = commands.add_parser("init-config", help="Write an editable source configuration; does not import")
    init.add_argument("--output", type=Path, help="Default: sources.json of the tool's folder, ~/.tokens-and-hours")
    for command in ("report", "compare", "series", "runs", "context", "categories"):
        sub = commands.add_parser(command)
        sub.add_argument("--db", type=Path, help=DB_HELP)
        sub.add_argument("--since", help="Inclusive ISO timestamp, explicit UTC offset required")
        sub.add_argument("--until", help="Exclusive ISO timestamp, explicit UTC offset required")
        for option in ("repo", "provider", "role", "agent", "model"):
            sub.add_argument("--" + option, action="append")
        sub.add_argument("--descendants", action="store_true", help="Include known descendants of --agent")
        if command not in ("runs", "context", "categories"):
            sub.add_argument("--group-by", default="" if command == "series" else "repo,provider,role",
                             help="Comma-separated: repo,provider,role,agent,model,client,run,label"
                             + (",account,change,stage" if command != "compare" else "") + " (label needs --labels)")
        sub.add_argument("--activity", choices=("buckets", "observed", "recorded"), default=Selection.activity,
                         help="How agent-hours are counted: the recorded times of each answer and its tools (default), 10-minute blocks, "
                              "or only the intervals that normalized input gives"
                              + (". No amount here depends on it: only the status, which tells when agent-hours are missing" if command in ("categories", "context") else ""))
        sub.add_argument("--bucket-seconds", type=int, default=600,
                         help="Length of the blocks (default 600). With recorded times, only the events without them use blocks")
        sub.add_argument("--prices", help="Revalue with another dated price book: a file, in-force, or the name of a shipped book")
        sub.add_argument("--format", choices=("json", "markdown") if command in ("runs", "context", "categories") else ("json", "markdown", "text", "auto"),
                         default="json" if command in ("runs", "context", "categories") else "auto")
        sub.add_argument("--output", type=Path)
        if command in ("report", "series"):
            sub.add_argument("--acknowledgments", type=Path, help="Explicit source-issue acknowledgments file")
        if command in ("report", "series"):
            sub.add_argument("--labels", type=Path, help="Per-user task labels file (workflow_auditor.labels.v1)")
            sub.add_argument("--label", help="Keep only events assigned this task label; requires --labels")
        if command == "series":
            sub.add_argument("--every", help="Period unit: <n>min with n dividing 60, <n>h with n dividing 24, day, week or month")
            sub.add_argument("--tz", default="UTC",
                             help="IANA zone name or fixed offset +HH:MM / -HH:MM; write a negative offset attached: --tz=-03:00")
        if command == "runs":
            sub.add_argument("--top", type=int, default=10, help="Runs listed in each ranking (default 10; 0 lists none)")
        if command == "context":
            sub.add_argument("--threshold", type=int, default=200000,
                             help="A request is above the threshold when its input size is greater than this many tokens (default 200000)")
        if command == "compare":
            for option in ("before-start", "before-end", "after-start", "after-end"):
                sub.add_argument("--" + option, required=True)
    page = commands.add_parser("html", help="Write the visual report: one HTML file, opened from disk")
    page.add_argument("--db", type=Path, help=DB_HELP)
    page.add_argument("--output", type=Path, required=True, help="The file to write; only an earlier visual report is replaced")
    page.add_argument("--until", help="Exclusive ISO timestamp, explicit UTC offset required (default: the end of the last day with data)")
    page.add_argument("--tz", default="UTC", help="Zone of the days: IANA name or fixed offset; write a negative offset attached: --tz=-03:00")
    page.add_argument("--prices", help="Revalue with another dated price book: a file, in-force, or the name of a shipped book")
    page.add_argument("--labels", type=Path, help="Per-user task labels file; its names become the titles of the runs")
    page.add_argument("--acknowledgments", type=Path, help="Explicit source-issue acknowledgments file")
    page.add_argument("--activity", choices=("buckets", "recorded"), default=Selection.activity,
                      help="How agent-hours are counted: the recorded times of each answer and its tools (default) or 10-minute blocks")
    page.add_argument("--hide-names", action="store_true", help="Leave the names of repositories, tasks, custom roles and private providers out of the file; model names stay")
    quota.options(commands.add_parser("quota", help="How much of each limit is used, and at what pace"), DB_HELP)
    commands.add_parser("note-quota", help="Record how much of a provider's limit is used, typed or from Claude Code's status line")
    paid.options(commands.add_parser("paid", help="What you paid each provider, from a file that you write", epilog=paid.HELP,
                                     formatter_class=argparse.RawDescriptionHelpFormatter), DB_HELP)
    outcomes.options(commands.add_parser("outcomes", help="What each merged change took, in agent-hours and list price",
                             description="What each merged change took, in agent-hours and list price. First put a mark such as [write feature/login] "
                                         "in the description of each agent: see docs/commands.md."), DB_HELP)
    args = parser.parse_args(argv)
    store, default_db = None, None
    collecting = gc.isenabled()
    try:
        if args.command is None:
            return overview()
        elif args.command == "init-config":
            target = args.output or folder.sources_file()
            if args.output and target.exists():
                raise ValueError("Configuration already exists")
            config, registered, not_found = initial_config()
            text = config_text(config)
            if args.output:
                target.write_text(text, encoding="utf-8")
            else:
                folder.make()
                write_new(target, text)
            print(json.dumps({"config": str(target), "registered": registered, "not_found": not_found}))
            return 0
        elif args.command == "ingest":
            if (args.config is None) != (args.db is None):
                raise ValueError("Give ingest both --config and --db, or neither: a second configuration over one "
                                 "database retires what the first registered")
            config_path, db = args.config, args.db
            if db is None:
                config_path = folder.present(folder.sources_file(), "sources", "init-config")
                db = folder.database()
            result = import_logs(db, ingest_config(config_path), args.full)
        elif args.command == "paid":
            gc.disable()  # As for the reports, below.
            acknowledgments, reason = read_acknowledgments(args.acknowledgments), ""
            try:
                db = args.db or default_database()
                store = Store(db, readonly=True)
            except (ValueError, OSError) as exc:
                if args.db:  # Named by hand, as for `quota`.
                    raise
                reason = str(exc)
            code = paid.run(args, datetime.now(timezone.utc), store, reason, acknowledgments)
            name_database(db if store and not args.db else None)
            return code
        elif args.command == "outcomes":
            gc.disable()  # As for the reports, below.
            db = args.db or default_database()
            store = Store(db, readonly=True)
            result = outcomes.run(args, store, read_labels(args.labels) if args.labels else None, read_acknowledgments(args.acknowledgments))
            if args.repo and not result["period"]["events"]:
                note = counted_as(store, tuple(args.repo))
            else:
                lines = result["period"]["lines"]
                note = HOW_TO_MARK if lines[UNMARKED]["known_agent_hours"] and not result["changes"] and not lines["orchestrate"]["known_agent_hours"] else None
            if note:
                say(note)
            name_database(None if args.db else db)
            return 0
        elif args.command == "quota" and (args.live or args.sessions or args.margin is not None):
            return quota.live(args, next(root for kind, _, root in usual_folders() if kind == "codex"), time.time())
        elif args.command == "quota":
            trouble: list[str] = []
            try:
                db = args.db or default_database()
                store = Store(db, readonly=True)
            except (ValueError, OSError) as exc:
                if args.db:  # Named by hand: a mistake in the path must not pass for no use.
                    raise
                if args.provider in (None, "openai"):
                    trouble.append(str(exc))
                elif os.path.lexists(folder.database()):  # Of the others it holds no reading, only what used the limits.
                    say(f"What used the limits is not shown: {exc}")
            code = (quota if args.past is None else quota_past).recorded(args, store, trouble, time.time())
            name_database(db if store and not args.db else None)
            return code
        else:
            # The events all live to the end: the collector would go through them again and again and free nothing.
            gc.disable()
            db = args.db
            if db is None:
                db = default_db = default_database()
            if args.command == "html":
                check_output(args.output)  # Before the work, and again when writing.
            else:
                sel = selection(args)
            store = Store(db, readonly=True)
            prices = book = None
            if args.prices is not None:
                path = resolve_price_book(args.prices, Path(args.prices))
                prices = load(path)
                book = path.name, prices.get("as_of")
            acknowledgments = read_acknowledgments(getattr(args, "acknowledgments", None))
            if args.command == "html":
                now, until = time.time(), timestamp(args.until) if args.until else None
                past = until is not None and until <= now  # Its page has no limits, since they are those of now.
                data = figures(store, until, args.tz, prices, read_labels(args.labels) if args.labels else None, acknowledgments,
                               args.hide_names, now, args.activity, None if past else partial(quota.for_page, store, now))
                write(args.output, document(data))
                name_database(default_db)
                statuses = "; ".join(f"{p['n']} days: {p['views'][0]['status']}" for p in data["periods"])
                print(f"Visual report to {data['until']} ({data['zone']}). {statuses}.")
                print(args.output.resolve())
                return 0
            elif args.command == "report":
                result = report(store, sel, prices, acknowledgments=acknowledgments)
            elif args.command == "series":
                if not args.every:
                    raise ValueError("--every is required for series")
                result = series(store, sel, args.every, args.tz, prices, acknowledgments=acknowledgments)
            elif args.command == "runs":
                result = run_ranking(store, sel, prices, args.top)
            elif args.command == "context":
                result = context_sizes(store, sel, prices, args.threshold)
            elif args.command == "categories":
                result = category_breakdown(store, sel, prices)
            else:
                before = replace(sel, since=timestamp(args.before_start), until=timestamp(args.before_end))
                after = replace(sel, since=timestamp(args.after_start), until=timestamp(args.after_end))
                result = compare_periods(store, before, after, prices)
        output = getattr(args, "output", None)
        fmt = getattr(args, "format", "json")
        terminal = sys.stdout.isatty() and not output
        if fmt == "auto":
            fmt = "text" if terminal else "json"
        if fmt == "text":
            text = as_text(args.command, result, terminal, output, book=book)
        else:
            text = with_book(markdown(result, given_options(args)), book) if fmt == "markdown" else json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        # A name from inside a log can hold a lone surrogate: written as `\udXXX`, which JSON reads back.
        text = text.encode("utf-8", "backslashreplace").decode()
        if output:
            output.write_text(text, encoding="utf-8")
        else:
            sys.stdout.write(text)
        note = counted_as(store, sel.repos) if args.command == "report" and sel.repos and not result["summary"]["events"] else None
        note = note or (how_to_mark(result) if args.command in ("report", "series") else None)
        if note:
            say(note)
        name_database(default_db)  # Last: after an error, the error is the only thing on stderr.
        return 0
    except FAILURES as exc:
        print(error_line(exc), file=sys.stderr)
        return 2
    except KeyboardInterrupt as exc:
        if args.command not in (None, "ingest"):
            raise
        say(with_notes("Interrupted: the files already imported are kept; run it again to finish.", exc))
        return 130
    finally:
        if collecting:  # Not when the caller had it off.
            gc.enable()
        if store:
            store.close()
