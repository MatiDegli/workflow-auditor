from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from functools import cache, lru_cache, partial
from itertools import chain
from pathlib import Path
from typing import Callable, Iterator
import hashlib
import json
import os
import re
import stat
import sys
import time

from .model import Event, Tokens, identifier, money, number, optional_number, read_mark, timestamp
from .quota_readings import QuotaReadings
from .store import Store
from .retention import capture, captured_file, parent_directory_present, input_shape, printable, result_shape, root_states, membership, membership_settings, suppress_empty, excluded, logical_path

# Other agent types map to roles only through config "type_roles".
ROLES = {"reviewer": "reviewer", "implementer": "implementer", "scout": "scout"}
# Errors from unexpected record shapes. They are recorded per row or per file; anything else
# (database errors, defects) escapes and leaves the import visibly "running".
SHAPE_ERRORS = (ValueError, TypeError, KeyError, AttributeError, IndexError)
UNATTRIBUTED = "unattributed"
PROVIDER_IDS = {"zai-coding": "z.ai", "zai": "z.ai"}  # Ids that clients give a provider.
CODEX_COUNTS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
                "output_tokens", "reasoning_output_tokens")
# Seconds added to each side of a dated issue: always for Claude, whose records can change an event
# beyond their neighbours, where the end of the file bounds the window, and for a record without a
# time of its own, which may have been written a little out of order.
WHEN_MARGIN = 600
# Native activity, in seconds: the most that a tool counts, since the rest may be a person who has not answered,
# and the most that a response counts before its last block.
TOOL_LIMIT, MODEL_LIMIT = 600, 3600
# Tools that only wait for other agents or for a person. See also waits().
WAITS = {"Agent", "Task", "TaskOutput", "AgentOutputTool", "AskUserQuestion", "ExitPlanMode", "Sleep",
         "wait_agent", "request_user_input", "sleep"}
CODEX_SHELLS = {"shell", "local_shell", "container.exec", "shell_command", "exec_command", "unified_exec", "exec"}
# What a command, or a script of Codex's `exec`, runs to sleep or to poll. Not the shell's own `wait`: the jobs it
# waits for are of the same command. A script holds its commands as strings, so a quote can have a backslash, and
# a command can be a list. The gaps have a limit, or one long line would take seconds.
SLEEPS = re.compile(r"""(?<![\w-])sleep(?:[ \t]+|\\?["'],\s*)\\?["']?(?:\.?[\d${]|infinity\b)|\btail\s[^|;&\n]{0,300}--pid"""
                    r"""|\bgh\s+(?:(?:-R|--repo)[ =]\S{1,200}\s+)?(?:run\s+watch|pr\s+checks\s[^|;&\n]{0,300}--watch)\b"""
                    r"""|\binotifywait\b|wait_agent["'\]]*\s*\(""")
SLEEP_WORDS = ("sleep", "--pid", "watch", "inotifywait", "wait_agent")  # One is in all that it finds: ten times faster.


def zstd_module():
    """`compression.zstd` (Python 3.14, where it was built) or None; all use of zstd goes through here."""
    try:
        import compression.zstd as zstd
    except ImportError:
        return None
    return zstd


def decompression_errors() -> tuple[type[Exception], ...]:
    zstd = zstd_module()
    return (EOFError, zstd.ZstdError) if zstd else (EOFError,)


@lru_cache(maxsize=1024)  # It reads only the text; each alias is compared with every folder of every file.
def path_key(value: str) -> str:
    value = value.replace("\\", "/").rstrip("/")
    if re.match(r"^[a-zA-Z]:/", value):
        value = "/mnt/" + value[0].lower() + value[2:]
    return value.casefold() if re.match(r"^/mnt/[a-z]/", value) else value


def drive_path(value: str) -> Path:
    value = value.replace("\\", "/")
    return Path("/mnt/" + value[0].lower() + value[2:] if re.match(r"^[a-zA-Z]:/", value) else value)


def local_path(value: str) -> Path:
    try:
        return drive_path(value).expanduser()
    except RuntimeError:  # No HOME and no account to take it from, or no such user.
        raise ValueError(f"There is no home folder for {value}: write the whole path") from None


def repo_alias(path: str, config: dict) -> str | None:
    aliases = config.get("repo_aliases")
    if not aliases:
        return None
    key = path_key(path)
    for prefix, repo in sorted(aliases.items(), key=lambda p: -len(path_key(p[0]))):
        if key == path_key(prefix) or key.startswith(path_key(prefix) + "/"):
            return repo
    return None


def repo_name(cwd: str | None, source: dict, config: dict, fallback: str | None = None,
              folder: Callable[[str], str] | None = None) -> str:
    if source.get("repo"):
        return source["repo"]
    named = repo_alias(cwd, config) if cwd else None
    if named is None:
        # A truthy cwd is a str by now; an empty one of another type could not be looked up in a cache.
        found = fallback if fallback is not None else (folder or repo_fallback)(cwd) if cwd else UNATTRIBUTED
        # An alias on the main repository also names its worktrees elsewhere.
        named = repo_alias(found, config) if found != UNATTRIBUTED else None
        return found if named is None else named
    return named


def looked_at(path: Path) -> os.stat_result | None:
    """None when it is not there. Any other error is the caller's: Path.exists() hides it in Python 3.14 alone."""
    try:
        return os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None


def main_repository(folder: Path) -> Path:
    """The main repository of a linked worktree, there or not; any other folder is its own. A worktree's `.git` is
    a file of one line, `gitdir: <Git folder of the main repository>/worktrees/<name>`. It is only text from a folder
    that may be anybody's: no command is run, and nothing that it names is opened. Git writes `commondir` in the
    folder of a worktree and not in that of a repository, so one that is there without it is a repository."""
    pointer = folder / ".git"
    try:
        if not stat.S_ISREG(os.stat(pointer).st_mode):  # Opening a pipe would wait for ever.
            return folder
        with pointer.open("rb") as stream:
            data = stream.read(4097)
        line = data.decode().rstrip("\r\n")
    except (OSError, ValueError):
        return folder
    if len(data) > 4096 or not line.startswith("gitdir: ") or "\n" in line or "\0" in line:
        return folder
    pointed = Path(os.path.normpath(folder / drive_path(line[8:])))  # Git does not expand `~` here.
    # Not a submodule called worktrees/x, nor a damaged line that stays beside the folder.
    if pointed.parent.name != "worktrees" or "/.git/modules/" in str(pointed) or pointed.parent in (folder, folder.parent):
        return folder
    try:
        if looked_at(pointed) and not looked_at(pointed / "commondir"):
            return folder
    except (OSError, ValueError):  # Closed to this user: the text decides, as when it is gone.
        pass
    common = pointed.parent.parent
    return common.parent if common.name in (".git", ".bare") else common  # The last, of a bare repository.


def repo_key(folder: Path) -> str:
    return path_key(str(main_repository(folder))) or "/"


