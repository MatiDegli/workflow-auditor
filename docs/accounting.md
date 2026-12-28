# How the figures are made

What an agent-hour is, how copied history is found, where prices come from, and what a status means.

tokens-and-hours is not a continuous collector, a census of every repository on a machine, or a reconciliation
with invoices or subscription quota. Figures in list-price units are equivalents under a dated
price book, not money charged.

## Agent-hours

Three agents that each work for one hour make **3 agent-hours**, though one hour of project time
passes. Intervals of one agent are unioned; distinct agents add up, the parent's own work included;
a parent that only waits for its children adds nothing. Cost per agent-hour measures intensity, not
efficiency per result: a slower agent can look cheaper per hour.

Claude Code also writes short records of its own, such as the notice of a limit, under the model name
`<synthetic>`. No model works in them, so they give no hours by any method; they still count in `events`, at
cost 0, but not in `recorded_events` or `bucketed_events`.

**The default changed: for the same work the hours are now usually lower, and cost and tokens per
agent-hour are higher.** Reports used to count 10-minute blocks and now count the times in the logs. The work
did not change, the method did. With a database that a version of 24 December 2026 or later has updated, the hours
change at once. An older one needs one `ingest` before it has those times: until then all its hours are still
estimated from blocks, as before, and what the logs no longer hold stays so.

For two releases, each report by recorded times also shows the hours by the earlier method, in the text, in
the last section of the page and in the JSON (`agent_hours_by_earlier_method`, in the summary only). It is the
`agent_hours` of the same command with `--activity buckets`. The text and the page leave it out when no event has
recorded times, since the two figures are then the same.

There are three methods, and a comparison must use the same one in both periods:

- `--activity recorded`, the default: the times in the logs of Claude Code and Codex, explained below, and
  the `own` intervals of `observed`. An event without recorded times counts as a block, and the report
  says how many hours are estimated so. `--bucket-seconds` then moves only that part.
- `--activity buckets`, the default before: each timestamp occupies a 600-second UTC bucket. Buckets of
  one agent are unioned and those of different agents add up, clipped at the window's edges. **It
  is an approximation**, not measured run time, CPU time or human work. `--bucket-seconds 300` or
  `900` shows the sensitivity.
- `--activity observed`: only intervals marked `activity_basis: "own"` in `normalized` input. They
  must measure the agent's own activity; parent durations that include waiting for children are
  not imported, and a session's wall-clock span is not read as activity.

Do not compare a figure of one method with one of another. Periods of recorded times can also differ: when over 5%
of the hours of one are estimated, `compare`, `series` and the page say "These periods do not use the same kind
of times; compare them with --activity buckets." In the JSON of `compare` and `series` that is
`activity_warning`, or `null`. It is not said when every period is wholly estimated.

A GLM `report.json` or a stream's final `modelUsage` gives token totals but no agent-hours. The
total and the rates that depend on it are then `null`, and the known subtotal stays available.
Wall-clock time never fills the gap. An aggregate crossing a window edge is withheld from tokens
and prices, never prorated. Boundary withholding alone gives `ready_with_missing_metrics`;
integrity failures still give `partial`. Crossing aggregates contribute only their own evidenced
activity, clipped to the window. Without usable activity evidence they keep agent-hours, project
hours and parallelism blank, while known activity subtotals remain visible.

Groups by model, provider, role or repository can share the time of one agent, so the global summary
is computed separately; `group_activity_totals_are_additive` says whether the rows may be added.

