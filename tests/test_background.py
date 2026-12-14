import importlib.util
from pathlib import Path
import unittest


script = Path(__file__).parents[1] / 'scripts/background.py'
spec = importlib.util.spec_from_file_location('background', script)
background = importlib.util.module_from_spec(spec)
spec.loader.exec_module(background)


class BackgroundTests(unittest.TestCase):
    def test_isolates_run_and_groups_children(self):
        tree = """10 1 ttys1 10:00 S Python
11 10 ttys1 10:00 S codex
12 11 ttys1 09:59 S node_repl
13 11 ?? 00:31 S sh
14 13 ?? 00:30 R pytest
15 11 ttys2 00:03 S npm
16 11 ?? 00:00 Z sleep
17 1 ttys3 00:40 S codex
18 17 ?? 00:10 S unrelated
"""
        groups = background.process_groups(tree, 10)
        self.assertEqual(background.summary(groups), '2')
        jobs, services = groups
        self.assertEqual([name for _, name in jobs], ['sh → pytest', 'npm'])
        self.assertEqual([name for _, name in services], ['node_repl'])
        self.assertIn('00:31', ' '.join(background.details(groups)))

    def test_displays_only_recognized_command_labels(self):
        self.assertEqual(background.program_label('npm', ['npm', 'run', 'dev', 'private']), 'npm dev')
        args = ['python3', '-m', 'http.server', 'private']
        self.assertEqual(background.program_label('Python', args), 'python -m http.server')
        self.assertEqual(background.program_label('python3', ['python3', 'private']), 'python3')

    def test_unavailable_is_distinct_from_idle(self):
        self.assertEqual(background.summary(background.process_groups('', 1)), 'нет данных')
        tree = '2 1 ttys1 00:10 S codex\n3 2 ttys1 00:08 S node'
        self.assertEqual(background.summary(background.process_groups(tree, 1)), '0')