def repo_fallback(cwd: str | None) -> str:
    # Discovery labels are paths; no speculative decoding of .claude directory names.
    # Capture this even when an alias wins, so removing it can be replayed without a live cwd.
    # In doubt it is unattributed, which is not remembered.
    if cwd:
        candidate = local_path(cwd)
        try:
            state = looked_at(candidate)
            if state and stat.S_ISDIR(state.st_mode):
                for parent in (candidate, *candidate.parents):
                    if looked_at(parent / ".git"):
                        return repo_key(parent)
        except (OSError, ValueError):
            pass
    return UNATTRIBUTED


class Folders:
    """The repository of each working folder, for one ingest. The memory is what the receipts of earlier ingests
    hold: a file keeps the first repository that each of its folders named. For a folder that is gone and that this
    file never saw, the answer is inferred: it is marked, teaches nothing, and gives way once the folder answers."""
    def __init__(self, rows: list[dict]):
        self.look = cache(repo_fallback)
        self.main = cache(lambda name: repo_key(Path(name)))
        self.files: dict[str, tuple[dict, dict]] = {}  # By id and by path: a renamed registration changes the id.
        self.others: dict[str, set[str]] = {}  # What all the files saw of each folder.
        earlier: dict[str, set[str]] = {}  # Of a log rotated before `folders` was stored: a worktree's own name.
        for row in rows:
            if row["sha256"] is not None:
                self.files[row["id"]] = self.files[row.get("real_path", row["path"])] = own = self.stored(row)
                for cwd, repo in own[0].items():
                    (self.others if "folders" in row else earlier).setdefault(cwd, set()).add(repo)
        self.others = {**earlier, **self.others}

    def stored(self, row: dict) -> tuple[dict[str, str], dict[str, str]]:
        """What the folders named, and what was inferred. A receipt that cannot be read teaches nothing."""
        seen, inferred = {}, {}
        try:
            marked = row["folders"].get("inferred", ()) if "folders" in row else ()
            for inputs in (pair["inputs"] for pair in row["receipt"]["attribution"]):
                cwd, repo = inputs["cwd"], inputs["fallback"]
                if not isinstance(cwd, (str, type(None))) or not isinstance(repo, str):
                    return {}, {}
                if cwd and repo not in ("", UNATTRIBUTED):
                    # Without `folders`, an earlier version stored it: a worktree had its own name.
                    (inferred if cwd in marked else seen)[cwd] = repo if "folders" in row else self.main(repo)
        except SHAPE_ERRORS:
            return {}, {}
        return seen, inferred

    def of(self, source_id: str, path: Path) -> tuple[dict, dict]:
        return self.files.get(source_id) or self.files.get(str(path)) or ({}, {})

    def repository(self, own: tuple[dict, dict], cwd: str | None) -> str:
        seen, inferred = own
        if cwd in seen:
            return seen[cwd]
        now = self.look(cwd)
        if now != UNATTRIBUTED or not cwd:
            return now
        others = self.others.get(cwd, ())
        return inferred.get(cwd) or (next(iter(others)) if len(others) == 1 else self.above(seen, cwd))

    def above(self, seen: dict[str, str], cwd: str) -> str:
        """What the same file saw of the nearest folder above, unless a folder on the way that is still there names
        another repository, or it is the home folder, which can hold many others."""
        known, met = {path_key(folder): repo for folder, repo in seen.items()}, set()
        folder = Path(path_key(cwd))
        for parent in map(str, (folder, *folder.parents)) if known else ():
            met.add(self.look(parent))
            if parent in known:
                repo = known[parent]
                return repo if met <= {UNATTRIBUTED, repo} and repo != path_key(os.path.expanduser("~")) else UNATTRIBUTED
        return UNATTRIBUTED

    def marks(self, own: tuple[dict, dict], receipt: dict, source: dict, config: dict) -> dict[str, list[str]]:
        """What the folders do not confirm today. `inferred`: the working folders whose answer is. The others hold names
        of repositories: `guessed`, inferred; `gone`, remembered of a folder that names none now; `other`, of one that
        names another. Not those that the registration or an alias on the folder gives."""
        found: dict[str, set[str]] = {}
        for pair in receipt["attribution"]:
            cwd, repo = pair["inputs"]["cwd"], pair["inputs"]["fallback"]
            if not cwd or repo == UNATTRIBUTED:
                continue
            try:
                now = self.look(cwd)
            except ValueError:  # `~name` of an account that is gone.
                now = UNATTRIBUTED
            if now == repo:
                continue
            inferred = now == UNATTRIBUTED and cwd not in own[0]
            if inferred:
                found.setdefault("inferred", set()).add(cwd)
            if not source.get("repo") and repo_alias(cwd, config) is None:
                found.setdefault("guessed" if inferred else "gone" if now == UNATTRIBUTED else "other", set()).add(pair["result"]["repo"])
        return {kind: sorted(names) for kind, names in sorted(found.items())}


def provider(model: str, source: dict, recorded: str | None = None) -> tuple[str, str]:
    """The provider of one event and its basis. Nearest first: the registration; for Codex, the prefix
    `zai-coding/` of the turn's model; what the client recorded, for Codex the last settings record
    before the turn's usage and, without one, the session; the model's family.
    The prefix goes before the record because Codex cannot change provider while it runs: behind one
    endpoint that serves several, every record keeps naming the session's. Other prefixes say nothing:
    a gateway names its models `zai/glm-4.6` too, and there the record is right."""
    if source.get("provider"):
        return source["provider"], "registration"
    named = "z.ai" if source.get("kind") == "codex" and model.startswith("zai-coding/") else None
    if recorded:
        known = PROVIDER_IDS.get(recorded, recorded)
        return (named, "model_prefix") if named and named != known else (known, "client_recorded")
    if model.startswith("claude-"):
        return "anthropic", "model_family_inference"
    if named or "glm-" in model:
        return "z.ai", "model_family_inference"
    if model.startswith("gpt-"):
        return "openai", "model_family_inference"
    return "unknown", "unknown"


def role_name(agent: str | None, agent_type: str | None, root: bool, source: dict, config: dict) -> tuple[str, str]:
    overrides = config.get("agent_roles", {})
    if agent in overrides:
        return overrides[agent], "explicit_agent_map"
    if source.get("role"):
        return source["role"], "registration"
    types = {**ROLES, **config.get("type_roles", {})}
    if agent_type in types:
        return types[agent_type], "agent_type"
    return ("lead", "structural_root") if root else ("unknown", "unclassified")


def replay_attribution(inputs: dict, source: dict, config: dict) -> dict:
    if inputs["explicit"] is not None:
        return dict(inputs["explicit"])
    agent = (source.get("agent") or inputs["native_agent"]) if source["kind"] == "router" else inputs["agent"]
    prov, basis = provider(inputs["model"], source, inputs["recorded_provider"])
    role, role_basis = role_name(agent, inputs["agent_type"], inputs["root"], source, config)
    return {"repo": repo_name(inputs["cwd"], source, config, inputs["fallback"]), "provider": prov,
            "provider_basis": basis, "agent": agent, "role": role, "role_basis": role_basis,
            "included": not (source["kind"] == "claude" and inputs["native_agent"] in source.get("exclude_agents", []))}


