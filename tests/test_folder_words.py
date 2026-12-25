"""What a report says of the repositories that the folders of the logs do not confirm."""
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
import json
import shutil

from test_folder_memory import LOST, MemoryCase
from test_grouped_storing import DAY
from workflow_auditor import cli
from workflow_auditor.labels import SCHEMA, parse_labels
from workflow_auditor.present import folder_words
from workflow_auditor.query import Selection, compare_periods, report, run_ranking, series
from workflow_auditor.store import Store

NOW = "2090-01-01T00:00:00Z"


class FolderCase(MemoryCase):
    def folders(self, **selection):
        with closing(Store(self.db, readonly=True)) as store:
            result = report(store, Selection(**selection))
        found = result["coverage"].get("folders")
        return found and {kind: {**case, **({"repos": {self.short(r): n for r, n in case["repos"].items()}} if "repos" in case else {})}
                          for kind, case in found.items()}

    def table(self):
        """The events of each repository."""
        with closing(Store(self.db, readonly=True)) as store:
            return {self.short(row["group"]["repo"]): row["events"] for row in report(store, Selection())["groups"]}

    def printed(self, *arguments, form="text"):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()):
            self.assertEqual(cli.main([*arguments, "--db", str(self.db), "--format", form]), 0)
        return out.getvalue()

    def words(self, *arguments):
        """The lines of the text report from `Folders` on, joined."""
        text = self.printed("report", *arguments).split("\nFolders ")
        return " ".join(text[1].split("\n\n")[0].split()) if len(text) == 2 else None

    def four(self):
        """A log for each case: `gone` in main, `other` in one, `guessed` in two, and one that nobody saw."""
        main, one, two = self.repo("main"), self.repo("one"), self.repo("two")
        self.log("gone", self.worktree(main))
        self.log("other", self.worktree(one, "used"))
        self.log("seen", self.worktree(two, "left"))
        self.step()
        self.worktree(main, "used")
        shutil.rmtree(self.root / "wt")
        shutil.rmtree(self.root / "left")
        self.log("late", self.root / "left")
        self.log("lost", self.root / "nowhere")
        self.log("plain", main)
        self.step()


class FolderWordsTests(FolderCase):
    def test_each_case(self):
        """Fault: a case is left out, takes the files of another one, or says nothing of what to do."""
        self.four()
        self.assertEqual(self.folders(), {
            "gone": {"files": 2, "repos": {"main": 1, "two": 1}}, "guessed": {"files": 1, "repos": {"two": 1}},
            "other": {"files": 1, "repos": {"one": 1}}, LOST: {"files": 1}})
        self.assertEqual(self.words(), (
            "Folder that now belongs to another repository: 1 log file, kept under the first one: one (1). "
            "No repository found in the folder when its log was read: 1 log file, named by a guess from what the logs say: two (1). "
            "No known Git repository: 1 log file, under unattributed; nothing to do, unless you want to name them (repo_aliases in sources.json). "
            "If a name is wrong, add an alias for the working folder (cwd in the log), not for that repository: repo_aliases in sources.json."))

    def test_nothing_to_say(self):
        """Fault: a line, or an empty key, when every folder confirms its repository."""
        self.log("a", self.worktree(self.repo("main")))
        self.log("b", "")  # A log without a folder: no alias can name it.
        self.step()
        self.assertIsNone(self.folders())
        self.assertIsNone(self.words())

    def test_a_deleted_folder_is_only_in_the_json(self):
        """Fault: the normal case, a worktree deleted after its merge, takes a line of the report; or the JSON loses it."""
        self.log("a", self.worktree(self.repo("main")))
        self.step()
        before = [self.printed("report", form=form) for form in ("text", "markdown")]
        shutil.rmtree(self.root / "wt")
        self.step()
        self.assertEqual([self.printed("report", form=form) for form in ("text", "markdown")], before)
        self.assertEqual(json.loads(self.printed("report", form="json"))["coverage"]["folders"]["gone"]["files"], 1)

    def test_work_outside_git(self):
        """Fault: somebody who does not use Git is told to correct a name."""
        self.log("a", self.root / "plain")
        self.step()
        self.assertTrue(self.words().endswith("nothing to do, unless you want to name them (repo_aliases in sources.json)."))

    def test_an_alias_ends_it(self):
        """Fault: the advice is followed and the line stays."""
        self.four()
        self.config["repo_aliases"] = {str(self.root / name): "named" for name in ("used", "left", "nowhere", "wt")}
        self.step()
        self.assertIsNone(self.folders())

    def test_the_alias_is_for_the_folder(self):
        """Fault: the text or the docs send the alias to the repository shown, which renames its correct work and leaves the line."""
        one, two = self.repo("one"), self.repo("two")
        self.log("right", one)
        self.log("before", self.worktree(one))
        self.step()
        shutil.rmtree(self.root / "wt")
        self.log("after", self.worktree(two))
        self.step()
        self.assertEqual(self.table(), {"one": 2, "two": 1})
        self.config["repo_aliases"] = {str(one): "named"}
        self.step()
        self.assertEqual(self.table(), {"named": 2, "two": 1})
        self.assertIn("other", self.folders())
        self.config["repo_aliases"] = {str(self.root / "wt"): "named"}
        self.step()
        self.assertEqual(self.table(), {"named": 2, "one": 1})
        self.assertIsNone(self.folders())

    def test_a_renamed_repository(self):
        """Fault: the docs' example does not join the two rows of a renamed repository."""
        self.log("a", self.repo("main"))
        self.step()
        (self.root / "main").rename(self.root / "new")
        self.log("b", self.root / "new")
        self.step()
        self.assertEqual(self.table(), {"main": 1, "new": 1})
        self.assertEqual(self.folders(), {"gone": {"files": 1, "repos": {"main": 1}}})
        self.config["repo_aliases"] = {str(self.root / name): "named" for name in ("main", "new")}
        self.step()
        self.assertEqual(self.table(), {"named": 2})
        self.assertIsNone(self.folders())


