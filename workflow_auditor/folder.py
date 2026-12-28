"""The tool's own folder: where the sources and the database are when no path is given."""
from __future__ import annotations

from pathlib import Path
import os

VARIABLE, HOME = "TOKENS_AND_HOURS_HOME", "~/.tokens-and-hours"
EARLIER, EARLIER_HOME = "WORKFLOW_AUDITOR_HOME", "~/.workflow-auditor"  # The names before 28 December 2026; both still work.


def folder() -> Path:
    """`TOKENS_AND_HOURS_HOME` when set and not empty, else `~/.tokens-and-hours`; the earlier name of each when
    only that one is there. Never relative, so it does not depend on where one stands. Nothing is created here."""
    name = EARLIER if os.environ.get(EARLIER) and not os.environ.get(VARIABLE) else VARIABLE
    value = os.environ.get(name, "")
    if value and not value.startswith("~"):
        if not os.path.isabs(value):
            raise ValueError(f"{name} must be an absolute path or start with ~, not {value!r}")
        return Path(value)
    path = os.path.expanduser(value or HOME)
    earlier = os.path.expanduser(EARLIER_HOME)
    # A link counts even when its target is away, such as a disk not mounted: a second folder would split the history.
    if not value and (os.path.isdir(earlier) or os.path.islink(earlier)) and not os.path.lexists(path):
        path = earlier
    own = not value or value.split("/")[0] == "~"
    if not os.path.isabs(path) or own and os.environ.get("HOME") == "":  # An empty HOME would mean /.
        raise ValueError(f"There is no home folder for {value or '~'}: set HOME, or {name} to an absolute path")
    return Path(path)


def sources_file() -> Path:
    return folder() / "sources.json"


def database() -> Path:
    return folder() / "history.sqlite"


def unused() -> str:
    """A sentence when the folder of the earlier name holds a database and is not the one in use, else nothing."""
    earlier = Path(os.path.expanduser(EARLIER_HOME))
    if os.environ.get(VARIABLE) or os.environ.get(EARLIER) or folder() == earlier or not os.path.isfile(earlier / "history.sqlite"):
        return ""
    return (f"{earlier}, the folder of the tool's earlier name, holds a database that is not read, because {folder()} is there too; "
            f"to use it, set {VARIABLE} to {earlier}")


def make() -> None:
    """Make the folder, private to its owner, when it is absent; an existing one keeps its mode."""
    path = folder()
    try:
        path.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        if not path.is_dir():
            raise ValueError(f"{path} is not a folder") from None
    except OSError as exc:
        raise ValueError(f"Cannot make the folder {path}: {exc.strerror}") from None


def present(path: Path, what: str, first: str) -> Path:
    """`path`, a file of the folder that must be there already; `first` says what makes it."""
    try:
        path.stat()
    except FileNotFoundError:
        if path.is_symlink():
            raise ValueError(f"{path} is a link to a file that is not there") from None
        other = unused()
        raise ValueError(f"No {what} at {path}; run {first} first" + (f". Or: {other}" if other else "")) from None
    except OSError as exc:
        raise ValueError(f"Cannot reach {path}: {exc.strerror}") from None
    return path