class Attribution:
    def __init__(self, source: dict, config: dict, folder: Callable[[str | None], str]):
        self.source, self.config, self.folder, self.pairs = source, config, folder, {}
        self.replayable = True

    def of(self, *, event=None, cwd=None, model="unknown", recorded=None, native=None,
           agent=None, agent_type=None, root=False, explicit=False):
        # Capture observes main's result; malformed metadata must never change the parser path.
        try:
            if (cwd and not isinstance(cwd, str)) or (recorded and not isinstance(recorded, str)):
                self.replayable = False
            inputs = dict(cwd=cwd if isinstance(cwd, str) else None, fallback="unattributed", model=model,
                          recorded_provider=recorded if isinstance(recorded, str) else None, native_agent=native,
                          agent=agent, agent_type=agent_type if isinstance(agent_type, str) else None,
                          root=root, explicit=None)
            if not input_shape(inputs):
                self.replayable = False
                return
            inputs["fallback"] = self.folder(inputs["cwd"])
            result = ({**{k: getattr(event, k) for k in
                       ("repo", "provider", "provider_basis", "agent", "role", "role_basis")}, "included": True}
                      if event is not None else replay_attribution(inputs, self.source, self.config))
            if explicit:
                inputs["explicit"] = result
            if not result_shape(result):
                self.replayable = False
                return
            self.pairs[json.dumps(inputs, sort_keys=True)] = {"inputs": inputs, "result": result}
        except (OSError, *SHAPE_ERRORS):
            self.replayable = False


def claude_tokens(usage: dict) -> Tokens:
    flat = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    if not any(usage.get(k, 0) for k in flat) and usage.get("iterations"):
        parts = [claude_tokens(item) for item in usage["iterations"]]
        def add(field: str) -> int | None:
            values = [getattr(x, field) for x in parts]
            return sum(values) if all(v is not None for v in values) else None
        return Tokens(**{k: add(k) for k in Tokens.__dataclass_fields__})
    fresh, output = optional_number(usage.get("input_tokens")), optional_number(usage.get("output_tokens"))
    read = number(usage.get("cache_read_input_tokens", 0))
    detail = usage.get("cache_creation") or {}
    w5 = optional_number(detail.get("ephemeral_5m_input_tokens"))
    w1 = optional_number(detail.get("ephemeral_1h_input_tokens"))
    written = number(usage.get("cache_creation_input_tokens", (w5 or 0) + (w1 or 0)))
    inp = fresh + read + written if fresh is not None else None
    reasoning = optional_number((usage.get("output_tokens_details") or {}).get("thinking_tokens"))
    return Tokens(inp, read, written, output, reasoning, w5, w1)


def service_option(value: object, standard: str) -> str:
    # Claude's speed and inference_geo: a missing key or null is unknown, an explicit "" is the
    # standard value (standard, global), and anything else is kept as recorded.
    return "unknown" if value is None else standard if value == "" else str(value)


def codex_tokens(usage: dict) -> Tokens:
    return Tokens(*(optional_number(usage.get(k)) for k in CODEX_COUNTS))


def counter_keys(session: str, vector: dict) -> tuple[str, ...]:
    # Where counters are compared across files, a null cache write and 0 are the same value.
    written = vector["cache_write_input_tokens"]
    return tuple(identifier("codex_counter", session, {**vector, "cache_write_input_tokens": w})
                 for w in ((None, 0) if written in (None, 0) else (written,)))


def base_counter(total: dict, last: object) -> dict | None:
    """The counter a file started from: its first total minus that request's usage, when above zero.
    None also when the usage is missing or unusable."""
    if not isinstance(last, dict):
        return None
    try:
        codex_tokens(last)
    except ValueError:
        return None
    base = {}
    for name in CODEX_COUNTS:
        above, used = total[name], last.get(name)
        # Keys already treat a null and a 0 cache write alike, so either may stand for the other here.
        if above is None and used is None or name == "cache_write_input_tokens" and not above and not used:
            base[name] = None
        elif above is None or used is None or used > above:
            return None
        else:
            base[name] = above - used
    return base if any(base.values()) else None


def json_object(raw: str | bytes) -> dict:
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("JSON document must be an object")
    return value


@dataclass
class Parsed:
    events: list[Event]
    issues: list[dict]
    digest: str
    raw_lines: int
    account: str | None = field(default=None, kw_only=True)  # Of Codex: a hash, see QuotaReadings.account().
    accounts: dict = field(default_factory=dict, kw_only=True)  # Of Claude, by the file's own agent: its last answer, and `[from, hash]` for each change.
    receipt: dict
    codex_copy: dict = field(default_factory=dict)  # A fork's parent, the lines its issues name, and the run of a file without rows.
    quota: list[tuple] = field(default_factory=list)  # Codex's readings of the account's limits.
    mark: tuple[str, str] | None = None  # The stage and branch in the agent's description, of which nothing else is kept.


def recorded_time(raw: object) -> float | None:
    """A record's timestamp as UTC epoch seconds, or None when it has no usable one."""
    try:
        return timestamp(raw)
    except (ValueError, OverflowError):
        return None


def date_issues(issues: list[dict], stamps: dict[int, object], yields: list[int], contexts: list[int] | None,
                meta_line: int | None, modified: float) -> None:
    """Add `when` to each issue that names a line: the UTC epoch seconds, inclusive, outside which
    the record changes no figure; None leaves that side open.

    stamps holds the raw timestamps by line, in file order; yields the lines that gave an event.
    contexts (Codex only, else None) holds the lines whose turn_context set the model, and meta_line
    the line of the session_meta. modified is the modification time of the file read.

    A record reaches to the next one that yields an event, for Codex the first after the next
    turn_context; without it, to the end of the file. Timestamps can go backwards, so every one up
    to there counts. Before the session_meta it stays open: the lost line may have named another
    session, whose forks are not known."""
    dated = [issue for issue in issues if "line" in issue]
    if not dated:
        return
    times = {line: value for line, raw in stamps.items() if (value := recorded_time(raw)) is not None}
    lines, values = list(times), list(times.values())
    for issue in dated:
        line, reach = issue["line"], None
        start = line
        if contexts is not None:
            following = bisect_right(contexts, line)
            start = (contexts[following] if following < len(contexts)
                     and meta_line is not None and meta_line < line else None)
        if start is not None:
            following = bisect_right(yields, start)
            if following < len(yields) and yields[following] in times:
                reach = yields[following]
        before, after = bisect_left(lines, line), bisect_right(lines, line)
        ahead = values[after:] if reach is None else values[after:bisect_right(lines, reach)]
        if reach is None:
            ahead.append(modified)
        own = times.get(line)
        if own is not None:
            low, high = min([own, *ahead]), max([own, *ahead])
        else:
            low = min([values[before - 1], *values[after:]]) if before else None
            high = max([*ahead, *values[:before]])
        margin = WHEN_MARGIN if contexts is None or reach is None or own is None else 0
        unnamed = contexts is not None and (meta_line is None or line < meta_line)
        issue["when"] = [None if low is None else low - margin, None if unnamed else high + margin]


