from pathlib import Path
from unittest import mock
import importlib
import tempfile
import unittest

import frozen_output


def declaring_modules():
    """Import every test module so that each one has declared the labels it compares."""
    for path in sorted(Path(__file__).parent.glob('test_*.py')):
        importlib.import_module(path.stem)


class FrozenOutputTests(unittest.TestCase):
    def test_expected_files_match_the_declared_labels_and_none_is_empty(self):
        """Fault: a file no module declares, a declared label without a file, or an empty file.

        This compares the files on disk with the declared labels; a label that is declared and
        never checked is not detected here (check_all keeps a loop from dropping labels)."""
        declaring_modules()
        files = {(path.parent.name, path.stem): path for path in frozen_output.EXPECTED.rglob('*')
                 if path.is_file()}
        self.assertEqual(sorted(files), sorted(frozen_output.DECLARED))
        for key, path in files.items():
            with self.subTest(file=key):
                self.assertIn(path.suffix, ('.json', '.md', '.txt'))
                self.assertEqual(frozen_output.expected_path(*key), path)
                self.assertTrue(path.read_bytes(), f'{path} is empty')


class StrictnessTests(unittest.TestCase):
    """The helper against a scratch directory of its own expected files."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patch = mock.patch.object(frozen_output, 'EXPECTED', self.root); patch.start()
        self.addCleanup(patch.stop)
        (self.root/'m').mkdir()

    def put(self, label, data, ext='txt', declare=True):
        (self.root/'m'/f'{label}.{ext}').write_bytes(data)
        if declare:
            frozen_output.declare('m', [label]); self.addCleanup(frozen_output.DECLARED.discard, ('m', label))

    def fails(self, label, text):
        with self.assertRaises(AssertionError) as caught:
            frozen_output.check(self, 'm', label, text)
        return str(caught.exception)

    def test_newline_translation_and_whitespace_are_differences(self):
        self.put('crlf', b'a\r\nb\n'); self.put('lf', b'a\nb\n'); self.put('ws', b'a \nb\n')
        self.put('nonl', b'a\nb')
        frozen_output.check(self, 'm', 'lf', 'a\nb\n')
        self.assertIn('carriage returns differ', self.fails('crlf', 'a\nb\n'))
        self.assertIn('carriage returns differ', self.fails('lf', 'a\r\nb\n'))
        self.fails('ws', 'a\nb\n'); self.fails('lf', 'a \nb\n')
        self.assertIn('expected ends with a newline, produced does not', self.fails('lf', 'a\nb'))
        self.assertIn('produced ends with a newline, expected does not', self.fails('nonl', 'a\nb\n'))

    def test_two_files_for_one_label_are_ambiguous(self):
        self.put('x', b'1', 'json'); self.put('x', b'1', 'md')
        self.assertIn('missing or ambiguous', self.fails('x', '1'))

    def test_a_missing_file_fails_and_is_named(self):
        """Fault: a label without its file passes, or stops with an error that does not say which file."""
        frozen_output.declare('m', ['none']); self.addCleanup(frozen_output.DECLARED.discard, ('m', 'none'))
        with self.assertRaisesRegex(AssertionError, 'missing or ambiguous: .*none'):
            frozen_output.read('m', 'none')
        self.assertIn('missing or ambiguous', self.fails('none', ''))

    def test_an_undeclared_label_fails(self):
        self.put('u', b'1', declare=False)
        self.assertIn('is not declared', self.fails('u', '1'))

    def test_a_difference_shows_a_short_unified_diff(self):
        body = ''.join(f'line {n}\n' for n in range(400))
        self.put('big', body.encode())
        message = self.fails('big', body.replace('line 200\n', 'line two hundred\n'))
        lines = message.splitlines()
        self.assertIn('m/big', lines[0])
        self.assertIn('-line 200', lines); self.assertIn('+line two hundred', lines)
        self.assertLess(len(message), len(body) // 10)

    def test_a_long_diff_is_cut_and_says_so(self):
        self.put('long', b''.join(b'a%d\n' % n for n in range(500)))
        message = self.fails('long', ''.join(f'b{n}\n' for n in range(500)))
        self.assertLess(len(message.splitlines()), frozen_output.DIFF_LINES + 10)
        self.assertRegex(message, r'\.\.\. \d+ more diff lines not shown')

    def test_check_all_needs_equal_lengths(self):
        self.put('a', b'1'); self.put('b', b'2')
        frozen_output.check_all(self, 'm', ['a', 'b'], ['1', '2'])
        for texts in (['1'], ['1', '2', '3']):
            with self.assertRaises(AssertionError):
                frozen_output.check_all(self, 'm', ['a', 'b'], texts)

    def test_check_all_reports_every_differing_label(self):
        self.put('a', b'1'); self.put('b', b'2'); self.put('c', b'3')

        class Inner(unittest.TestCase):
            def runTest(inner):
                frozen_output.check_all(inner, 'm', ['a', 'b', 'c'], ['x', '2', 'y'])
        result = unittest.TestResult()
        Inner().run(result)
        self.assertEqual(len(result.failures), 2)
        described = [str(test) for test, _ in result.failures]
        self.assertTrue(any("label='a'" in text for text in described))
        self.assertTrue(any("label='c'" in text for text in described))
