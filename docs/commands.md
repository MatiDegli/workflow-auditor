# Commands

What each command prints and how to choose what it covers.
Commands are written as `python3 audit.py ...`, which runs from a checkout. With the tool installed, write
`tokens-and-hours ...` instead.
`python3 audit.py COMMAND --help` lists every option.

| Command | What it gives |
| --- | --- |
| none | Imports the logs and prints the last 7 days |
| `init-config`, `ingest` | The sources to read, and the import (see [Reading your logs](sources.md)) |
| `report` | Totals for any dates and grouping |
| `series` | The same figures per day; also `1h`, `week` or `month` |
| `compare` | Two periods side by side |
| `html` | The visual report, one file |
| `runs` | The runs with the highest list estimate |
| `context` | How large the requests are |
| `categories` | The list estimate split into fresh input, cache and output |
| `outcomes` | What each merged change took, in agent-hours and list price |
| `quota` | How much of each limit is used, at what pace, and what used it; `--past`: what past weeks left, and what used the newest |
| `note-quota` | Records how much of a limit is used, typed or from Claude Code's status line |
| `paid` | What you paid each provider, from a file that you write, and the list price of the logged use for each unit of what the dates cost |

## One command

```bash
tokens-and-hours    # or, from a checkout: python3 audit.py
```

It imports your Claude Code and Codex logs into `~/.tokens-and-hours` and prints the last 7 days, in
UTC days with today included, by repository, provider and role. An invented example:

```text
Window      Thu Dec 17 2026 00:00 UTC → Thu Dec 24 2026 00:00 UTC
Status      ready

Repository   Provider   Role      Events  Agent-h   Input  Output   List USD   List credits
example-app  anthropic  lead          12      2.0    1.9M   14.4K  1.22–1.51              —
example-app  anthropic  reviewer       6      1.0  960.0K    7.2K  0.31–0.38              —
example-app  openai     lead           6      1.0  240.0K    5.4K          —          19.20
...
Data: /home/you/.tokens-and-hours
Visual page: tokens-and-hours html --output tokens-and-hours.html
All history, by model: tokens-and-hours report --group-by repo,model

Codex, weekly limit      57% used, 44% of the week gone: 13 points above an even pace
Claude Code does not log its percentage; `tokens-and-hours note-quota --help` shows how to record it
```

