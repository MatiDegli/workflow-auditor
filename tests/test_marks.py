"""Work by change and stage: the marks that `ingest` keeps, and the groups that they give."""
import contextlib
import io
import json

from test_grouped_storing import GroupedCase, content
from workflow_auditor import cli
from workflow_auditor.labels import Marks, parse_labels
from workflow_auditor.model import read_mark
from workflow_auditor.query import Selection, report, series
from workflow_auditor.store import Store

HOUR = 3600
START = 1792454400.0  # 2026-10-20T00:00:00Z


class MarkCase(GroupedCase):
    def setUp(self):
        super().setUp()
        self.settled(True)
        self.config["sources"][0]["kind"] = "claude"

    def agent(self, name, description=None, parent=None, hours=(0,), session="s"):
        """The log of an agent, or of the main session, with an answer at each of these hours."""
        folder = self.logs / session / "subagents"
        folder.mkdir(parents=True, exist_ok=True)
        path = self.logs / f"{session}.jsonl" if name == "main" else folder / f"agent-{name}.jsonl"
        path.write_text("".join(json.dumps({
            "type": "assistant", "sessionId": session, **({"agentId": name} if name != "main" else {}),
            "timestamp": f"2026-10-{20 + h // 24}T{h % 24:02}:00:00Z", "message": {
                "id": f"{session}-{name}-{h}", "model": "claude-a", "usage": {"input_tokens": 1, "output_tokens": 1}}}) + "\n" for h in hours))
        if name != "main":
            self.sidecar(path, description, parent)
        return path

    def sidecar(self, path, description, parent=None):
        path.with_suffix(".meta.json").write_text(json.dumps(
            {"agentType": "scout", "description": description, **({"parentAgentId": parent} if parent else {})}))

    def read(self, make=report, *args, labels=None, by=("change", "stage"), since=None, until=None, **chosen):
        labels = parse_labels({"schema": "workflow_auditor.labels.v1", "labels": labels}, "x") if labels is not None else None
        store = Store(self.db, readonly=True)
        try:
            return make(store, Selection(since, until, group_by=by, labels=labels, **chosen), *args)
        finally:
            store.close()

    def groups(self, **options):
        return self.named(self.read(**options)["groups"])

    def named(self, rows):
        return {" ".join(dict.fromkeys(row["group"].values())): row["events"] for row in rows}

    def label(self, name, **filters):
        return {"name": name, "since": "2026-10-01T00:00:00Z", "until": "2026-12-01T00:00:00Z", **filters}


