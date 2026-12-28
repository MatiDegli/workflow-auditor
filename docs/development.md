# Installing, checking and developing

## Install

Installing is optional: `python3 audit.py ...` runs from a checkout. To get a `tokens-and-hours`
command that takes the same arguments, use one of these:

```bash
uv tool install --python 3.14 .    # from a checkout
uv tool install --python 3.14 git+https://github.com/MatiDegli/workflow-auditor
```

`pipx install`, or `pip install` in a virtual environment, takes the same checkout or Git URL. It is
not on PyPI yet. Python 3.14 is recommended because it reads the compressed Codex rollouts; without
it they are left out and the report is `partial`. Linux, WSL and macOS (see
[the checks](#requirements-and-checks)). Native Windows is not supported. After you delete or update a checkout, a `build/` folder left by an
earlier installation can carry old files: delete it before installing again.

Until 28 December 2026 the package and its command were called `workflow-auditor`. That command is still
installed and does the same. If you installed the old package, remove it before you install this one, with
`uv tool uninstall`, `pipx uninstall` or `pip uninstall` and the name `workflow-auditor`; your data stays where
it is. An `upgrade` does not cross the change of name.

## Requirements and checks

Python 3.11 or later, standard library only (SQLite included). Developed on Python 3.12 under
Linux and WSL2. From the repository root:

```bash
python3 -m unittest discover -s tests
python3 demo_parallelism.py
```

On every push to `main`, GitHub runs the tests on macOS 26 (Apple silicon) with Python 3.11, 3.12 and 3.14,
then installs the command and makes a report of invented logs (`.github/workflows/macos.yml`). Nobody has
tried real logs on macOS yet.

`demo_parallelism.py` reproduces the [agent-hour](accounting.md#agent-hours) example with synthetic events.
`demo_month.py FOLDER` writes eight weeks of invented Claude Code, Codex and GLM logs to a new or empty folder,
with a `sources.json` and a `labels.json`; the logs are the same on every run. It refuses a folder that
overlaps those of the real logs.

## The picture in the README

`docs/images/report-light.webp` and `report-dark.webp` show the top of the visual report of the logs
that `demo_month.py` invents. Only the README uses them: they are not in the package. To make them again
after a change of the page, run this from the repository root with a Chromium of your own (made with
Chromium's `chrome-headless-shell`, version 156). `data/demo` must not exist yet:

```bash
python3 demo_month.py data/demo
python3 audit.py ingest --config data/demo/sources.json --db data/demo.sqlite
python3 audit.py html --db data/demo.sqlite --labels data/demo/labels.json --output data/demo.html
CHROMIUM=chrome-headless-shell    # or its full path
shot() { "$CHROMIUM" --hide-scrollbars --force-prefers-reduced-motion --window-size=1200,1160 \
  --blink-settings=preferredColorScheme="$2" --screenshot="docs/images/report-$1.webp" "file://$PWD/data/demo.html"; }
shot light 1
shot dark 0
```

`--force-prefers-reduced-motion` matters: without it the picture is taken before the bars have grown. Look at
both pictures before you commit them, and run `check_public.py` (below) after: by chance the bytes of a
compressed picture can look like a path, and then a height a few pixels larger gives other bytes.

## Status and roadmap

This is an early version. Its author uses it on Linux and WSL2 across their own repositories. The
accounting rules are reviewed and tested; commands and output fields may still change.

Delivered: rotation retention with verified receipts, emptied-folder suppression, inactive history
disclosure, coverage gaps judged by the dates of a report, an installable package and the visual report.

Out of scope for now: continuous capture, balance and invoice reconciliation, automatic joins
between clients without shared IDs, accepted outcomes and a web dashboard.

Planned, roughly in this order:

- **Periods that cross a boundary.** Aggregates that span a report's edges will be disclosed with
  their known subtotals.
- **Outcomes.** Agent-hours will be linked to accepted results, such as merged changes and
  approved reviews, so workflows can be compared by what they deliver, not only by intensity.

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