class PartOfTheHistoryTests(FolderCase):
    def test_only_the_files_with_work_in_the_report(self):
        """Fault: a report on some dates, a repository or a model speaks of files that are not in it."""
        self.four()
        later = json.loads((self.logs / "late.jsonl").read_text())
        (self.logs / "late.jsonl").write_text(json.dumps({**later, "timestamp": NOW}) + "\n")
        self.step()
        with closing(Store(self.db, readonly=True)) as store:
            start = min(e.at for e in store.events()[0])
        self.assertEqual(self.folders(since=start + 86400), {"guessed": {"files": 1, "repos": {"two": 1}}})
        self.assertEqual(set(self.folders(until=start + 86400)), {"gone", "other", LOST})
        self.assertEqual(self.folders(repos=(str(self.root / "one"),)), {"other": {"files": 1, "repos": {"one": 1}}})
        self.assertEqual(self.folders(repos=(LOST,)), {LOST: {"files": 1}})
        self.assertIsNone(self.folders(providers=("openai",)))
        self.assertIsNone(self.folders(models=("none",)))
        self.assertIsNone(self.folders(until=start - 86400))

    def test_a_session_continued_in_another_file(self):
        """Fault: a report on some dates counts a log whose work is all outside, as another log of its session has work inside."""
        tree = self.worktree(self.repo("main"))
        for name, at in (("a", DAY + "00Z"), ("b", NOW)):
            self.log(name, tree)
            row = {**json.loads((self.logs / f"{name}.jsonl").read_text()), "sessionId": "one", "timestamp": at}
            (self.logs / f"{name}.jsonl").write_text(json.dumps(row) + "\n")
        self.step()
        shutil.rmtree(tree)
        self.step()
        with closing(Store(self.db, readonly=True)) as store:
            middle = max(e.at for e in store.events()[0]) - 1
        self.assertEqual([self.folders(**dates)["gone"]["files"] for dates in ({}, {"since": middle}, {"until": middle})], [2, 1, 1])

    def test_a_response_under_two_sessions(self):
        """Fault: a log that holds one response under two sessions stores it by session, and is not found."""
        tree = self.worktree(self.repo("main"))
        self.log("a", tree)
        row = json.loads((self.logs / "a.jsonl").read_text())
        (self.logs / "a.jsonl").write_text("".join(json.dumps({**row, "sessionId": name}) + "\n" for name in ("one", "two")))
        self.step()
        shutil.rmtree(tree)
        self.step()
        self.assertEqual(self.folders()["gone"]["files"], 1)

    def test_a_file_of_two_repositories(self):
        """Fault: a file counts for a repository whose folder is well, twice in its case, or outside `--repo`."""
        one, two, three = (self.worktree(self.repo(name), f"wt-{name}") for name in ("one", "two", "three"))
        self.log("a", one, two, three)
        self.log("b", two)
        self.step()
        shutil.rmtree(one)
        shutil.rmtree(two)
        self.step()
        self.assertEqual(self.folders(), {"gone": {"files": 2, "repos": {"two": 2, "one": 1}}})
        self.assertEqual(self.folders(repos=(str(self.root / "one"),)), {"gone": {"files": 1, "repos": {"one": 1}}})
        self.assertIsNone(self.folders(repos=(str(self.root / "three"),)))
        self.worktree(self.root / "three", "wt-one")
        self.step()
        self.assertEqual(self.folders(), {"gone": {"files": 2, "repos": {"two": 2}}, "other": {"files": 1, "repos": {"one": 1}}})

    def test_copies_of_one_response(self):
        """Fault: a log is counted for a response that the report gives to the repository of another log, or that a source left out of
        the totals holds too; its repository, which has no row, is named."""
        for name in ("one", "two"):
            self.log(name, self.worktree(self.repo(name), f"wt-{name}"))
            row = json.loads((self.logs / f"{name}.jsonl").read_text())
            row["sessionId"] = row["message"]["id"] = "same"
            (self.logs / f"{name}.jsonl").write_text(json.dumps(row) + "\n")
        self.step()
        shutil.rmtree(self.root / "wt-one")
        shutil.rmtree(self.root / "wt-two")
        self.step()
        self.assertEqual(self.folders(), {"gone": {"files": 1, "repos": {"one": 1}}})
        shutil.copytree(self.logs, self.root / "copies")
        self.config["sources"].append({**self.source, "name": "copies", "roots": [str(self.root / "copies")], "accounting_role": "corroborating"})
        self.step()
        self.assertEqual(self.folders(), {"gone": {"files": 1, "repos": {"one": 1}}})

    def test_hours_of_an_answer_dated_outside(self):
        """Fault: with recorded hours, the row of a repository has work inside the dates and its file is not counted."""
        main = self.repo("main")
        cwd = str(self.worktree(main))
        (self.logs / "a.jsonl").write_text("".join(json.dumps({"sessionId": "a", "cwd": cwd, "timestamp": DAY + at, **row}) + "\n" for at, row in (
            ("00Z", {"type": "user", "message": {"role": "user", "content": "x"}}),
            ("50Z", {"type": "assistant", "message": {"id": "i", "model": "m", "stop_reason": "end_turn", "content": [{"type": "text", "text": "x"}],
                                                      "usage": {"input_tokens": 1, "output_tokens": 1}}}))))
        self.step()
        shutil.rmtree(cwd)
        self.step()
        with closing(Store(self.db, readonly=True)) as store:
            event, = store.events()[0]
        self.assertLess(event.activity_start, event.at - 20)
        dates = {"since": event.activity_start, "until": event.at - 10}
        self.assertEqual(self.folders(activity="recorded", **dates), {"gone": {"files": 1, "repos": {"main": 1}}})
        self.assertIsNone(self.folders(activity="buckets", **dates))

    def test_files_that_are_not_counted_or_are_gone(self):
        """Fault: the advice is an alias for a deleted log, which would make the report `partial`; or a file that two sources hold is two."""
        self.four()
        self.config["sources"].append({**self.source, "name": "twice"})
        self.step()
        self.assertEqual(self.folders()["other"]["files"], 1)
        self.config["sources"].pop()
        (self.logs / "other.jsonl").unlink()
        self.step()
        self.assertNotIn("other", self.folders())
        self.source["accounting_role"] = "corroborating"
        self.step()
        self.assertIsNone(self.folders())

    def test_work_withheld_as_an_overlap(self):
        """Fault: a log is counted whose work the report withholds, as a total and its details cover the same run."""
        self.four()
        total = self.root / "total"
        total.mkdir()
        (total / "a.jsonl").write_text("".join(json.dumps(row) + "\n" for row in (
            {"type": "system", "subtype": "init", "session_id": "other", "cwd": str(self.root / "used"), "model": "claude-a"},
            {"type": "result", "session_id": "other", "total_cost_usd": 1, "modelUsage": {"claude-a": {"inputTokens": 1, "outputTokens": 1, "costUSD": 1}}})))
        self.config["sources"].append({"name": "total", "kind": "claude_stream", "roots": [str(total)],
                                       "since": DAY + "00Z", "until": DAY + "59Z"})
        self.step()
        with closing(Store(self.db, readonly=True)) as store:
            self.assertEqual(report(store, Selection())["coverage"]["withheld_overlap_events"], 2)
        self.assertEqual(set(self.folders()), {"gone", "guessed", LOST})

    def test_labels_and_prices(self):
        """Fault: a report with a label or another price book loses the cases, or counts the files outside the label."""
        self.four()
        rule = {"name": "ours", "since": "2000-01-01T00:00:00Z", "until": NOW, "repos": [str(self.root / "one")]}
        labels = parse_labels({"schema": SCHEMA, "labels": [rule]}, "0" * 64)
        everything = self.folders()
        self.assertEqual(self.folders(labels=labels), everything)
        self.assertEqual(self.folders(labels=labels, label="ours"), {"other": {"files": 1, "repos": {"one": 1}}})
        with closing(Store(self.db, readonly=True)) as store:
            priced = report(store, Selection(), {"models": {}})["coverage"]["folders"]
        self.assertEqual({kind: case["files"] for kind, case in priced.items()}, {kind: case["files"] for kind, case in everything.items()})

    def test_rows_that_cannot_be_read(self):
        """Fault: a damaged row, or one of a version without the marks, stops the report."""
        self.four()
        self.edit(lambda detail: detail.update(folders=7))
        self.assertIsNone(self.folders())
        self.edit(lambda detail: detail.pop("folders"))
        self.assertEqual(self.folders(), {LOST: {"files": 1}})
        self.edit(lambda detail: detail["receipt"].update(attribution=[7]))
        self.assertIsNone(self.folders())


