# tokens-and-hours

**Where did my agents' hours and tokens go?** tokens-and-hours reads the logs that Claude Code and Codex
already leave on your machine and says, in one report, how long your agents worked, on what, and what that
use costs at list price. It works offline, never changes a log and never stores your prompts.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/MatiDegli/workflow-auditor/main/docs/images/report-dark.webp">
  <img alt="The visual report of invented data: 129 agent-hours in 28 days, 54% of them in one repository; one bar per day, coloured by tool; and tiles with hours on the clock, list prices, input tokens and runs" src="https://raw.githubusercontent.com/MatiDegli/workflow-auditor/main/docs/images/report-light.webp">
</picture>

The top of the visual report, with four weeks of invented data from `demo_month.py`.

## Install

With [uv](https://docs.astral.sh/uv/), from this repository (it is not on PyPI yet):

```bash
uv tool install --python 3.14 git+https://github.com/MatiDegli/workflow-auditor
```

If the shell then does not find `tokens-and-hours`, run `uv tool update-shell` and open a new one. Linux, WSL
and macOS; on macOS only the automatic tests run, with invented data, and native Windows is not supported. It
needs Python 3.11 or later and nothing else; 3.14 also reads the logs that Codex has compressed.

You can also run it without installing: clone the repository and write `python3 audit.py` where this page
says `tokens-and-hours`. [Other ways to install][install].

## One command

```bash
tokens-and-hours
```

It imports your Claude Code and Codex logs into `~/.tokens-and-hours` and prints the last 7 days, by
repository, provider and role. The first run reads all your history, so it can take long; a later run reads only
the files that changed. A Git worktree counts as its main repository, and work keeps its repository after you
delete the folder. Work in a folder that is not in Git, or that was gone before the first import, shows as
`unattributed`; [you can name it][repositories]. To get the page in the picture, open the file this writes:

```bash
tokens-and-hours html --output tokens-and-hours.html
```

To see a report before you read your own logs, make the one in the picture (the same four weeks), from a clone:

```bash
git clone https://github.com/MatiDegli/workflow-auditor && cd workflow-auditor
python3 demo_month.py data/demo
python3 audit.py ingest --config data/demo/sources.json --db data/demo.sqlite
python3 audit.py html --db data/demo.sqlite --labels data/demo/labels.json --output data/demo.html
python3 audit.py report --db data/demo.sqlite --group-by provider,role --since 2026-11-21T00:00:00Z
```

```text
Tokens and hours

Window      since Sat Nov 21 2026 00:00 UTC
Status      ready, some metrics missing
            126 events have no list price (zai-coding/glm-5.3).

Provider   Role         Events  Agent-h  Input  Output  List USD   List credits
anthropic  implementer   1,030     61.6  41.8M    1.5M     34.94              —
anthropic  reviewer        308     17.6   9.6M  449.1K     21.35              —
anthropic  lead            248     12.6   6.7M  362.4K     19.17              —
openai     lead            458     29.1  23.1M  689.1K         —         358.67
z.ai       lead            126      7.9   6.0M  180.4K  unpriced       unpriced
────────────────────────────────────────────────────────────────────────────────
Total                    2,170    128.8  87.2M    3.2M     75.45+        358.67+

+ At least: part of this row's usage is unpriced, unknown or priced in another unit.

Activity    128.8 agent-hours over 86.9 h of activity; 1.5 agents at once on average; method
            native_intervals_v1
            Agent-hours run from each prompt or tool result to the end of the answer and of the
            tools it calls, by the times in the logs. Time between turns, and waits for other agents
            or for the reply to a question, are not counted. A tool counts for 10 minutes at most,
            any wait for approval included.
            By the earlier method (10-minute blocks): 180.8 agent-hours. The work did not change,
            the method did.
Prices      list-price equivalents as of 2026-12-23; not billing; registered sources only
Not counted 1,778 events outside the window
Issues      126 unpriced events (tokens kept)

Exact values and provenance: --format json
```

What it does not know, it says: the price lists have no price for GLM, so its cost is `unpriced`, not zero.

## What makes it different

- **Agent-hours of parallel agents.** Three agents that work for one hour make three agent-hours. The time of
  one agent is never counted twice, and a parent that only waits for its subagents adds nothing. The
  hours come from [the times in the logs][hours]. Earlier versions counted ten-minute blocks, which usually give more
  hours for the same work, so cost and tokens per agent-hour are now higher; reports show both figures for now.
- **Copied history is not counted twice.** A resumed or forked session repeats earlier use in its own log; the
  tool [finds the copies][copies] and counts them once.
- **No network calls.** Everything happens on your machine. It uses only Python's standard library.
- **List price is an estimate, not money you paid.** Each amount is what the use would cost under a
  [dated price list][prices]. It is not your bill and not your subscription's limit.
- **It says what is missing.** A log folder that is missing, or a log that cannot be read, changes the
  report's [status][statuses]; the totals do not shrink in silence.

## Commands

| Command | What it gives |
| --- | --- |
| `tokens-and-hours` | Imports what changed and prints the last 7 days, and the weekly limits it knows |
| `tokens-and-hours html --output FILE` | The visual report; add `--hide-names` before you share it |
| `tokens-and-hours report --group-by repo,model` | All history, grouped as you choose |
| `tokens-and-hours series --since DATE --until DATE --every day` | The same figures per day; also `1h`, `week` or `month` |
| `tokens-and-hours runs --format markdown` | The runs with the highest list price |
| `tokens-and-hours outcomes --git FOLDER` | What each merged branch of a repository took, in agent-hours and list price, when your agents [carry a mark][outcomes] such as `[write feature/login]` |
| `tokens-and-hours quota` | How much of each limit is used, when it would run out, and what used it |
| `tokens-and-hours paid` | What you paid each provider, from [a file that you write][paid], and the list price of the use for each unit of what the dates cost |

A `DATE` has a time and a zone, such as `2026-10-20T00:00:00Z`. [All the commands][commands] also covers
comparing two periods, your own task labels, the size of requests and the price of cached tokens.

### Acknowledging a source issue

A line that cannot be read can make a report `partial` and withhold its totals. To accept that gap, name the
issue in a small file and pass it with `--acknowledgments`: [how to write that file][acknowledging].

## What it reads and what it keeps

- **It reads** the logs in `~/.claude/projects` and `~/.codex/sessions`, and other folders only if you
  [register them][sources]: GLM attempt reports, for example. It never changes a log. Only `paid` reads your file of
  payments, and only `outcomes` reads the merges of a Git repository, the one that you name with `--git`; neither
  stores anything of what it reads there.
- **It keeps**, in a database in `~/.tokens-and-hours`: token counts, times, models, providers, roles, service
  speed and region, costs that a client recorded, repository names, session and agent identifiers, the stage and
  the branch of a mark such as `[write feature/login]` in an agent's description, and nothing else of that
  description, and paths of working folders; the path, size, dates and hash of each log, and which lines it could
  not read; your configuration; from Codex's logs, the readings of your account's limits and credit balance; from
  those of Codex and Claude Code, a short hash to tell accounts apart (never the account's id); and the
  limits you record with `note-quota`. To remove it all, delete that folder; history whose logs are gone goes with it, and so
  does the file of payments that you wrote for `paid`, if it is there: copy it first to keep it.
- **It never stores** prompts, responses or tool arguments. The logs hold them, so they pass through memory
  while a file is read. It opens no file with credentials.

## Documentation

- [Commands][commands]: every command, dates, filters, labels and output formats.
- [Reading your logs][sources]: folders, configuration, kinds of log, and deleted or compressed files.
- [How the figures are made][accounting]: agent-hours, copies, prices, statuses and issues.
- [Installing, checking and developing][development]: tests, status and plans, and the checks before a push.

This is an early version: commands and output fields may still change.

## License

MIT. See [LICENSE][license]. The page's font, Inter, is under the SIL Open Font License 1.1
(`workflow_auditor/page/inter/OFL.txt`).

[install]: https://github.com/MatiDegli/workflow-auditor/blob/main/docs/development.md#install
[hours]: https://github.com/MatiDegli/workflow-auditor/blob/main/docs/accounting.md#agent-hours
[copies]: https://github.com/MatiDegli/workflow-auditor/blob/main/docs/accounting.md#copies-of-one-claude-response
[prices]: https://github.com/MatiDegli/workflow-auditor/blob/main/docs/accounting.md#prices
[statuses]: https://github.com/MatiDegli/workflow-auditor/blob/main/docs/accounting.md#coverage-and-statuses
[acknowledging]: https://github.com/MatiDegli/workflow-auditor/blob/main/docs/accounting.md#acknowledging-a-source-issue
[commands]: https://github.com/MatiDegli/workflow-auditor/blob/main/docs/commands.md
[paid]: https://github.com/MatiDegli/workflow-auditor/blob/main/docs/commands.md#money-paid
[outcomes]: https://github.com/MatiDegli/workflow-auditor/blob/main/docs/commands.md#what-each-merged-change-took
[sources]: https://github.com/MatiDegli/workflow-auditor/blob/main/docs/sources.md
[repositories]: https://github.com/MatiDegli/workflow-auditor/blob/main/docs/sources.md#repositories-and-roles
[accounting]: https://github.com/MatiDegli/workflow-auditor/blob/main/docs/accounting.md
[development]: https://github.com/MatiDegli/workflow-auditor/blob/main/docs/development.md
[license]: https://github.com/MatiDegli/workflow-auditor/blob/main/LICENSE
