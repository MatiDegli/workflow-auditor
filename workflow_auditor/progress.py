"""Progress of an ingest, on stderr and only on a terminal: files done of files found and the share of
their bytes, in one line rewritten. Never a file name, path or repository."""
from __future__ import annotations

from contextlib import contextmanager
import os
import sys
import time

from .adapters import discover, readable_forms


def sizes(sources: list[dict]) -> dict:
    """Bytes of each file the sources list now. A second listing, so the ingest's own is untouched: a
    file that appears in between is imported and counted, with no bytes in the share."""
    found = {}
    for source in sources:
        try:
            paths = discover(source)[0]
        except OSError:
            continue
        for path in paths:
            try:
                forms = readable_forms(path, source)
                found[source["name"], path] = forms[0].stat().st_size if forms else 0
            except OSError:
                found[source["name"], path] = 0
    return found


class Progress:
    """What `ingest` wraps each source's files in."""

    def __init__(self, sources: list[dict], stream):
        self.sources, self.stream, self.sizes = sources, stream, None
        self.done = self.read = self.total = self.width = 0
        self.drawn = float("-inf")

    def __call__(self, source: dict, paths: list):
        if self.sizes is None:  # Here, not earlier: the database already says that an ingest is running.
            self.sizes = sizes(self.sources)
            self.total = sum(self.sizes.values())
        for path in paths:
            self.draw()
            yield path
            self.done += 1
            self.read += self.sizes.get((source["name"], path), 0)
        if self.done >= len(self.sizes):  # Files not read again pass too fast to be drawn: show the end.
            self.drawn = float("-inf")
            self.draw()

    def draw(self) -> None:
        now = time.monotonic()
        if now - self.drawn < 0.1:
            return
        self.drawn = now
        share = min(100, self.read * 100 // self.total) if self.total else 0
        text = f"Reading logs: {self.done:,} of {max(len(self.sizes), self.done):,} files, {share}% of bytes"
        room = self.room()
        text = text[:room]
        self.write("\r" + text.ljust(min(self.width, room)))
        self.width = len(text)

    def erase(self) -> None:
        if self.width:
            self.write("\r" + " " * min(self.width, self.room()) + "\r")

    def room(self) -> int:
        """The terminal's columns but one, as they are now: a longer line could not be rewritten."""
        try:
            columns = os.get_terminal_size(self.stream.fileno()).columns
        except (AttributeError, OSError, ValueError):
            columns = 0
        return (columns or 80) - 1

    def write(self, text: str) -> None:
        try:
            if self.stream:
                self.stream.write(text)
                self.stream.flush()
        except (OSError, ValueError):  # The terminal went away: the ingest goes on.
            self.stream = None


@contextmanager
def on_terminal(sources: list[dict]):
    """A `Progress` when stderr is a terminal that can rewrite a line, else None; the line is erased on the
    way out."""
    try:
        shown = sys.stderr is not None and sys.stderr.isatty() and os.environ.get("TERM") != "dumb"
    except (OSError, ValueError):
        shown = False
    progress = Progress(sources, sys.stderr) if shown else None
    try:
        yield progress
    finally:
        if progress:
            progress.erase()