class NamesTests(FolderCase):
    def test_no_name_that_the_report_does_not_show(self):
        """Fault: a report by provider, which shows no path, names a repository; or any report names a folder."""
        self.four()
        self.assertEqual(self.folders(group_by=("provider",)), {
            "gone": {"files": 2}, "guessed": {"files": 1}, "other": {"files": 1}, LOST: {"files": 1}})
        for form in ("text", "json", "markdown"):
            self.assertNotIn(str(self.root), self.printed("report", "--group-by", "provider,role", form=form))
            shown = self.printed("report", form=form)
            for name in ("wt", "used", "left", "nowhere"):
                self.assertNotIn(f"/{name}", shown)
        self.assertEqual(self.folders(group_by=("provider",), repos=(str(self.root / "one"),)), {"other": {"files": 1, "repos": {"one": 1}}})

    def test_names_as_the_table_has_them(self):
        """Fault: two repositories of one name cannot be told apart, or a name breaks out of the Markdown list."""
        self.log("a", self.worktree(self.repo("x/api")))
        self.log("b", self.worktree(self.repo("y/api"), "wt2"))
        self.log("c", self.worktree(self.repo("z/we|ird*"), "wt3"))
        self.step()
        for name in ("wt", "wt2", "wt3"):
            self.worktree(self.repo(f"new-{name}"), name)
        self.step()
        self.assertIn("first one: x/api (1), y/api (1), we|ird* (1). If", self.words())
        self.assertIn("we\\|ird\\* (1).\n- If a name is wrong", self.printed("report", form="markdown"))

    def test_short_names_without_a_column_of_repositories(self):
        """Fault: with `--repo` and no column of repositories, the line has the whole path."""
        self.four()
        self.assertIn("first one: one (1). If", self.words("--repo", str(self.root / "one"), "--group-by", "provider"))

    def test_the_most_files_first(self):
        """Fault: the three names of the line are not those with the most files, or ties change places between runs."""
        for repo, files in (("a", 1), ("b", 2), ("d", 1), ("c", 3)):
            tree = self.worktree(self.repo(repo), f"wt-{repo}")
            for n in range(files):
                self.log(f"{repo}{n}", tree)
        self.step()
        for repo in "abcd":
            self.worktree(self.repo(f"new-{repo}"), f"wt-{repo}")
        self.step()
        self.assertEqual(list(self.folders()["other"]["repos"].items()), [("c", 3), ("b", 2), ("a", 1), ("d", 1)])
        self.assertIn("first one: c (3), b (2), a (1) and 1 more. If", self.words())

    def test_what_to_do(self):
        """Fault: a doubtful name comes without the advice, or a case that asks for nothing brings it."""
        self.assertEqual({kind: len(folder_words({"folders": {kind: {"files": 1}}}, str)) for kind in ("other", "guessed", LOST, "gone")},
                         {"other": 2, "guessed": 2, LOST: 1, "gone": 0})

    def test_many_names(self):
        """Fault: a line for each of many repositories, or a cut list that does not say so."""
        case = {"files": 5000, "repos": {"a": 4000, "b": 900, "c": 99, "d": 1, "e": 1}}
        line, _ = folder_words({"folders": {"other": case}}, str.upper)
        self.assertIn(": 5,000 log files, kept", line)
        self.assertTrue(line.endswith("first one: A (4,000), B (900), C (99) and 2 more."))


class OtherCommandsTests(FolderCase):
    def test_who_says_it(self):
        """Fault: a comparison mixes its two sides, or another command changes its output."""
        self.four()
        with closing(Store(self.db, readonly=True)) as store:
            start = min(e.at for e in store.events()[0])
            before, after = Selection(start - 86400, start), Selection(start, start + 86400)
            sides = compare_periods(store, before, after)
            self.assertEqual(["folders" in sides[side]["coverage"] for side in ("before", "after")], [False, True])
            self.assertNotIn("folders", series(store, after, "day", None)["coverage"])
            self.assertNotIn("folders", json.dumps(run_ranking(store, after)))