def waits(name: str, given: str = "") -> bool:
    """Codex's `wait` was the first name of `wait_agent`; the one that names a cell follows a command that runs."""
    return name in WAITS or name == "wait" and "cell_id" not in given


def sleeps(command: str) -> bool:
    """The whole command counts as a wait. Codex's arguments are JSON in a string: a new line is written `\\n`, a tab `\\t`."""
    return any(word in command for word in SLEEP_WORDS) and SLEEPS.search(command.replace("\\n", "\n").replace("\\t", "\t")) is not None


@dataclass(slots=True)
class Response:
    """When one answer of the model worked. Times only: never a command, nor what matched in it."""
    asked: float  # The latest input before it.
    first: float
    last: float
    calls: list[list] = field(default_factory=list)  # Of each tool: called, returned or None, whether it sleeps.

    def activity(self) -> dict:
        """The event's native fields: one interval, from the input to the last block or to the end of its tools."""
        end = unclear = shell = self.last
        for called, returned, asleep in self.calls:
            if returned is None:
                continue
            if asleep:
                shell = max(shell, returned)
            else:
                end, unclear = max(end, min(returned, called + TOOL_LIMIT)), max(unclear, returned)
        start = max(min(self.asked, self.first), self.last - MODEL_LIMIT)
        return {"activity_start": start, "activity_end": end, "activity_basis": "native",
                "unclear_until": unclear if unclear > end else None, "shell_until": shell if shell > end else None}


class Responses:
    """The responses of one file, by agent. Records can be out of order, so times are compared, never places."""

    def __init__(self) -> None:
        self.asked: dict[str, float] = {}  # Per agent, the latest input that no response has answered.
        self.found: dict[tuple, Response] = {}
        self.calls: dict[tuple, list] = {}
        self.inputs = 0  # Codex: what comes between two of them is one response.
        self.latest: Response | None = None
        self.events: list[tuple[int, Response]] = []

    def input(self, agent: str, at: float) -> None:
        self.asked[agent] = max(at, self.asked.get(agent, at))

    def block(self, agent: str, name: object, at: float) -> Response:
        response = self.found.get((agent, name))
        if response is None:
            response = self.found[agent, name] = Response(self.asked.pop(agent, at), at, at)
        response.first, response.last = min(response.first, at), max(response.last, at)
        return response

    def call(self, response: Response, agent: str, call_id: object, at: float, asleep: bool) -> None:
        if isinstance(call_id, str):
            response.calls.append(self.calls.setdefault((agent, call_id), [at, None, asleep]))

    def result(self, agent: str, call_id: object, at: float) -> None:
        call = self.calls.get((agent, call_id)) if isinstance(call_id, str) else None
        if call and call[1] is None:
            call[1] = at

    def claude_input(self, agent: str, row: dict) -> None:
        at = recorded_time(row.get("timestamp"))
        if at is not None:
            self.input(agent, at)
            for block in content_blocks(row, "tool_result"):
                self.result(agent, block.get("tool_use_id"), at)

    def claude_block(self, event: Event, index: int, row: dict) -> None:
        if event.at is None:
            return
        known = len(self.found)
        response = self.block(event.agent, event.key, event.at)
        if len(self.found) > known:
            self.events.append((index, response))
        for block in content_blocks(row, "tool_use"):
            if not waits(str(block.get("name"))):
                given = block.get("input")
                command = given.get("command") if isinstance(given, dict) else None
                self.call(response, event.agent, block.get("id"), event.at, isinstance(command, str) and sleeps(command))

    def codex_item(self, payload: object, at: float | None) -> None:
        if at is None or not isinstance(payload, dict):
            self.latest = None  # Its counter must not take the times of an earlier response.
            return
        kind, call_id = str(payload.get("type")), payload.get("call_id")
        if kind.endswith("_output") or kind.endswith("message") and payload.get("role") != "assistant":
            self.inputs += 1
            self.input("", at)
            self.result("", call_id, at)
            return
        self.latest = self.block("", self.inputs, at)
        if kind.endswith("_call"):
            name = str(payload.get("name") or kind.removesuffix("_call"))
            given = payload.get("arguments") or payload.get("input") or payload.get("action")
            given = given if isinstance(given, str) else json.dumps(given)
            if not waits(name, given):
                self.call(self.latest, "", call_id, at, name in CODEX_SHELLS and sleeps(given))

    def date(self, events: list[Event]) -> None:
        """Give each response's activity to its event: of Claude's, which has one for each block, to the first read."""
        for index, response in self.events:
            for name, value in response.activity().items():  # Nobody else has the event yet; replace() costs 8% of a parse.
                object.__setattr__(events[index], name, value)


def claude_file_agent(path: Path) -> tuple[str, str]:
    """The session and the agent of a Claude file, for its records that do not say theirs."""
    if path.stem.startswith("agent-"):
        return path.parent.parent.name, path.stem.removeprefix("agent-")
    return path.stem, "main"


def content_blocks(row: dict, kind: str) -> list[dict]:
    """The blocks of one kind in a Claude record; none when it has another shape."""
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [b for b in content if isinstance(b, dict) and b.get("type") == kind] if isinstance(content, list) else []


def read_jsonl(path: Path, issues: list[dict], digest: object, codex: bool = False) -> Iterator[tuple[int, dict]]:
    # Digest and line numbers are those of the uncompressed content.
    zstd = zstd_module() if codex and path.name.endswith(".jsonl.zst") else None
    with zstd.open(path, "rb") if zstd else path.open("rb") as stream:
        for line, raw in enumerate(stream, 1):
            digest.update(raw)
            try:
                value = json.loads(raw)
                if isinstance(value, dict):
                    yield line, value
                else:
                    issues.append({"code": "json_record_not_object", "line": line})
            except (ValueError, UnicodeError):
                issues.append({"code": "invalid_json", "line": line})


