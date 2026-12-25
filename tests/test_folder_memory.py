"""A repository keeps its history when a folder goes, and a linked worktree counts as its main repository.
Every step() also checks that an ingest that skips stores what one that reads everything does."""
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock
import json
import os
import shutil
import sqlite3
import subprocess
import sys

from test_folder import ROOT_USER
from test_grouped_storing import DAY
from test_native_activity import called, rollout
from test_unchanged_files import UnchangedCase
from workflow_auditor import adapters, cli
from workflow_auditor.model import Event, Tokens, reconcile
from workflow_auditor.query import Selection, report
from workflow_auditor.store import Store

LOST = "unattributed"


class MemoryCase(UnchangedCase):
    def setUp(self):
        super().setUp()
        self.source["kind"] = "claude"

    def folder(self, name):
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def repo(self, name):
        (self.folder(name) / ".git").mkdir()
        return self.root / name

    def worktree(self, main, name="wt"):
        path = self.folder(name)
        (path / ".git").write_text(f"gitdir: {main}/.git/worktrees/{path.name}\n")
        return path

    def log(self, name, *cwds):
        """A session with one response in each folder."""
        (self.logs / f"{name}.jsonl").write_text("".join(json.dumps({
            "type": "assistant", "sessionId": name, "cwd": str(cwd), "timestamp": DAY + "00Z", "message": {
                "id": f"{name}{n}", "model": "claude-a", "usage": {"input_tokens": 1, "output_tokens": 1}}}) + "\n" for n, cwd in enumerate(cwds)))

    def short(self, name):
        return name.removeprefix(f"{self.root}/")

    def rows(self):
        with closing(Store(self.db, readonly=True)) as store:
            return {Path(s["path"]).stem: s for s in store.sources()}

    def names(self):
        """The repositories of the responses of each file, sorted."""
        with closing(sqlite3.connect(self.db)) as db:
            found = {stem: sorted(self.short(name) for name, in db.execute(
                "SELECT json_extract(data,'$.repo') FROM observations o JOIN scopes s ON s.source_id=o.source_id AND n=scope "
                "WHERE o.source_id=?", (row["id"],))) for stem, row in self.rows().items()}
        return {stem: names[0] if len(names) == 1 else names for stem, names in found.items()}

    def marks(self, stem="a"):
        return {kind: [self.short(name) for name in names] for kind, names in self.rows()[stem]["folders"].items()}

    def now(self, **expected):
        """After an ingest, the repositories of each file."""
        self.step()
        self.assertEqual(self.names(), expected)

    def edit(self, change):
        """Of the stored row of each file, in both databases."""
        for path in (self.db, self.root / "full.sqlite"):
            with closing(sqlite3.connect(path)) as db, db:
                for sid, raw in db.execute("SELECT id,detail FROM sources").fetchall():
                    detail = json.loads(raw)
                    change(detail)
                    db.execute("UPDATE sources SET detail=? WHERE id=?", (json.dumps(detail), sid))


