import importlib.util
from pathlib import Path
import unittest
from unittest.mock import call, patch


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


class MacBackgroundTests(unittest.TestCase):
    def setUp(self):
        platform = patch.object(background.sys, 'platform', 'darwin')
        platform.start()
        self.addCleanup(platform.stop)
        ps = patch.object(background.subprocess, 'check_output')
        self.ps = ps.start()
        self.addCleanup(ps.stop)

    def test_counter_only_visits_launcher_and_cli(self):
        process = background.Process
        tree = {
            1: [process(2, 1, 100, '01:00', 'codex')],
            2: [
                process(3, 2, 100, '01:00', 'node'),
                process(4, 2, 200, '00:10', 'sh'),
            ],
            3: [],
            4: [process(5, 4, 200, '00:08', 'pytest')],
            5: [],
        }
        with patch.object(background, 'mac_children', side_effect=tree.__getitem__) as children:
            self.assertEqual(background.summary(background.snapshot(1)), '1')
            self.assertEqual(children.call_args_list, [call(1), call(2)])
            jobs, services = background.snapshot(1, labels=True)
            self.assertEqual(jobs[0][1], 'sh → pytest')
            self.assertEqual(services[0][1], 'node')
            tree[2].pop()
            self.assertEqual(background.summary(background.snapshot(1)), '0')
        self.ps.assert_not_called()

    def test_lookup_failure_does_not_trigger_system_scan(self):
        with patch.object(background, 'mac_children', side_effect=PermissionError()):
            self.assertIsNone(background.snapshot(1))
            self.assertIsNone(background.snapshot(1, labels=True))
        self.ps.assert_not_called()

    def test_libproc_retries_full_buffer_and_skips_stale_entries(self):
        def enumerate_children(parent, pids, size):
            count = min(34, len(pids))
            pids[:count] = list(range(10, 10 + count))
            return count

        def lookup(pid, flavor, arg, pointer, size):
            if pid == 10:
                background.ctypes.set_errno(background.errno.ESRCH)
                return 0
            info = pointer._obj
            info.pid = pid
            info.ppid = 999 if pid == 11 else 1
            info.status = background.SZOMB if pid == 12 else 2
            info.tty = 42
            info.comm = b'sh'
            info.started = 100
            return size

        with patch.object(background, 'libproc') as load, patch.object(background.time, 'time', return_value=170):
            load.return_value.proc_listchildpids.side_effect = enumerate_children
            load.return_value.proc_pidinfo.side_effect = lookup
            children = background.mac_children(1)
            self.assertEqual(load.return_value.proc_listchildpids.call_count, 2)
        self.assertEqual([p.pid for p in children], list(range(13, 44)))
        self.assertEqual(children[0], background.Process(13, 1, 42, '01:10', 'sh'))
        self.ps.assert_not_called()

    def test_popup_uses_only_targeted_lookup_for_labels(self):
        job = background.Process(12, 1, 42, '01:10', 'Python')
        self.ps.return_value = '12 python3 -m http.server 7777\n'
        with patch.object(background, 'collect_groups', return_value=([(job, 'Python')], [])):
            jobs, _ = background.snapshot(1, labels=True)
        self.assertEqual(jobs[0][1], 'python -m http.server')
        self.assertEqual(self.ps.call_args.args[0], ['ps', '-ww', '-p', '12', '-o', 'pid=,args='])

    def test_elapsed_time(self):
        self.assertEqual(background.elapsed_time(-1), '00:00')
        self.assertEqual(background.elapsed_time(3601), '01:00:01')
        self.assertEqual(background.elapsed_time(90061), '1-01:01:01')
