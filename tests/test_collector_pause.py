"""Python's garbage collector is off while a command loads events to report them, and only then."""
from unittest import mock
import gc
import unittest

from test_folder import FolderCase, QUERIES
from workflow_auditor import cli

# What does the work of each command that loads events, as `cli.py` names it.
WORK = {'report': 'report', 'runs': 'run_ranking', 'context': 'context_sizes', 'categories': 'category_breakdown',
        'series': 'series', 'compare': 'compare_periods', 'html': 'figures'}


class CollectorPauseTests(FolderCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(gc.enable if gc.isenabled() else gc.disable)
        gc.enable()
        self.filled()

    def watched(self, name, error=None):
        """The function of `cli.py`, which first notes in `self.seen` whether the collector is on."""
        real, self.seen = getattr(cli, name), []

        def stand_in(*args, **kwargs):
            self.seen.append(gc.isenabled())
            if error:
                raise error
            return real(*args, **kwargs)
        return mock.patch.object(cli, name, stand_in)

    def test_off_in_every_command_that_loads_events_and_on_after_it(self):
        """Fault: a later change loses the pause, for one command or all, or leaves the caller without a collector."""
        commands = (*QUERIES, ('html', '--output', self.root / 'page.html'))
        self.assertEqual({argv[0] for argv in commands}, set(WORK))
        for argv in commands:
            with self.subTest(command=argv[0]), self.watched(WORK[argv[0]]):
                self.ok(*argv)
                self.assertEqual((self.seen, gc.isenabled()), ([False], True))

    def test_on_again_after_an_error_and_after_ctrl_c(self):
        """Fault: a program that calls `main()`, like this suite, has no collector after a command that failed."""
        with self.watched('report', ValueError('no')):
            self.refused('report')
        self.assertEqual((self.seen, gc.isenabled()), ([False], True))
        with self.watched('report', KeyboardInterrupt()), self.assertRaises(KeyboardInterrupt):
            self.cli('report')
        self.assertEqual((self.seen, gc.isenabled()), ([False], True))

    def test_a_caller_that_had_it_off_keeps_it_off(self):
        """Fault: a report turns on a collector that its caller had turned off."""
        gc.disable()
        self.ok('report')
        self.assertFalse(gc.isenabled())

    def test_on_during_ingest(self):
        """Fault: the pause reaches the command that lives for minutes."""
        with self.watched('import_logs'):
            self.ok('ingest')
        self.assertEqual((self.seen, gc.isenabled()), ([True], True))


if __name__ == '__main__':
    unittest.main()