def parse(path: Path, source: dict, config: dict, folder: Callable[[str | None], str] | None = None) -> Parsed:
    """`folder` answers for repo_fallback(); an ingest gives one that looks at each working folder once."""
    kind, folder = source["kind"], folder or repo_fallback
    attribution = Attribution(source, config, folder)
    def finish(events, issues, digest, lines):
        receipt = capture(source, digest, list(attribution.pairs.values()), attribution.replayable)
        return Parsed(events, issues, digest, lines, receipt, codex_copy, quota.rows(), mark)
    issues: list[dict] = []
    events: list[Event] = []
    digest = hashlib.sha256()
    last_line = 0
    meta: dict = {}
    mark = None
    previous: dict | None = None
    model = "unknown"
    last_result: dict | None = None
    result_cost: str | None = None
    settings: dict = {}
    codex_copy: dict = {}
    quota = QuotaReadings()
    meta_line = 0
    # Codex: the provider of the last settings record, and whether the file may hold another thread's records.
    settings_provider: str | None = None
    inherited = False
    # What dating the issues needs: raw timestamps by line, and the lines that gave an event or a model.
    stamps: dict[int, object] = {}
    yields: list[int] = []
    contexts: list[int] = []
    # Codex `info: null` readings: whether model output came before, those awaiting a counter, those excused.
    output = False
    awaiting: list[int] = []
    excused: set[int] = set()
    responses = Responses()
    file_sid, file_aid = claude_file_agent(path)
    account: str | None = None  # Claude: the one that the latest line of this file's own agent names.
    accounts: dict[str, list] = {}
    def own(sid: str, aid: str) -> bool:  # A row of another session, or of another agent, is a copy.
        return aid == file_aid and (sid == file_sid if aid == "main" else sid in path.parts)  # Some are deeper than subagents/.
    if kind == "claude":
        sidecar = path.with_suffix(".meta.json")
        if sidecar.is_file():
            data = json_object(sidecar.read_text())
            settings = {k: data.get(k) for k in ("agentType", "parentAgentId")}
            mark = read_mark(data.get("description"))
    if kind == "glm_report":
        raw = path.read_bytes()
        digest.update(raw)
        row = json_object(raw)
        if not row.get("session_id") or not isinstance(row.get("usage"), dict):
            return finish([], [{"code": "not_an_attempt_report"}], digest.hexdigest(), 1)
        model = str(row.get("model") or "unknown")
        prov, basis = provider(model, source)
        sid = str(row["session_id"])
        start, end = timestamp(row.get("started_utc")), timestamp(row.get("finished_utc"))
        role, role_basis = role_name(None, None, False, source, config)
        attribution.of(cwd=row.get("worktree"), model=model)
        events.append(Event(identifier("glm_report", sid, row.get("started_utc")), "claude_code", prov, basis,
                            model, repo_name(row.get("worktree"), source, config, folder=folder), sid, None, None, role, role_basis,
                            claude_tokens(row["usage"]), "aggregate", start=start, end=end,
                            cli_usd=money(row.get("total_cost_usd")), unit="attempt_total"))
        return finish(events, issues, digest.hexdigest(), 1)
    for line, row in read_jsonl(path, issues, digest, kind == "codex"):
        last_line = line
        if "timestamp" in row:
            stamps[line] = row["timestamp"]
        try:
            if kind == "claude" and row.get("type") in ("session-owner", "attachment") and own(
                    row.get("sessionId") or file_sid, row.get("agentId") or file_aid):
                named = row if row["type"] == "session-owner" else row.get("attachment")
                account = quota.account(named, "claude", "accountUuid") or account
            if kind == "normalized":
                values = dict(row)
                for k in ("at", "start", "end", "activity_start", "activity_end"):
                    if isinstance(values.get(k), str):
                        values[k] = timestamp(values[k])
                events.append(Event.from_data(values))
                attribution.of(event=events[-1], model=events[-1].model, explicit=True)
            elif kind == "claude" and row.get("type") == "assistant" and isinstance(row.get("message"), dict):
                msg = row["message"]
                if not isinstance(msg.get("usage"), dict):
                    continue
                if row.get("session_id") and not row.get("timestamp"):
                    issues.append({"code": "stream_requires_claude_stream_adapter", "line": line})
                    continue
                sid, aid = str(row.get("sessionId") or file_sid), row.get("agentId") or file_aid
                if aid in source.get("exclude_agents", []):
                    attribution.of(cwd=row.get("cwd"), model=str(msg.get("model") or "unknown"),
                                   native=aid, agent=f"claude:{sid}:{aid}",
                                   agent_type=settings.get("agentType"), root=aid == "main")
                    continue
                agent = f"claude:{sid}:{aid}"
                role, role_basis = role_name(agent, settings.get("agentType"), aid == "main", source, config)
                model = str(msg.get("model") or "unknown")
                prov, basis = provider(model, source)
                attribution.of(cwd=row.get("cwd"), model=model, native=aid,
                               agent=agent, agent_type=settings.get("agentType"), root=aid == "main")
                usage = msg["usage"]
                if not (msg.get("id") or row.get("requestId")):
                    # Progressive blocks of one response share no other key; a per-row uuid would count each block.
                    issues.append({"code": "missing_response_identity", "line": line})
                    continue
                key = identifier("claude_response", msg.get("id") or row.get("requestId"))
                parent = f"claude:{sid}:main" if aid != "main" else None
                if settings.get("parentAgentId"):
                    parent = f"claude:{sid}:{settings['parentAgentId']}"
                events.append(Event(key, "claude_code", prov, basis, model,
                                    repo_name(row.get("cwd"), source, config, folder=folder), sid, agent, parent, role, role_basis,
                                    claude_tokens(usage), "point", at=timestamp(row.get("timestamp")),
                                    speed=service_option(usage.get("speed"), "standard"),
                                    geo=service_option(usage.get("inference_geo"), "global")))
                if events[-1].at is not None and own(sid, aid):
                    known = accounts.setdefault(agent, [events[-1].at, []])
                    known[0] = max(known[0], events[-1].at)
                    if account and (not known[1] or known[1][-1][1] != account):
                        known[1].append([events[-1].at, account])
                yields.append(line)
                responses.claude_block(events[-1], len(events) - 1, row)
            elif kind == "claude" and row.get("type") in ("user", "attachment"):
                responses.claude_input(f"claude:{row.get('sessionId') or file_sid}:{row.get('agentId') or file_aid}", row)
            elif kind == "codex":
                payload = row.get("payload") or {}
                if row.get("type") == "session_meta" and not meta:
                    meta, meta_line = payload, line
                if row.get("type") == "session_meta" and isinstance(payload, dict) and isinstance(meta, dict):
                    inherited = inherited or bool(payload.get("forked_from_id")) or payload.get("id") != meta.get("id")
                if row.get("type") == "turn_context":
                    responses.inputs += 1  # A turn may have no input of its own; the time of one before it is kept.
                    responses.latest = None  # One cut off before its counter must not lend its times to the next.
                if row.get("type") == "turn_context" and payload.get("model"):
                    model = str(payload["model"])
                    contexts.append(line)
                # Anything but a user, system or developer message; a tool's result implies a call.
                if row.get("type") == "response_item" and not (isinstance(payload, dict) and payload.get("type") == "message"
                                                             and payload.get("role") in ("user", "system", "developer")):
                    output = True
                if row.get("type") == "response_item":
                    responses.codex_item(payload, recorded_time(row.get("timestamp")))
                if row.get("type") == "event_msg" and payload.get("type") == "thread_settings_applied":
                    # Older records name no thread: in a fork one may be the parent's, and its own may be missing.
                    applied = payload.get("thread_settings")
                    value = applied.get("model_provider_id") if isinstance(applied, dict) else None
                    if value and isinstance(value, str) and (payload.get("thread_id") or not inherited):
                        settings_provider = value
                if row.get("type") != "event_msg" or payload.get("type") != "token_count":
                    continue
                try:  # Before a counter that is repeated or missing is left; an odd reading is not an issue of the usage.
                    quota.add(line, recorded_time(row.get("timestamp")), payload)
                except (*SHAPE_ERRORS, ArithmeticError):
                    pass
                if "info" in payload and payload["info"] is None and isinstance(payload.get("rate_limits"), dict):
                    if output:
                        awaiting.append(line)
                    else:
                        excused.add(line)
                info = payload.get("info") or {}
                current = info.get("total_token_usage")
                if not isinstance(current, dict) or not meta.get("id"):
                    issues.append({"code": "missing_counter_identity", "line": line})
                    continue
                vector = {k: optional_number(current.get(k)) for k in CODEX_COUNTS}
                if previous == vector:
                    excused.update(awaiting)
                    continue
                if previous is not None and any(a is not None and b is not None and b < a for a, b in zip(previous.values(), vector.values())):
                    issues.append({"code": "counter_reset_unresolved", "line": line})
                    previous = vector
                    awaiting.clear()  # A later total may not hold what was spent before the reset.
                    continue
                delta = {k: v - ((previous or {}).get(k) or 0) if v is not None and (previous is None or previous[k] is not None) else None
                         for k, v in vector.items()}
                first, previous = previous is None, vector
                sid = str(meta["id"])
                parent_source = meta.get("source")
                parent_id = parent_source.get("subagent", {}).get("thread_spawn", {}).get("parent_thread_id") if isinstance(parent_source, dict) else None
                agent = f"codex:{sid}"
                role, role_basis = role_name(agent, None, not parent_id, source, config)
                recorded = meta.get("model_provider")
                # A record that names the same provider changes nothing, the published basis included.
                if settings_provider and provider(model, source, settings_provider)[0] != provider(model, source, recorded)[0]:
                    recorded = settings_provider
                prov, basis = provider(model, source, recorded)
                attribution.of(cwd=meta.get("cwd"), model=model,
                               recorded=recorded, native=sid, agent=agent, root=not parent_id)
                forked = meta.get("forked_from_id")
                forked = forked if isinstance(forked, str) and forked != sid else None
                origin_keys = counter_keys(forked, vector) if forked else ()
                base_keys: tuple[str, ...] = ()
                base = base_counter(vector, info.get("last_token_usage")) if first else None
                if base:  # The file continues a session: only this request was spent in it.
                    delta = info["last_token_usage"]
                    base_keys = counter_keys(sid, base) + (counter_keys(forked, base) if forked else ())
                events.append(Event(identifier("codex_counter", sid, vector), "codex", prov, basis, model,
                                    repo_name(meta.get("cwd"), source, config, folder=folder), sid, agent,
                                    f"codex:{parent_id}" if parent_id else None, role, role_basis,
                                    codex_tokens(delta), "point", at=timestamp(row.get("timestamp")), unit="counter_delta",
                                    origin_keys=origin_keys, base_keys=base_keys))
                yields.append(line)
                if responses.latest:  # Before or after the results of its tools, as the version of Codex writes it.
                    responses.events.append((len(events) - 1, responses.latest))
                    responses.latest = None  # A later counter without items of its own is not of this response.
                excused.update(awaiting)
                if forked:
                    codex_copy.update(parent=forked, meta_line=meta_line)
                if base_keys:
                    codex_copy["base_line"] = line
            elif kind == "claude_stream":
                if row.get("type") == "system" and row.get("subtype") == "init" and not meta:
                    meta = {k: row.get(k) for k in ("session_id", "cwd", "model")}
                if row.get("type") == "result":
                    last_result = row
                    value = money(row.get("total_cost_usd"))
                    if value is not None and (result_cost is None or float(value) > float(result_cost)):
                        result_cost = value
            elif kind == "router":
                if not row.get("requestId"):
                    issues.append({"code": "router_request_id_missing", "line": line})
                    continue
                model = str(row.get("model") or "unknown")
                prov, basis = provider(model, source, row.get("provider"))
                # Billed counters take precedence over local accepted-context estimates.
                tokens = Tokens(optional_number(row.get("billedInputTokens", row.get("inputTokens"))),
                                optional_number(row.get("cachedInputTokens")), 0,
                                optional_number(row.get("billedOutputTokens", row.get("outputTokens"))),
                                optional_number(row.get("reasoningTokens")))
                agent = source.get("agent") or row.get("agentId") or row.get("threadId")
                role, role_basis = role_name(agent, None, False, source, config)
                attribution.of(cwd=row.get("cwd"), model=model,
                               recorded=row.get("provider"), native=row.get("agentId") or row.get("threadId"))
                events.append(Event(identifier("router_request", prov, row["requestId"]), "model_router", prov, basis,
                                    model, repo_name(row.get("cwd"), source, config, folder=folder), str(row.get("threadId") or row["requestId"]),
                                    agent, None, role, role_basis, tokens, "point", at=timestamp(row.get("at")), unit="router_request"))
        except SHAPE_ERRORS as exc:
            issues.append({"code": "invalid_accounting_record", "line": line, "exception": type(exc).__name__})
    responses.date(events)
    if kind == "claude_stream" and last_result:
        sid = str(last_result.get("session_id") or meta.get("session_id") or identifier(str(path)))
        models = last_result.get("modelUsage") or {}
        if not isinstance(models, dict) or not models:
            issues.append({"code": "final_model_usage_missing"})
            return finish(events, issues, digest.hexdigest(), last_line)
        for model, usage in models.items():
            prov, basis = provider(model, source)
            tokens = Tokens(number(usage.get("inputTokens", 0)) + number(usage.get("cacheReadInputTokens", 0)) + number(usage.get("cacheCreationInputTokens", 0)),
                            number(usage.get("cacheReadInputTokens", 0)), number(usage.get("cacheCreationInputTokens", 0)),
                            optional_number(usage.get("outputTokens")), optional_number(usage.get("thinkingTokens")))
            role, role_basis = role_name(None, None, False, source, config)
            attribution.of(cwd=meta.get("cwd"), model=model)
            events.append(Event(identifier("cli_total", sid, model), "claude_code", prov, basis, model,
                                repo_name(meta.get("cwd"), source, config, folder=folder), sid, None, None, role, role_basis,
                                tokens, "aggregate", start=timestamp(source.get("since")), end=timestamp(source.get("until")),
                                cli_usd=money(usage.get("costUSD")) if len(models) > 1 else result_cost, unit="run_model_total"))
    elif kind == "claude_stream":
        issues.append({"code": "final_result_missing"})
    if excused:
        issues[:] = [i for i in issues if not (i["code"] == "missing_counter_identity" and i["line"] in excused)]
    if issues and kind in ("claude", "codex"):
        date_issues(issues, stamps, yields, contexts if kind == "codex" else None,
                    meta_line if meta else None, path.stat().st_mtime)
        if kind == "codex":
            # After a reset the counter can pass again through a total it had: the two requests share
            # a key and merge into the earlier one, so a later loss can change it.
            reset = min((i["line"] for i in issues if i["code"] == "counter_reset_unresolved"), default=float("inf"))
            repeated = len({e.key for e in events}) < len(events)
            for issue in issues:
                if "when" in issue and (repeated or issue["line"] > reset and issue["code"] != "counter_reset_unresolved"):
                    issue["when"][0] = None
            if not events and isinstance(meta, dict) and meta.get("id"):
                codex_copy["run"] = str(meta["id"])
    if (kind == "codex" and not events and isinstance(meta, dict) and isinstance(meta.get("forked_from_id"), str)
            and meta["forked_from_id"] != meta.get("id")):
        codex_copy["fork"] = True  # Its readings of the limits can be copied; `parent` is for the usage it may repeat.
    parsed = finish(events, issues, digest.hexdigest(), last_line)
    if kind == "codex" and meta_line == 1:  # A later one can be that of a fork's parent.
        parsed.account = quota.account(meta)
    parsed.accounts = accounts
    return parsed


