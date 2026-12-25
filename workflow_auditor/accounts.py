"""The account that did each piece of work: of Claude Code and Codex, from the hashes that `ingest` keeps."""
from __future__ import annotations

from collections import defaultdict
import json
import math

from .model import Event
from .quota_readings import COPIED
from .store import Store

NAMES = {"openai": "Codex", "anthropic": "Claude Code"}
# The sources that the reports choose. A fork repeats its parent's readings, dated at its own start: they would make
# an old percentage look new. For speed, most sources are neither left out nor forks, and only those with readings are looked at.
LEFT_OUT = "status='retired' OR :active<>'[]' AND registration NOT IN (SELECT value FROM json_each(:active))"
OWN = f"""(source_id NOT IN (SELECT id FROM sources WHERE id IN (SELECT source_id FROM quota) AND ({LEFT_OUT}
                            OR json_extract(detail,'$.codex_copy.parent') IS NOT NULL OR json_extract(detail,'$.codex_copy.fork')))
  OR source_id NOT IN (SELECT id FROM sources WHERE {LEFT_OUT})
     AND at>:copied+(SELECT at FROM quota WHERE source_id=q.source_id AND n=0))"""
NOT_RECORDED = "not recorded"


def active(store: Store) -> str:
    """The names of the registrations, for the two texts above."""
    return json.dumps([s["name"] for s in store.config().get("sources", [])])


def codex_numbers(store: Store, now: float) -> tuple[dict[str, int], list[tuple[str, str]]]:
    """The number of each account of Codex, by its first reading of a limit, and the account of each source with readings."""
    known = store.db.execute(
        "SELECT id,json_extract(detail,'$.account') account FROM sources JOIN (SELECT source_id,min(at) first "
        f"FROM quota q WHERE at<=:now AND {OWN} GROUP BY 1) ON id=source_id WHERE account IS NOT NULL ORDER BY first,account",
        {"now": now, "active": active(store), "copied": COPIED}).fetchall()
    return {account: n for n, account in enumerate(dict.fromkeys(account for _, account in known), 1)}, known


class Accounts:
    """The account of each event, by its agent: a copy that another file keeps has the agent of the file that made it. The
    numbers go by first use in `events`, which are those of the whole database, so the dates of a report do not change them.
    Codex's accounts have first the numbers that `quota` shows."""

    def __init__(self, store: Store, events: list[Event], sources: list[dict], now: float):
        # By provider and agent, for each file: the time of its last answer, and `[from, hash]` for each change of account.
        self.files: dict[tuple[str, str], list] = defaultdict(list)
        sources = [s for s in sources if s.get("primary", True)]
        for source in sources:
            for agent, known in source.get("accounts", {}).items():
                self.files["anthropic", agent].append(known)
        codex = {s["id"]: s["account"] for s in sources if s.get("account")}
        for sid, agent in store.db.execute("SELECT DISTINCT source_id,json_extract(data,'$.agent') FROM scopes") if codex else ():
            if sid in codex:
                self.files["openai", agent].append([math.inf, [[0, codex[sid]]]])

        self.found: dict[str, tuple[str, str]] = {}  # By event, its provider and account.
        first: dict[tuple[str, str], float] = {}
        for e in events:
            if account := self._account(e.provider, e.agent, e.at or 0):
                self.found[e.key] = used = e.provider, account
                first[used] = min(first.get(used, math.inf), e.at or math.inf)
        # A database of an earlier version, which no ingest has opened yet, may not have the table.
        readings = store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='quota'").fetchone()
        numbers = {"anthropic": {}, "openai": codex_numbers(store, now)[0] if codex and readings else {}}
        for _, provider, account in sorted((at, *used) for used, at in first.items()):
            numbers[provider].setdefault(account, len(numbers[provider]) + 1)
        self.names = {(provider, account): f"{NAMES[provider]}, account {numbers[provider][account]}" for provider, account in first}

    def _account(self, provider: str, agent: str | None, at: float) -> str | None:
        """What the agent's file says at that time; when it says nothing, what the file of the agent's session does. Of two
        files of one session, one began as a copy of the other: the one that ends first made what both hold."""
        files = self.files.get((provider, agent), [])
        end = min((last for last, _ in files if last >= at), default=max((last for last, _ in files), default=None))
        said = {next((account for since, account in reversed(changes) if since <= at), None) for last, changes in files if last == end}
        said.discard(None)
        if not said and agent and not agent.endswith(":main"):
            return self._account(provider, agent.rpartition(":")[0] + ":main", at)
        return said.pop() if len(said) == 1 else None  # Two that end together and name two accounts: which is the copy is not known.

    def of(self, event: Event) -> str:
        return self.names.get(self.found.get(event.key), NOT_RECORDED)
