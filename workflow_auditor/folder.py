"""The tool's own folder: where the sources and the database are when no path is given."""
from __future__ import annotations

from pathlib import Path
import os

VARIABLE = "WORKFLOW_AUDITOR_HOME"


def folder() -> Path:
    """`WORKFLOW_AUDITOR_HOME` when set and not empty, else `~/.workflow-auditor`. Never relative, so it
    does not depend on where one stands. Nothing is created here."""
    value = os.environ.get(VARIABLE, "")
    if value and not value.startswith("~"):
        if not os.path.isabs(value):
            raise ValueError(f"{VARIABLE} must be an absolute path or start with ~, not {value!r}")
        return Path(value)
    path = os.path.expanduser(value or "~/.workflow-auditor")
    own = not value or value.split("/")[0] == "~"
    if not os.path.isabs(path) or own and os.environ.get("HOME") == "":  # An empty HOME would mean /.
        raise ValueError(f"There is no home folder for {value or '~'}: set HOME, or {VARIABLE} to an absolute path")
    return Path(path)


def sources_file() -> Path:
    return folder() / "sources.json"


def database() -> Path:
    return folder() / "history.sqlite"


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
        raise ValueError(f"No {what} at {path}; run {first} first") from None
    except OSError as exc:
        raise ValueError(f"Cannot reach {path}: {exc.strerror}") from None
    return path
