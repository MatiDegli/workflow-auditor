# workflow-auditor

**Where did my agent-hours, and my weekly limit, go?**

workflow-auditor is an offline audit of AI coding-agent workflows across Claude Code, Codex and
GLM. It reports usage, dated list-price equivalents and **agent-hours**, by date, repository,
provider, model, role, agent and task.

Once several agents run in parallel across tools and repositories, each provider shows only its
own slice. This tool reads the logs those clients already leave on your machine and puts them in
one ledger. You can then see what each workflow costs and how intensely it runs, and pace it.

- **Offline and private.**
  - It makes no network calls.
  - It stores accounting metadata in SQLite.
  - It never stores prompts, responses or tool arguments.
- **Agent-hours that add up honestly.**
  - Three agents working for one hour make three agent-hours.
  - Intervals of one agent are unioned.
  - A parent that only waits for its subagents adds nothing.
- **List-price equivalents, not bills.**
  - Each figure names its dated price book, and shows a range when the price is uncertain.
  - What is unknown stays unknown instead of becoming zero.
- **Reports and series.**
  - Group by repository, provider, model, role, agent or your own task labels.
  - Split any report into hours, days or weeks.
  - Reports offer terminal text, JSON or Markdown.
- **Coverage you can check.** Missing folders, unreadable lines and conflicting copies change the
  report's status instead of silently shrinking the totals.
- **Standard library only.** Python 3.11 or later, no dependencies.

A report on the synthetic example in `examples/history/`, abridged:

```text
Status: ready_with_missing_metrics. Registered sources only; estimates are not billing.
Activity method: occupied_request_buckets_v1. Parallel agents add to agent-hours.

| Group                             | Events | Agent-hours | Input tokens | Output tokens | List estimate                                  |
| --------------------------------- | -----: | ----------: | -----------: | ------------: | ---------------------------------------------- |
| provider=anthropic, role=lead     |      3 |    0.333333 |        28500 |           680 | USD_list 0.013450–0.013450                     |
| provider=anthropic, role=reviewer |      2 |    0.166667 |         4500 |           490 | USD_list 0.009340–0.009340                     |
| provider=openai, role=lead        |      2 |    0.166667 |         2500 |           250 | OpenAI_credits_list_estimate 0.116250–0.116250 |
| provider=z.ai, role=unknown       |      1 |     unknown |        12000 |           700 | unpriced                                       |
```

A GLM attempt report holds one total per session and no per-agent activity, so its agent-hours
stay unknown and the status says so.

It is not a continuous collector, a census of every repository on a machine, or a reconciliation
with invoices or subscription quota. Figures in list-price units are equivalents under a dated
price book, not money charged.

## Requirements and checks

Python 3.11 or later, standard library only (SQLite included). Developed on Python 3.12 under
Linux and WSL2. From the repository root:

```bash
python3 -m unittest discover -s tests
python3 demo_parallelism.py
```

`demo_parallelism.py` reproduces the agent-hour example below with synthetic events.

## Install

Installing is optional: `python3 audit.py ...` runs from a checkout. To get a `workflow-auditor`
command that takes the same arguments, use one of these:

```bash
uv tool install --python 3.14 .    # from a checkout
uv tool install --python 3.14 git+https://github.com/MatiDegli/workflow-auditor
```

`pipx install`, or `pip install` in a virtual environment, takes the same checkout or Git URL. It is
not on PyPI yet. Python 3.14 is recommended because it reads the compressed Codex rollouts; without
it they are left out and the report is `partial`. Linux, WSL and macOS; macOS is not tested. Native
Windows is not supported. After you delete or update a checkout, a `build/` folder left by an
earlier installation can carry old files: delete it before installing again.

## One command

```bash
workflow-auditor    # or, from a checkout: python3 audit.py
```

It imports your Claude Code and Codex logs into `~/.workflow-auditor` and prints the last 7 days, in
UTC days with today included, by repository, provider and role. An invented example:

```text
Window      Thu Dec 17 2026 00:00 UTC → Thu Dec 24 2026 00:00 UTC
Status      ready

Repository   Provider   Role      Events  Agent-h   Input  Output   List USD   List credits
example-app  anthropic  lead          12      2.0    1.9M   14.4K  1.22–1.51              —
example-app  anthropic  reviewer       6      1.0  960.0K    7.2K  0.31–0.38              —
example-app  openai     lead           6      1.0  240.0K    5.4K          —          19.20
...
Data: /home/you/.workflow-auditor
Visual page: workflow-auditor html --output workflow-auditor.html
All history, by model: workflow-auditor report --group-by repo,model
```

**The first run reads all your history, so it can take long; a later run reads only the files that
changed.** On a terminal, stderr shows how many files are done. Ctrl-C keeps the files already imported;
the report stays `partial` until a run finishes. The first run says on stderr which log folders it
registered; a usual folder with no log in it is left out, and a later run says when one has logs that
are not registered. With no log in either folder it exits 1 and creates nothing.

## Quick start with the synthetic example