class HistoryStaysTests(MemoryCase):
    def test_a_deleted_worktree_stays_its_main_repository(self):
        """Fault: a worktree is a repository of its own, or its history is lost when it goes, even with --full."""
        main = self.repo("main")
        tree = self.worktree(main)
        self.log("a", tree)
        self.log("b", main)
        self.now(a="main", b="main")
        self.assertEqual(self.marks(), {})
        shutil.rmtree(tree)
        self.assertEqual(self.step(), (0, 2))  # Nor is the file read again.
        self.assertEqual((self.names(), self.marks(), self.marks("b")), ({"a": "main", "b": "main"}, {"gone": ["main"]}, {}))
        shutil.rmtree(main)
        self.now(a="main", b="main")
        self.assertIsNone(self.ingest(full=True).get("unnoticed_changes"))
        self.assertEqual(self.names(), {"a": "main", "b": "main"})

    def test_the_mark_alone_is_no_unnoticed_change(self):
        """Fault: the first --full after a folder went tells of a fault of the skip."""
        main = self.repo("main")
        self.log("a", main)
        self.step()
        shutil.rmtree(main)
        self.assertIsNone(self.ingest(full=True).get("unnoticed_changes"))
        self.assertEqual(self.marks(), {"gone": ["main"]})

    def test_a_subfolder_a_clone_and_a_drive_that_go(self):
        """Fault: history moves for a folder below that was deleted, or while a folder is away for a day."""
        main = self.repo("main")
        self.log("a", self.folder("main/sub"))
        self.log("b", main)
        self.step()
        (main / "sub").rmdir()
        self.now(a="main", b="main")
        main.rename(self.root / "away")
        self.now(a="main", b="main")
        self.repo("main")
        self.now(a="main", b="main")
        self.assertEqual(self.marks("b"), {})

    def test_a_repository_that_was_renamed(self):
        """Fault: its old history is lost, or an alias cannot join both names."""
        main = self.repo("main")
        self.log("a", main)
        self.step()
        main.rename(self.root / "new")
        self.log("b", self.root / "new")
        self.now(a="main", b="new")
        self.config["repo_aliases"] = {str(main): "one", str(self.root / "new"): "one"}
        self.now(a="one", b="one")
        self.assertEqual(self.marks(), {})  # What a person named needs no notice.
        self.config["repo_aliases"] = {}
        self.source["repo"] = "stated"
        self.now(a="stated", b="stated")
        self.assertEqual(self.marks(), {})

    def test_the_first_name_stays_and_unattributed_is_not_one(self):
        """Fault: a later `git init` moves history, or work outside Git can never get a name."""
        inner = self.folder("outer/in")
        self.log("a", inner)
        self.now(a=LOST)
        self.repo("outer")
        self.now(a="outer")
        self.repo("outer/in")
        self.log("b", inner)
        self.now(a="outer", b="outer/in")
        self.assertEqual((self.marks(), self.marks("b")), ({"other": ["outer"]}, {}))
        self.config["repo_aliases"] = {str(inner): "inner"}
        self.now(a="inner", b="inner")
        self.config["repo_aliases"] = {}
        self.now(a="outer", b="outer/in")

    def test_a_path_used_again_by_another_repository(self):
        """Fault: two repositories are mixed under one name; also when the main repository's own path is used again."""
        one, two = self.repo("one"), self.repo("two")
        tree = self.worktree(one)
        self.log("a", tree)
        self.log("m", one)
        self.step()
        self.worktree(two)
        shutil.rmtree(one)
        self.worktree(two, "one")
        self.log("b", tree)
        self.now(a="one", m="one", b="two")

    def test_a_folder_that_cannot_be_looked_at(self):
        """Fault: one closed folder fails the file, or gives the name of the folder above on some versions of Python."""
        self.repo("outer")
        shut = self.repo("outer/shut")
        self.log("a", shut)
        self.step()
        self.log("b", shut / "x")
        self.log("c", shut)
        look = os.stat

        def refused(path, *args, **kwargs):
            if str(path).startswith(f"{shut}/"):
                raise PermissionError
            return look(path, *args, **kwargs)
        with mock.patch("os.stat", refused):
            self.now(a="outer/shut", b=LOST, c="outer/shut")
            self.assertEqual(adapters.repo_fallback(str(shut)), LOST)
        if not ROOT_USER:
            shut.chmod(0)
            self.addCleanup(shut.chmod, 0o755)
            self.now(a="outer/shut", b=LOST, c="outer/shut")

    def test_a_registration_with_another_name(self):
        """Fault: renaming a registration after a folder went loses the history, or marks as a guess what the same file saw."""
        main = self.repo("main")
        tree = self.worktree(main)
        self.log("a", tree)
        self.log("b", tree)
        odd = {"%FF": "main"} if sys.platform == "linux" else {}  # A name that is not UTF-8, which macOS refuses.
        if odd:
            shutil.copy(self.logs / "a.jsonl", os.fsencode(self.logs) + b"/\xff.jsonl")
        self.step()
        self.worktree(self.repo("two"))
        self.log("b", tree, self.root)  # It changes, and keeps what it saw.
        self.step()
        shutil.rmtree(tree)
        self.source["name"] = "new"
        for db in (self.db, self.root / "full.sqlite"):  # A first reading that fails has no memory to give.
            self.ingest(db, full=True, parse=self.stop_at("a", OSError))
        for _ in range(2):
            self.now(a="main", b=["main", LOST], **odd)
            self.assertEqual([self.marks(name) for name in ("a", *odd)], [{"gone": ["main"]}] * (1 + len(odd)))