def discover(source: dict) -> tuple[list[Path], list[dict], dict]:
    """Logical paths: a Codex `.jsonl.zst` is listed without `.zst`, readable here or not."""
    found, provenance = set(), {}
    codex = source["kind"] == "codex"
    roots = root_states(source)
    pattern = source.get("pattern") or ("**/report.json" if source["kind"] == "glm_report" else "**/*.jsonl")
    for value, root in zip(source.get("roots", []), roots):
        if root["health"] != "healthy":
            continue
        try:
            base = local_path(value)
            if root["type"] == "directory":
                list(base.iterdir())  # glob may swallow enumeration errors; check the root directly.
            paths = [base] if root["type"] == "file" else base.glob(pattern)
            # A trailing `**` or slash cannot take a suffix.
            if codex and root["type"] != "file" and not pattern.endswith("/") and Path(pattern).name != "**":
                paths = chain(paths, (p for p in base.glob(pattern + ".zst") if p.name.endswith(".jsonl.zst")))
            for path in paths:
                if path.is_file():
                    resolved = str(path.resolve())
                    # A pattern may name the compressed form alone. A link to an unnamed blob is not one.
                    if codex and (excluded(resolved, source) or path.name.endswith(".jsonl.zst") and not resolved.endswith(".jsonl.zst")):
                        continue
                    relative = path.relative_to(base).as_posix() if path != base else ""
                    if codex:
                        resolved, relative = logical_path(resolved), logical_path(relative)
                    matched, _ = membership(resolved, source, [root], [{**root, "relative": relative}], discovered=True)
                    if matched:
                        found.add(Path(resolved))
                        records = provenance.setdefault(resolved, [])
                        records.extend([r for r in matched if r not in records])
        except (OSError, ValueError):
            root.update(health="error", type="unknown")
            for matches in provenance.values():
                for record in matches:
                    if record["identity"] == root["identity"]:
                        record.update(health="error", type="unknown")
    return sorted(found), roots, provenance