`examples/history/` holds a small synthetic history: a Claude Code session with one reviewer
subagent, a Codex rollout and a GLM attempt report, all under the repository name `example-app`.

```bash
mkdir -p data
python3 audit.py ingest --config examples/history/sources.json --db data/example.sqlite
python3 audit.py report --db data/example.sqlite --group-by provider,role --format markdown
python3 validate_history.py --fixtures examples/history --db data/example.sqlite
```

Run these from the repository root, since the example's roots are relative to it.
`validate_history.py` compares a database with frozen references: token sums per case in
`history-fixtures.json`, and list-price totals in `cost-fixtures.json`. It opens the database
read-only. It exits 0 when every check passes and no conflict is recorded, 1 when a check fails or
the snapshot holds conflicts, and 2 when it could not check, naming the fixture file, case and key.
Use the same script with your own fixtures to guard an accounting history against regressions.

## Output formats

`report`, `series` and `compare` show text on a terminal and JSON when piped or written
with `--output`.
Choose explicitly with `--format text`, `json`, `markdown` or `auto` (the default).
`NO_COLOR=1` disables terminal color. Files use UTF-8 and contain no color codes.
Exact values and provenance live in JSON; use `--group-by` and filters such as
`--repo example-app` or `--provider anthropic` for detail.

### The visual report

`html` writes one page with the last 7 and 28 days: agent-hours per day and tool, how many agents worked
at once in the largest runs, list prices, and where the hours went.

    python3 audit.py html --db data/example.sqlite --output data/report.html --labels examples/history/labels.json

Open the file from disk. It needs no server and no network, and its security policy lets the browser
make no request. The dates end with the last day that has data, or at `--until`; `--tz` sets the zone of
the days. Its figures are those of `report`, `series` and `runs` for the same dates; where a figure is
incomplete, the page says "at least", rounded down, or "unknown". When the totals are withheld, the headline
and each panel say that they show the known part. The last section says why.

