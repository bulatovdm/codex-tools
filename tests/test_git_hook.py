import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).parents[1]
HOOK = ROOT / 'scripts/git-hooks/commit-msg'
CODEX = 'Co-Authored-By: Codex <noreply@openai.com>'
HUMAN = 'Co-Authored-By: Ivan <ivan@example.com>'
CLAUDE = 'Co-Authored-By: Claude <noreply@anthropic.com>'


class GitHookTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='git hooks ')
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.env = {
            'HOME': str(self.home),
            'PATH': os.environ['PATH'],
            'TMPDIR': tempfile.gettempdir(),
            'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_AUTHOR_NAME': 'Test',
            'GIT_AUTHOR_EMAIL': 'test@example.com',
            'GIT_COMMITTER_NAME': 'Test',
            'GIT_COMMITTER_EMAIL': 'test@example.com',
        }
        self.repo = self.home / 'project'
        self.repo.mkdir()
        self.git('init', '-q')

    def command(self, *args):
        return subprocess.check_output(args, cwd=self.repo, env=self.env, text=True).strip()

    def git(self, *args):
        return self.command('git', *args)

    def install(self):
        result = self.command(ROOT / 'install.sh', '--git-hook-only')
        if 'Skipping' in result:
            self.skipTest('Git lacks configurable hooks')

    def test_only_standalone_codex_lines_are_removed(self):
        file = self.home / 'message file'
        keep = [
            'feat: пример',
            '',
            'Example: ' + CODEX,
            'Co-Authored-By: Codex <person@example.com>',
            'Co-Authored-By: Someone <noreply@openai.com>',
            CLAUDE,
            HUMAN,
            'Signed-off-by: Test <test@example.com>',
        ]
        expected = '\r\n'.join(keep) + '\r\n'
        message = expected + '\r\n' + CODEX + '\r\nco-authored-by:  CODEX  <NOREPLY@OPENAI.COM>'
        file.write_bytes(message.encode())
        self.command(HOOK, file)
        self.command(HOOK, file)
        self.assertEqual(file.read_bytes(), expected.encode())

    def test_global_hook_survives_no_verify_and_preserves_project_hooks(self):
        self.git('config', '--global', 'core.hooksPath', '~/.git-hooks')
        self.install()
        self.install()
        self.assertEqual(self.git('config', '--global', 'core.hooksPath'), '~/.git-hooks')
        events = self.git('config', '--global', '--get-all', 'hook.codex-tools-strip-signature.event')
        self.assertEqual(events.splitlines(), ['prepare-commit-msg', 'commit-msg'])
        self.git('config', 'core.hooksPath', '.githooks')
        local = self.repo / '.githooks/commit-msg'
        local.parent.mkdir()
        local.write_text('#!/bin/sh\ncat "$1" > hook-result\n')
        local.chmod(0o700)
        for option in ('--verify', '--no-verify'):
            self.git('commit', '-q', '--allow-empty', option, '-m', 'test', '-m', CODEX + '\n' + HUMAN)
            self.assertEqual(self.git('log', '-1', '--format=%B'), 'test\n\n' + HUMAN)
        self.assertEqual((self.repo / 'hook-result').read_text().strip(), 'test\n\n' + HUMAN)

    def test_signature_added_by_editor_is_removed(self):
        self.install()
        self.env['GIT_EDITOR'] = 'printf "\\n%s\\n" "' + CODEX + '" >>'
        self.git('commit', '-q', '--allow-empty', '--edit', '-m', 'edited')
        self.assertEqual(self.git('log', '-1', '--format=%B'), 'edited')