[`outcomes`](commands.md#what-each-merged-change-took) divides hours by merged changes, and counts no hour in
another way. Its lines add up to the total of the dates: when two of them share time of one agent, as when
labels divide its work or it works in two repositories, that time is in the first. Hours for each merged change
say what the merged work took, not how good it is. A merge is what Git shows, not a person's acceptance, so `accepted_outcomes` in `report` stays `null`.

### Hours from recorded times

Each answer counts from the prompt or tool result it replies to until its
last block, or until the results of the tools it called. Each moment of an agent is in one figure
only, the first of these that holds it:

| In JSON | What it holds |
| --- | --- |
| `agent_hours` | Active hours: the two figures below together. `null` when the total is withheld; `known_agent_hours` stays. |
| `recorded_agent_hours` | The part that comes from recorded times. |
| `recorded_events` | How many events have recorded times, those that took no time included. |
| `bucketed_agent_hours` | The part that is **estimated**: `bucketed_events` events have no recorded times, for example because their logs were deleted before this version read them, and count as blocks. |
| `shell_wait_agent_hours` | Not active: commands that sleep or poll until something else ends (`sleep`, `tail --pid`, `gh run watch`). |
| `unclear_agent_hours` | Not active: what a tool took beyond its first 10 minutes. |

When `agent_hours` is `null`, each of the other figures is only the known part too, and the text says
"known" beside it.

An answer dated outside the dates of a report, or of a period of a `series`, gives the part of its hours
that is inside them. Its tokens and cost do not count there, so cost per agent-hour comes out lower.
A row with **0 events** holds only such answers: they worked, slept or ran a tool inside the dates.

Time between turns, waits for other agents and the wait for the reply to a question are in none of them. These
hours have limits:

- **A slow tool looks like a person who has not answered.** The logs do not record how long an
  approval took. So a tool counts for 10 minutes at most: tests of 30 minutes count 10, with 20
  unclear, and an approval given after 5 minutes counts those 5.
- **One `sleep` makes its whole command a wait.** `sleep 3; run-tests` counts no test time. Tests that
  run in the background while the agent sleeps count as waiting; the same tests in the foreground
  count as active.
- A wait inside a script, or a `wait` of Codex for a running cell, counts as active.
- A computer that was suspended can add up to one hour to an answer and 10 minutes to a tool.
- The days of a `series` add up to the whole, except where midnight falls inside a block, as in zones at
  45 minutes past the hour. The block then counts only in the day of its event. In the other day, a wait
  or an unclear rest that it covered counts as such, so those figures can add up to more than the whole.
- `group_activity_totals_are_additive` speaks of `agent_hours` only: the other figures of the groups
  can add up to more than the summary's when an agent works in several groups.

## Copies of one Claude response

A resumed Claude Code session rewrites earlier responses into its own transcript under its own
session ID. Copies of one response with the same accounting counters are counted once and given to
one owner, chosen in this order:

1. The earliest timestamp wins.
2. On a tie, a tied run that holds everything another tied run holds, and adds only responses at or
   after that run's latest one, is a copy and drops out.
3. Among the runs still contending, the one whose own activity began first wins: its earliest
   response that no other contending run holds.
4. Last, the smallest attribution tuple wins.

Reassigned copies are reported as `copied_responses_reattributed` and do not lower trust. Other
copies are reported in the same way when only the repository found for their folder differs, because it
changed between the first readings of each; the first name in alphabetical order gets the work. Outside
Codex, that needs copies that recorded one same folder: with different folders they conflict. Copies
that differ only in a known `speed` or `inference_geo` are kept unpriced and listed under
`coverage.speed_geo_mismatches`. Any other difference between copies (counters, client, provider,
model, or attribution outside these rules) is a conflict and makes the report `partial`. A Claude
row without `message.id` or `requestId` is a `missing_response_identity` issue.

## Copied Codex counters

A rollout can start with a total that another rollout already recorded. In a fork (`forked_from_id`
in its first `session_meta`), a counter its parent also holds is not counted; only for this
comparison a null cache write equals 0. In a file whose first total is above that request's
`last_token_usage`, only the request counts; without a usable `last_token_usage` the whole total
counts. `coverage.copied_codex_history` and `coverage.continued_codex_sessions` report these for the
whole database, not only the selection; `input_tokens` is what the copied counters would have added,
and a first counter above its request adds only the request. A fork with no observation of its
parent session counts everything and raises `fork_parent_missing`; a continued file whose starting
counter is not observed raises `counter_base_missing`. Both are source issues.

Codex files that an earlier version stored without this are parsed again at the next ingest. A rotated
Codex file imported by the earlier adapter cannot be, and makes the report `partial` with an
adapter-version mismatch, because it may hold copied history.
A retired Codex file imported by the earlier adapter cannot be restored once its file is gone.

## Prices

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
(`prices-20261022.json`, unless a file of that name is where the path would lead) or a path. With
`--prices`, Markdown and text say on their first lines that the amounts were revalued, with the book's file name
and date; the visual report gives only the date. Each
model declares rates per million tokens and a unit; USD and credits are never added together. Models without a
rate stay unpriced and keep their tokens; GLM has no invented dollar rate. For Claude Code, fast
mode doubles the rates and `inference_geo: "us"` multiplies them by 1.1. Codex use in Fast or
Ultrafast mode is priced at the Standard rate, because this version does not read the speed of a
Codex request: its list estimate is then too low. A response with known zero usage is priced at 0.
CLI-reported cost, list equivalent, billed money and quota deduction are separate fields; the last
two stay `null`. [`paid`](commands.md#money-paid) shows the money you paid, from a file that you write,
and the list price of the logged use for each unit of what the dates cost.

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

### What another model would have cost

No report can tell. List prices only say what **the same tokens** cost at the rates of another model, and
another model does not use the same tokens. The model and its effort decide how long the answers are and how
many requests the work needs. Later requests carry those answers, so input and cache change too.

For the same tokens, multiply by new rate / old rate. These are the ratios in the book of 2026-12-23:

| From → to | Input, cache writes, output | Cache reads |
| --- | ---: | ---: |
| `claude-opus-5-5` or `claude-opus-5-6` → `claude-sonnet-5-5` or `claude-sonnet-5-6` | 0.5 | 0.5 |
| `gpt-6.1-sol` or `gpt-6.2-sol` → `gpt-6.1-terra` | 0.5 | 0.5 |
| `gpt-6.1-sol` or `gpt-6.2-sol` → `gpt-6.2-astra` or `gpt-6.3-astra` | 4 | 4 |
| `claude-fable-5-2` → `claude-opus-5-6` | 0.5 | 1 |
| `claude-fable-5-2` → `claude-sonnet-5-6` | 0.25 | 0.5 |
| `claude-opus-5-6` → `claude-haiku-5-5`, requests up to 100,000 tokens | 0.025 | 0.05 |
| `claude-opus-5-6` → `claude-haiku-5-5`, larger requests | 0.125 | 0.25 |

Where the two ratios are equal, the answer is the same for all work. Where they differ, take the total and the
cache reads of the old model from [`categories`](commands.md#list-estimate-by-token-category):
`new = ratio × (total − cache reads) + cache-read ratio × cache reads`. An invented example: Fable 5.2 cost
8.08 USD, 1.20 of it cache reads. At the rates of Sonnet 5.6, `0.25 × (8.08 − 1.20) + 0.5 × 1.20 = 2.32` USD.
That is not a saving of 5.76: Sonnet costs the same if it needs 3.48 times the tokens.

Two limits. The Haiku rows need all requests on one side of 100,000 tokens, which `context --threshold 100000`
shows; `categories` does not separate them. And the ratios do not hold for work in fast mode, which has double
rates and which not every model has; no report shows how much of the work was fast.

Between providers there is no answer: tokens are counted in another way, the client sends other instructions
and tools, and this book has no rate between dollars and credits. Between models of one provider, what does answer is a
trial: give similar tasks to both, one [label](commands.md#task-labels) for each, and divide its cost by the
results you accepted. Between providers a trial compares the results and the hours, never the two costs.

## Coverage and statuses

**Coverage you can check.** Missing folders, unreadable lines and conflicting copies change the
report's status instead of silently shrinking the totals.

Reports publish coverage, source hashes, missing counters, attribution and conflicts; they never
include transcript text. Statuses:

- `ready`: the selection has every supported metric within the registered sources.
- `ready_with_missing_metrics`: some metric is missing, such as activity or a price.
- `partial`: a source, reconciliation, time or import problem. Known subtotals are shown, and
  totals and rates that would imply full coverage are withheld, agent-hours, project hours and
  parallelism included. A problem in a primary source can withhold rates for other selections of
  the same database; that is a deliberate, conservative choice. Source issues do not when their
  `when` lies outside the dates (see [Source issues of Claude and Codex files](#source-issues-of-claude-and-codex-files)).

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