class StoredMarkTests(MarkCase):
    def test_only_the_two_words_of_the_mark_are_stored(self):
        """Fault: free text of a description reaches the database, with a mark or without one."""
        self.agent("a", "SECRET one [write feature/login] SECRET two [fix SECRET]")
        self.agent("b", "SECRET three [SECRET four]")
        self.ingest()
        self.assertNotIn("SECRET", repr(content(self.db)))
        self.assertEqual(self.groups(), {"feature/login write": 1, "unmarked": 1})

    def test_what_is_a_mark(self):
        """Fault: other words in brackets pass for a mark, or a branch takes the name of a group of unmarked work."""
        self.assertEqual(read_mark("Look [review a/b-2.x_y] again"), ("review", "a/b-2.x_y"))
        self.assertEqual(read_mark("[fix " + "b" * 100 + "]"), ("fix", "b" * 100))
        for text in (None, 3, "", "[review]", "[test a]", "[review a b]", "[review a", "[Review a]", "[review añb]", "[write a\n]",
                     "[fix " + "b" * 101 + "]", "[write unmarked]", "[write Orchestrate]"):
            self.assertIsNone(read_mark(text), text)
        self.assertIsNone(read_mark("task [write a]", whole=True))

    def test_a_changed_sidecar_counts_and_a_deleted_log_keeps_its_mark(self):
        """Fault: a corrected mark is not read again, or the work of a deleted log becomes unmarked."""
        path = self.agent("a", "[write one]")
        self.agent("b", "[review one]")
        self.ingest()
        self.sidecar(path, "[write two]")
        self.assertEqual(self.ingest()["imported_files"], 1)
        self.assertEqual(self.groups(), {"two write": 1, "one review": 1})
        path.unlink()
        path.with_suffix(".meta.json").unlink()
        self.ingest()
        self.assertEqual(self.groups(), {"two write": 1, "one review": 1})

    def test_of_two_copies_the_log_that_is_there_and_counts_gives_the_mark(self):
        """Fault: a log that was moved keeps its old mark, or a source left out of the totals gives its own."""
        self.agent("a", "[write old]", session="s")
        self.ingest()
        (self.logs / "s").rename(self.logs / "moved")
        moved = self.logs / "moved" / "subagents" / "agent-a.jsonl"
        self.sidecar(moved, "[write new]")
        other = self.root / "other"
        other.mkdir()
        (other / moved.name).write_bytes(moved.read_bytes())
        self.sidecar(other / moved.name, "[write other]")
        for name in ("m", "o"):  # Two, since the order of the ids is by chance.
            self.config["sources"].append({"name": name, "kind": "claude", "roots": [str(other)], "accounting_role": "corroborating"})
        self.ingest()
        self.assertEqual(self.groups(), {"new write": 1})

    def test_a_file_marks_its_own_agent_only(self):
        """Fault: a row copied from another agent gives that agent the mark of this file."""
        first = self.agent("a", "[write one]", hours=(0, 1))
        second = self.agent("b", "[review two]")
        second.write_text(first.read_text().splitlines(True)[0] + second.read_text())
        self.ingest()
        store = Store(self.db, readonly=True)
        self.addCleanup(store.close)
        self.assertEqual({k: v for s in store.sources() for k, v in s["marks"].items() if s["path"] == str(second)},
                         {"claude:s:b": ["review", "two"]})
        self.assertEqual(self.groups(), {"one write": 2, "two review": 1})

    def test_the_order_of_the_sources_changes_nothing(self):
        """Fault: with a copied row that has another parent, or two copies with other marks, the source read last decides."""
        first = self.agent("a", "none", hours=(0, 1, 2))
        second = self.agent("b", "none", parent="c")
        second.write_text(first.read_text().splitlines(True)[0] + second.read_text())
        self.agent("c", "[write one]")
        for name, mark in (("y", "[fix old]"), ("z", "[fix new]")):
            self.sidecar(self.agent("d", session=name), mark)
            path = self.logs / name / "subagents" / "agent-d.jsonl"
            path.write_text(path.read_text().replace(f'"sessionId": "{name}"', '"sessionId": "x"'))
        self.ingest()
        store = Store(self.db, readonly=True)
        self.addCleanup(store.close)
        events, sources = store.events()[0], store.sources()
        events.sort(key=lambda e: e.parent or "")
        for step in (1, -1):
            marks = Marks(events[::step], (), sources[::step], None)
            self.assertEqual({e.agent[-3:]: marks.of(e)["change"] for e in events}, {"s:a": "unmarked", "s:b": "one", "s:c": "one", "x:d": "new"})

    def test_the_next_ingest_of_a_new_version_gets_the_marks(self):
        """Fault: a database of an earlier version needs --full to have marks, or reads every file each time."""
        self.agent("a", "[write one]")
        self.ingest(CODE="earlier", read_mark=lambda text: None)
        self.assertEqual(self.groups(), {"unmarked": 1})
        self.assertEqual([self.ingest()["imported_files"] for _ in range(2)], [1, 0])
        self.assertEqual(self.groups(), {"one write": 1})