class InferredTests(MemoryCase):
    def test_from_other_sessions(self):
        """Fault: a session first read after its folder went is lost, or the guess is not marked."""
        main = self.repo("main")
        tree = self.worktree(main)
        self.log("a", tree)
        self.step()
        shutil.rmtree(tree)
        self.log("b", tree)
        self.log("c", self.root / "never")
        self.now(a="main", b="main", c=LOST)
        self.assertEqual((self.marks("b"), self.marks("c")), ({"guessed": ["main"], "inferred": ["wt"]}, {}))
        self.log("a", main)
        self.now(a="main", b="main", c=LOST)  # Its source forgot; the answer stays.
        self.log("d", tree)
        self.now(a="main", b="main", c=LOST, d=LOST)  # A guess teaches nothing.
        self.worktree(self.repo("two"))
        self.now(a="main", b="two", c=LOST, d="two")  # And gives way.
        self.assertEqual(self.marks("b"), {})
        shutil.rmtree(tree)
        self.now(a="main", b="two", c=LOST, d="two")  # Now it was seen.
        self.assertEqual(self.marks("b"), {"gone": ["two"]})

    def test_sessions_that_disagree(self):
        """Fault: of two repositories that had one path, any is taken."""
        self.log("a", self.worktree(self.repo("one")))
        self.step()
        self.log("b", self.worktree(self.repo("two")))
        self.step()
        shutil.rmtree(self.root / "wt")
        self.log("c", self.root / "wt")
        self.now(a="one", b="two", c=LOST)

    def test_from_the_folder_above(self):
        """Fault: a session that went into a folder below after the last ingest is lost, or takes the repository
        of a folder above over that of another one on the way."""
        main = self.repo("main")
        tree = self.worktree(main)
        self.log("a", tree)
        self.log("c", main)
        self.step()
        self.log("a", tree, tree / "src/deep", f"{tree}/")
        self.log("b", tree / "src")
        self.log("c", main, main / "gone")
        self.folder("main/there")
        self.log("d", main, main / "there/gone")
        shutil.rmtree(tree)
        self.now(a=["main"] * 3, b=LOST, c=["main"] * 2, d=["main", LOST])  # d has no memory of its own yet.
        self.assertEqual(self.marks(), {"gone": ["main"], "guessed": ["main"], "inferred": ["wt/", "wt/src/deep"]})
        self.now(a=["main"] * 3, b=LOST, c=["main"] * 2, d=["main"] * 2)
        self.repo("main/other")
        self.log("d", main, main / "other/gone")
        self.now(a=["main"] * 3, b=LOST, c=["main"] * 2, d=["main", LOST])

    def test_not_from_the_home_folder(self):
        """Fault: with the home folder in Git, every folder that is gone below it takes its name."""
        home = self.repo("home")
        self.log("a", home)
        self.step()
        self.log("a", home, home / "project")
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            self.now(a=["home", LOST])
        self.now(a=["home", "home"])


    def test_a_rotated_log_of_an_earlier_version(self):
        """Fault: the worktree's own name, which a log deleted before the upgrade keeps, stops the inference that the other logs allow."""
        tree = self.worktree(self.repo("main"))
        other = self.folder("other")
        self.log("a", tree, other)
        self.log("b", tree)
        self.step()

        def earlier(detail):
            detail.pop("folders")
            detail.pop("read")
            for pair in detail["receipt"]["attribution"]:
                pair["inputs"]["fallback"] = pair["result"]["repo"] = pair["inputs"]["cwd"]
        self.edit(earlier)
        (self.logs / "a.jsonl").unlink()
        self.step()
        shutil.rmtree(tree)
        self.log("c", tree)
        self.log("d", other)
        self.step()
        self.assertEqual([self.names()[name] for name in "bcd"], ["main", "main", "other"])  # What it alone knows still counts.


