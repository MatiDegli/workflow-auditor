# Reading your logs

How the tool finds logs, what each kind of log gives, and what happens when a file changes or is deleted.
Commands are written as `python3 audit.py ...`, which runs from a checkout. With the tool installed, write
`tokens-and-hours ...` instead.

## Importing your own logs

`tokens-and-hours` alone does the first of these when there are no sources yet, then the other two for
the last 7 days. Run them apart to edit the sources before importing, or to choose what to report:

```bash
python3 audit.py init-config
python3 audit.py ingest
python3 audit.py report
```

These use the tool's own folder, `~/.tokens-and-hours`. It holds `sources.json`, the configuration
`init-config` writes, which you may edit (Windows roots, repository aliases, roles, price book), and
`history.sqlite`, the database `ingest` fills. `note-quota` keeps `quota.jsonl` there. `TOKENS_AND_HOURS_HOME` moves the folder: set it to an
absolute path or one that starts with `~`, and move there everything the folder holds. To back it up,
copy the whole folder. Do either while no `ingest` is running. To start over or remove your data,
delete it; the database can keep history whose logs are gone, so that history can be lost. The
`payments.json` that you write for `paid` is in that folder too: copy it first if you want to keep it.
`init-config` makes the folder private to you; one that was already there keeps its permissions.

Until 28 December 2026 the tool was called `workflow-auditor`. If you have the folder `~/.workflow-auditor` and
no `~/.tokens-and-hours`, the tool goes on using it; to change its name, move it while no `ingest` is running.
Do not make `~/.tokens-and-hours` beside it, for `payments.json` or anything else: the tool would then use the
new folder, and says so when the earlier one holds a database.
`WORKFLOW_AUDITOR_HOME` is still read when `TOKENS_AND_HOURS_HOME` is not set.

A query or `html` without `--db` reads that database and says which on stderr.

With paths of your own, `init-config` takes `--output`, and `ingest` takes `--config` and `--db`, both
or neither: a second configuration over one database retires what the first registered.

```bash
python3 audit.py init-config --output my-sources.json
python3 audit.py ingest --config my-sources.json --db data/my-workflow.sqlite
python3 audit.py report --db data/my-workflow.sqlite --group-by repo,provider,role --format markdown
```

`tokens-and-hours` alone does not look for paths of your own: it makes the tool's folder and imports all the
logs there, into a second database. If you already keep one, go on giving `--config` and `--db`.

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
when a working folder in it had no repository and now has one. A file that failed, or that was absent
and came back, is read too. Every file is read once more after a new version of the code that reads
the logs, of Python (3.13 to 3.14, not 3.14.1 to 3.14.2), or once `.zst` files can be read; a changed
setting reads again the files of the sources it affects. Prices, roots, patterns and roles in the
accounting are not such settings. The receipt counts the files read in `imported_files` and the
others in `unchanged_files`, so `"imported_files": 0` beside it is not a failure.
`ingest --full` reads every file again. Its receipt shows `unnoticed_changes` only when a file that
an ordinary `ingest` would have left out was stored differently: that is a fault to report, unless
another `ingest` with other settings was running.

A database written by an earlier version, with one JSON text per event, is converted once, by the first
`ingest` or bare command after the upgrade: about a minute for each 2.5 GB. For that moment it needs 60%
of its size free beside it, and a third in the temporary folder; then a large one takes about a third of the size.
Queries ask for that `ingest` first. Earlier versions refuse the converted database, so copy it before
if you may go back. A conversion that is cut, or finds no room, changes nothing; cut in its last step,
when it gives the space back, the database is converted and stays large. An event it cannot convert
stays as it was, and stops only the reports that read it. To convert a copy without reading logs, open
it for writing:
`python3 -c "from workflow_auditor.store import Store; Store('copy.sqlite', say=print).close()"`.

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

## Repositories and roles

A log says in which folder the work was done. The repository of that work is, in this order:

1. the `repo` of its source, if you wrote one;
2. the name that `repo_aliases` gives to the folder;
3. the Git repository the folder is in, or the name that `repo_aliases` gives to that repository;
4. `unattributed`, when the folder is not in Git, was already gone when its log was first read, or cannot be read,
   for example for lack of permission. The next `ingest` that can read it gives the name.

**A linked worktree counts as its main repository**, so a report has one row for both. Earlier versions gave each
worktree a row: a `--repo` or a label with the path of a worktree now finds nothing, and for `--repo` the report
says on stderr which repository has that work. A submodule, a
clone and a bare repository each count as themselves. A repository made with
`git init --separate-git-dir` shows its worktrees under the path of that separate Git folder: an alias joins them.

**The first name stays.** `ingest` keeps the repository that it found the first time it read the folder in
each log. The history does not move when you delete the folder or the worktree, when you rename the
repository, or when another repository takes the same path. After you rename a repository, old
work has the old path and new work the new one. After `git init` in a folder inside another repository, the
logs read before stay with the outer one. `ingest --full` keeps the names too. Work that is `unattributed`
gets its name as soon as its folder is in a repository.

For a folder that was gone before its log was read, `ingest` uses what other logs say of it, if they agree, or
what the same log says of a folder above. That answer changes if the folder comes back with another one.

**An alias corrects any of this while the log is there**; the folder does not have to exist. `repo_aliases` in `sources.json`
gives a name to a folder and to all below it; the longest path wins. One on a repository
also names its worktrees, wherever they are. This joins the two paths of a renamed repository:

```json
"repo_aliases": {"/home/me/old-name": "my-project", "/home/me/new-name": "my-project"}
```

The work of a deleted log keeps the name it was stored with. An alias that would change it, also one on the main
repository of its worktree, makes the report `partial` until you remove the alias. A log deleted before the
version that joins worktrees keeps the path of its worktree as its repository.

**The report says when a folder does not confirm its repository**, by what the last `ingest` saw. `report`, `compare`
and the command without arguments have the first three cases under `Folders`, with the number of log files; the JSON has all four:

| In `coverage.folders` | The folder | What to do |
| --- | --- | --- |
| `other` | now belongs to another repository; the earlier work stays under the first | An alias, if the first is wrong |
| `guessed` | had no repository when the log was read; its name comes from other logs, or from a folder above | An alias, if the guess is wrong |
| `unattributed` | has no known repository: it is not in Git, was gone before the log was read, or cannot be read | Nothing, unless you want a name: then an alias |
| `gone` | is gone, or no longer in Git; the work keeps its repository | Nothing. If you renamed the repository, its work is in two rows: the example above joins them |

Write the alias for the working folder, which is `cwd` in the log, not for the repository that the report shows: that one would
rename its correct work too, and the line would stay. An alias names all the work of its folder, before and after it changed hands, from the next `ingest`.

Only log files that are still there and have work in the report count. `repos` has the files of each repository, when the report
shows repositories; a file with work in two is in both. The report does not show the working folder.

**A new database forgets.** The names are kept only in the database. One made again from the logs finds nothing
for folders that are gone, so keep the database, or write aliases for what matters.

Roles come from configuration and native metadata only, never from reading prompts. `agent_roles`
assigns a role by full agent ID. Claude subagent types `reviewer`, `implementer` and `scout` map to
those roles; `type_roles` maps any other `agentType`. The main session is labelled `lead` by
structure. `general-purpose` stays `unknown` unless configuration assigns it.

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

## Compressed Codex rollouts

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

## Deleted files and retained history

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