The file holds the names of repositories, custom roles, providers and, with `--labels`, tasks. The switch on
the page hides those of repositories, roles and tasks, and only on the screen. To share a report, make it with
`--hide-names`: the file then has none of them, except providers on a short list of public ones. Model
identifiers stay, and so does the time zone of `--tz`. A name that is a path keeps only its last part, with or
without the option (`org/model` is not taken for a path, nor is a task's name), and the file holds no run or agent identifier and no
log text. A new report is readable only by you; one that replaces an
earlier report keeps its permissions, and any other file is refused. The page's font is Inter, under the SIL
Open Font License (`workflow_auditor/page/inter/`).

### Runs ranked by list estimate

`runs` ranks the runs of a selection by their known list estimate, per price unit: the total,
percentiles, the share of the costliest tenth of runs, and the top runs (`--top N`, default 10).
It writes JSON or Markdown only.

    python3 audit.py runs --db accounting.sqlite --since 2026-10-20T00:00:00Z --top 5 --format markdown

Amounts are known list estimates, not billing. A run with unpriced events is ranked by a lower
bound. Shares and percentiles bound the true values only when `complete` is true; otherwise they
are computed from known amounts. `runs` takes no acknowledgments file, so its status is that of
`report` without one.

### Context size per request

`context` gives the input size of the requests of a selection, per provider, model and size basis:
the p50, p90 and p99, the maximum, and how many requests are above a threshold (`--threshold N`
tokens, default 200000). Per price unit it also gives the known list estimate of the requests above
the threshold and its share of the selection's total. It takes the selection options and `--prices`
of `runs`, without `--group-by`, and writes JSON or Markdown only.

    python3 audit.py context --db accounting.sqlite --since 2026-10-20T00:00:00Z --format markdown

A request is the word for a sized event: a selected point event with a known input size, above the
threshold when its input size is greater than the threshold. What one event is depends on the
adapter (see Adapters); `size_basis` (`Basis` in Markdown) is the unit of the event:

- `counter_delta` (Codex): the difference between two readings of a cumulative counter. The first
  reading of a file carries everything before it, equal readings are skipped, and a lost reading
  merges two requests. Forks and continued sessions are the exceptions (see Copied Codex counters).
- `response` (Claude): one response. A response whose usage is reported only per iteration is sized
  as the sum of its iterations.
- `router_request` (Router): the size comes from `billedInputTokens`, or from `inputTokens` when the
  row has no `billedInputTokens`.

The percentiles, the maximum and the counts above the threshold of a `counter_delta` group describe
counter differences, which are requests only if the client wrote one reading per request.

The events of the runs listed in `aggregate_detail_overlaps`, where an aggregate sits beside the
requests of one provider, run and model, are in neither the sizes nor the totals. Also, selected
aggregates and point events of unknown input size are left out of the sizes and counted under
`excluded`. Amounts are known list estimates, not billing, kept apart per price unit. The shares
bound the true values only when `complete` is true, which asks for a status other than `partial`,
no unpriced event, no aggregate crossing the selection boundary and nothing under `excluded`;
otherwise they are lower bounds computed from known amounts.

`complete` is also given at the top level, the same value, so it is there when `totals` is empty.

### List estimate by token category

`categories` splits the list estimate into fresh input, cache reads, cache writes and output, per
price unit and per provider and model, with each category's tokens and its share of the total. It
takes the selection options and `--prices` of `runs`, without `--group-by`, and writes JSON or
Markdown only.

    python3 audit.py categories --db accounting.sqlite --since 2026-10-20T00:00:00Z --format markdown

A range comes from price tiers a record cannot choose between and from cache writes of unknown
lifetime. `at_min` is the split in the cheapest reading of each event and `at_max` the split in the
dearest, so the four categories add up to the total's `known_min` and `known_max`; a category's
`at_min` can exceed its `at_max`, so the two are readings, not a range. In Markdown, a unit whose
total is a range shows both readings, each with its own share, and the group table prints
`<at_min> at min, <at_max> at max`.

- Tokens: fresh input is the input total less cache reads and cache writes; cache write tokens
  include every lifetime (5-minute, 1-hour and unknown); output is the output total as recorded.
- A share is a fraction from 0 to 1 of the total at the same end (`share_at_min` of `known_min`,
  `share_at_max` of `known_max`), null when that total is 0. It is not a bound on the true share.
- Service multipliers are inside each category and apply only to events of the `claude_code`
  client: `fast` speed doubles the amount and geo `us` multiplies it by 1.1.
- The sums are exact within `Decimal`'s 28 significant digits, which the price books shipped with
  the tool (short decimal rates) stay well inside; rates given as long binary floats with very large
  token counts can differ in the last digit.

Events of the runs listed in `aggregate_detail_overlaps`, known zero usage and events the book
cannot price are left out; unpriced events are counted. `complete` is true when the status is not
`partial`, no event is unpriced and no aggregate crosses the selection boundary; otherwise the
amounts are known amounts only.

## Importing your own logs

`workflow-auditor` alone does the first of these when there are no sources yet, then the other two for
the last 7 days. Run them apart to edit the sources before importing, or to choose what to report:

```bash
python3 audit.py init-config
python3 audit.py ingest
python3 audit.py report
```

These use the tool's own folder, `~/.workflow-auditor`. It holds `sources.json`, the configuration
`init-config` writes, which you may edit (Windows roots, repository aliases, roles, price book), and
`history.sqlite`, the database `ingest` fills. `WORKFLOW_AUDITOR_HOME` moves the folder: set it to an
absolute path or one that starts with `~`, and move there everything the folder holds. To back it up,
copy the whole folder. Do either while no `ingest` is running. To start over or remove your data,
delete it; the database can keep history whose logs are gone, so that history can be lost.
`init-config` makes the folder private to you; one that was already there keeps its permissions.

A query or `html` without `--db` reads that database and says which on stderr.

With paths of your own, `init-config` takes `--output`, and `ingest` takes `--config` and `--db`, both
or neither: a second configuration over one database retires what the first registered.

```bash
python3 audit.py init-config --output my-sources.json
python3 audit.py ingest --config my-sources.json --db data/my-workflow.sqlite
python3 audit.py report --db data/my-workflow.sqlite --group-by repo,provider,role --format markdown
```

`init-config` registers the Claude Code and Codex folders it finds, by default `~/.claude/projects`
and `~/.codex/sessions`, or `$CLAUDE_CONFIG_DIR/projects` and `$CODEX_HOME/sessions` when those
variables are set and not empty. It prints what it registered and what it did not find. A folder
that is not found is left out; when neither is found, both defaults are registered anyway so the
report shows them missing. A folder that exists but is still empty is registered too, and is
reported as having no matching files until it fills. Add Windows roots explicitly if clients run
there; both `C:/Users/...` and `/mnt/c/Users/...` are accepted.
`ingest` checks the configuration before it creates or opens a database. It reads the sources and
writes only the chosen database. A root that is missing or first has no matching files is reported
as partial coverage. Re-importing replaces observations of the same file and deduplicates copies
by accounting identity.

`ingest`, like the bare command, reads only the files that changed since they were stored. A file
counts as changed when it was replaced, or its size, modification time or change time differs, or
those of its `.zst` or its `.meta.json`; when it changed less than two seconds before it was read; and
when a working folder in it now belongs to another repository. A file that failed, or that was absent
and came back, is read too. Every file is read once more after a new version of the code that reads
the logs, of Python (3.13 to 3.14, not 3.14.1 to 3.14.2), or once `.zst` files can be read; a changed
setting reads again the files of the sources it affects. Prices, roots, patterns and roles in the
accounting are not such settings. The receipt counts the files read in `imported_files` and the
others in `unchanged_files`, so `"imported_files": 0` beside it is not a failure.
`ingest --full` reads every file again. Its receipt shows `unnoticed_changes` only when a file that
an ordinary `ingest` would have left out was stored differently: that is a fault to report, unless
another `ingest` with other settings was running.

`report` and `compare` open the database read-only. Keep generated
databases and reports out of version control; `data/` is ignored for that purpose.

A further source registration inside `sources`:

```json
{
  "name": "my-glm-attempts",
  "kind": "glm_report",
  "roots": ["/path/to/project/agent-runs"],
  "pattern": "**/report.json",
  "rotation_policy": "retain",
  "repo": "my-project",
  "provider": "z.ai"
}
```

Do not register an aggregate view and the detailed logs of the same run as primary sources. The
auditor holds back overlaps it can identify by provider, session and model; it cannot find
duplicates across systems that share no identity. The `router` adapter corroborates by default and
adds nothing to totals.

## Dates, roles, agents and the agent tree

Dates need an explicit zone: `2026-10-20T07:00:00-03:00` is `2026-10-20T10:00:00Z`. Ranges are
half-open, `[start, end)`. A detailed token record is placed at its own timestamp; tokens are never
spread over minutes.

```bash
# Find the identifiers recorded in a period.
python3 audit.py report --db data/my-workflow.sqlite --repo my-project \
  --since 2026-10-20T00:00:00Z --until 2026-10-21T00:00:00Z --group-by agent,role

# One role; repeated filters of the same kind combine with OR.
python3 audit.py report --db data/my-workflow.sqlite --repo my-project --role reviewer --group-by agent

# One agent and its known descendants.
python3 audit.py report --db data/my-workflow.sqlite --agent 'claude:SESSION:AGENT' \
  --descendants --group-by agent,role

# Two periods under the same activity method.
python3 audit.py compare --db data/my-workflow.sqlite --repo my-project --group-by role \
  --before-start 2026-10-16T00:00:00Z --before-end 2026-10-18T00:00:00Z \
  --after-start 2026-10-18T00:00:00Z --after-end 2026-10-20T00:00:00Z --format markdown
```

### Task labels

To answer what one task cost, write a labels file of your own (`examples/history/labels.json` is a
synthetic example) and pass it with `--labels`; `--group-by label` groups by it and `--label NAME`
keeps one task (NAME must name a label in the file, or be `unlabeled`). The labels file is your own
configuration, and labels never change totals: they only group and filter.

```bash
python3 audit.py report --db data/my-workflow.sqlite --labels my-labels.json --group-by label,provider
```

A label is a `name`, a half-open `[since, until)` window whose timestamps need an explicit offset,
and optional exact-match lists `repos`, `providers`, `roles`, `agents`, `runs` and `models`. For a
task that spans several windows (a GLM run in one, two reviewer agents in another, the
orchestrator's main thread in a third), use `any_of`: a nonempty list of such window-plus-filter
rules, of which the event must match any one; it cannot be mixed with the flat window and filters.
A point event matches by its own time, an aggregate only when its whole interval lies inside the
window, and an event with an unknown time matches none. The first matching label in file order
wins; an event matching no label is `unlabeled`, a name reserved in any letter case. Assignment
ignores the report's window and filters, which apply exactly as without `--labels`.

Overlap withholding is decided on the selected events, so `--label A` can show a run that the
unfiltered report withholds because its aggregate sits under another label. With `--labels`,
coverage carries the file's SHA-256, per-label event counts over the selection (a label that
matched nothing still shows, and the counts include rows that overlap withholding keeps out of the
groups), and the counts of `unlabeled` and multi-matched events; the Markdown report repeats the
last two in one line.

### Series over calendar periods

```bash
python3 audit.py series --db data/my-workflow.sqlite --repo my-project \
  --since 2026-10-20T00:00:00Z --until 2026-10-27T00:00:00Z --every day --tz America/New_York
```

`series` gives the report's figures for each consecutive period over the range: `--every` takes `day`,
`week` (Monday 00:00), `month` (the 1st), or `<n>min`/`<n>h` with n dividing 60/24. Boundaries are
local wall-clock times in `--tz` (an IANA name or a fixed `+HH:MM` / `-HH:MM` offset; write a
negative offset attached, as in `--tz=-03:00`), so a DST day can be 23 or 25 hours long,
a repeated local hour is two periods and a skipped one has no period; the first and last period are
clipped to the range. Each period applies the report's rules unchanged, including withholding
aggregates that cross a period edge; more than 10,000 periods is refused.

Filters of different kinds combine with AND. `--agent` takes a full ID or a `:`-separated suffix;
use the full ID to avoid matching several instances. `--descendants` walks the **known**
descendants without repeating nodes; cycles and contradictory parents are reported, and missing
relations are not reconstructed.

`repo_aliases` maps folder prefixes, clones and worktrees included, to stable names; the most
specific prefix wins. Without an alias or an explicit `repo`, the Git root of the recorded working
directory is used, and otherwise the repository is `unattributed`.

Roles come from configuration and native metadata only, never from reading prompts. `agent_roles`
assigns a role by full agent ID. Claude subagent types `reviewer`, `implementer` and `scout` map to
those roles; `type_roles` maps any other `agentType`. The main session is labelled `lead` by
structure. `general-purpose` stays `unknown` unless configuration assigns it.

## Agent-hours

Three agents that each work for one hour make **3 agent-hours**, though one hour of project time
passes. Intervals of one agent are unioned; distinct agents add up, the parent's own work included;
a parent that only waits for its children adds nothing. Cost per agent-hour measures intensity, not
efficiency per result: a slower agent can look cheaper per hour.

There are two methods, and a comparison must use the same one in both periods:

- `--activity buckets`, the default: each timestamp occupies a 600-second UTC bucket. Buckets of
  one agent are unioned and those of different agents add up, clipped at the window's edges. **It
  is an approximation**, not measured run time, CPU time or human work. `--bucket-seconds 300` or
  `900` shows the sensitivity.
- `--activity observed`: only intervals marked `activity_basis: "own"` in `normalized` input. They
  must measure the agent's own activity; parent durations that include waiting for children are
  not imported, and a session's wall-clock span is not read as activity.

A GLM `report.json` or a stream's final `modelUsage` gives token totals but no agent-hours. The
total and the rates that depend on it are then `null`, and the known subtotal stays available.
Wall-clock time never fills the gap. An aggregate crossing a window edge is withheld from tokens
and prices, never prorated. Boundary withholding alone gives `ready_with_missing_metrics`;
integrity failures still give `partial`. Crossing aggregates contribute only their own evidenced
activity, clipped to the window. Without usable activity evidence they keep agent-hours, project
hours and parallelism blank, while known activity subtotals remain visible.

Groups by model, provider, role or repository can share one agent's bucket, so the global summary
is computed separately; `group_activity_totals_are_additive` says whether the rows may be added.

## Adapters

| `kind` | Source | Unit and limits |
| --- | --- | --- |
| `claude` | Native JSONL under `.claude/projects`, with the `.meta.json` sidecar | One response. Progressive blocks and copies are merged. Roles from `agentType` or explicit maps. |
| `codex` | Native rollout JSONL, plain or `.jsonl.zst` | Delta of cumulative counters; keeps the first identity and native parent links. Unresolved counter resets are reported. Copied counters are not counted again. |
| `glm_report` | `report.json` of registered attempts | Total per session plus attempt start. Distinct resumes are not merged. No per-agent activity. |
| `claude_stream` | `--output-format stream-json` with `result.modelUsage` | Final total per model, helper models included once. No time detail. |
| `router` | JSONL of requests with ID and tokens | Corroborating by default, left out of totals; primary only for an exclusive source of known coverage. |
| `normalized` | JSONL events in the `workflow_auditor.model.Event` schema | Input for explicit measurement and the synthetic demo. |

What counts as one event depends on the adapter and is listed in `event_units`; it is not a plan
prompt, a tool call or a human turn. Client and provider are kept apart: Codex running GLM is client
`codex` and provider `z.ai`. The attribution basis (registration, native metadata, or inference from
the model name) is published; it does not prove which account was billed. The provider of a Codex turn
is, in this order, the registration's, z.ai when its model starts with `zai-coding/`,
the last one the rollout's settings records name, the session's, and the one the model's family suggests.

### Source issues of Claude and Codex files

A Codex `token_count` with `info: null` and `rate_limits` is a `missing_counter_identity` issue
only when model output, or a tool's result, comes before it in the file and no readable counter
follows it before any counter reset. Otherwise nothing is reported.

An issue can carry `when: [low, high]` in `coverage.source_issues[]`: UTC epoch seconds, inclusive,
`null` for an open side, estimating when the skipped record could have changed a figure. An issue
without it can affect any date. It comes from the timestamps around the record, or the file's
modification time when no event follows, with ten minutes more on each side where those are less
certain. It is widened when other files hold the same responses, the same run or a fork of it, and
has no end when the file does not say which Codex session it holds. It
can miss a line that cannot be read and was written far out of time order, and copies of a response
that carry different times. An unreadable line does not name its session: in a Claude file that
holds several, one whose only line was lost is not widened over what it shares.

`report` and `series` withhold totals for an issue unless its `when` lies wholly outside the dates
of the selection: before `--since`, or at or after `--until`. Each series period is judged by its own
dates; `runs`, `context`, `categories` and `compare` follow the same rule. Only dates excuse an
issue: a repository, model or agent filter never does. With `--descendants` every issue counts,
because a lost record of any date can remove the link that makes an agent a descendant. Issues
stored by an earlier version get their `when` at the next ingest of their file; those of a file that
is no longer there stay without it.
`coverage.source_issues[]` still lists every issue; `coverage.source_issues_outside_selection`, and
the same field in a series period, counts those outside and is present only above zero.

### Compressed Codex rollouts

Codex compresses cold rollouts from `X.jsonl` to `X.jsonl.zst`. Both are forms of one source, named
`X.jsonl` in receipts, issues and acknowledgments, with the digest and line numbers of the
uncompressed content, so compressing a rollout changes no figure. Under a `codex` registration the
pattern also matches the name with `.zst`. When both forms are there the newer one is read, the
plain one on a tie, and the plain one also when the newer `.zst` fails; the source then carries
`compressed_form_unreadable`, which makes the report `partial` because figures may have gone down.
A damaged or truncated `.zst` alone is a failed import that keeps the previous snapshot. Codex
writes no checksum in its `.zst` files, so some damage passes unnoticed. Without zstd, or with
`*.zst` excluded, an older plain file beside a newer `.zst` is read, and figures may be lower.
Without zstd the source then carries `newer_compressed_form_unread`, which makes the report
`partial` and cannot be acknowledged; an exclusion raises nothing. An
`exclude` pattern matching `X.jsonl` drops both forms; one matching only the `.zst` name, such as
`*.zst`, drops that form and retires nothing already captured. Compressing a rollout, or a change in
either form, makes the next ingest read it again.

Reading `.zst` needs `compression.zstd`, in Python 3.14 when it was built with it. Without it:

- A rollout captured earlier is rotated, as any deleted file; what it gained since the last ingest
  is not seen.
- A rollout never captured is counted per registration as `zstd_unavailable`, which makes the report
  `partial` and cannot be acknowledged. Reports and the ingest receipt say how many. Ingest with
  Python 3.14, or exclude `*.zst` to leave them out.

The next ingest retires rows where an earlier version imported a `.jsonl.zst` as raw bytes.

Upgrading changes figures: compressed rollouts, left out in silence by earlier versions, now raise
Codex totals at the next ingest, or make the report `partial` without zstd. A root registered as one
file, plain or `.zst`, that changes form is not supported.

### Copies of one Claude response

A resumed Claude Code session rewrites earlier responses into its own transcript under its own
session ID. Copies of one response with the same accounting counters are counted once and given to
one owner, chosen in this order:

1. The earliest timestamp wins.
2. On a tie, a tied run that holds everything another tied run holds, and adds only responses at or
   after that run's latest one, is a copy and drops out.
3. Among the runs still contending, the one whose own activity began first wins: its earliest
   response that no other contending run holds.
4. Last, the smallest attribution tuple wins.

Reassigned copies are reported as `copied_responses_reattributed` and do not lower trust. Copies
that differ only in a known `speed` or `inference_geo` are kept unpriced and listed under
`coverage.speed_geo_mismatches`. Any other difference between copies (counters, client, provider,
model, or attribution outside these rules) is a conflict and makes the report `partial`. A Claude
row without `message.id` or `requestId` is a `missing_response_identity` issue.

### Copied Codex counters

A rollout can start with a total that another rollout already recorded. In a fork (`forked_from_id`
in its first `session_meta`), a counter its parent also holds is not counted; only for this
comparison a null cache write equals 0. In a file whose first total is above that request's
`last_token_usage`, only the request counts; without a usable `last_token_usage` the whole total
counts. `coverage.copied_codex_history` and `coverage.continued_codex_sessions` report these for the
whole database, not only the selection; `input_tokens` is what the copied counters would have added,
and a first counter above its request adds only the request. A fork with no observation of its
parent session counts everything and raises `fork_parent_missing`; a continued file whose starting
counter is not observed raises `counter_base_missing`. Both are source issues.

A database that holds such rows moves to schema version 2, which earlier auditors refuse. Codex files
are parsed again at the next ingest. A rotated Codex file imported by the earlier adapter cannot be,
and makes the report `partial` with an adapter-version mismatch, because it may hold copied history.
A retired Codex file imported by the earlier adapter cannot be restored once its file is gone.

## Prices, coverage and statuses

The price books ship inside the package, in `workflow_auditor/prices/`. The file `PRICE_BOOK` there
names the book in force, in one line:
`prices-YYYYMMDD.json`. That book is a dated list-price book, never updated from the Internet, and
`init-config` writes `"price_book": "in-force"`, which means that book, looked up at each ingest.
A configuration written before the books moved there names one at the repository root: set its
`price_book` to `in-force`.
Each model in the book names its source and the date its rates were read. A database stores the
rates it was ingested with, so a new book applies from the next ingest, or at once with `--prices`.
Moving the pointer to a new book is one line; the tests that pin the rates of the book in force
(`tests/test_price_book.py`) change with the rates. Earlier books stay for revaluing under them; the
shipped example uses `prices-20261022.json`, whose date its expected output names.
`--prices other-book.json` revalues the same selection under another book. The configuration's
`price_book` and `--prices` both take `in-force`, the bare name of a shipped book
(`prices-20261022.json`, unless a file of that name is where the path would lead) or a path. Each
model declares rates per million tokens and a unit; USD and credits are never added together. Models without a
rate stay unpriced and keep their tokens; GLM has no invented dollar rate. For Claude Code, fast
mode doubles the rates and `inference_geo: "us"` multiplies them by 1.1. A response with known zero
usage is priced at 0. CLI-reported cost, list equivalent, billed money and quota deduction are
separate fields; the last two stay `null`.

When a price book leaves events unpriced, `coverage.unpriced_models` names each provider and model
with unpriced events, its known token subtotals and the reason; the Markdown report lists the same
models beside its unpriced-events count. A report made without a price book looked nothing up, so it
names no models; `summary.unpriced_events` still counts them. A model missing from the price book is
the usual cause after a new release.

Input totals include fresh, cache-read and cache-write tokens; output totals include reasoning
when the source reports it. A missing fresh-input or output counter stays unknown rather than zero,
with one exception: a stream's final `modelUsage` reads absent input, cache-read and cache-write
counters as 0, and its output still stays unknown. Absent Claude cache-read and cache-write
counters, in transcripts and GLM attempt reports, also read as 0 (an absent cache write reads as
the sum of its 5-minute and 1-hour breakdown when that is present), and router rows always carry a
cache write of 0. Absent Codex counters and router cache reads stay unknown. Context-dependent
rates, or cache writes without a known TTL, produce a range.

Reports publish coverage, source hashes, missing counters, attribution and conflicts; they never
include transcript text. Statuses:

- `ready`: the selection has every supported metric within the registered sources.
- `ready_with_missing_metrics`: some metric is missing, such as activity or a price.
- `partial`: a source, reconciliation, time or import problem. Known subtotals are shown, and
  totals and rates that would imply full coverage are withheld, agent-hours, project hours and
  parallelism included. A problem in a primary source can withhold rates for other selections of
  the same database; that is a deliberate, conservative choice. Source issues do not when their
  `when` lies outside the dates (see "Source issues of Claude and Codex files").

Under a `partial` status, `report` and `series` (text and Markdown) say what withholds the totals:

```text
Status      partial: complete totals withheld, known subtotals shown
            1 record in 1 file could not be read (Oct 20 2026 09:55 to Oct 20 2026 10:15 UTC), so
            some use may be missing, dated later or counted under another model.
            Nothing to fix; acknowledge it to release the totals (README, "Acknowledging a source
            issue").
```

Each cause has its effect ("may be higher", "may be missing", "may be wrong either way") and what to
do. At most three are shown, then "and N more"; `--format json` lists every issue. The dates run
from the earliest to the latest the issues can affect, "up to" or "since" when a side is open (no
date when both are), in UTC or in the zone of `series --tz`. Acknowledged issues and issues outside
the dates are not causes. Under `ready_with_missing_metrics` the lines name what is missing. The
Markdown of `runs`, `context` and `categories` points to `report` with the same options.

Queries read one SQLite snapshot, each file's update is transactional, and an interrupted import
keeps the report `partial`. One importer runs at a time; this is not a concurrent multi-host
collector. A database written by an earlier version keeps its import-time decisions until it is
re-imported.

### Acknowledging a source issue

To accept one skipped-record gap, re-ingest first, then take the source file's SHA-256 and its
exact stored path, registration, issue code and line. The path, code and line come from
`coverage.source_issues[]` in the report JSON, where the path is the key `source` and
`registration` is the configured source's `name`. Report Markdown shows only a count of
issues, so use the JSON to find them. Supply a separate file per invocation:

```json
{
  "schema": "workflow_auditor.acknowledgments.v1",
  "acknowledgments": [{
    "registration": "synthetic",
    "path": "/path/to/synthetic.jsonl",
    "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    "code": "invalid_json",
    "line": 2,
    "reason": "Accepted skipped synthetic record"
  }]
}
```

```bash
python3 audit.py report --db data/my-workflow.sqlite --acknowledgments my-acknowledgments.json --format markdown
```

`report` and `series` accept the option; `compare` does not. Configuration is explicit on every
invocation and is never persisted or discovered. An empty list behaves like omission. Each entry
acknowledges one exact issue, limited to `invalid_json`, `json_record_not_object`,
`invalid_accounting_record`, `missing_response_identity`, `missing_counter_identity`,
`router_request_id_missing`, `fork_parent_missing` and `counter_base_missing`. Reasons are never
included in reports.

Matching uses the captured database snapshot, without checking live files. If a file grows after
ingest, its new live hash lapses against the stored snapshot; re-ingestion also lapses an old
digest while the issue remains. A repaired or absent issue is unmatched (`issue_absent`);
lapsed and `issue_absent` disclosures show
`stored_registration` and `stored_sha256`, which can be used to correct the entry. Retained files
match only when the captured snapshot verifies.

Matched issues remain visible but stop blocking totals. In
`coverage.acknowledgments.source_issue_counts`, `acknowledged` and `effective_blockers` count only
issues inside the dates, so `total` is their sum plus those outside; `unknown_usage_accepted` is true
only when an acknowledged issue is inside. With acknowledgments, `ready` means all
supported metrics are available subject to the accepted gap; `ready_with_missing_metrics` still has
metric limits; `partial` still has another integrity blocker. Released totals use unchanged recorded
amounts, and unknown usage may be missing; after `fork_parent_missing`, copied usage may also be
counted more than once. Acknowledgments supply no missing counters, prices or activity and do not
undo boundary withholding. Lapsed or unmatched entries release nothing. Markdown qualifies affected
statuses and discloses identities and the file digest.

### Deleted files and retained history

A deleted file keeps counting when its captured receipt and stored observation count verify.
Each registration's `rotation_policy` defaults to `retain`; `require_present` keeps deletion a
collection failure. An explicit file root rotates only while its parent folder is present and
readable. A missing or unhealthy directory remains a collection failure for its own files.
An emptied folder stops failing with `no_matching_files` only when selected captured history
qualifies; an empty first import, excluded history or a corrupt receipt cannot qualify.
Parser and provenance problems keep their trust effects, including after retention. A deleted Codex
rollout keeps the provider an earlier version gave its turns: with a `zai-coding/` model it is listed as
`attribution_mismatch`; with settings records that changed the provider nothing shows it, because that
version did not store them. When the same log is then read from another path it counts once, as an
`identity_conflict`, and either provider may be the one shown.
Removing a root from the configuration retires its root failures and failed-import placeholders
that no remaining root selects. Re-adding a missing root makes its failure visible again.
A failed import whose file is then deleted stays unavailable while selected. A first-empty folder
that later goes missing lists both `no_matching_files` and `registered_root_missing`.
The ingest receipt counts all registered source rows still unavailable after the ingest finishes.

Removed or renamed registrations become inactive: reports disclose their captured files and
stored observations separately, excluding them from active totals. Removing or renaming a
registration never migrates its history or silently reactivates it. Restoring its name makes
the history eligible for the ordinary lifecycle again.

WSL UNC spellings (`\\wsl$\...`, `\\wsl.localhost\...`) are not mapped to POSIX paths.
Paths under `/mnt/<drive>` are case-folded. In a case-sensitive Windows folder, a deleted explicit
file stays a collection failure instead of rotating. These rules were checked on Python 3.12.
From Python 3.13, a pattern ending in `**` also matches files; re-check membership on newer Python.

Out of scope for now: continuous capture, balance and invoice reconciliation, automatic joins
between clients without shared IDs, accepted outcomes, quota accounting and a web dashboard.

## Status and roadmap

This is an early version. Its author uses it on Linux and WSL2 across their own repositories. The
accounting rules are reviewed and tested; commands and output fields may still change.

Delivered: rotation retention with verified receipts, emptied-folder suppression, inactive history
disclosure, coverage gaps judged by the dates of a report, an installable package and the visual report.

Planned, roughly in this order:

- **Periods that cross a boundary.** Aggregates that span a report's edges will be disclosed with
  their known subtotals.
- **Outcomes.** Agent-hours will be linked to accepted results, such as merged changes and
  approved reviews, so workflows can be compared by what they deliver, not only by intensity.
- **Quota pace.** A view of where a weekly limit went, against a linear pace through the week.

## Publishing safely

Before pushing, run both checks from the repository root:

```bash
python3 tools/check_public.py --terms /path/outside/the/repo/private-terms.txt
bash tools/check_secrets.sh
```

`check_public.py` reads every blob reachable from any ref or staged; every path name in a commit,
in a tree that a tag or ref points to, or in the index; every ref name; and the headers and
messages of commits and annotated tags, a merged tag included. It fails on:

- home-folder paths in Unix, macOS, Windows, WSL and UNC forms, URL- or JSON-escaped, `~name/` and
  Claude Code project-folder names, unless the folder name is a placeholder such as `user`; and
  paths inside the root account's home folder, in plain form only: the form without the trailing
  slash, the JSON-escaped form and the project-folder name of a root session are not matched;
- email addresses other than `<name>@users.noreply.github.com`, `noreply@anthropic.com` and
  `<name>@example.com`, `.org` or `.net`, and author, committer or tagger emails that are not one
  of those;
- any term from a private list kept outside the repository, in any case, also inside an allowed
  email address. Write a compound name with a separator (`hidden-project`): it then also matches
  `hiddenproject`, `HiddenProject` and `hidden_project`. A term inside a longer lowercase word is
  not matched: `hiddenprojects` and `myhiddenproject` pass, while `HiddenProjectRunner` is flagged.

It matches patterns, so it is a guard, not proof. Blobs, path names and ref names are read as
UTF-8, and commit and tag headers and messages as UTF-8 and in their declared encoding, so text in
another encoding or compressed is not seen, nor is content kept outside Git, such as Git LFS
objects; and a name missing from the list gets through. It ignores replace refs, since a push sends
the original objects. `--repo` must be the top-level folder of a repository, and the environment
variables that point Git elsewhere (`GIT_DIR` and the like) are ignored; `GIT_INDEX_FILE` is not,
since a pre-commit hook sets it to the index being committed.

It exits 0 when clean, 1 on findings and 2 when it could not check, including when no list is
given. Where no list is available, for example in a public CI job, pass `--no-terms`; the check
then says that names were not checked.

`check_secrets.sh` runs a pinned, checksum-verified Gitleaks over every commit.

## License

MIT. See [LICENSE](LICENSE). The page's font, Inter, is under the SIL Open Font License 1.1
(`workflow_auditor/page/inter/OFL.txt`).
