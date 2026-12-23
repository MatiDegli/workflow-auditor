"""The visual report as one HTML file that needs nothing else: no network, no other file, no server."""
from __future__ import annotations

from pathlib import Path
import base64
import hashlib
import json
import os
import stat
import tempfile

PAGE = Path(__file__).resolve().parent / "page"
MARK = "<!DOCTYPE html>\n<!-- workflow-auditor visual report v1 -->\n"  # How a file is known to be one of these.


def source(name: str) -> str:
    return (PAGE / name).read_text(encoding="utf-8")


def embedded(data: dict) -> str:
    """JSON that is safe inside a script element: names come from logs, and no < or > leaves here as such."""
    text = json.dumps(data, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _hash(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode("ascii") + "'"


def document(data: dict) -> str:
    font = base64.b64encode((PAGE / "inter" / "inter.woff2").read_bytes()).decode("ascii")
    style = "\n" + source("page.css").replace("INTER_WOFF2", font)
    script = "\n" + source("page.js")
    # Only this style, this script and this font: any other source, and every request, is refused by the browser.
    policy = (f"default-src 'none'; script-src {_hash(script)}; style-src {_hash(style)}; font-src data:; "
              "base-uri 'none'; form-action 'none'")
    page = source("page.html")
    for name, text in (("POLICY", policy), ("STYLE", style), ("SCRIPT", script), ("DATA", embedded(data))):
        before, mark, after = page.partition("{{" + name + "}}")
        if not mark:
            raise ValueError(f"page.html has no place for {name}")
        page = before + text + after
    return MARK + page


def check_output(path: Path) -> None:
    """Refuse a place where writing would replace anything but a report of this kind."""
    if path.is_symlink():
        raise ValueError("--output is a symbolic link; name a file")
    if not path.parent.is_dir():
        raise ValueError("The folder of --output does not exist")
    if not path.exists():
        return
    if not path.is_file():
        raise ValueError("--output exists and is not a file")
    with open(path, "rb") as handle:
        if handle.read(len(MARK)) != MARK.encode("ascii"):
            raise ValueError("--output exists and is not a visual report; choose another name")


def write(path: Path, text: str) -> None:
    """All of the file or none of it: written beside the target, under a name of its own, and then moved into place.
    A new report is private, since it names repositories; one that replaces another keeps its permissions."""
    check_output(path)
    handle, name = tempfile.mkstemp(prefix=f".{path.name[:40]}.", suffix=".part", dir=path.parent)
    partial, taken = Path(name), False
    try:
        with open(handle, "w", encoding="utf-8", newline="\n") as file:
            file.write(text)
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))  # The name was free, and now it is ours.
            taken = True
        except FileExistsError:
            check_output(path)  # The report to replace, or something that appeared meanwhile.
            os.chmod(partial, stat.S_IMODE(path.stat().st_mode))
        os.replace(partial, path)
        taken = False
    finally:
        partial.unlink(missing_ok=True)
        if taken:
            path.unlink(missing_ok=True)