class DoubtTests(MemoryCase):
    def test_a_damaged_receipt_teaches_nothing(self):
        """Fault: one odd row stops every ingest, or its half is believed."""
        def pair(detail):
            return detail["receipt"]["attribution"][0]
        for number, damage in enumerate((lambda d: pair(d).update(inputs={}), lambda d: d["receipt"].update(attribution=7), lambda d: d.update(receipt=None),
                                         lambda d: pair(d)["inputs"].update(cwd=[1]), lambda d: pair(d)["inputs"].update(fallback=""),
                                         lambda d: pair(d)["inputs"].update(fallback=5), lambda d: d.update(folders=3))):
            with self.subTest(number=number):
                main = self.root / f"main{number}"
                self.repo(main.name)
                self.log("a", main)
                self.step()
                self.edit(damage)
                self.now(a=main.name)
                self.edit(damage)
                shutil.rmtree(main)
                self.now(a=LOST)

    def test_a_home_folder_that_is_gone(self):
        """Fault: a remembered `~name` whose account was deleted fails the file."""
        main = self.repo("main")
        with mock.patch.object(adapters, "drive_path", lambda value: Path(value.replace("~0no-such-user", str(main)))):
            self.log("a", "~0no-such-user")
            self.now(a="main")
        self.now(a="main")
        self.assertEqual(self.marks(), {"gone": ["main"]})

    def test_names_that_an_earlier_version_stored(self):
        """Fault: old history stays under a worktree that is still there, or a file without `folders` is refused."""
        main = self.repo("main")
        tree = self.worktree(main)
        for name, folder in (("a", tree), ("b", main), ("c", tree), ("d", self.folder("plain"))):
            self.log(name, folder)
        self.step()

        def earlier(detail):
            detail.pop("folders")
            detail.pop("read")  # A new version reads every file again.
            for pair in detail["receipt"]["attribution"]:
                if pair["inputs"]["cwd"] == str(tree):
                    pair["inputs"]["fallback"] = pair["result"]["repo"] = str(tree)
        self.edit(earlier)
        self.log("c", self.root)  # Only a remembers it.
        self.now(a="main", b="main", c=LOST, d=LOST)
        self.edit(earlier)
        shutil.rmtree(tree)
        self.now(a="wt", b="main", c=LOST, d=LOST)  # Too late to know.


