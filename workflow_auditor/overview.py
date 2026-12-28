"""What the command without arguments needs beyond the other commands."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
import json
import os
import shlex
import shutil
import sys

from .adapters import discover, local_path


def say(text: str) -> None:
    if sys.stderr:  # None when it is closed, and print would then use stdout.
        print(text, file=sys.stderr)


def week(now: datetime) -> tuple[float, float]:
    """The last 7 UTC days, today included, as `html` counts days: a second run of the same day reads
    the same window, which a window ending at the moment of the run would not."""
    end = datetime.combine(now.astimezone(timezone.utc).date() + timedelta(days=1), time(), timezone.utc)
    return (end - timedelta(days=7)).timestamp(), end.timestamp()


def listing(kind: str, root: str) -> tuple[bool, bool]:
    """Whether a usual folder shows a log, and whether it could be read."""
    paths, roots, _ = discover({"name": kind, "kind": kind, "roots": [root]})
    return bool(paths), roots[0]["health"] == "healthy"


def may_hold_logs(kind: str, root: str) -> bool:
    """Not registered at first only when it is known to be empty: an unreadable one is reported."""
    found, readable = listing(kind, root)
    return found or not readable


def not_read(usual: list[tuple[str, str, str]]) -> list[str]:
    """The usual folders that are there but cannot be read, whole or in part."""
    found = []
    for *_, root in usual:
        errors = []
        try:
            path = local_path(root)
            for _ in os.walk(path, onerror=errors.append):
                pass
            if (any(not isinstance(e, FileNotFoundError) for e in errors)  # Not there is not a fault,
                    or any(p.is_symlink() and not p.exists() for p in (path, *path.parents))):  # a dead link is.
                found.append(root)
        except OSError:
            found.append(root)
    return found


def not_registered(sources: list[dict], usual: list[tuple[str, str, str]]) -> list[dict]:
    """A source for each usual folder with logs that no source of its kind reads."""
    names, missing = {s["name"] for s in sources}, []
    for kind, _, root in usual:
        try:
            if not local_path(root).is_dir():
                continue
            target = Path(os.path.realpath(local_path(root)))
            read = [Path(os.path.realpath(local_path(value))) for source in sources if source.get("kind") == kind
                    for value in source.get("roots", [])]
        except OSError:
            continue
        if any(path == target or path in target.parents for path in read) or not listing(kind, root)[0]:
            continue
        name, number = kind, 1
        while name in names:
            number += 1
            name = f"{kind}-{number}"
        missing.append({"name": name, "kind": kind, "roots": [root]})
    return missing


def missing_line(path: Path, missing: list[dict]) -> str:
    roots = " and ".join(source["roots"][0] for source in missing)
    return (f"{path} does not read {roots}, where there are logs; to count them, add to its \"sources\": "
            + ", ".join(json.dumps(source) for source in missing))


@contextmanager
def one_at_a_time(path: Path):
    """Hold a lock on the folder itself, so that two runs at once take turns; no file is made. Where the
    system or the file system has no such lock, go on without it."""
    handle = None
    try:
        import fcntl
        handle = os.open(path, os.O_RDONLY)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            say("Waiting for another run to finish.")
            fcntl.flock(handle, fcntl.LOCK_EX)
    except (ImportError, OSError):
        pass
    try:
        yield
    finally:
        if handle is not None:
            os.close(handle)


def started_as() -> str:
    """How to type this program again, the way it was started."""
    script, python = sys.argv[0], shlex.quote(sys.orig_argv[0])
    name = os.path.basename(script)
    if name == "__main__.py":
        return f"{python} -m workflow_auditor"
    if name not in ("tokens-and-hours", "workflow-auditor"):  # The second is the earlier name; both are installed.
        return f"{python} {shlex.quote(script)}"
    found = shutil.which(name)
    try:
        return name if found and os.path.samefile(found, script) else shlex.quote(script)
    except OSError:
        return shlex.quote(script)