The last lines are the weekly limits that are known; [`quota`](#how-much-of-a-limit-is-used) says more.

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
python3 audit.py report --db data/example.sqlite --group-by provider,role --activity buckets --format markdown
python3 validate_history.py --fixtures examples/history --db data/example.sqlite
```

Run these from the repository root, since the example's roots are relative to it.
`validate_history.py` compares a database with frozen references: token sums per case in
`history-fixtures.json`, and list-price totals in `cost-fixtures.json`. It opens the database
read-only. It exits 0 when every check passes and no conflict is recorded, 1 when a check fails or
the snapshot holds conflicts, and 2 when it could not check, naming the fixture file, case and key.
Use the same script with your own fixtures to guard an accounting history against regressions.

The report, abridged:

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

These small logs hold answers without the prompts before them, so their recorded times would give Claude Code almost
no hours: `--activity buckets` counts 10-minute blocks instead. A GLM attempt report holds one total per session and no per-agent activity, so its agent-hours
stay unknown and the status says so.

## Choosing what a report covers

- Group by repository, provider, model, role, agent or your own task labels.
- Split any report into hours, days or weeks.
- Reports offer terminal text, JSON or Markdown.

Dates need an explicit zone: `2026-10-20T07:00:00-03:00` is `2026-10-20T10:00:00Z`. Ranges are
half-open, `[start, end)`. A detailed token record is placed at its own timestamp; tokens are never
spread over minutes.

A report with dates reads only the records it needs and counts the others, so a week takes less time and
memory than all history; `--label`, `--group-by account` and `html` read everything. A damaged record stops the reports that read
it: one outside the dates may be found only by a report without them.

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

# Agent-hours from 10-minute blocks, as before, not from the times in the logs.
python3 audit.py report --db data/my-workflow.sqlite --repo my-project --activity buckets
```

Agent-hours come from the times in the logs. What they count and leave out, and why they are lower than those of
earlier versions: [Agent-hours](accounting.md#agent-hours). `html --activity buckets` makes the page with the hours
of blocks.

Filters of different kinds combine with AND. `--agent` takes a full ID or a `:`-separated suffix;
use the full ID to avoid matching several instances. `--descendants` walks the **known**
descendants without repeating nodes; cycles and contradictory parents are reported, and missing
relations are not reconstructed.

Repository names and roles come from the configuration and the logs: see
[Repositories and roles](sources.md#repositories-and-roles).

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

Under the headline, one line shows how much of each weekly limit is used and how that compares with an even
pace; it opens into a bar for each limit, with the reset and the run-out dates. These are the figures of `quota`:
from the Codex logs in the database, and from what `note-quota` recorded in the tool's folder, whichever `--db` is
given. A percentage covers the whole account, also with one tool selected. The closed line gives a run-out date
only from 5 points above an even pace. A page with `--until` in the past has no limits, since they are those of now.

Hours come from the times in the logs, or with `--activity buckets` from 10-minute blocks. Compare the
page only with a `report`, `series` or `runs` that has the same `--activity`. The last section says how the hours
were counted and, for recorded times, what they leave out. The timeline of a run then draws them in about 2,000
steps: its curve shows the most agents at once in each step. The printed hours come from the full times.

The file holds the names of repositories, custom roles, providers and, with `--labels`, tasks. The switch on
the page hides those of repositories, roles and tasks, and only on the screen. To share a report, make it with
`--hide-names`: the file then has none of them, except providers on a short list of public ones. The
limits stay, and one with a name of its own becomes "Limit 1". Model
identifiers stay, and so does the time zone of `--tz`. A name that is a path keeps only its last part, with or
without the option (`org/model` is not taken for a path, nor is a task's name), and the file holds no run or agent identifier and no
log text. A new report is readable only by you; one that replaces an
earlier report keeps its permissions, and any other file is refused. The page's font is Inter, under the SIL
Open Font License (`workflow_auditor/page/inter/`).

## Task labels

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

## Work by change and stage

To see what each change took, from plan to fixes, put a mark in the description of every agent that
you start in Claude Code: `[STAGE BRANCH]`, as in `[review feature/login] Check the form`. STAGE is `plan`,
`write`, `review` or `fix`, in lower case. BRANCH has at most 100 letters without accents, digits, `.`, `_`, `/`
and `-`; `orchestrate` and `unmarked` are not taken as branches. The first mark in a description counts.

```bash
python3 audit.py report --db data/my-workflow.sqlite --group-by change,stage
python3 audit.py series --db data/my-workflow.sqlite --group-by stage --every week \
  --since 2026-10-19T00:00:00Z --until 2026-11-02T00:00:00Z
```

Work takes its change and stage from the first of these that it has:

1. a [task label](#task-labels) whose name is a mark, as `"name": "[write feature/login]"`. It corrects a mark, and serves
   Codex, GLM and old work. It counts only for the work that it matches, not for the agents below, and even when
   another label matches first;
2. the mark of its agent;
3. the mark of the nearest agent above it.

A main session without a mark that has an agent with one below it, at any depth, is `orchestrate`: all its work, never
divided among changes. The rest is `unmarked`. When everything is `unmarked`, a line on stderr says how to write a mark.
An agent without stored work, as one in `exclude_agents`, gives no mark to those below it, and of those above it
only the main session is known.

`ingest` reads the description in the agent's `.meta.json` file and stores only the stage and the branch. A
mark that is added or changed there counts from the next `ingest`, and one already stored stays when both files are
deleted. A database written by an earlier version shows `unmarked` until its next `ingest`, which reads every file
once, as after any new version that reads the logs in another way; no `--full` is needed. Logs deleted before that
have no mark: use a label.

Only `report` and `series` take these two groups: `compare` refuses them, and the other commands have no
`--group-by`. `outcomes`, below, adds what was merged.

## What each merged change took

`outcomes` joins the marks of [the section above](#work-by-change-and-stage) with the merges of your Git
repository. Work without a mark is `Unmarked`, so first put marks in your agents' descriptions. An invented
example:

```bash
python3 audit.py outcomes --db data/my-workflow.sqlite --git ~/code/example-app --since 2026-12-01 --until 2026-12-08
```

```text
Changes merged, from 2026-12-01 until 2026-12-08, not included (UTC)
Only work of example-app; other work: report --group-by repo

Change          Merged  Agent-h  Plan  Write  Review  Fix     List USD  Reviews  Fixes
feature/login   Dec 03      4.2   0.4    1.6     1.2  1.0  18.40–21.00        2      1
feature/export  Dec 05      2.5     —    1.6     0.9    —   9.10–10.30        1      0
fixes/dates     Dec 06      0.8     —    0.5     0.3    —    2.60–2.90        1      0

In these dates                  Agent-h     List USD
Changes merged (3)                  7.5  30.10–34.20
Changes with no merge seen (1)      1.5    5.00–5.60  feature/search
Orchestrate, shared by all          3.0  14.00–16.00
Unmarked                            2.0    4.00–4.40  14% of the hours: not tied to any change
Total                              14.0  53.10–60.20

Per merged change: 2.5 h of its own agents (at least: some work is unmarked); 4.7 h with everything
  in these dates divided by 3.
List prices are estimates, not what you paid. Every figure: --format json
```

The hours and the amounts are those of `report --group-by change,stage`. An hour is an
[agent-hour](accounting.md#agent-hours): two reviewers at work for the same hour make two. With `--git`, only the
work of those repositories counts, as if `--repo` named them; when `--repo` is given too, both apply, and
the rows hold only that work.

- **A row holds all the work of its change, of any date**; "In these dates" holds only the work of the dates, and
  adds up to its total. When the two differ, a line says so.
- **Reviews** and **Fixes** count the agents with that mark of their own. Two at once count two; a second task
  given to the same agent adds none.
- **At least**: some work has no mark, so the changes can have taken more.
- **A change** is a branch with at least one `write` or `fix` agent. A merged branch that was only planned or
  reviewed has a line of its own, no row, and is not counted in the hours for each merged change.
- **Orchestrate** and **Unmarked** are never divided among the changes. "With everything" is the total of the
  dates, with both, for each change merged in them.

**Give `--git` each time**, once for each repository; no configuration can hold it. Without it nothing tells what
was merged: the merge dates and the figures for each merged change are missing (`null` in the JSON, not 0). A
branch counts as merged when the main branch has one of these:

- a merge commit whose first paragraph has the whole name of the branch: `Merge feature/login: the form`, `Merge
  branch 'feature/login'`, `Merge pull request #7 from owner/feature/login`. `feature/login-2` is another branch,
  and `Merge main into feature/login` merges nothing. Beside a name with a `/`, a common word counts only in
  quotes: `Merge feature/login, better docs` does not merge `docs`. In `merge: feature/login, the form`, only the
  first name with a `/` counts;
- a commit whose message has the line `Change: feature/login`. Write it for a squash, a direct commit or a branch
  that you renamed; otherwise that change has "no merge seen".

"No merge seen" says only that: the change can be in progress. A revert is not noticed. The main branch is `main`,
else `master`; `--into BRANCH` names another. When your local `main` is behind, use `--into origin/main`. A shallow
clone lacks some merges, and a line says so.

Of several merges of one branch, the date is that of the first one after its work began, so that a change counts in
one period only. All its work is in that row, also when you use the name again for something else: a line gives the
dates of the first and the last merge. A merge before the first marked work of its branch is not tied to that work,
and is told apart. A branch that came only inside another one has the date of its merge into that one.

**The folder and the work must be of one repository.** `outcomes` takes the names that `ingest` gave to the work in
that folder, in its subfolders and in its worktrees, also deleted ones, with your `repo_aliases`; several names of
one repository make one change. A line says when no work has those names. When an alias gives two repositories the
same name, their work cannot be told apart, and a merge of one can be tied to a branch with that name in the other.

`outcomes` runs one `git rev-list` for each main branch that it tries, which changes no file, downloads nothing and
runs no program that the repository's settings name. It stores nothing of what it reads, and shows only the branch,
the date and the hash of the last commit. When Git refuses a folder, as one of another user, the command stops with
Git's reason.

`--since` and `--until` take a day, in the zone of `--tz`, or a time with its offset. `--labels` and
`--acknowledgments` work as in `report`. When the status is `partial`, the totals and divisions are withheld and
what is known is shown with a "+".

`--format json` has every figure. The hours of each line are in `period`, as `merged_hours`, and are `null` when
they are withheld; `period.lines` has what else is known of each line: its known hours, list prices and tokens.
`merge` tells the state of each change: `merged`, `merged_other_dates`, `merged_only_planned_or_reviewed`,
`merged_before_its_work`, `no_merge_seen` or, without `--git`, `merges_not_read`.

## Use by account

With several accounts of Claude Code or Codex, `--group-by account` shows what each one used:

```bash
python3 audit.py report --db data/my-workflow.sqlite --group-by account,model
```

The groups are "Claude Code, account 1", "Codex, account 1" and so on, and "not recorded" for all other work: that of
GLM, the Router and other providers, and of logs that name no account. `ingest` keeps only a short hash of each account's
id. After an update, the next `ingest` reads each log that still exists once and finds it.

- **Claude Code** names the account in lines of its recent logs. Work is of the account in the last such line before it,
  and before the first one it is "not recorded": an old session can get the line weeks later, when it is resumed.
- When an agent's log gives no account to some work, that work is of the account that the log of its session gives at
  that time. Logs of agents from before about 2026-12-10 name none.
- **Codex** names the account that [created the session](#several-codex-accounts), so work done there after you change
  the account still counts under the old one.
- Work that a log copied from another, as a continued session does, is of the account of the log that made it. In
  some cases the logs do not tell which one that is, and copied work can count under the account of the copy: when the
  first log was never read, when its session went on after it was copied, when the copy has no new work yet, and when
  one session is kept in two folders under two accounts.
- The numbers are of the whole database, whatever the dates of the report. Those of Claude Code go by the earliest work
  that counts under each account. Those of Codex are the ones that `quota` shows, by first reading of a limit; accounts
  without a reading come after them, by earliest work. They can change: when `ingest` reads an older log later, and in
  Codex also when an account without a reading gets its first one.

Only `report` and `series` take this group.

## Series over calendar periods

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

## Runs ranked by list estimate

`runs` ranks the runs of a selection by their known list estimate, per price unit: the total,
percentiles, the share of the costliest tenth of runs, and the top runs (`--top N`, default 10).
It writes JSON or Markdown only.

    python3 audit.py runs --db accounting.sqlite --since 2026-10-20T00:00:00Z --top 5 --format markdown

Amounts are known list estimates, not billing. A run with unpriced events is ranked by a lower
bound. Shares and percentiles bound the true values only when `complete` is true; otherwise they
are computed from known amounts. `runs` takes no acknowledgments file, so its status is that of
`report` without one.

## Context size per request

`context` gives the input size of the requests of a selection, per provider, model and size basis:
the p50, p90 and p99, the maximum, and how many requests are above a threshold (`--threshold N`
tokens, default 200000). Per price unit it also gives the known list estimate of the requests above
the threshold and its share of the selection's total. It takes the selection options and `--prices`
of `runs`, without `--group-by`, and writes JSON or Markdown only.

    python3 audit.py context --db accounting.sqlite --since 2026-10-20T00:00:00Z --format markdown

A request is the word for a sized event: a selected point event with a known input size, above the
threshold when its input size is greater than the threshold. What one event is depends on the
adapter (see [Adapters](sources.md#adapters)); `size_basis` (`Basis` in Markdown) is the unit of the event:

- `counter_delta` (Codex): the difference between two readings of a cumulative counter. The first
  reading of a file carries everything before it, equal readings are skipped, and a lost reading
  merges two requests. Forks and continued sessions are the exceptions (see [Copied Codex counters](accounting.md#copied-codex-counters)).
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

## How much of a limit is used

`quota` shows how much of each limit is used, how that compares with an even pace, and when it would
run out at two paces: the window's average and that of the last 24 hours. Codex writes its limits in its logs,
so run `ingest` first. Claude Code and z.ai do not: record theirs with `note-quota`, below. An invented example:

```text
Claude Code, weekly limit  63% used, 70% of the week gone: 7 points below an even pace
  read 15 min ago        window Sat 19 Dec 14:00 to Sat 26 Dec 14:00
  runs out               it lasts at either pace
  what used Claude Code, by list price (an estimate, of the logged use)
    repository           shop-api 86%   docs 14%
    model                claude-opus-5-6 86%   claude-sonnet-5-6 14%
Claude Code, 5 hours     24% used, resets Thu 24 Dec 14:00
  read 15 min ago
Codex, weekly limit      57% used, 44% of the week gone: 13 points above an even pace
  read 60 min ago        window Mon 21 Dec 09:00 to Mon 28 Dec 09:00
  runs out               at this week's average, about Sat 26 Dec 19:00, 38 h before the reset;
                         at the pace of the last 24 hours, about Sat 26 Dec 03:00, 2 days before the reset
  what used Codex, by list price (an estimate, of the logged use)
    repository           shop-api 65%   billing 27%   unattributed 8%
    model                gpt-6.2-sol 92%   gpt-6.1-sol 8%
A percentage covers the whole account, other machines and chat included; the shares cover only the logs read here.
```

**What used Codex** or Claude Code splits its logged use between the start of the window and the reading, as
`report` does for the same dates, by list price; after a fall of the percentage it counts from the fall. It is an
estimate: how a provider weighs each model is not known, so 65% of the logged use is not 65% of the percentage
used. A model without a price is named and left out; "partial" says what could not be read. A line shows the first
names and adds the others up; `used_by` in JSON has them all, and the roles. The shares are of all the provider's
use, also under a limit with its own name; limits with the same dates show them once. `--live` has none.

`--live` reads Codex's newest sessions instead. With `--live --margin 2` it exits 1 when the limit is used up
or use is more than 2 points above an even pace now, 0 when it is not, and 2 without a reading: a script can
ask it before it starts more work. The percentage covers the whole account, also other machines and chat.
A run-out date is left out when there are too few readings.

`note-quota` records how much of a limit is used: typed, or from Claude Code's status line with
`--status-line`. `note-quota --help` shows the setting to add. From the status line it keeps only percentages
and reset times, in `quota.jsonl` of the tool's folder.

```bash
python3 audit.py note-quota --provider anthropic --used 35 --resets 2027-03-05T18:00+02:00
```

Write your own percentage and next reset: a time that has passed, or is more than one window away, is refused.

`quota` reads that file whichever database `--db` names, and also when there is no database yet.

- **Two sources for one limit.** You can also type a reading of Codex's limit. The newest reading counts,
  typed or from the logs. If it is more than 2 points lower, `quota` says that the use fell, and gives no
  run-out date for that window. A wrong percentage goes away when you type the right one within 10 minutes, or
  when the readings before and after it agree without it. If its reset is more than 10 minutes away from the other one, `quota` shows the
  older reading as "also seen".
- **Several Codex accounts.** When the logs tell of more than one, `quota` shows each one that has an open window on its own, as
  "Codex, account 1" and "Codex, account 2", numbered by their first reading in the database. What used Codex is still
  the logged use of all of them. [How accounts are told apart](#several-codex-accounts). The page of `html` has one card.
- **After a reset** the use is unknown until the next reading. Claude's weekly limit moves on to its next week.
  One window after the reset, the limit is no longer shown.
- **What cannot be read**, such as a damaged row, is said on stderr, and the rest is shown. `quota` exits 2 only
  when something could not be read and no limit is left to show, or when the file that `--db` names cannot be opened as a database.
- In JSON, `source` is `codex_log`, `typed` or `status_line`.

### What past weeks left unused

`quota --past` shows the weekly windows that ended instead: the last 4 of each limit, or `--past N`. An invented example:

```text
Claude Code, weekly windows that ended
  Sat 19 Dec 13:00 to Sat 26 Dec 13:00  40% used: at most 60% was left
    last read            38 h before the reset
                         none of the logged use came after it
    fell                 from 55% to 25% on Mon 21 Dec 05:00
    what used Claude Code, by list price (an estimate, of the logged use)
      repository         shop-api 77%   docs 23%
      model              claude-opus-5-6 81%   claude-sonnet-5-6 19%
Codex, weekly windows that ended
  Sat 19 Dec 23:00 to Sat 26 Dec 23:00  64% used: at most 36% was left
    last read            31 h before the reset
                         22% of the logged use came after it
    what used Codex, by list price (an estimate, of the logged use)
      repository         shop-api 52%   billing 30%   docs 18%
      model              gpt-6.2-sol 100%
  Wed 16 Dec 17:00 to Wed 23 Dec 17:00  read 35%; another began 19 Dec 23:00
  Thu 10 Dec 19:00 to Thu 17 Dec 19:00  read 90%; another began 16 Dec 17:00
  Sun 29 Nov 03:00 to Thu 10 Dec 19:00  no use read: what was left is unknown
  Sun 22 Nov 03:00 to Sun 29 Nov 03:00  100% used: nothing was left
    used up              by Fri 27 Nov 01:00, 2 days before the reset
Another window before the reset means a reset given early or another account:
what was left is then unknown.
A fall means a reset given early, another account or an old value from an idle
session. The use before it is not in the percentage; the shares cover the whole
week.
If a reset came early after the last reading, more was left.
A percentage covers the whole account, other machines and chat included.
The shares cover only the logs read here.
What used a week is shown only for the newest one that ended in the last 28 days
and in which no other window began.
Any other: `report --provider P --group-by repo --since S --until U`; --format
json has them as provider, starts and resets.
```

- **"At most"**: the use after the last reading is not known, so less may have been left. An estimate is never given.
  It is false in one case: the provider gave a reset early after the last reading, and nothing was read again. Then more was left.
  The use is rounded down and what was left is rounded up, so `quota` can show 1 point more for the same reading.
- **"Another began"**: another window of the same limit began before this one's reset. The provider gave a reset
  early, or you used another account. The percentage is the last one read, perhaps days before, and nothing can be said of
  what was left, so no figure is given. "Rose after that" says that this window was still in use then.
  With [several accounts](#several-codex-accounts) known it says which: "probably reset" when sessions of the same account
  began the other window, so its limit was probably reset early, and "account 2 began" when sessions of another did.
  In the second case this window was not cut short, so it has its figure if it was read again later, or was used up.
- **"Fell"**: the percentage went down inside one window. The use before the fall is shown and not added. Of several
  falls, one line gives their number, the first and the last. When nothing higher was read after the last fall, the line says
  "read 40%" and not "40% used": the value can be an old one, from an idle session.
- **"Jumped"**: after a fall, the percentage rose more than 2 points between two readings, to no more than it was before the
  fall. That can be new use, or an old value: an idle Claude Code session keeps showing the one it had. What was left is
  unknown until a later reading settles it: a small step up from there, one above all the others, a lower one or a typed one.
  In Codex's logs only a jump back to the value before the fall counts, as only another account causes it.
- **"No use read"**: at least a week passed between two windows without a percentage above 0. A window that was never
  read above 0% is not listed. Claude Code's windows are known only from the first use of `note-quota`.
- The 5-hour windows are left out, and `--past` does not go with `--live`, `--sessions` or `--margin`.
- **"What used Codex"**, or Claude Code, or one account's logged use: as [without `--past`](#how-much-of-a-limit-is-used), but of the
  whole week, from its start to its reset, also after a fall. It is not a part of the percentage. When another window began before the
  reset, the week has no shares, since whose use it was is not known. A limit with its own name, such as that of one model, has none either.
  "Partial" means that some use may be missing: `notes` in JSON tells what, and so does `report`.
- **"Came after it"**: the part of that same use that was logged after the last reading. It does not say how many points
  they were. It is left out when the shares may not be of all the use: a model has no price, the logs were not read
  whole, or some use has no account or that of another.
- `--labels FILE` adds a line with what each of your [task labels](#task-labels) used. The other shares do not change.
- Windows of one limit can end within 10 minutes of each other. Two of them count as two only when the readings go from one
  reset to the other, back, and again to the other, and the resets are more than a minute apart. A reset that only moves
  a little, or drifts one way, is one window. One case is told wrong: a reset that moved by more than a minute, while an old
  session goes on giving the one before it, counts as two windows.
- In JSON (`workflow_auditor.quota_past.v1`), `left_percent_at_most` is null when nothing can be said of it: another window
  began before the reset (`other_window_from`), or it jumped after a fall (`jumped_to`). `reading` has the time of the
  last reading, and `hours_unread` its distance to the reset. `rose_after_other` is null when nothing was read before the
  other window began. `falls` has at most 20 falls, the first and the last ones, and `falls_count` their number.
  `sources` names those of all the readings, of the other window too. Only a window with shares has `used_by`, with every
  name and the roles, and `logged_after_reading`, a part of 1, or null when it is left out.

### Several Codex accounts

Since version 0.163.0 of its CLI (2026-10-21), Codex writes in the first line of each session which account created it.
`ingest` keeps only a short hash of that id, to tell accounts apart; never the id, a name or an address.
The hash has no secret in it: whoever already knows an id can check whether it is in your database.
After an update, the next `ingest` reads each log that still exists once and finds it.

- A window belongs to the account of most of its readings above 0% that have one. Some can come from another: a session resumed
  after you change the account keeps the one that created it. The reset, never the account, tells two windows apart.
- The numbers follow the first reading of each account in the database, so they are not fixed: when `ingest` reads an older
  log later, accounts 1 and 2 can change places.
- With one account known in the whole database there is no number, and nothing changes.
- A window of older sessions, of typed readings, or with as many readings of one account as of another is under
  "account not recorded", when some other window shown has an account.
- `--past N` gives N windows for each account. "No use of account 1 read" can hide use under "account not recorded".
- What used a past week is the logged use of that account alone, when the window has one. Use with no account recorded is then
  left out, and a line says so (`accounts_note` in JSON). A session counts for the account that created it, also when you resume it
  after a change. A window of no recorded account has no shares when a known account worked in its dates. The readings of Claude Code
  name no account: when two worked in the week, the shares are of both, and a line says it.
- In JSON, `account` is the number or null; `quota` without `--past` has it only for Codex and when several are known.
  `other_window_account` is that of the window in `other_window_from`.
- The readings of Claude Code and z.ai, and those of `--live`, name no account.

## Money paid

`paid` says what you paid each provider in some dates, what those dates cost, and the list price of the logged use for each unit
of that cost. No log holds what you paid, so you write it in a file: `payments.json` in the tool's folder
(`~/.tokens-and-hours`, or the one on the `Data:` line of the command alone), or another one with `--file`. An example with invented amounts:

```json
{"schema": "workflow_auditor.payments.v1", "payments": [
  {"provider": "anthropic", "name": "main",   "paid": "2026-10-10", "amount": 83.65, "currency": "EUR", "since": "2026-10-10", "until": "2026-11-10"},
  {"provider": "anthropic", "name": "main",   "paid": "2026-11-10", "amount": 83.65, "currency": "EUR", "since": "2026-11-10", "until": "2026-12-10"},
  {"provider": "anthropic", "name": "second", "paid": "2026-11-16", "amount": 41.30, "currency": "EUR", "since": "2026-11-16", "until": "2026-12-16"},
  {"provider": "openai", "paid": "2026-10-05", "amount": 52.60, "currency": "EUR", "since": "2026-10-05", "until": "2026-11-05"},
  {"provider": "openai", "paid": "2026-11-05", "amount": 52.60, "currency": "EUR", "since": "2026-11-05", "until": "2026-12-05"},
  {"provider": "openai", "paid": "2026-11-20", "amount": 61.90, "currency": "EUR", "credits": 700},
  {"provider": "z.ai", "paid": "2026-10-01", "amount": 23.70, "currency": "EUR", "since": "2026-10-01", "until": "2027-01-01"}]}
```

`python3 audit.py paid --since 2026-11-01 --until 2026-12-01` then prints:

```text
Money paid, 1 Nov to 1 Dec 2026 (30 days, UTC)
anthropic
  paid in these dates     124.95 EUR, 2 payments
  cost of these dates     103.49 EUR, by days (an estimate)
  logged use              386.55 to 410.88 USD, by list price
  per 1 EUR of the cost   3.73 to 3.98 USD of list price
openai
  paid in these dates     114.50 EUR, 2 payments
  credits bought          700
  cost of these dates     52.37 to 114.27 EUR, by days (an estimate); the credits may not be used up
  logged use              6,274.50 credits, by list price
  per 1 EUR of the cost   54.9 to 120 credits of list price
z.ai
  paid in these dates     nothing
  cost of these dates     7.73 EUR, by days (an estimate)
  logged use              no list price for glm-5.3
All of them               239.45 EUR paid; cost 163.59 to 225.49 EUR
The amounts are those of your file; nothing was checked with a provider.
The list price of the logged use is not money saved: without the plan you might have used less, or another model.
A plan may also pay for chat and other machines, which are not in these logs.
```

**What to write in each row:**

- `provider`: the name that `report` shows.
- `paid`: the day of the charge.
- `amount` and `currency`: the total charged, with taxes, and three capital letters. The tool converts no currency
  and never adds two.
- `since` and `until`: the days that the payment covers. `until` is the first day that it does not cover, usually the day
  of the next charge.
- `name`: needed only with two plans of one provider: it says which rows are of one plan. It is never shown.
- `credits`: how many you bought. Leave out `since` and `until` while you have some left; write them when they are used up.

Write an API bill as a row with the days that it bills. Extra use on top of a plan is one more row: give it the name of that
plan, or it may look like another plan that ends. A refund has a negative amount and the days that it gives back; it counts as
a payment, with its minus sign. For days without a plan, write a row with amount 0. When bought credits are refunded, give the purchase and the refund the same days.

**How it counts:**

- **Paid in these dates** is a fact: the whole amount of each payment whose `paid` day is in the dates.
- **Cost of these dates** is an estimate: each payment is divided equally over the days that it covers. Bought
  credits without days count from nothing to their whole price, in all dates that end after the purchase, because no log says
  when they were used.
- **Days that no payment covers** are named: a payment that you forgot, or days without a plan. The cost is then only that of
  the other days. When a plan ends and another plan of that provider covers the days after it, a line asks if it ended.
  A row with its name and amount 0 answers yes. With bought credits only, all the days from the first purchase are covered.
- **Rounding.** Amounts are added exactly, and each figure is rounded once: to the cent, or to 3 or 4 decimals when you wrote an
  amount of that provider and currency with so many (in the last line, of any provider). So the printed costs of two halves of a
  month can differ in the last digit from that of the whole month.
- **Logged use** is the list price that `report --provider` gives for the same dates. "Not complete" means that some use may
  be missing from it or counted twice.
- **Per 1 EUR of the cost** is that list price divided by the cost of the dates: the smallest use by the largest cost, and the
  largest use by the smallest cost, with three digits. It has the unit of the list price, dollars or credits, and it is
  never given for all the providers together.

**When the figure is only "at least" some amount.** The line says why: a model has no list price; a run total is only in part
inside the dates; the logs of the provider begin after the first day; all of the cost is credits that may not be used up;
the dates are not over, which is so while today is one of them; or "incomplete logs", with the number of problems in these dates.
`report` explains those problems. The figure is also "at least" when the newest logged use, of any provider, is from before the
last day: run `ingest` again if you worked later. If you did not, nothing is missing; the tool cannot tell, because the database
does not hold when `ingest` last ran.

**When there is no figure.** The line says why: a day without a payment, two currencies, list prices in two units, a cost that is
not above 0, or a problem in the logs that can make the use look higher than it was, such as copies that disagree, a record of a
Codex log that could not be read, or a Codex log not read whole when another log can repeat its use. A problem that can only be of another
provider or of other dates does not count. For some of those problems, `--acknowledgments` takes the same file as for `report`
([how](accounting.md#acknowledging-a-source-issue)). The figure then comes with "1 problem acknowledged" beside it: the list price
is the same as before, and what you accepted may still be missing from it or counted twice.

**What it cannot see.** When a Codex session went on after the last `ingest`, was then forked, and its log was deleted before the next one,
or compressed where this Python cannot read `.zst` files, the forks can count its last use twice, or on the day of the fork. `report` counts it in the same way, and
neither says so. A daily `ingest` makes this unlikely.

The use comes from the database: the usual one, or another with `--db`. Without a database you still see the money, and the reason
goes to stderr. A provider with logged tokens and no row in your file has a line of its own: "no payment written for" it.

`--since` and `--until` are days here, without a time: `--until` is the first day after the dates. Without them you get the last
28 days, today included; `--tz` says in which zone the days begin and end. A day counts as one day also when the clocks change.
`--provider` keeps one provider, and `--format json` gives the same figures; there `until` is always the first day not included.
In `list_per_unit_paid`, `max` is `null` when the figure is only a minimum, and `why_no_max` says why; without a figure,
`withheld` says why. `problems_acknowledged` is how many problems in these dates you accepted.

**Keep the file private.** The tool never writes it, and no other command reads it: no amount reaches the database, `report` or the
visual report, and no error message repeats one. Keep it out of repositories, and make it readable only by you
(`chmod 600 ~/.tokens-and-hours/payments.json`). What `paid` prints holds your amounts.

## List estimate by token category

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
