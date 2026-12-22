"""Frozen outputs kept as files under tests/expected/<module>/<label>.<ext>.

The suite runs with `python3 -m unittest discover -s tests`, so `tests/` is on `sys.path` and a
test module imports this one with `import frozen_output`. Each test module that compares frozen
outputs lists its labels once at import time with `declare(<module>, [<label>, ...])`, where
`<module>` is the test file's name without `test_` and `.py`. It compares one text with
`check(self, <module>, <label>, <text>)` and several with `check_all(self, <module>, <labels>,
<texts>)`, which fails unless both have the same length and reports every differing label, so a
loop cannot drop labels. Expected files are only ever read here; nothing in this module writes
or regenerates them.

The guard test compares the files on disk with the *declared* labels. A label that is declared
and never checked is not detected by it.
"""
from pathlib import Path
import difflib
import glob

EXPECTED = Path(__file__).resolve().parent/'expected'
DECLARED = set()  # (module, label) pairs that some test compares with a file.
DIFF_LINES = 200  # Longest diff shown in a failure message.


def declare(module, labels):
    """Register the labels a test module compares; the guard test checks them against the files."""
    DECLARED.update((module, label) for label in labels)


def expected_path(module, label):
    """The one file for a label, whatever its extension (json, md or txt), or None."""
    found = sorted((EXPECTED/module).glob(f'{glob.escape(label)}.*'))
    return found[0] if len(found) == 1 else None


def read(module, label):
    """The expected text: the file's bytes decoded as UTF-8, with no newline translation."""
    path = expected_path(module, label)
    if path is None:
        raise AssertionError(f'expected file missing or ambiguous: {EXPECTED/module/label}.<ext>')
    return path.read_bytes().decode('utf-8')


def difference(module, label, expected, produced):
    """A failure message: the file, a bounded unified diff, and invisible differences in words."""
    path = expected_path(module, label)
    lines = list(difflib.unified_diff(expected.splitlines(True), produced.splitlines(True),
                                      'expected', 'produced'))
    shown = [line if line.endswith('\n') else line + '\n\\ No newline at end of file\n'
             for line in lines[:DIFF_LINES]]
    notes = []
    if expected.endswith('\n') != produced.endswith('\n'):
        has = 'expected' if expected.endswith('\n') else 'produced'
        lacks = 'produced' if has == 'expected' else 'expected'
        notes.append(f'{has} ends with a newline, {lacks} does not')
    if expected.count('\r') != produced.count('\r'):
        notes.append(f'carriage returns differ: expected {expected.count(chr(13))}, '
                     f'produced {produced.count(chr(13))}')
    if len(lines) > DIFF_LINES:
        shown.append(f'... {len(lines) - DIFF_LINES} more diff lines not shown\n')
    return (f'{module}/{label} differs from {path}\n' + ''.join(f'note: {n}\n' for n in notes)
            + ''.join(shown))


def check(case, module, label, text):
    """Fail with a bounded diff unless `text` equals the expected file; never skips."""
    case.assertIn((module, label), DECLARED, f'{module}/{label} is not declared')
    expected = read(module, label)
    if text != expected:
        case.fail(difference(module, label, expected, text))


def check_all(case, module, labels, texts):
    """`check` for each label and text, one subTest per label, after a strict length check."""
    labels, texts = list(labels), list(texts)
    case.assertEqual(len(labels), len(texts), f'{module}: {len(labels)} labels, {len(texts)} texts')
    for label, text in zip(labels, texts, strict=True):
        with case.subTest(label=label):
            check(case, module, label, text)
