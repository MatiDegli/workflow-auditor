"""Pure terminal presentation helpers; amounts retain their original price units."""
from collections import Counter
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import re
import textwrap
import unicodedata

from .model import issue_touches
from .query import EARLIER, RECORDED_NOTE
from .status_words import SHOWN, explain, series_status

CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u200e\u200f\u061c\u2028\u2029\u202a-\u202e\u2066-\u2069]")
UNITS = {"USD_list": "USD", "OpenAI_credits_list_estimate": "credits"}
UNKNOWN = "—"


def clean(value):
    return CONTROL.sub("?", str(value))


def ascii_text(value):
    for source, target in (("─", "-"), ("…", "..."), ("→", "->"), ("—", "-"), ("–", "-")):
        value = value.replace(source, target)
    return re.sub("[█▏▎▍▌▋▊▉]", "#", value).encode("ascii", "replace").decode("ascii")


def count(value):
    return f"{value:,}"


def counted(value, words):
    singular = dict(events="event", agents="agent", aggregates="aggregate", sources="source", issues="issue", conflicts="conflict", copies="copy", mismatches="mismatch", receipts="receipt", responses="response", files="file", observations="observation")
    if value == 1:
        words = re.sub(r"\b(" + "|".join(singular) + r")\b", lambda m: singular[m[0]], words)
    return f"{count(value)} {words}"


def display_width(value):
    return sum(0 if unicodedata.combining(c) or unicodedata.category(c) == "Cf" else 2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in value)


def tokens(value):
    if value is None:
        return UNKNOWN
    for size, suffix, places in ((10**9, "B", 2), (10**6, "M", 1), (1000, "K", 1)):
        if value >= size:
            return f"{value / size:.{places}f}{suffix}"
    return str(value)


def number(value, places, threshold, small):
    if value is None:
        return UNKNOWN
    value = Decimal(str(value))
    rounded = value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    return small if 0 < value < Decimal(threshold) else f"{rounded:,.{places}f}"


def hours(value):
    return number(value, 1, "0.05", "<0.1")


def money(value):
    return number(value, 2, "0.005", "<0.01")


def span(low, high):
    a, b = money(low), money(high)
    equal = low is not None and high is not None and Decimal(str(low)).quantize(Decimal(".01"), rounding=ROUND_HALF_UP) == Decimal(str(high)).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    return b if equal or a == b else f"{a}–{b}"


