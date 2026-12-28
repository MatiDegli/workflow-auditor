"""`note-quota`: keep the percentage of a limit that the person types or Claude Code hands its status line.
Claude Code runs it at every refresh, so nothing of the reports is imported and argparse only when needed."""
from __future__ import annotations

import errno
import json
import os
import re
import stat
import sys
import time

from .folder import folder, make
from .quota_readings import MARGIN, within

PROVIDERS = ("anthropic", "openai", "z.ai")  # As the reports name them.
NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9 ._-]{0,38}[A-Za-z0-9._-])?")
WINDOWS = {"5h": 300, "week": 10080}
SLOTS = (("five_hour", "5h", 300), ("seven_day", "7d", 10080))  # Claude Code's name, ours, minutes.
KEYS = ("at", "provider", "limit", "minutes", "used", "resets_at", "how")  # Times in seconds since 1970.
INPUT = 1 << 20  # Bytes; a real payload has a few thousand.
LARGEST = 1 << 20  # Bytes of the file. Past it, the newest half stays, more than 3,000 rows, and little of the rest.
PAST = 2000  # Rows of past weeks that a cut keeps, a quarter of the file: 110 weeks of 18 rows. A fall adds up to 6.
DAY, FALL = 86400, 2  # Seconds; and points, as in quota.py, which is not imported here.
TAIL = 1 << 14  # Bytes read to find the last row of a window; one that is not there is only written again.
WAIT = {"typed": 2.0, "status_line": 0.2}  # Seconds for other writers, which need about a millisecond each.
SETTING = '"statusLine": {"type": "command", "command": "tokens-and-hours note-quota --status-line"}'
PIPE = ("input=$(cat); printf %s \\\"$input\\\" | tokens-and-hours note-quota --status-line >/dev/null; "
        "printf %s \\\"$input\\\" | ~/.claude/statusline.sh")
HELP = f"""Example, from what the provider's page shows (write your own percentage and next reset):
  tokens-and-hours note-quota --provider anthropic --used 35 --resets 2027-03-05T18:00+02:00

To record Claude Code's limits by itself, add this to ~/.claude/settings.json (this tool never edits it):
  {SETTING}
If you already have a status line, for example ~/.claude/statusline.sh, keep it and use this instead:
  {SETTING.replace("tokens-and-hours note-quota --status-line", PIPE)}
If `tokens-and-hours` is not on your PATH, write there how you start it, with full paths.
Only the percentages and resets of the 5-hour and 7-day limits are kept, in quota.jsonl of the tool's folder.
"""


def _parse(data: bytes) -> tuple[list[tuple], int]:
    rows, damaged = [], 0
    for line in filter(bytes.strip, data.split(b"\n")):
        try:
            found = json.loads(line)
            row = at, provider, limit, minutes, used, resets, how = tuple(found[key] for key in KEYS)
            good = (within(at, 0, 10**11) and provider in PROVIDERS and (limit is None or NAME.fullmatch(limit))
                    and within(minutes, 1, 10**7) and within(used, 0, 1000) and within(resets, 0, 10**11)
                    and how in ("typed", "status_line"))
        except (ValueError, KeyError, TypeError, RecursionError):
            good = False
        if good:
            rows.append(row)
        else:
            damaged += 1
    return rows, damaged


def noted() -> tuple[list[tuple], int]:
    """For `quota`: the rows `(at, provider, limit, minutes, used, resets_at, balance, source)` in the order of
    the file, and how many damaged ones were skipped. `limit` is None when no name was given."""
    try:
        with _open(str(folder() / "quota.jsonl"), "rb") as file:
            rows, damaged = _parse(file.read())
    except FileNotFoundError:
        return [], 0
    return [(*row[:6], None, row[6]) for row in rows], damaged


def _open(path: str, mode: str):
    """A file of the tool's folder, private to the person. Neither a link, which could lead to a file that is not
    ours, nor a device or a pipe, which may never end."""
    def opener(name: str, flags: int) -> int:
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600)
    try:
        file = open(path, mode, buffering=0, opener=opener)
        if stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            return file
        file.close()
    except OSError as exc:
        if exc.errno not in (errno.ELOOP, errno.EISDIR, errno.ENXIO):  # A link, a folder, a pipe or a socket.
            raise
    raise ValueError(f"{path} is not a regular file: move it away and try again")


