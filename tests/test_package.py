"""The package folder alone is the tool: it carries its price books, and pyproject.toml packages it."""
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

import workflow_auditor

REPO = Path(__file__).resolve().parent.parent


class PackageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        shutil.copytree(REPO / 'workflow_auditor', self.root / 'workflow_auditor',
                        ignore=shutil.ignore_patterns('__pycache__'))

    def run_copy(self, *argv):
        env = {**os.environ, 'HOME': str(self.root), 'USERPROFILE': str(self.root),
               'CLAUDE_CONFIG_DIR': '', 'CODEX_HOME': '', 'PYTHONPATH': ''}
        return subprocess.run([sys.executable, '-m', 'workflow_auditor', *argv], cwd=self.root, env=env,
                              capture_output=True, text=True)

    def test_the_package_alone_finds_its_book_and_imports(self):
        """Fault: the package needs a file that stayed outside it."""
        session = self.root / '.claude' / 'projects' / 'one'
        session.mkdir(parents=True)
        usage = {'input_tokens': 10, 'cache_creation_input_tokens': 0, 'cache_read_input_tokens': 0,
                 'output_tokens': 5}
        (session / 's1.jsonl').write_text(json.dumps(
            {'type': 'assistant', 'timestamp': '2026-10-20T12:00:00Z', 'sessionId': 's1', 'requestId': 'r1',
             'message': {'id': 'm1', 'model': 'claude-fable-5-2', 'usage': usage}}) + '\n')
        for argv in (('init-config', '--output', 'sources.json'),
                     ('ingest', '--config', 'sources.json', '--db', 'db.sqlite')):
            done = self.run_copy(*argv)
            self.assertEqual(done.returncode, 0, done.stderr)
        report = json.loads(self.run_copy('report', '--db', 'db.sqlite').stdout)
        self.assertEqual((report['summary']['events'], report['summary']['unpriced_events']), (1, 0))

    def test_version_and_address(self):
        """Fault: --version or the project's metadata disagree with the package."""
        done = self.run_copy('--version')
        self.assertEqual((done.returncode, done.stdout),
                         (0, f'workflow-auditor {workflow_auditor.__version__} {workflow_auditor.__url__}\n'))
        project = tomllib.loads((REPO / 'pyproject.toml').read_text(encoding='utf-8'))
        self.assertEqual(project['project']['urls']['Homepage'], workflow_auditor.__url__)
        self.assertEqual(project['tool']['setuptools']['dynamic']['version']['attr'], 'workflow_auditor.__version__')


if __name__ == '__main__':
    unittest.main()
