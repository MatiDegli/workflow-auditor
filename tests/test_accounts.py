"""Work by account: what `ingest` keeps of the accounts, and the groups and numbers that they give. Every id is invented."""
from contextlib import closing
from unittest import mock
import json
import shutil
import time

from test_codex_zst import FakeZstd
from test_grouped_storing import content
from test_quota import HOUR, START, QuotaCase, plain
from workflow_auditor import adapters, cli
from workflow_auditor.labels import parse_labels
from workflow_auditor.query import Selection, report, series
from workflow_auditor.store import Store

SECRET = "not-to-be-stored"
ONE, TWO, NONE = "Claude Code, account 1", "Claude Code, account 2", "not recorded"
CODEX, SECOND, THIRD = (f"Codex, account {n}" for n in (1, 2, 3))


def owner(account, **more):
    return {"type": "session-owner", "accountUuid": account, **more}


def attached(account, **more):
    return {"type": "attachment", "attachment": {"type": "x", "accountUuid": account}, **more}


class AccountCase(QuotaCase):
    def setUp(self):
        super().setUp()
        self.claude = self.root / "claude"
        self.claude.mkdir()
        self.config["sources"].append({"name": "claude", "kind": "claude", "roots": [str(self.claude)]})
        self.enterContext(mock.patch.object(time, "time", lambda: START + 100 * HOUR))

    def log(self, name, *rows, folder="p", model="claude-a"):
        """The log of a session, or of the agent of `session/agent`. A number is an answer at that hour."""
        session, _, agent = name.partition("/")
        path = self.claude / folder / (f"{session}/subagents/agent-{agent}.jsonl" if agent else f"{session}.jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        own = {"sessionId": session, **({"agentId": agent} if agent else {})}
        path.write_text("".join(json.dumps(row if isinstance(row, dict) else self.answer(row, f"{name}-{row}", model, **own)) + "\n" for row in rows))
        return path

    def answer(self, hour, key, model="claude-a", **own):
        return {"type": "assistant", "timestamp": plain(START + hour * HOUR, "at"), **own,
                "message": {"id": key, "model": model, "usage": {"input_tokens": 1, "output_tokens": 1}}}

    def codex(self, name, account, *readings, **meta):
        self.rollout(name, *readings, model_provider="openai", **({"creator_account_id": account} if account else {}), **meta)

    def case(self, **logs):
        """The groups of a new database with these logs alone: `p_a` is session a in folder p, and `b` one in a folder of its own."""
        shutil.rmtree(self.claude)
        self.claude.mkdir()
        self.db.unlink(missing_ok=True)
        for name, rows in logs.items():
            folder, _, session = name.rpartition("_")
            self.log(session, *rows, folder=folder or session)
        self.ingest()
        return self.groups()

    def ask(self, make=report, *args, by=("account",), **dates):
        with closing(Store(self.db, readonly=True)) as store:
            return make(store, Selection(group_by=by, **dates), *args)

    def groups(self, **options):
        return self.named(self.ask(**options)["groups"])

    def named(self, rows):
        return {" ".join(row["group"].values()): row["events"] for row in rows}


class ClaudeTests(AccountCase):
    def test_each_session_and_agent_has_the_account_of_its_file(self):
        """Fault: a line that names the account is not read in one of its two forms, or numbers do not go by first use."""
        self.log("a", owner("late"), 5, 6)
        self.log("b", attached("early", sessionId="b"), 1, 10, 11, 12)
        self.log("a/x", attached("early", agentId="x"), 7, 8, 9)
        self.log("c", 0)
        self.ingest()
        self.assertEqual(self.groups(), {ONE: 7, TWO: 2, NONE: 1})
        result = self.ask(by=("account", "repo"))
        self.assertEqual(sum(g["events"] for g in result["groups"]), result["summary"]["events"])

    def test_a_file_with_two_accounts_is_divided_by_its_lines(self):
        """Fault: after a change of account in one session, all its work counts under one, or the work before the first
        line that names an account is given to it; or an answer without a time stops the report."""
        untimed = {**self.answer(0, "untimed", sessionId="a"), "timestamp": None}
        self.log("a", 1, owner("x"), 2, attached("y"), attached(None), 3, 4, 5, owner("x"), untimed, 6)
        self.log("b", 7, owner("y"))
        self.ingest()
        self.assertEqual(self.groups(), {ONE: 2, TWO: 3, NONE: 3})
        self.assertNotIn("invalid_accounting_record", json.dumps(self.ask()))

    def test_a_copied_row_is_of_the_account_of_the_file_that_made_it(self):
        """Fault: a continued session, or a row or a line copied from another file, takes work to its own account."""
        first = self.log("a", owner("x"), 1, 2)
        copies = [self.answer(h, f"a-{h}", sessionId="b") for h in (1, 2)]
        self.log("b", *copies, owner("y"), attached("x", sessionId="a"), 3)
        self.log("c", self.answer(4, "gone", sessionId="old"), owner("y"), 5)  # Of a file that is not here.
        self.log("c/n", self.answer(6, "m", sessionId="c", agentId="m"), attached("y"), attached("x", agentId="m"), 7)
        self.ingest()
        self.assertEqual(self.groups(), {ONE: 2, TWO: 4, NONE: 1})  # That of c/m, which has no file, as its session.
        first.write_text("".join(first.read_text().splitlines(True)[1:]))
        self.ingest()
        self.assertEqual(self.groups(), {ONE: 4, NONE: 3})

    def test_a_copy_dates_no_change_of_account(self):
        """Fault: copied answers, before or after the line that names the account of the copy, count under it or give it
        the first number. Both orders of the two hashes, as a tie can fall to the smaller one."""
        copies, kept = ([self.answer(h, f"a-{h}", sessionId=session) for h in (1, 2)] for session in "ba")
        for x, y in (("x", "y"), ("y", "x")):
            x, y = owner(x), owner(y)
            with self.subTest(x=x):
                for copy, rows in (("q_a", (1, 2, y)), ("b", (*copies, y)), ("b", (y, *copies)), ("b", (y, *kept))):
                    self.assertEqual(self.case(p_a=(x, 1, 2), **{copy: rows}), {ONE: 2})
                    self.assertEqual(self.case(p_a=(x, 1, 2), **{copy: (*rows, 3)}), {ONE: 2, TWO: 1})
                self.assertEqual(self.case(p_a=(x, 1, 3, 2), q_a=(y, 1, 2, 3, 4)), {ONE: 3, TWO: 1})  # Lines can be out of order.
                self.assertEqual(self.case(p_a=(x, 1, 2), q_a=(y, 1, 2)), {NONE: 2})  # Which is the copy is not known.
                self.assertEqual(self.case(p_a=(1, 2), q_a=(y, 1, 2, 3)), {NONE: 2, ONE: 1})
                self.assertEqual(self.case(p_a=(1, x, 2), b=(y, *copies, 3)), {NONE: 1, ONE: 1, TWO: 1})
                self.assertEqual(self.groups(since=START + 3 * HOUR), {TWO: 1})

    def test_an_agent_whose_file_names_no_account(self):
        """Fault: its work is not recorded though its session's file names the account at that time, or is given to the
        first account from before the line that names it, or to that of another session."""
        self.log("a", 1, owner("x"), 3, owner("y"), 5)
        self.log("a/m", 2, 4, 6, 7)  # It goes on after its session's last answer.
        self.log("b/m", 4)
        self.ingest()
        self.assertEqual(self.groups(), {NONE: 3, ONE: 2, TWO: 3})
        self.assertEqual(self.groups(since=START + 4 * HOUR, until=START + 5 * HOUR), {ONE: 1, NONE: 1})

    def test_a_copied_agent_log_takes_no_work(self):
        """Fault: an agent's log that another session copied gives the copied answer to its account; or a log in a deeper
        folder, as those of workflows, is taken for a copy."""
        for x, y in (("x", "y"), ("y", "x")):
            copied = self.answer(2, "a/m-2", sessionId="a", agentId="m")
            for named in ((), (owner(x),)):
                with self.subTest(x=x, named=named):
                    logs = {"a": (owner(x), 1, 3), "a/m": (*named, 2), "b": (owner(y), 8), "b/m": (owner(y), copied, 9)}
                    self.assertEqual(self.case(**logs), {ONE: 3, TWO: 2})
        path = self.log("c/n", owner("z"), 10)
        deeper = path.parent / "workflows" / "w" / path.name
        deeper.parent.mkdir(parents=True)
        path.rename(deeper)
        self.ingest()
        self.assertEqual(self.groups(), {ONE: 3, TWO: 2, "Claude Code, account 3": 1})

    def test_a_session_kept_in_two_files(self):
        """Fault: of a session continued under another folder, the file read last decides for both."""
        for one, two in (("p", "q"), ("q", "p")):
            self.log("a", owner("x"), 1, folder=one)
            self.log("a", owner("y"), 2, 3, folder=two)
            self.ingest()
            self.assertEqual(self.groups(), {ONE: 1, TWO: 2})

    def test_an_account_of_other_work_alone_takes_no_number(self):
        """Fault: the only account that used Claude is account 2, since another one used GLM through Claude Code before."""
        self.log("a", owner("y"), 0, model="glm-5")
        self.log("b", owner("x"), 1)
        self.ingest()
        self.assertEqual(self.groups(), {NONE: 1, ONE: 1})

    def test_other_providers_and_sources_have_no_account(self):
        """Fault: work of GLM counts under the Claude account of the same log, or a source left out gives a number."""
        self.log("a", owner("x"), 1, 2, model="glm-5")
        self.ingest()
        self.assertEqual(self.groups(), {NONE: 2})
        self.log("a", owner("x"), 1, 2)
        self.config["sources"].append({"name": "z", "kind": "claude", "roots": [str(self.root / "z")], "accounting_role": "corroborating"})
        self.claude = self.root / "z"
        self.log("a", owner("y"), 1, 2)
        result = self.claude / "result.txt"  # Totals of a run, which name no agent.
        result.write_text(json.dumps({"type": "result", "session_id": "a", "modelUsage": {"claude-b": {"inputTokens": 1, "outputTokens": 1}}}))
        self.config["sources"].append({"name": "run", "kind": "claude_stream", "roots": [str(result)],
                                       "since": "2026-12-20T00:00:00Z", "until": "2026-12-21T00:00:00Z"})
        self.ingest()
        self.assertEqual(self.groups(), {ONE: 2, NONE: 1})

    def test_only_a_hash_is_kept(self):
        """Fault: an id, an address or an organization reaches the database or an error, or an odd one stops the file."""
        more = {"emailAddress": f"{SECRET}@example.com", "organizationUuid": SECRET}
        self.log("a", owner(SECRET, **more), 1, attached(SECRET, **more), {**owner(SECRET), "timestamp": SECRET}, owner(5))
        for name, odd in (("b", 5), ("c", [SECRET]), ("d", {"x": SECRET}), ("e", ""), ("f", None)):
            self.log(name, owner(odd), attached(odd), {"type": "attachment", "attachment": SECRET}, 2)
        self.codex("g", SECRET, (3, 1))
        self.log("h", owner("\ud800"), 4)
        self.assertEqual(self.ingest()["unavailable_sources"], 0)
        self.assertNotIn(SECRET, repr(content(self.db)))
        self.assertNotIn(SECRET, json.dumps(self.ask()))
        self.assertEqual(self.groups(), {ONE: 1, TWO: 1, NONE: 5, CODEX: 1})
        with closing(Store(self.db, readonly=True)) as store:
            kept = {s["path"][-7:-6]: s for s in store.sources()}
        _, [[_, found]] = kept["a"]["accounts"]["claude:a:main"]
        self.assertRegex(found, "^[0-9a-f]{12}$")
        self.assertNotEqual(found, kept["g"]["account"])  # Else the two tools could be told to be of one person.

    def test_a_deleted_log_keeps_its_account_and_a_new_version_finds_it(self):
        """Fault: work changes its account when its log is deleted, or a database of an earlier version needs --full."""
        path = self.log("a", owner("x"), 1)
        self.ingest(CODE="earlier")
        with closing(Store(self.db)) as store, store.db:
            store.db.execute("UPDATE sources SET detail=json_remove(detail,'$.accounts')")
        self.assertEqual(self.groups(), {NONE: 1})
        self.ingest()
        path.unlink()
        self.ingest()
        self.assertEqual(self.groups(), {ONE: 1})


class NumberTests(AccountCase):
    def test_codex_has_the_numbers_of_quota(self):
        """Fault: `report` and `quota` give one account two numbers, or one without readings takes the number of another."""
        self.codex("n", "no readings", (1, 1))
        path = self.logs / "rollout-n.jsonl"
        path.write_text(path.read_text().replace("rate_limits", "other"))
        self.codex("a", "a-id", (60, 90), (61, 91))
        self.codex("b", "b-id", (50, 20), (51, 21), (52, 22), resets=START + 200 * HOUR)
        self.codex("old", None, (2, 1), (3, 1), (4, 1), (5, 1))
        self.ingest()
        self.assertEqual(self.groups(), {CODEX: 3, SECOND: 2, THIRD: 1, NONE: 4})
        limits = json.loads(self.run_quota("--db", self.db, "--format", "json")[1])["limits"]
        self.assertEqual({l["account"]: l["reading"]["used_percent"] for l in limits}, {1: 22, 2: 91})
        with closing(Store(self.db)) as store, store.db:
            store.db.execute("DROP TABLE quota")
        self.assertEqual(self.groups(), {CODEX: 1, SECOND: 3, THIRD: 2, NONE: 4})  # Of an earlier version: by first use.

    def test_a_fork_is_of_the_account_that_made_it(self):
        """Fault: the counters that a fork copies count under its account, or its own under that of its parent."""
        self.codex("a", "a-id", (1, 1), (2, 2))
        self.codex("b", "b-id", (3, 1), (4, 2), (5, 3), forked_from_id="a")
        self.ingest()
        self.assertEqual(self.groups(), {CODEX: 2, SECOND: 1})

    def test_the_two_tools_stay_apart_and_dates_change_no_number(self):
        """Fault: account 1 of each tool is one row, or an account takes another number in a report with dates."""
        self.log("a", owner("x"), 1)
        self.log("b", owner("y"), 30)
        self.codex("c", "a-id", (2, 1))
        self.codex("d", "b-id", (31, 2))
        self.ingest()
        self.assertEqual(self.groups(), {ONE: 1, TWO: 1, CODEX: 1, SECOND: 1})
        later = {TWO: 1, SECOND: 1}
        self.assertEqual(self.groups(since=START + 24 * HOUR), later)
        periods = self.ask(series, "day", None, since=START - 2 * HOUR, until=START + 46 * HOUR)["periods"]
        self.assertEqual([self.named(p["groups"]) for p in periods], [{ONE: 1, CODEX: 1}, later])

    def test_with_a_label_and_with_the_agents_below(self):
        """Fault: a report of one label or of an agent with those below it gives accounts or numbers of its own."""
        self.log("a", owner("x"), 1)
        self.log("b", owner("y"), 2, 9)
        self.log("b/m", 3)
        self.ingest()
        dates = {"since": "2026-12-20T03:30:00Z", "until": "2026-12-20T06:00:00Z"}
        labels = parse_labels({"schema": "workflow_auditor.labels.v1", "labels": [{"name": "task", **dates}]}, "0")
        self.assertEqual(self.groups(labels=labels, label="task"), {TWO: 2})
        self.assertEqual(self.named(self.ask(by=("label", "account"), labels=labels)["groups"]),
                         {f"task {TWO}": 2, f"unlabeled {ONE}": 1, f"unlabeled {TWO}": 1})
        self.assertEqual(self.groups(agents=("claude:b:main",), descendants=True), {TWO: 3})

    def test_a_compressed_log(self):
        """Fault: the account of a session is lost when Codex compresses its log."""
        self.codex("a", "a-id", (1, 1), (2, 2))
        path = self.logs / "rollout-a.jsonl"
        path.with_suffix(".jsonl.zst").write_bytes(FakeZstd.compress(path.read_bytes()))
        path.unlink()
        with mock.patch.object(adapters, "zstd_module", lambda: FakeZstd):
            self.ingest()
        self.assertEqual(self.groups(), {CODEX: 2})

    def test_the_command(self):
        """Fault: the option refuses the group, the table does not name it, or compare takes it."""
        self.log("a", owner("x"), 1)
        self.ingest()
        out = self.root / "out.txt"
        self.assertEqual(cli.main(["report", "--db", str(self.db), "--group-by", "account,model", "--format", "text", "--output", str(out)]), 0)
        self.assertRegex(out.read_text(), r"(?s)Account +Model.*Claude Code, account 1 +claude-a")
        side = Selection(START, START + HOUR, group_by=("account",))
        with closing(Store(self.db, readonly=True)) as store, self.assertRaisesRegex(ValueError, "does not group by account"):
            cli.compare_periods(store, side, side)