def _write(file, data: bytes) -> None:
    if file.write(data) != len(data):
        raise OSError(f"Cannot write all of {file.name}: is the disk full?")


def _due(rows: list[tuple], new: tuple) -> bool:
    """Whether a status line's value is worth a row. A clear rise is, at once; the same value every 10 minutes, to
    show that it still held; a step back only when no other session wrote for 20, as a late one repeats it."""
    last = next((row for row in reversed(rows) if row[1:4] == new[1:4]), None)
    if last is None:
        return True
    age, later, rise = abs(new[0] - last[0]), new[5] - last[5], new[4] - last[4]  # A clock can go back.
    if later > MARGIN or abs(later) <= MARGIN and rise >= 1:
        return True
    return age >= (MARGIN if later >= -MARGIN and rise >= 0 else 2 * MARGIN)


def _alone(file) -> bool:
    """Take the file for this process; the system frees it when the process ends, killed or not. Where there
    is no such lock, go on without it: a row is still written whole."""
    try:
        import fcntl
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    except (ImportError, OSError):
        pass
    return True


def _store(new: list[tuple]) -> str:
    """Append what was typed, or of a status line the rows that are due; the file's path."""
    make()
    path = str(folder() / "quota.jsonl")
    end = time.monotonic() + WAIT[new[0][6]]
    while True:
        with _open(path, "a+b") as file:
            if _alone(file) and os.path.samestat(os.fstat(file.fileno()), os.lstat(path)):  # Else just replaced.
                _append(path, file, new)
                return path
        if time.monotonic() > end:
            raise TimeoutError(f"{path} is in use by another process; try again")
        time.sleep(0.005)