def readable_forms(path: Path, source: dict) -> list[Path]:
    """The files to try for a logical path, in order; none when only zstd could read it and it is missing."""
    packed = Path(f"{path}.zst")
    if source["kind"] != "codex" or path.suffix != ".jsonl" or excluded(str(packed), source) or not packed.is_file():
        return [path]
    plain = path.is_file()
    if zstd_module() is None:
        return [path] if plain else []
    if not plain:
        return [packed]
    # The newer form wins, the plain one on a tie, and is also what a failed `.zst` falls back to.
    return [packed, path] if packed.stat().st_mtime_ns > path.stat().st_mtime_ns else [path]


def newer_form_unread(path: Path, source: dict, read_mtime_ns: int) -> bool:
    """A plain rollout was read and its newer compressed form could not be, for want of zstd."""
    packed = Path(f"{path}.zst")
    return (source["kind"] == "codex" and path.suffix == ".jsonl" and zstd_module() is None
            and not excluded(str(packed), source) and packed.is_file() and packed.stat().st_mtime_ns > read_mtime_ns)


def validate_config(config: dict) -> None:
    """Checked before any database is created or opened for writing."""
    if not isinstance(config.get("sources"), list) or not config["sources"]:
        raise ValueError("Config needs a nonempty sources list")
    if not all(isinstance(s, dict) and isinstance(s.get("name"), str) and s["name"] for s in config["sources"]):
        raise ValueError("Each source registration needs a name")
    names = [s["name"] for s in config["sources"]]
    if len(names) != len(set(names)):
        raise ValueError("Source registration names must be unique")
    allowed = {"claude", "codex", "glm_report", "claude_stream", "router", "normalized"}
    for source in config["sources"]:
        if source.get("kind") not in allowed:
            raise ValueError("Unsupported source kind")
        if source.get("accounting_role", "primary") not in ("primary", "corroborating"):
            raise ValueError("Accounting role must be primary or corroborating")
        if source.get("rotation_policy", "retain") not in ("retain", "require_present"):
            raise ValueError("Rotation policy must be retain or require_present")
        pattern = source.get("pattern")
        if pattern is not None and (not isinstance(pattern, str) or not pattern or Path(pattern).is_absolute() or "\x00" in pattern
                        or any("**" in p and p != "**" for p in Path(pattern).parts)):
            raise ValueError("Pattern must be a usable relative glob")


# The modules that decide what is stored of a file: editing any of them reads every file again.
READ_BY = ("adapters.py", "model.py", "quota_readings.py", "retention.py", "store.py")


def code_digest() -> str | None:
    """Taken once, as the modules load; None, and then nothing is skipped, when they cannot be read."""
    try:
        return hashlib.sha256(b"\0".join((Path(__file__).parent / name).read_bytes() for name in READ_BY)).hexdigest()
    except OSError:
        return None


CODE = code_digest()
SETTLED_NS = 2_000_000_000  # A file changed this recently could change again without its times showing it.
# Settings that change no parse; keep_sources() refreshes what a row says of them. Any other counts, known or not.
NOT_PARSED = {"name", "roots", "pattern", "accounting_role", "rotation_policy", "prices", "price_book", "notes"}


def reading_rules(source: dict, config: dict) -> str | None:
    """All that a parse depends on, but the files and the working folders."""
    settings = [[(k, v) for k, v in s.items() if k not in NOT_PARSED] for s in (source, {**config, "sources": None})]
    return CODE and identifier(CODE, sys.version_info[:2], zstd_module() is not None, json.dumps(settings))


def file_states(path: Path, source: dict) -> list | None:
    """Identity, size, modification and change times of each file that reading `path` looks at, or None if in doubt.
    The inode, because files written together can share the rest, and a renamed folder moves them unmarked."""
    files = [path]
    if source["kind"] == "codex":
        files.append(Path(f"{path}.zst"))
    elif source["kind"] == "claude":
        files.append(path.with_suffix(".meta.json"))
    states, settled = [], time.time_ns() - SETTLED_NS
    for file in files:
        try:
            stat = file.stat()
        except FileNotFoundError:
            states.append(None)
            continue
        except OSError:
            return None
        if stat.st_ctime_ns > settled:
            return None
        states.append([stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns])
    return states


