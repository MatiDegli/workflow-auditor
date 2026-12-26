"""pyproject.toml promises Python 3.11, and the tests usually run on a later one."""
from pathlib import Path
import io
import sys
import tokenize
import unittest

ROOT = Path(__file__).resolve().parent.parent


def newer(source):
    """The lines with an f-string that Python 3.11 cannot read: inside its braces, its own quote, a backslash,
    a comment, or a new line where the quote is a single one. A line that a backslash continues there is not found."""
    found, around = [], []  # `around`: the quotes of the f-strings that a token is in.
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        kind, text = tokenize.tok_name[token.type], token.string
        quoted = text.lstrip("rRbBuUfF")
        outer = around[:-1] if kind == "FSTRING_MIDDLE" else around  # The text of an f-string can hold what its own braces cannot.
        if kind in ("FSTRING_START", "STRING", "FSTRING_MIDDLE") and outer and ("\\" in text or any(quote in quoted for quote in outer)) or (
                kind == "COMMENT" and outer or kind == "NL" and any(len(quote) == 1 for quote in outer)):
            found.append(token.start[0])
        if kind == "FSTRING_START":
            around.append(quoted)
        elif kind == "FSTRING_END":
            around.pop()
    return found


@unittest.skipIf(sys.version_info < (3, 12), "here the import of each module is the test")
class OldestPythonTests(unittest.TestCase):
    def test_every_f_string_can_be_read(self):
        """Fault: a quote used again inside an f-string, which 3.12 reads and which stops every command on 3.11."""
        files = [*ROOT.glob("*.py"), *(path for folder in ("workflow_auditor", "tests", "tools", "bin") for path in (ROOT / folder).rglob("*.py"))]
        self.assertGreater(len(files), 20)
        for path in files:
            with self.subTest(path=path.name):
                self.assertEqual(newer(path.read_text(encoding="utf-8")), [])

    def test_what_it_finds(self):
        cases = {
            r"""x = f'{a["b"]}'""": False, r"""x = f'{a['b']}'""": True, r'''x = f"{f"{a}"}"''': True, r'''x = f"{f'{a}'}"''': False,
            r'''x = f"{'\n'.join(a)}"''': True, r'''x = f"\n{a}" "b"''': False, r"""x = f'''{a['b']}'''""": False,
            'x = f"{a +\n b}"': True, 'x = f"""{a +\n b}"""': False, r"""x = f'{f"it\'s {a}"}'""": True, r"""x = f'{f"\n{a}"}'""": True,
            r"""x = f'{a:{f"{b}"}}'""": False}
        for source, fault in cases.items():
            with self.subTest(source=source):
                self.assertEqual(newer(source + "\n"), [1] if fault else [])


if __name__ == "__main__":
    unittest.main()
