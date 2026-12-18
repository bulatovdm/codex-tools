import hashlib
import importlib.util
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch


ROOT = pathlib.Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('restore_installer', ROOT / 'scripts/install.py')
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class RestoreTerminalsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = pathlib.Path(tmp.name)
        self.root = self.home / '.vscode/extensions/ethansk.restore-terminals-1.1.11'
        self.out = self.root / 'out'
        self.target = self.out / 'extension.js'

    def install(self):
        return installer.install_restore_terminals(self.home, ROOT)

    def test_skip_missing_unknown_or_multiple_versions(self):
        self.assertFalse(self.install())
        self.assertFalse(self.root.exists())
        self.out.mkdir(parents=True)
        self.target.write_bytes(b'local edits')
        self.assertFalse(self.install())
        (self.root.parent / 'ethansk.restore-terminals-1.1.12').mkdir()
        self.assertFalse(self.install())
        self.assertEqual(self.target.read_bytes(), b'local edits')

    def test_patch_and_backup_only_once(self):
        self.out.mkdir(parents=True)
        before = b'        if (config.runOnStartup) {}\nexports.activate = activate;'
        previous = before.replace(b'config.runOnStartup', b'config.runOnStartup && vscode.window.terminals.length === 0')
        helper = ROOT / 'scripts/patches/restore-terminals.js'
        after = installer.patch_restore_startup(before, helper.read_bytes())
        self.assertIn(b'yield restoreMissing(', after)
        self.assertEqual(after.count(b'exports.activate = activate;'), 1)
        module = self.out / 'terminalCwd.js'
        module.write_bytes(b'cwd')
        with patch.multiple(
            installer,
            RESTORE_MODULES={module.name: hashlib.sha256(b'cwd').hexdigest()},
            RESTORE_ORIGINAL=hashlib.sha256(before).hexdigest(),
            RESTORE_PREVIOUS=hashlib.sha256(previous).hexdigest(),
            RESTORE_PATCHED=hashlib.sha256(after).hexdigest(),
        ):
            for original in (before, previous):
                self.target.write_bytes(original)
                self.assertTrue(self.install())
                self.assertEqual(self.target.read_bytes(), after)
                self.assertTrue(self.install())
            self.target.write_bytes(b'local edits')
            self.assertFalse(self.install())
            self.assertEqual(self.target.read_bytes(), b'local edits')
            self.target.write_bytes(before)
            module.write_bytes(b'changed')
            self.assertFalse(self.install())
            self.assertEqual(self.target.read_bytes(), before)
        backups = self.home.glob('.local/share/codex-tools/backups/*/extension.js')
        self.assertCountEqual([path.read_bytes() for path in backups], [before, previous])

    @unittest.skipUnless(shutil.which('node'), 'requires Node.js')
    def test_startup_during_late_terminal_restoration(self):
        subprocess.run(
            ['node', str(ROOT / 'tests/restore-terminals.cjs')],
            check=True,
        )