class GroupTests(MarkCase):
    def test_reviewers_at_once_add_up_and_the_groups_are_the_summary(self):
        """Fault: two reviewers in one block count once, or some work is in no group or in two."""
        self.agent("main", hours=(0, 1))
        self.agent("a", "[review one]")
        self.agent("b", "[review one]")
        self.agent("c", "[fix one]", hours=(0, 1, 2))
        self.agent("d", "no mark")
        self.ingest()
        result = self.read(activity="buckets")
        hours = {tuple(g["group"].values()): round(g["activity"]["agent_hours"] * 6) for g in result["groups"]}
        self.assertEqual(hours, {("one", "review"): 2, ("one", "fix"): 3, ("orchestrate",) * 2: 2, ("unmarked",) * 2: 1})
        self.assertTrue(result["group_activity_totals_are_additive"])
        self.assertEqual(sum(g["events"] for g in result["groups"]), result["summary"]["events"])
        self.assertEqual(self.groups(by=("stage",)), {"review": 2, "fix": 3, "orchestrate": 2, "unmarked": 1})

    def test_an_agent_takes_the_nearest_mark_above_and_a_loop_ends(self):
        """Fault: the child of a marked agent is unmarked or takes a mark further up, or two parents in a loop never end."""
        self.agent("a", "[write one]")
        self.agent("b", "[review two]", parent="a")
        self.agent("c", "none", parent="b", hours=(0, 1))
        self.agent("d", "none", parent="e", hours=(0, 1, 2))
        self.agent("e", "none", parent="d", hours=(0, 1, 2))
        self.agent("f", "[fix three]", parent="g")
        self.agent("g", "none", parent="f")
        self.ingest()
        self.assertEqual(self.groups(), {"one write": 1, "two review": 3, "unmarked": 6, "three fix": 2})

    def test_agents_in_a_loop_above_a_mark_do_not_orchestrate(self):
        """Fault: the last agent of a loop passes for the session at the top."""
        self.agent("f", "[fix three]", parent="g")
        self.agent("g", "none", parent="h")
        self.agent("h", "none", parent="g")
        self.ingest()
        self.assertEqual(self.groups(), {"three fix": 1, "unmarked": 2})

    def test_a_session_orchestrates_above_an_agent_that_is_left_out(self):
        """Fault: an agent without stored events between the session and the marked agent makes the session unmarked."""
        self.config["sources"][0]["exclude_agents"] = ["x"]
        self.agent("main")
        self.agent("x", "none")
        self.agent("b", "[write one]", parent="x")
        self.ingest()
        self.assertEqual(self.groups(), {"orchestrate": 1, "one write": 1})

    def test_only_a_session_above_a_mark_orchestrates(self):
        """Fault: a session without marks is shown as orchestrate, or one whose marked agent is deeper or outside the dates is not."""
        self.agent("main", hours=(0, 30))
        self.agent("a", "none", hours=(0, 30))
        self.agent("b", "[write one]", parent="a", hours=(0,))
        self.agent("main", session="other", hours=(30, 31, 32))
        self.agent("z", "none", session="other", hours=(30,))
        self.ingest()
        week = {"orchestrate": 1, "unmarked": 5}
        self.assertEqual(self.groups(since=START + 24 * HOUR), week)
        days = self.read(series, "day", None, since=START, until=START + 48 * HOUR)["periods"]
        self.assertEqual([self.named(day["groups"]) for day in days], [{"orchestrate": 1, "unmarked": 1, "one write": 1}, week])

    def test_a_label_with_a_mark_for_a_name_goes_first(self):
        """Fault: a label corrects nothing, a task label before it hides it, or it depends on the dates of the report."""
        self.agent("main", hours=(0, 30))
        self.agent("a", "[write one]")
        self.agent("main", session="old", hours=(0, 30))
        self.agent("b", session="old")
        self.ingest()
        labels = [self.label("task"), self.label("[fix two]", agents=["claude:s:a"]), self.label("[plan three]", agents=["claude:old:b"])]
        self.assertEqual(self.groups(labels=labels), {"two fix": 1, "three plan": 1, "orchestrate": 4})
        self.assertEqual(self.groups(labels=labels, since=START + 24 * HOUR), {"orchestrate": 2})
        self.assertEqual(self.groups(labels=[{**self.label("[plan three]", runs=["old"]), "since": "2026-10-21T00:00:00Z"}]),
                         {"one write": 1, "orchestrate": 2, "three plan": 1, "unmarked": 2})
        self.assertEqual(self.groups(labels=labels[:1]), {"one write": 1, "orchestrate": 2, "unmarked": 3})
        self.assertEqual(self.groups(labels=labels, by=("label",)), {"task": 6})

    def test_a_label_divides_an_agent_by_time(self):
        """Fault: the answer for the agent's work without a label is given again for its work with one."""
        self.agent("a", "[write one]", hours=range(20, 28))
        self.ingest()
        self.assertEqual(self.groups(labels=[{**self.label("[fix two]"), "since": "2026-10-21T00:00:00Z"}]), {"one write": 4, "two fix": 4})

    def test_a_label_with_more_than_a_mark_in_its_name_is_not_a_mark(self):
        """Fault: a task label that only mentions a mark hides the label below it, or makes the session orchestrate."""
        self.agent("main")
        self.agent("a", "none")
        self.ingest()
        mention = self.label("after [write one]")
        self.assertEqual(self.groups(labels=[mention]), {"unmarked": 2})
        self.assertEqual(self.groups(labels=[mention, self.label("[fix two]", agents=["claude:s:a"])]), {"two fix": 1, "orchestrate": 1})


class CommandTests(MarkCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return cli.main([*argv, "--db", str(self.db)]), out.getvalue(), err.getvalue()

    def test_a_report_without_marks_says_how_to_write_one(self):
        """Fault: a new user sees only `unmarked`, or the line stays when there are marks or other groups."""
        self.agent("main")
        self.ingest()
        dates = "--every", "day", "--since", "2026-10-20T00:00:00Z", "--until", "2026-10-21T00:00:00Z"
        for argv in (("report",), ("series", *dates)):
            code, out, err = self.run_cli(*argv, "--group-by", "change", "--format", "text")
            self.assertEqual((code, err.count("\n"), "unmarked" in out, "[write feature/login]" in err), (0, 1, True, True), argv)
            self.assertEqual(self.run_cli(*argv, "--group-by", "role")[2], "")
        self.agent("a", "[write one]")
        self.agent("b", "none")
        self.ingest()
        self.assertEqual(self.run_cli("report", "--group-by", "change,stage")[2], "")

    def test_compare_refuses_the_groups(self):
        """Fault: compare groups by change without the labels that report can take, so the two differ in silence."""
        self.agent("a", "[write one]")
        self.ingest()
        dates = [x for side in ("before", "after") for x in (f"--{side}-start", "2026-10-20T00:00:00Z", f"--{side}-end", "2026-10-21T00:00:00Z")]
        code, out, err = self.run_cli("compare", *dates, "--group-by", "role,stage")
        self.assertEqual((code, out, "report and series" in err), (2, "", True))
