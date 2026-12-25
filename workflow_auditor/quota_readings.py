"""What a Codex rollout says of the account's limits. Only capture: any edit here reads every file again."""
from __future__ import annotations

import hashlib
import re

NAME = re.compile(r"[a-z]{1,20}[0-9]{0,3}(?:_[a-z]{1,20}[0-9]{0,3}|_[0-9]{1,3}){0,4}")  # Words, never a key or a token.
BALANCE = re.compile(r"-?[0-9]{1,12}(?:\.[0-9]{1,20})?")
MARGIN = 600  # Seconds: a reset that moves less is the same one, and a balance alone is kept this often.
COPIED = 60  # Seconds from its first reading in which a fork repeats its parent's; whoever reads them drops them.


def within(value: object, low: float, high: float) -> bool:
    return type(value) in (int, float) and low <= value <= high  # Neither true, nor NaN, nor what SQLite refuses.


class QuotaReadings:
    """The readings of one file, `(at, limit, minutes, used, resets_at, balance)`: of each window those that
    change something, and its last."""

    def __init__(self) -> None:
        self.start: float | None = None
        self.kept: dict[tuple, tuple] = {}  # By line and window.
        self.windows: dict[tuple, list] = {}  # The last one kept, the last one, and the last one with a balance.

    def add(self, line: int, at: float | None, payload: dict) -> None:
        found, info = payload.get("rate_limits"), payload.get("info")
        if not (found and isinstance(found, dict)):
            found = info.get("rate_limits") if isinstance(info, dict) else None
        if at is None or not isinstance(found, dict):
            return
        name, credits = found.get("limit_id"), found.get("credits")
        if name is not None and not (isinstance(name, str) and NAME.fullmatch(name)):
            return  # Without its name it would pass for another limit's.
        balance = credits.get("balance") if isinstance(credits, dict) else None
        balance = str(balance) if type(balance) in (int, float, str) and BALANCE.fullmatch(str(balance)) else None
        for slot in ("primary", "secondary"):
            window = found.get(slot)
            if not isinstance(window, dict):
                continue
            minutes, used, resets = (window.get(k) for k in ("window_minutes", "used_percent", "resets_at"))
            if within(minutes, 1, 10**7) and within(used, 0, 10**4) and within(resets, 0, 10**11):
                self._window((name, slot, minutes), (line, slot), (at, name, minutes, used, resets, balance))

    def _window(self, window: tuple, place: tuple, row: tuple) -> None:
        at, _, _, used, resets, balance = row
        if self.start is None:
            self.start = at
        entry = place, row
        kept, last, known = self.windows.get(window) or (None, None, None)
        if kept and (used < kept[3] or abs(resets - kept[4]) > MARGIN):
            self.kept[last[0]] = last[1]  # How far the window had got, and until when it was seen.
        rise = balance is not None and known is not None and float(balance) > float(known[1][5])
        if rise:
            self.kept[known[0]] = known[1]
        if (kept is None or rise or used != kept[3] or abs(resets - kept[4]) > MARGIN
                or balance not in (None, kept[5]) and (kept[5] is None or at - kept[0] >= MARGIN)
                or kept[0] <= self.start + COPIED < at):  # Else a fork's own reading would hide behind a copied one.
            self.kept[place] = kept = row
        self.windows[window] = [kept, entry, known if balance is None else entry]

    @staticmethod
    def account(meta: object, client: str = "codex", field: str = "creator_account_id") -> str | None:
        """A short hash of the account that a record names, which only tells accounts apart; the id is never kept.
        Codex names the one that created the session, since version 0.163.0 of its CLI."""
        found = meta.get(field) if isinstance(meta, dict) else None
        if not (found and isinstance(found, str)):
            return None
        return hashlib.sha256(f"workflow-auditor {client} account ".encode() + found.encode("utf-8", "backslashreplace")).hexdigest()[:12]

    def rows(self) -> list[tuple]:
        """In the order of the file."""
        return [row for _, row in sorted({**self.kept, **dict(last for _, last, _ in self.windows.values())}.items())]