class WorktreeTests(MemoryCase):
    def test_pointers(self):
        """Fault: a form of `.git` that Git writes is not followed, or a submodule or a damaged file is."""
        self.folder("project/worktrees/x")
        for name, line, expected in (
                ("absolute", "/r/main/.git/worktrees/x", "/r/main"),
                ("tree/relative", "../../main/.git/worktrees/x", "main"),
                ("windows", r"C:\R\Main\.git\worktrees\x", "/mnt/c/r/main"),
                ("bare", "/r/.dotfiles/worktrees/x", "/r/.dotfiles"),
                ("inside", "/r/project/.bare/worktrees/x", "/r/project"),
                ("modules", "/r/modules/main/.git/worktrees/x", "/r/modules/main"),
                ("tilde", "~/main/.git/worktrees/x", "tilde/~/main"),
                ("top", "/.git/worktrees/x", "/"),
                ("submodule", "/r/main/.git/modules/worktrees/x", None),
                ("submodule-tree", "/r/main/.git/modules/sub/worktrees/x", None),
                ("separate", "/r/git/x", None),
                ("project/worktrees/x", "", None),
                ("project/worktrees/x", "../y", None),
                ("project/worktrees", "x", None),
                ("null", "/r/main/.git/worktrees/\0", None),
                ("two-lines", "/r/main/.git/worktrees/x\n/y/worktrees/z", None),
                ("long", "/r/main/.git/worktrees/" + "x" * 5000, None),
                ("bytes", b"/r/\xff/.git/worktrees/x", None)):
            with self.subTest(name=name, line=line):
                folder = self.folder(name)
                (folder / ".git").write_bytes(b"gitdir: " + (line if isinstance(line, bytes) else line.encode()) + b"\r\n")
                self.assertEqual(self.short(adapters.repo_fallback(str(folder))), expected or name)
        for data in (b"", b"\0" * 9000, b"/r/main/.git/worktrees/x", b"gitdir:/r/main/.git/worktrees/x", os.urandom(300)):
            (self.root / "bytes/.git").write_bytes(data)
            self.assertEqual(self.short(adapters.repo_fallback(str(self.root / "bytes"))), "bytes", data)

    def test_a_pointer_is_only_read(self):
        """Fault: a pipe or a device stops the ingest for ever, a large file is loaded, a command is run, or what the
        text names is opened."""
        script = "import sys; from workflow_auditor.adapters import repo_fallback; print(repo_fallback(sys.argv[1]))"
        os.mkfifo(self.folder("pipe") / ".git")
        (self.folder("device") / ".git").symlink_to("/dev/zero")
        for name in ("pipe", "device"):
            done = subprocess.run([sys.executable, "-c", script, str(self.root / name)], cwd=Path(__file__).parents[1],
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual((self.short(done.stdout.strip()), done.stderr), (name, ""))
        large = self.folder("large") / ".git"
        with large.open("wb") as stream:
            stream.write(b"gitdir: /r/main/.git/worktrees/x")
            stream.truncate(10**12)
        self.assertEqual(self.short(adapters.repo_fallback(str(large.parent))), "large")
        tree, touched = self.worktree("/r/main", "tree"), []
        sys.addaudithook(lambda event, args: touched.append((event, str(args[0]))) if event in ("open", "os.listdir", "subprocess.Popen") else None)
        looks = mock.Mock(side_effect=os.stat)
        with mock.patch("os.stat", looks):
            touched.clear()
            self.assertEqual(adapters.repo_fallback(str(tree)), "/r/main")
            opened = list(touched)
        self.assertEqual(opened, [("open", str(tree / ".git"))])
        self.assertEqual({str(call.args[0]) for call in looks.call_args_list}, {str(tree), str(tree / ".git"), "/r/main/.git/worktrees/tree"})

    def test_a_git_folder_that_is_no_worktree(self):
        """Fault: two repositories whose Git folders are in a folder called `worktrees` are joined, or a submodule of a
        worktree is lost; or a worktree whose Git folder is closed to this user is a repository."""
        git = self.folder("store/worktrees/a")
        inner = self.folder("main/.git/worktrees/wt/modules/worktrees/lib")
        for name, pointed in (("one", git), ("lib", inner)):
            (self.folder(name) / ".git").write_text(f"gitdir: {pointed}\n")
            self.assertEqual(self.short(adapters.repo_fallback(str(self.root / name))), name)
        tree = self.worktree(self.root / "main")
        self.assertEqual(self.short(adapters.repo_fallback(str(tree))), "wt")
        look = os.stat

        def refused(path, *args, **kwargs):
            if str(path).startswith(str(self.root / "main/.git/worktrees/wt/")):
                raise PermissionError
            return look(path, *args, **kwargs)
        with mock.patch("os.stat", refused):
            self.assertEqual(self.short(adapters.repo_fallback(str(tree))), "main")
        (self.root / "main/.git/worktrees/wt/commondir").write_text("../..\n")
        self.assertEqual(self.short(adapters.repo_fallback(str(tree))), "main")

    def test_what_git_itself_writes(self):
        """Fault: the forms above are not those of the Git that is installed."""
        if not shutil.which("git"):
            self.skipTest("Git is not installed")
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

        def git(folder, *args):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *args], cwd=folder, env=env, check=True, capture_output=True)
        main = self.folder("main")
        git(main, "init", "-q")
        git(main, "commit", "-q", "--allow-empty", "-m", "x")
        git(main, "worktree", "add", "-q", "../wt", "-b", "one")
        git(self.root, "clone", "-q", "--bare", "main", "bare.git")
        git(self.root / "bare.git", "worktree", "add", "-q", "../other", "-b", "two")
        git(self.root, "clone", "-q", "--separate-git-dir", "store", "main", "apart")
        git(self.root, "clone", "-q", "--separate-git-dir", self.folder("x/worktrees") / "a", "main", "named")
        git(self.root / "wt", "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(main), "worktrees/lib")
        for name, expected in (("main", "main"), ("wt", "main"), ("other", "bare.git"), ("apart", "apart"), ("named", "named"),
                               ("wt/worktrees/lib", "wt/worktrees/lib")):
            self.assertEqual(self.short(adapters.repo_fallback(str(self.root / name))), expected)

    def test_an_alias_on_the_main_repository(self):
        """Fault: a worktree elsewhere does not take the alias of its repository, or that wins over one of its own."""
        main = self.repo("main")
        for name in "abc":
            self.log(name, self.worktree(main, f"trees/{name}"))
        self.log("n", self.root)
        self.step()
        shutil.rmtree(self.root / "trees/b")
        self.config["repo_aliases"] = {str(main): "nice", str(self.root / "trees/c"): "own", LOST: "never"}
        self.now(a="nice", b="nice", c="own", n=LOST)
        self.assertEqual((self.marks("b"), self.marks("c")), ({"gone": ["nice"]}, {}))


    def test_many_aliases_cost_little(self):
        """Fault: each alias is normalized again for every folder of every file; or a cache of it grows without end."""
        self.config["repo_aliases"] = {f"/elsewhere/{n}/": "x" for n in range(20)}
        adapters.path_key.cache_clear()
        for n in range(3000):
            self.assertIsNone(adapters.repo_alias(f"/r/{n}", self.config))
        cached = adapters.path_key.cache_info()
        self.assertEqual((cached.misses, cached.currsize), (3020, cached.maxsize))

    def test_a_report_of_a_worktree_says_where_its_work_is(self):
        """Fault: `--repo` with the path of a worktree gives no events and not a word."""
        main = self.repo("main")
        self.log("a", self.worktree(main))
        self.worktree(main, "tree")
        self.log("b", self.folder("tree/src"))
        self.log("c", self.folder("plain"))
        self.log("d", self.repo("two"))
        self.log("e", main)
        self.step()

        def said(*repos, since="2020-01-01T00:00:00Z"):
            with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                self.assertEqual(cli.main(["report", "--db", str(self.db), "--since", since, *(word for repo in repos for word in ("--repo", str(repo)))]), 0)
            json.loads(out.getvalue())
            return self.short(err.getvalue()).replace(f"{self.root}/", "")
        shutil.rmtree(self.root / "wt")  # From what is stored: no folder is read.
        note = "No events for that --repo: the work in that folder counts as main. A worktree counts as its main repository.\n"
        self.assertEqual([said(self.root / "wt"), said(f"{self.root}/wt/"), said(self.root / "tree")], [note] * 3)
        self.assertEqual([said(*repos) for repos in ((), (main,), (self.root / "two", self.root / "wt"), (self.root / "plain",), ("/none",), (self.root,))], [""] * 6)
        self.assertEqual(said(main, since="2090-01-01T00:00:00Z"), "")
        self.edit(lambda detail: detail["receipt"].update(attribution=7))
        self.assertEqual(said(self.root / "wt"), "")


class CopyTests(MemoryCase):
    """One request in two logs, whose working folder named another repository when the second was read."""
    def test_logs_of_the_other_clients(self):
        """Fault: the exception is for Codex alone, and a copy of another log makes every report `partial`."""
        usage = {"input_tokens": 1, "output_tokens": 1}
        for kind, name, rows in (
                ("claude", "a.jsonl", [{"type": "assistant", "sessionId": "s", "cwd": "CWD", "timestamp": DAY + "00Z",
                                        "message": {"id": "i", "model": "m", "usage": usage}}]),
                ("claude_stream", "a.jsonl", [{"type": "system", "subtype": "init", "session_id": "s", "cwd": "CWD"},
                                              {"type": "result", "session_id": "s", "modelUsage": {"m": {"inputTokens": 1, "outputTokens": 1}}}]),
                ("glm_report", "a/report.json", [{"session_id": "s", "started_utc": DAY + "00Z", "finished_utc": DAY + "09Z", "worktree": "CWD",
                                                  "model": "m", "usage": usage}]),
                ("router", "a.jsonl", [{"requestId": "q", "threadId": "t", "model": "m", "cwd": "CWD", "at": DAY + "00Z", "inputTokens": 1}])):
            with self.subTest(kind=kind):
                for folder in ("outer", "logs"):
                    shutil.rmtree(self.root / folder, ignore_errors=True)
                for db in (self.db, self.root / "full.sqlite"):
                    db.unlink(missing_ok=True)
                self.source.update(kind=kind, accounting_role="primary")
                self.repo("outer")
                text = "".join(json.dumps(row) + "\n" for row in rows).replace("CWD", str(self.folder("outer/in")))
                for path in (self.logs / name, self.logs / name.replace("a", "b", 1)):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(text)
                    self.step()
                    (self.root / "outer/in/.git").mkdir(exist_ok=True)
                with closing(Store(self.db, readonly=True)) as store:
                    events, issues = store.events()
                    self.assertEqual(([self.short(e.repo) for e in events], [i["code"] for i in issues]), (["outer"], ["copied_response_reattributed"]))
                    self.assertNotEqual(report(store, Selection())["status"], "partial")


class CodexCopyTests(MemoryCase):
    """One rollout in two folders of logs, whose working folder named another repository when the second was read."""
    def test_copies_that_recorded_different_folders_conflict(self):
        """One session in two logs, each with its own folder: neither name is a memory of the other's."""
        self.source.update(kind="claude_stream", accounting_role="primary")
        for name in ("one", "two"):
            self.repo(name)
            (self.logs / f"{name}.jsonl").write_text("".join(json.dumps(row) + "\n" for row in (
                {"type": "system", "subtype": "init", "session_id": "s", "cwd": str(self.folder(name))},
                {"type": "result", "session_id": "s", "modelUsage": {"m": {"inputTokens": 1, "outputTokens": 1}}})))
        self.step()
        with closing(Store(self.db, readonly=True)) as store:
            self.assertIn("attribution_conflict", [i["code"] for i in store.events()[1]])
            self.assertEqual(report(store, Selection())["status"], "partial")

    def setUp(self):
        super().setUp()
        self.source.update(kind="codex", roots=[str(self.logs), str(self.folder("archive"))])

    def rollout(self, path, cwd, *rows):
        rows = rollout(*(rows or (1, 2)))
        rows[0]["payload"]["cwd"] = str(cwd)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def result(self):
        with closing(Store(self.db, readonly=True)) as store:
            events, issues = store.events()
            return {self.short(e.repo) for e in events}, {i["code"] for i in issues}, report(store, Selection())["status"]

    def two_readings(self, *rows, later=()):
        self.repo("outer")
        self.rollout(self.logs / "a.jsonl", self.folder("outer/in"), *rows)
        self.step()
        self.repo("outer/in")
        self.rollout(self.root / "archive/b.jsonl", self.root / "outer/in", *(later or rows))
        self.step()

    def test_only_the_repository_differs(self):
        """Fault: a copy found after a `git init` turns every report `partial`."""
        self.two_readings()
        self.assertEqual(self.names(), {"a": ["outer"] * 2, "b": ["outer/in"] * 2})
        names, codes, status = self.result()
        self.assertEqual((names, codes), ({"outer"}, {"copied_response_reattributed"}))
        self.assertNotEqual(status, "partial")

    def test_a_rotated_rollout_found_in_an_archive(self):
        """Fault: the same rollout, first read there after its folder went, conflicts with what was stored."""
        main = self.repo("main")
        self.rollout(self.logs / "a.jsonl", main)
        self.step()
        (self.logs / "a.jsonl").rename(self.root / "archive/b.jsonl")
        shutil.rmtree(main)
        self.now(a=["main"] * 2, b=["main"] * 2)
        self.assertEqual(self.rows()["a"]["status"], "rotated")
        names, codes, status = self.result()
        self.assertEqual((names, codes), ({"main"}, set()))
        self.assertNotEqual(status, "partial")

    def test_a_copy_that_was_cut_has_shorter_times(self):
        """Fault: the times of a tool that had not ended when the file was copied make a conflict, or the shorter ones are kept."""
        call, output = called(until=4)
        for cut, whole in (((call, 2), (call, 2, output)), ((call, 2, output), (call, 2))):
            with self.subTest(first=len(cut)):
                shutil.rmtree(self.root / "outer", ignore_errors=True)
                self.db.unlink(missing_ok=True)
                (self.root / "full.sqlite").unlink(missing_ok=True)
                (self.root / "archive/b.jsonl").unlink(missing_ok=True)
                self.two_readings(*cut, later=whole)
                self.assertEqual(self.result()[:2], ({"outer"}, {"copied_response_reattributed"}))
                with closing(Store(self.db, readonly=True)) as store:
                    event, = store.events()[0]
                self.assertEqual((event.activity_end - event.at) / 60, 2)

    def test_what_still_conflicts(self):
        """Fault: two registrations that state two repositories, another kind of log, or a difference beside the repository
        pass as information."""
        self.two_readings()
        other = {**self.source, "name": "other", "roots": [str(self.root / "archive")], "repo": "stated"}
        self.source["roots"] = [str(self.logs)]
        self.config["sources"].append(other)
        for stated in ("one", None):
            self.source["repo"] = stated
            self.ingest()
            self.assertEqual(self.result()[1:], ({"attribution_conflict"}, "partial"))
        with closing(Store(self.db, readonly=True)) as store:
            event = store.events()[0][0]
        self.config["sources"].pop()
        self.source["repo"] = None
        (self.logs / "n.jsonl").write_text(json.dumps({**event.data(), "repo": "elsewhere"}))
        self.config["sources"].append({"name": "other", "kind": "normalized", "roots": [str(self.logs)], "pattern": "n.jsonl"})
        self.source["exclude"] = ["n.jsonl"]
        self.ingest()
        self.assertIn("attribution_conflict", self.result()[1])

    def test_each_difference(self):
        """Fault: the exception for the repository hides another run, agent, parent, role or interval."""
        first = Event("k", "codex", "p", "b", "m", "r1", "run", None, None, "lead", "b", Tokens(1, 0, 0, 1), "point", 1.0)
        for change, code in (({}, "copied_response_reattributed"), ({"run": "x"}, "attribution_conflict"), ({"agent": "x"}, "attribution_conflict"),
                             ({"parent": "x"}, "attribution_conflict"), ({"role": "x"}, "attribution_conflict"), ({"start": 0.0}, "attribution_conflict")):
            other = Event.from_data({**first.data(), "repo": "r2", **change})
            self.assertEqual([reconcile([first, other], by_folder=lambda: answer)[1] for answer in (True, False)], [[code], ["attribution_conflict"]], change)