def share(value, whole, biggest, unicode=True):
    if value is None or not whole:
        return UNKNOWN
    pct = value / whole * 100
    label = "<0.1%" if 0 < pct < Decimal("0.05") else f"{pct.quantize(Decimal('.1'), rounding=ROUND_HALF_UP):.1f}%"
    blocks = min(64, int(value / biggest * 64)) if biggest else 0
    bar = "█" * (blocks // 8) + ("", "▏", "▎", "▍", "▌", "▋", "▊", "▉")[blocks % 8]
    if not unicode:
        bar = "#" * ((blocks + 4) // 8)
    return f"{label:>6} {bar:<8}"


def short_names(values):
    # Non-path names (including configured aliases with slashes) stay as supplied.
    parts = {v: v.replace("\\", "/").strip("/").split("/") if v.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:[\\/]", v) else [v]
             for v in values if isinstance(v, str)}
    depths = dict.fromkeys(parts, 1)
    while True:
        shown = {v: "/".join(p[-depths[v]:]) for v, p in parts.items()}
        clashes = [v for v in parts if list(shown.values()).count(shown[v]) > 1 and depths[v] < len(parts[v])]
        if not clashes:
            return shown
        for v in clashes:
            depths[v] += 1


def style(value, code, color):
    return f"\033[{code}m{value}\033[0m" if color and code and value else value


def table(head, rows, right, width, total=None, color=False, kinds=None, unicode=True):
    kinds = kinds or ["name" if not r else "number" for r in right]
    convert = clean if unicode else lambda v: ascii_text(clean(v))
    head, rows, total = [convert(c) for c in head], [[convert(c) for c in row] for row in rows], [convert(c) for c in total] if total else None
    body = rows + ([total] if total else [])
    marked = [r and any(row[i].endswith(("*", "+")) for row in body) for i, r in enumerate(right)]
    grid = [[c + " " if marked[i] and not c.endswith(("*", "+")) else c for i, c in enumerate(row)]
            for row in [head] + body]
    widths = [max(display_width(row[i]) for row in grid) for i in range(len(head))]
    excess = sum(widths) + 2 * (len(head) - 1) - width
    for i, kind in enumerate(kinds):
        cut = min(max(excess, 0), max(widths[i] - 8, 0)) if kind == "name" else 0
        widths[i] -= cut; excess -= cut
    lines = []
    for n, row in enumerate(grid):
        cells = []
        for i, (c, w, r, kind) in enumerate(zip(row, widths, right, kinds)):
            if display_width(c) > w:
                marker, prefix = ("…" if unicode else "..."), ""
                for ch in c:
                    if display_width(prefix + ch) > w - len(marker):
                        break
                    prefix += ch
                c = prefix + marker
            padding = " " * (w - display_width(c))
            c = padding + c if r else c + padding
            if i == len(row)-1:
                c = c.rstrip()
            code = "1" if n == 0 or total is not None and n == len(grid)-1 else {"name": "34", "money": "32"}.get(kind, "")
            if total is not None and n == len(grid)-1 and kind == "money":
                code = "1;32"
            if n and kinds[0] == "metric" and i in (1, 2) and (row[0].startswith("List ") or "/agent-h" in row[0]):
                code = "32"
            if kind == "status" and n:
                code = "1;31" if c.lstrip().startswith("partial") else "1;32" if c.lstrip().startswith("ready") else "33"
            c = style(c, code, color) if code else c
            if color and kind == "share":
                c = re.sub(r"[█▏▎▍▌▋▊▉#]+", lambda m: style(m[0], "35", True), c)
            if color and (r or kind == "period"):
                c = re.sub(r"[*+]", lambda m: style(m[0], "1;33", True), c)
            cells.append(c)
        if total is not None and n == len(grid)-1:
            lines.append(style(("─" if unicode else "-") * (sum(widths) + 2 * (len(head)-1)), "2", color))
        lines.append("  ".join(cells).rstrip())
    return lines


def status_text(value, short=False):
    return {"partial": "partial" if short else "partial: complete totals withheld, known subtotals shown",
            "ready_with_missing_metrics": "missing metrics" if short else "ready, some metrics missing"}.get(value, value)


def prose(out, text, width, color, unicode, code="2"):
    text = clean(text) if unicode else ascii_text(clean(text))
    out.extend(style(line[0], "1;33", color) + style(line[1:], code, color) if line.startswith(("*", "+")) else style(line, code, color)
               for line in textwrap.wrap(text, max(8, width), subsequent_indent="  "))


def blocks(out, width, color, unicode):
    seen = set()

    def block(label, value, code="", indent=None):
        if value:
            if label == "Notes" and label in seen:
                label = ""
            seen.add(label)
            indent = indent or (12 if len(label) <= 11 else len(label)+2)
            value = clean(value) if unicode else ascii_text(clean(value))
            lines = textwrap.wrap(value, max(1, width-indent), break_long_words=False, break_on_hyphens=False) or [""]
            out.extend(style(f"{label:<{indent-1}}", "2", color) + " " + style(lines[0], code, color) if i == 0 else " " * indent + style(line, code, color)
                       for i, line in enumerate(lines))
    return block


def when(value):
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    return dt.strftime("%a %b %d %Y %H:%M" + (":%S" if dt.second else "") + " UTC")


def acknowledged_count(entry):
    """Acknowledged issues inside the dates of a report's coverage or of a series period."""
    return ((entry.get("acknowledgments") or {}).get("source_issue_counts") or {}).get("acknowledged", 0)


def unknown_usage(cov, sel=None):
    """What an acknowledged issue leaves open; a missing fork parent can also leave copies counted."""
    entries = (cov.get("acknowledgments") or {}).get("dispositions", [])
    twice = any(e["disposition"] == "matched" and e["code"] == "fork_parent_missing"
                and issue_touches(cov["source_issues"][e["source_issue_index"]], sel["since_utc_epoch"],
                                  sel["until_exclusive_utc_epoch"], sel["include_descendants"])
                for e in entries)
    return "unknown usage may be missing" + (" or counted more than once" if twice else "")


def zstd_note(cov):
    files = sum(i.get("files", 0) for i in cov["source_issues"] if i.get("code") == "zstd_unavailable")
    return (f"Compressed Codex rollouts not read (no zstd): {counted(files, 'files')}; "
            "ingest with Python 3.14, or exclude *.zst") if files else ""


def revalued_words(book, show=str):
    """That `--prices` changed the amounts; nothing without it. `book` is the name of its file and its date, never a path."""
    if book is None:
        return ""
    name, as_of = book
    return f"Revalued with --prices: book {show(name)}, " + (f"dated {show(as_of)}." if as_of else "without a date.")


def explanation_blocks(result, block):
    for sentence, action in explain(result):
        block("", sentence)
        block("", action)


def period_rows(periods):
    """The rows of a series that can hold answers dated outside their period. Without groups, a total that crosses the edge can be all a row has."""
    return [row for p in periods for row in p.get("groups") or ([] if p["omitted"]["aggregate_crosses_boundary"] else [p["summary"]])]


def earlier_words(summaries, show=hours):
    """The hours by the earlier method; nothing where every event is estimated, since both are then the same."""
    if not any(s["activity"]["recorded_events"] for s in summaries):
        return ""
    found = [s[EARLIER] for s in summaries]
    known = "known " if any(e["agent_hours"] is None for e in found) else ""
    return (f"By the earlier method ({block_size(found[0])} blocks): {show(sum(e['known_agent_hours'] for e in found))} {known}agent-hours. "
            "The work did not change, the method did.")


def block_size(found):
    size = found["bucket_seconds"]
    return f"{size // 60}-minute" if size % 60 == 0 else f"{size}-second"


def recorded_words(summaries, rows=(), show=hours):
    """What recorded hours hold and what they leave out, for the summary of one report or those of a series, and why one of the
    rows shown has 0 events; none for the other methods."""
    summaries = [s for s in summaries if "shell_wait_agent_hours" in s.get("activity", {})]
    found = [s["activity"] for s in summaries]
    if not found:
        return []
    active, blocks, events, shell, unclear = (sum(a[k] for a in found) for k in (
        "known_agent_hours", "bucketed_agent_hours", "bucketed_events", "shell_wait_agent_hours", "unclear_agent_hours"))
    known = "known " if any(a["agent_hours"] is None for a in found) else ""  # Where the total is withheld, each figure is a part of it.
    lines = [RECORDED_NOTE]
    if any(not row["events"] and any(row["activity"][k] for k in ("known_agent_hours", "shell_wait_agent_hours", "unclear_agent_hours")) for row in rows):
        lines.append("A row with 0 events holds answers dated outside the dates of the row, whose work or waiting is partly inside them. Their hours "
                     "count here; their tokens and cost do not, so cost per agent-hour comes out lower.")
    if events:
        lines.append(("All" if blocks == active else show(blocks)) + f" of these {known}agent-hours are estimated: {counted(events, 'events')} without "
                     f"recorded times, each counted as the {block_size(found[0])} block of the clock that holds it, which usually gives more hours than recorded times.")
    apart = [f"{show(shell)} {known}h waiting in the shell, in commands that sleep or poll until something else ends"] if shell else []
    apart += [f"{show(unclear)} {known}h unclear, the rest of tools that ran for over 10 minutes: a slow tool, or a person who had not "
              "answered; the logs cannot tell"] if unclear else []
    lines += ["Not in the agent-hours: " + "; ".join(apart) + "."] if apart else []
    earlier = earlier_words(summaries, show)
    return lines + ([earlier] if earlier else [])


# coverage.folders, in the order shown. `gone` is only in the JSON: a folder deleted after its work is the normal case and asks nothing.
FOLDER_WORDS = {
    "other": "Folder that now belongs to another repository: {}, kept under the first one",
    "guessed": "No repository found in the folder when its log was read: {}, named by a guess from what the logs say",
    "unattributed": "No known Git repository: {}, under unattributed; nothing to do, unless you want to name them (repo_aliases in sources.json)"}
ALIAS_NOTE = "If a name is wrong, add an alias for the working folder (cwd in the log), not for that repository: repo_aliases in sources.json."


def folder_words(cov, show):
    """What the folders of the logs do not confirm, a line for each case and one for what to do; `show` writes a repository."""
    cases, lines = cov.get("folders", {}), []
    for kind in (kind for kind in FOLDER_WORDS if kind in cases):
        repos = cases[kind].get("repos", {})
        named = ", ".join(f"{show(repo)} ({count(n)})" for repo, n in list(repos.items())[:SHOWN])
        named += f" and {len(repos) - SHOWN} more" if len(repos) > SHOWN else ""
        lines.append(FOLDER_WORDS[kind].format(counted(cases[kind]["files"], "log files")) + (f": {named}." if named else "."))
    return lines + ([ALIAS_NOTE] if cases.keys() & {"other", "guessed"} else [])


def report_footer(result, block):
    s, cov = result["summary"], result["coverage"]
    act = s["activity"]
    activity = f"{hours(act['agent_hours'])} agent-hours over {hours(act['project_active_hours'])} h of activity; {hours(act['parallelism'])} agents at once on average" if act["agent_hours"] is not None else f"{hours(act['known_agent_hours'])} known agent-hours; the total is withheld"
    block("Activity", activity + "; method " + act["method"])
    for line in recorded_words([s], result["groups"]):
        block("", line)
    block("Prices", f"list-price equivalents as of {result['price_basis']['as_of'] or UNKNOWN}; not billing; registered sources only")
    omitted = cov["omitted"]
    words = {"outside_window": "events outside the window", "filters": "filtered out", "unknown_time": "with unknown time", "aggregate_crosses_boundary": "crossing aggregates withheld"}
    block("Not counted", "; ".join(counted(v, words.get(k, k)) for k, v in omitted.items() if v))
    issues_block(cov, block, [(s["unpriced_events"], "unpriced events (tokens kept)"), (len(act["agents_or_aggregates_missing_activity"]), "agents or aggregates without activity evidence")])
    notes = [(s["zero_usage_events"], "zero-usage events priced at 0"), (cov["copied_responses_reattributed"], "copied responses reattributed")]
    block("Notes", "; ".join(counted(n, word) for n, word in notes if n))
    names = short_names({g["group"]["repo"] for g in result["groups"] if "repo" in g["group"]} | set(result["selection"]["repos"]))
    for n, line in enumerate(folder_words(cov, lambda repo: names.get(repo, repo))):
        block("" if n else "Folders", line)
    labels = cov.get("labels")
    if labels:
        block("Notes", f"Labels: {counted(labels['unlabeled_events'], 'unlabeled events')}; {count(labels['overlapping_events'])} matched more than one label")
    if omitted["aggregate_crosses_boundary"]:
        block("Notes", "Crossing aggregates are withheld from tokens and prices, never prorated; agent-hours stay blank unless they carry their own activity evidence.")
    history_footer(cov, block)


def issues_block(cov, block, extra=()):
    notes = [(acknowledged_count(cov), "acknowledged"), (cov.get("source_issues_outside_selection", 0), "outside the dates")]
    note = ", ".join(f"{count(n)} {word}" for n, word in notes if n)
    issues = list(extra) + [(cov["unavailable_primary_sources"], "unavailable primary sources"),
              (len(cov["source_issues"]), "source issues" + (f" ({note})" if note else "")), (len(cov["conflicts"]), "conflicts"), (len(cov["speed_geo_mismatches"]), "copies disagreeing on speed or geo (unpriced)")]
    rotation = cov.get("rotated_sources", {})
    issues += [(rotation.get(k, 0), word) for k, word in (("attribution_mismatches", "retained attribution mismatches"), ("adapter_version_mismatches", "retained adapter-version mismatches"), ("unverified_receipts", "retained unverified receipts"))]
    issue_text = "; ".join(counted(n, word) for n, word in issues if n)
    block("Issues", issue_text or "none", "33" if issue_text else "")


def history_footer(cov, block):
    if zstd_note(cov):
        block("Notes", zstd_note(cov), "33")
    rotation = cov.get("rotated_sources", {})
    ack = cov.get("acknowledgments")
    if rotation.get("files"):
        block("Notes", f"Retained rotation: {counted(rotation['files'], 'files')} ({count(rotation['primary_files'])} primary); {counted(rotation['observations'], 'stored observations before deduplication')}")
    copies, continued = cov.get("copied_codex_history"), cov.get("continued_codex_sessions")
    if copies:
        block("Notes", f"Copied Codex history, not counted (whole database): {counted(copies['files'], 'files')}; {counted(copies['events'], 'events')}; {count(copies['input_tokens'])} input tokens")
    if continued:
        block("Notes", f"Continued Codex sessions, counted from their first request (whole database): {counted(continued['files'], 'files')}")
    excluded, inactive = cov.get("retained_history_excluded", []), cov.get("inactive_registrations", [])
    if excluded:
        block("Notes", f"Membership exclusions: {counted(len(excluded), 'captured files')}; {counted(sum(x['observations'] for x in excluded), 'stored observations excluded from active totals')}")
    if inactive:
        block("Notes", f"Inactive registrations: {count(len(inactive))}; {counted(sum(x['captured_files'] for x in inactive), 'captured files')}; {counted(sum(x['observations'] for x in inactive), 'stored observations excluded from active totals')}")
    if ack:
        digest = clean(ack["file_sha256"])
        block("Acknowledgments", "; ".join(f"{k} {v}" for k, v in ack["entries"].items()) + f"; file {digest[:8]}…{digest[-8:]}")
        for entry in ack["dispositions"]:
            block("", "; ".join(clean(entry[k]) for k in ("disposition", "code", "line", "registration")) + "; " + clean(entry["path"].replace("\\", "/").rsplit("/", 1)[-1]), indent=len("Acknowledgments")+2)


def report_table(result, width=100, color=False, unicode=True):
    s, sel = result["summary"], result["selection"]
    partial = result["status"] == "partial"
    units = price_units([s])
    groups = [g for g in result["groups"] if g["group"]]  # Without a grouping, the one group is the total.
    keys = list(groups[0]["group"]) if groups else ["group"]
    repos = {g["group"]["repo"] for g in result["groups"] if "repo" in g["group"]} | set(sel["repos"])
    names = short_names(repos)
    single = len(units) == 1
    quotes = lambda row: {q["unit"]: q for q in row["list_estimates"]}
    whole = Decimal(quotes(s)[units[0]]["known_max"]) if single else 0
    biggest = max((Decimal(q["known_max"]) for g in result["groups"] for q in g["list_estimates"]), default=0) if single else 0
    additive = result["group_activity_totals_are_additive"]
    lower_bound = False

    def cells(row, total=False):
        nonlocal lower_bound
        values = metric_cells(row, partial, units)
        values[1] += "*" if total and not additive else ""
        found = quotes(row)
        lower_bound |= any(not q["complete_for_selection"] for q in found.values())
        if single:
            q = found.get(units[0])
            values += ["  100%" if total and whole else share(Decimal(q["known_max"]) if q else None, whole, biggest, unicode),
                       span(q["per_agent_hour_min"], q["per_agent_hour_max"]) if q and not partial else UNKNOWN]
        return values

    def sort_key(row):
        found = quotes(row)
        return tuple(-Decimal(found[u]["known_max"]) if u in found else Decimal(1) for u in units) + (bool(row["unpriced_events"]), -row["events"], tuple(clean(v) for v in row["group"].values()))

    rows = [[clean(UNKNOWN if not isinstance(v, str) else names.get(v, v) if k == "repo" else v) for k, v in g["group"].items()] + cells(g)
            for g in sorted(groups, key=sort_key)]
    total = ["Total"] + [""] * (len(keys)-1) + cells(s, True)
    head = [{"repo": "Repository"}.get(k, k.title()) for k in keys] + ["Events", "Agent-h", "Input", "Output"] + ["List " + UNITS.get(u, clean(u)) for u in units]
    head += [] if units else ["List estimate"]
    head += ["Share", UNITS.get(units[0], clean(units[0])) + "/agent-h"] if single else []
    kinds = ["name"] * len(keys) + ["number"] * 4 + ["money"] * max(1, len(units)) + (["share", "number"] if single else [])
    out = table(head, rows, [k not in ("name", "share") for k in kinds], width, total, color, kinds, unicode) + [""]
    for on, note in ((not additive, "* Agents work across groups, so the total is not the column's sum."), (lower_bound, plus_legend(units))):
        if on:
            prose(out, note, width, color, unicode)
    if not additive or lower_bound:
        out.append("")
    return out


def text_report(result, width=100, color=False, unicode=True, notice="", book=None):
    cov, sel = result["coverage"], result["selection"]
    partial = result["status"] == "partial"
    names = short_names({g["group"]["repo"] for g in result["groups"] if "repo" in g["group"]} | set(sel["repos"]))
    out = [style("Tokens and hours", "1", color), ""]

    block = blocks(out, width, color, unicode)

    since, until = when(sel["since_utc"]), when(sel["until_exclusive_utc"])
    block("Window", f"{since} → {until}" if since and until else f"since {since}" if since else f"until {until}" if until else "all history")
    filters = [f"{k.rstrip('s')} {', '.join(clean(names.get(v, v) if k == 'repos' else v) for v in sel[k])}"
               for k in ("repos", "providers", "roles", "agents", "models") if sel.get(k)]
    filters += ["label " + clean(sel["label"])] if sel.get("label") else []
    filters += ["including descendants"] if sel.get("include_descendants") else []
    block("Filters", "; ".join(filters))
    block("Prices", revalued_words(book))
    block("Status", status_text(result["status"]), "1;31" if partial else "33" if result["status"] != "ready" else "1;32")
    block("", notice, "1;31")
    explanation_blocks(result, block)
    acknowledged = acknowledged_count(cov)
    if acknowledged:
        block("", f"Source issues acknowledged: {acknowledged}; {unknown_usage(cov, sel)}." + ("" if partial else " Released totals use unchanged recorded amounts."), "33")
    out += [""] + report_table(result, width, color, unicode)
    report_footer(result, block)
    out += ["", "Exact values and provenance: --format json"]
    text = "\n".join(out) + "\n"
    return text if unicode else ascii_text(text)


def price_units(rows):
    return sorted({q["unit"] for row in rows for q in row["list_estimates"]},
                  key=lambda u: (u not in UNITS, list(UNITS).index(u) if u in UNITS else u))


def plus_legend(units):
    return "+ At least: part of this row's usage is " + ("unpriced, unknown or priced in another unit." if len(units) > 1 else "unpriced or unknown.")


def metric_cells(row, partial, units):
    t = row["known_token_subtotals"] if partial else row["tokens"]
    values = [count(row["events"]), hours(row["activity"]["known_agent_hours" if partial else "agent_hours"]), tokens(t["input_total"]), tokens(t["output_total"])]
    found = {q["unit"]: q for q in row["list_estimates"]}
    for unit in units or [None]:
        q = found.get(unit)
        values.append(span(q["known_min"], q["known_max"]) + ("+" if not q["complete_for_selection"] else "") if q else
                      "0" if row["events"] == 0 else "unpriced" if row["unpriced_events"] and not found else "0" if row["zero_usage_events"] and not found else UNKNOWN)
    return values


def text_series(result, width=100, color=False, unicode=True, book=None):
    periods, cov = result["periods"], result["coverage"]
    groups = [g for period in periods for g in period.get("groups", [])]
    keys = list(groups[0]["group"]) if groups else []
    names = short_names(g["group"].get("repo") for g in groups)
    units = price_units([p["summary"] for p in periods] + groups)
    head = ["Period", "Status"] + [{"repo": "Repository"}.get(k, k.title()) for k in keys] + ["Events", "Agent-h", "Input", "Output"]
    head += ["List " + UNITS.get(u, clean(u)) for u in units] or ["List estimate"]
    kinds = ["period", "status"] + ["name"] * len(keys) + ["number"] * 4 + ["money"] * max(1, len(units))
    rows = []
    starts = [datetime.fromisoformat(period["start_local"]) for period in periods]
    labels = [start.strftime("%a %b %d" + (" %H:%M" if result["every"].endswith(("h", "min")) else "")) for start in starts]
    repeats = Counter(labels)
    for period, start, label in zip(periods, starts, labels):
        offset = start.strftime("%z")
        start = label + (" " + offset[:3] + ":" + offset[3:] if repeats[label] > 1 else "")
        status = status_text(period["status"], short=True)
        status += " (ack)" if acknowledged_count(period) else ""
        for i, row in enumerate(period.get("groups", []) or [period["summary"]]):
            group_cells = [names.get(v, v) if k == "repo" and isinstance(v, str) else UNKNOWN if v is None else v for k in keys for v in [row.get("group", {}).get(k)]] if "group" in row else [""] * len(keys)
            rows.append(([start + ("*" if period["clipped"] else "") if i == 0 else "", status] + group_cells + metric_cells(row, period["status"] == "partial", units)))
    out = [style("Tokens and hours by " + clean(result["every"]), "1", color), ""]
    block = blocks(out, width, color, unicode)
    block("Range", f"{when(result['since_utc'])} → {when(result['until_exclusive_utc'])}")
    block("Zone", result["tz"])
    block("Prices", revalued_words(book))
    worst = series_status(periods)
    if worst:
        block("Status", f"{status_text(worst[0])}, in {worst[1]}", "1;31" if worst[0] == "partial" else "33")
        explanation_blocks(result, block)
    out += [""] + table(head, rows, [k in ("number", "money") for k in kinds], width, color=color, kinds=kinds, unicode=unicode) + [""]
    notes = [(any(p["status"] == "partial" for p in periods), "Partial periods show known subtotals."),
             (any(p["clipped"] for p in periods), "* Clipped to the range."),
             (any("(ack)" in r[1] for r in rows), f"(ack) Source issues acknowledged in the period; {unknown_usage(cov, result['selection'])}."),
             (any(c.endswith("+") for r in rows for c in r[2+len(keys)+4:]), plus_legend(units))]
    for on, note in notes:
        if on:
            prose(out, note, width, color, unicode)
    if any(on for on, note in notes):
        out.append("")
    for n, line in enumerate(recorded_words([p["summary"] for p in periods], period_rows(periods))):
        block("" if n else "Activity", line)
    block("", result.get("activity_warning"), "33")
    block("Prices", f"list-price equivalents as of {result['price_basis']['as_of'] or UNKNOWN}; not billing; registered sources only")
    issues_block(cov, block)
    acknowledged = acknowledged_count(cov)
    if acknowledged:
        released = any(p["status"] != "partial" and acknowledged_count(p) for p in periods)
        block("Notes", f"Source issues acknowledged: {acknowledged}; {unknown_usage(cov, result['selection'])}." + (" Released totals use unchanged recorded amounts." if released else ""), "33")
    if cov["omitted"]["aggregate_crosses_boundary"] or any(p["omitted"]["aggregate_crosses_boundary"] for p in periods):
        block("Notes", "Crossing aggregates are withheld from tokens and prices, never prorated; agent-hours stay blank unless they carry their own activity evidence.")
    history_footer(cov, block)
    out += ["", "For totals over the range: report with the same --since and --until.", "Exact values and provenance: --format json"]
    text = "\n".join(out) + "\n"
    return text if unicode else ascii_text(text)


def exact_span(low, high):
    if low is None or high is None:
        return None
    low = Decimal(str(low))
    return low if low == Decimal(str(high)) else None


def text_compare(result, width=100, color=False, unicode=True, book=None):
    sides = [result[k] for k in ("before", "after")]
    summaries = [side["summary"] for side in sides]
    units = price_units(summaries)
    out = [style("Period comparison", "1", color), ""]
    block = blocks(out, width, color, unicode)
    for label, side in zip(("Before", "After"), sides):
        sel = side["selection"]
        block(label, f"{when(sel['since_utc'])} → {when(sel['until_exclusive_utc'])}")
        block("Status", status_text(side["status"]), "1;31" if side["status"] == "partial" else "1;32" if side["status"] == "ready" else "33")
    block("Prices", revalued_words(book))
    partial = [side["status"] == "partial" for side in sides]
    cells = [metric_cells(s, withheld, units) for s, withheld in zip(summaries, partial)]
    amounts = [[s["events"], s["activity"]["agent_hours"], s["tokens"]["input_total"], s["tokens"]["output_total"]]
               for s in summaries]
    metrics = ["Events", "Agent-hours", "Input", "Output"]
    for unit in units or [None]:
        quotes = [next((q for q in s["list_estimates"] if q["unit"] == unit), {}) for s in summaries]
        metrics.append("List " + UNITS.get(unit, clean(unit)) if unit else "List estimate")
        for side_amounts, q in zip(amounts, quotes):
            # Without a quote, only a zero-usage List cell passes the display check.
            side_amounts.append(exact_span(q["known_min"], q["known_max"]) if q else 0)
        if len(units) == 1:
            metrics.append(UNITS.get(unit, clean(unit)) + "/agent-h")
            for values, side_amounts, q, withheld in zip(cells, amounts, quotes, partial):
                low, high = q.get("per_agent_hour_min"), q.get("per_agent_hour_max")
                values.append(span(low, high) if q and not withheld else UNKNOWN)
                side_amounts.append(exact_span(low, high))
    rows = []
    for label, values, row_amounts in zip(metrics, zip(*cells), zip(*amounts)):
        a, b = [Decimal(str(amount))
                if amount is not None and re.fullmatch(r"[0-9][0-9,]*(?:\.[0-9]+)?[KMB]?", value) else None
                for value, amount in zip(values, row_amounts)]
        change = number((b / a - 1) * 100, 1, "0", "") if not any(partial) and a and b is not None else UNKNOWN
        change = "0.0" if change == "-0.0" else change
        rows.append([label, *values, change])
    out += [""] + table(["Metric", "Before", "After", "Change (%)"], rows, [False, True, True, True], width, color=color, kinds=["metric", "number", "number", "number"], unicode=unicode) + [""]
    if result.get("activity_warning"):
        prose(out, result["activity_warning"], width, color, unicode, "33")
    prose(out, result["interpretation"], width, color, unicode, "")
    if any(c.endswith("+") for row in rows for c in row[1:3]):
        prose(out, plus_legend(units), width, color, unicode)
    for label, side in zip(("Before", "After"), sides):
        out += ["", style(label, "1", color)]
        block = blocks(out, width, color, unicode)
        out += [""] + report_table(side, width, color, unicode)
        report_footer(side, block)
    out += ["", "Exact values and provenance: --format json"]
    text = "\n".join(out) + "\n"
    return text if unicode else ascii_text(text)