def _append(path: str, file, new: list[tuple]) -> None:
    size = file.seek(0, os.SEEK_END)
    file.seek(max(0, size - TAIL))
    tail = file.read()
    known = _parse(tail)[0]
    rows = [row for row in new if row[6] == "typed" or _due(known, row)]
    if not rows:
        return
    text = _lines(rows)
    if tail and not tail.endswith(b"\n"):
        text = b"\n" + text  # Half a row of a killed writer spoils only itself.
    if size + len(text) <= LARGEST:
        return _write(file, text)
    file.seek(max(0, size - LARGEST))
    data = file.read()
    start = data.find(b"\n", max(0, len(data) - LARGEST // 2)) + 1
    old = _parse(data[:start])[0]
    typed_rows = {row[1:4]: row for row in old if row[6] == "typed"}  # The newest of each limit stays.
    telling = _telling(old)
    past = [row for row in old if row in telling][-PAST:]
    with _open(path + ".new", "wb") as cut:
        _write(cut, _lines(typed_rows.values()) + _lines(past) + data[start:] + text)
    os.replace(path + ".new", path)  # Whole or not at all, also when killed here.


def _telling(rows: list[tuple]) -> set[tuple]:
    """Of the status line's weekly rows, those that tell how each week went: of every day the first one at its
    highest value, as an idle session can repeat that value after another window began; the last one at the highest
    value before a fall and before the week's end; the first one after a fall; and the first one at 100% or more.
    The row before each of these stays too: where an idle session repeats an old value after a fall, it is the low row
    that shows the jump. Without it `quota --past` would take the old value for the use, and say "at most" of what was
    left when it is unknown. The last row of a day alone would hide a fall after a rise of the same day, and show one
    where an idle session repeated an old value. Rows of which this cut cannot yet say that they are old values stay
    until the next one."""
    weeks: list[list[tuple]] = []
    for row in sorted((r for r in rows if r[6] == "status_line" and r[3] == WINDOWS["week"]), key=lambda r: r[5]):
        if not weeks or row[5] - weeks[-1][0][5] > MARGIN:
            weeks.append([])
        weeks[-1].append(row)
    kept = set()
    for week in weeks:
        week.sort(key=lambda row: row[0])
        high, days, last = 0, {}, week[0]  # Since the last fall: the highest value, and the rows to keep.
        for number, row in enumerate(week):
            at, used = row[0], row[4]
            if high - used > FALL:
                if any(r[4] >= high - FALL and r[0] <= at + DAY for r in week[number:]):
                    continue  # An idle session's old value: `quota` does not take it for a fall either.
                kept.update(days.values(), [last, row])
                high, days = used, {}
            if used >= 100 > high:
                kept.add(row)  # When it was used up.
            high = max(high, used)
            if at // DAY not in days or used > days[at // DAY][4]:
                days[at // DAY] = last = row
            elif used == days[at // DAY][4]:
                last = row
        kept.update(days.values(), [last])
        kept.update([before for before, row in zip(week, week[1:]) if row in kept])
    return kept


def _lines(rows) -> bytes:
    return b"".join(json.dumps(dict(zip(KEYS, row))).encode() + b"\n" for row in rows)


def status_line(now: float) -> int:
    """Whatever arrives: one line on stdout, nothing on stderr, exit 0."""
    limits, rows, shown = None, [], []
    try:
        with open(0, "rb", closefd=False) as stdin:
            data = stdin.read(INPUT + 1)
        limits = json.loads(data)["rate_limits"] if len(data) <= INPUT else None
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    for slot, label, minutes in SLOTS:
        window = limits.get(slot) if isinstance(limits, dict) else None
        if not isinstance(window, dict):
            continue
        used, resets = window.get("used_percentage"), window.get("resets_at")
        if within(used, 0, 1000) and within(resets, now, now + minutes * 60 + MARGIN):
            shown.append(f"{label} {used:.0f}%")
            rows.append((int(now), "anthropic", None, minutes, round(used, 2), int(resets), "status_line"))
    try:
        os.write(1, (" · ".join(shown) + "\n").encode())  # First: the client may stop this at any moment.
        if rows:
            _store(rows)
    except (OSError, ValueError):
        pass
    return 0


def typed(args, now: float) -> tuple:
    from datetime import datetime
    if args.provider not in PROVIDERS:
        raise ValueError(f"Write --provider as one of {', '.join(PROVIDERS)}")
    if args.limit is not None and not NAME.fullmatch(args.limit):
        raise ValueError("Write --limit with at most 40 letters, digits, spaces, dots, _ or -, such as Fable; "
                         "it starts with a letter or digit and does not end in a space")
    minutes = WINDOWS.get(args.window) or re.fullmatch("[0-9]{1,7}", args.window) and int(args.window)
    if not minutes:
        raise ValueError("Write --window as week, 5h or a number of minutes, such as 1440")
    limit = args.limit
    if args.provider == "openai" and (limit or "codex").lower() == "codex":
        limit = "codex"  # As Codex names its own in its logs.
    if not re.fullmatch(r"[0-9]{1,4}(\.[0-9]+)?", args.used) or float(args.used) > 1000:
        raise ValueError("Write --used as a percentage from 0 to 1000, without the sign, such as 81")
    try:
        resets = datetime.fromisoformat(args.resets)
        resets = resets.timestamp() if resets.tzinfo else None
    except (ValueError, OverflowError):
        resets = None
    if resets is None:
        raise ValueError("Write --resets as a date, a time and its zone, such as 2027-03-05T18:00+02:00")
    if resets <= now:
        raise ValueError("The time in --resets has passed: write the next reset, and the percentage used since then")
    if resets > now + minutes * 60 + MARGIN:  # The provider's page may round the time.
        raise ValueError(f"The time in --resets is more than one window ({minutes} minutes) away: write the next "
                         "reset, or the right length with --window")
    return int(now), args.provider, limit, minutes, round(float(args.used), 2), int(resets), "typed"


def main(argv: list[str]) -> int:
    try:
        return status_line(time.time()) if argv == ["--status-line"] else note(argv)
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": type(exc).__name__, "message": str(exc)}), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


def note(argv: list[str]) -> int:
    if "--status-line" in argv:
        raise ValueError("Give --status-line alone: it reads the values from Claude Code")
    import argparse
    parser = argparse.ArgumentParser(
        prog="tokens-and-hours note-quota", description="Record how much of a provider's limit is used.",
        epilog=HELP, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    parser.add_argument("--provider", required=True, help=", ".join(PROVIDERS))
    parser.add_argument("--used", required=True, help="Percentage used, such as 81")
    parser.add_argument("--resets", required=True, help="When the limit resets: date, time and zone")
    parser.add_argument("--limit", help="Name of a separate limit or a second account, such as Fable (openai: codex when left out)")
    parser.add_argument("--window", default="week", help="Length of the limit: week (default), 5h or a number of minutes")
    parser.add_argument("--status-line", action="store_true", help="Alone: read Claude Code's status line data from stdin")
    row = typed(parser.parse_args(argv), time.time())
    path = _store([row])
    print(json.dumps({"noted": dict(zip(KEYS, row)), "file": path}))
    return 0