def unchanged(row: dict | None, read: dict | None, folder: Callable[[str | None], str]) -> bool:
    """Reading the file again would store what `row` holds, but for what keep_sources() refreshes."""
    if not read or not row or row["status"] != "imported" or row.get("provenance_valid") is not True or row.get("read") != read:
        return False
    try:  # The repository also comes from the working folder and the `.git` above it.
        return all(folder(pair["inputs"]["cwd"]) == pair["inputs"]["fallback"] for pair in row["receipt"]["attribution"])
    except (OSError, ValueError):
        return False


def ingest(store: Store, config: dict, progress=None, full: bool = False) -> dict:
    """Reads the files that changed since they were stored, or all of them with `full`.
    `progress(source, paths)`, when given, yields those paths in order and counts them."""
    validate_config(config)
    store.put_config(config, {"state": "running", "registered_sources": len(config["sources"])})
    imported, failed, unread_files, unchanged_files, unnoticed = 0, 0, 0, 0, 0
    folders = None  # For this ingest alone: the next one looks again.
    for source in config["sources"]:
        primary = source.get("accounting_role", "corroborating" if source["kind"] == "router" else "primary") == "primary"
        store.replay_receipts(source, config)
        try:
            paths, roots, provenance = discover(source)
        except OSError:
            paths, roots, provenance = [], root_states(source), {}
            for root in roots:
                root.update(health="error", type="unknown")
        missing = [local_path(value) for value, root in zip(source.get("roots", []), roots) if root["health"] != "healthy"]
        known = {s["id"]: s for s in store.sources(include_retired=True)}
        folders = folders or Folders([*store.former_sources(), *known.values()])  # As they were before this ingest.
        seen: set[str] = set()
        failed_imports: set[str] = set()
        unread = 0  # Never captured, compressed only, without zstd.
        rules = reading_rules(source, config)
        kept: dict[str, tuple[list, dict]] = {}  # Not read: the roots that match each now, and Folders.marks().
        again: list[tuple] = []  # Read only because of `full`.
        for path in missing:
            path = str(path)
            missing_id = identifier(source["name"], path)
            root = roots[[str(local_path(v)) for v in source.get("roots", [])].index(path)]
            if (root["health"] == "missing" and source.get("rotation_policy", "retain") == "retain"
                    and parent_directory_present(root)
                    and any(s["registration"] == source["name"] and captured_file(root, s) for s in known.values())):
                continue
            if missing_id in known and known[missing_id]["sha256"] is not None:
                failed += 1
                continue
            seen.add(missing_id)
            code = "registered_root_missing" if root["health"] == "missing" else "registered_root_unreadable"
            store.failed_source(missing_id, source["name"], printable(path), code, primary)
            failed += 1
        with store.grouped():  # Nothing in it reads what it stored; all is stored when it ends.
            for path in paths if progress is None else progress(source, paths):
                store.flush(due=True)  # Outside the `try`: a failure to store is not this file's.
                source_id = identifier(source["name"], str(path))
                seen.add(source_id)
                try:
                    files = file_states(path, source)  # Before anything else looks at them.
                    forms = readable_forms(path, source)
                    if not forms:  # Judged below as any absent file: a captured one rotates.
                        seen.discard(source_id)
                        unread += known.get(source_id, {}).get("sha256") is None
                        continue
                    read = {"files": files, "rules": rules} if files and rules else None
                    own = folders.of(source_id, path)
                    folder = partial(folders.repository, own)
                    skipped = unchanged(known.get(source_id), read, folder)
                    if skipped and not full:
                        kept[source_id] = provenance.get(str(path), []), folders.marks(own, known[source_id]["receipt"], source, config)
                        continue
                    stored = store.file_content(source_id) if skipped else None
                    for physical in forms:
                        try:
                            before = physical.stat()
                            parsed = parse(physical, source, config, folder)
                            after = physical.stat()
                            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                                raise ValueError("source_changed_during_import")
                            if physical != forms[0]:  # The newer form failed: figures may have gone down.
                                read = None  # It may be readable next time.
                                parsed.issues.append({"code": "compressed_form_unreadable"})
                            if newer_form_unread(path, source, before.st_mtime_ns):
                                parsed.issues.append({"code": "newer_compressed_form_unread"})
                            break
                        except (OSError, *SHAPE_ERRORS, *decompression_errors()):
                            if physical == forms[-1]:
                                raise
                    store.replace_source(source_id, source["name"], printable(str(path)), parsed.digest, parsed.events,
                                         {"kind": source["kind"], "raw_lines": parsed.raw_lines, "issues": parsed.issues, "receipt": parsed.receipt,
                                          "matching_roots": provenance.get(str(path), []),
                                          **({"real_path": str(path)} if printable(str(path)) != str(path) else {}),
                                          **({"codex_copy": parsed.codex_copy} if parsed.codex_copy else {}),
                                          # Of the file's own agent: a row copied from another is not marked by this file's description.
                                          **({"marks": {e.agent: parsed.mark for e in parsed.events
                                                        if e.agent.endswith(":" + claude_file_agent(path)[1])}} if parsed.mark else {}),
                                          "membership_settings": membership_settings(source),
                                          "role_metadata": "sidecar agentType or explicit configuration", "bytes": before.st_size,
                                          **({"account": parsed.account} if parsed.account else {}),
                                          **({"accounts": parsed.accounts} if parsed.accounts else {}),
                                          "folders": folders.marks(own, parsed.receipt, source, config),
                                          **({"read": read} if read else {})}, primary, parsed.quota)
                    imported += 1
                    if skipped:
                        again.append((path, files, source_id, stored))
                except (OSError, *SHAPE_ERRORS, *decompression_errors()) as exc:
                    store.failed_source(source_id, source["name"], printable(str(path)), "source_import_failed:" + type(exc).__name__, primary)
                    if source_id in known and known[source_id]["status"] == "retired" and known[source_id]["sha256"] is not None:
                        seen.discard(source_id)
                        failed_imports.add(source_id)
                    failed += 1
        store.keep_sources(source, kept, known, primary)
        unchanged_files += len(kept)
        # A file that changed meanwhile says nothing of the skip.
        unnoticed += sum(store.file_content(source_id) != content and file_states(path, source) == files
                         for path, files, source_id, content in again)
        store.finish_registration(source, seen, primary, roots, failed_imports)
        if paths or suppress_empty(source, roots, store.sources(include_retired=True)):
            store.retire_empty(source["name"])
        elif not missing:
            store.failed_source(identifier(source["name"], "empty"), source["name"], "", "no_matching_files", primary)
            failed += 1
        # After retire_empty, which retires every row without a path.
        store.set_unread(identifier(source["name"], "zstd_unavailable"), source["name"], unread, primary)
        unread_files += unread
    failed = sum(s["status"] == "unavailable" for s in store.sources())
    receipt = {"imported_files": imported, **({"unchanged_files": unchanged_files} if unchanged_files else {}),
               **({"unnoticed_changes": unnoticed} if unnoticed else {}),
               "unavailable_sources": failed, "registered_sources": len(config["sources"]), "network_calls": 0, "raw_prompt_storage": False,
               **({"zstd_unavailable_files": unread_files} if unread_files else {})}
    store.set_import_state("complete", receipt)
    return receipt
