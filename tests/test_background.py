import collections
import importlib.util
import io
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock, call, patch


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
        self.assertEqual(jobs[0][0].elapsed, '00:31')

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
            jobs, services = background.snapshot(1, tree=collections.defaultdict(list))
            self.assertEqual(jobs[0][1], 'sh → pytest')
            self.assertEqual(services[0][1], 'node')
            tree[2].pop()
            self.assertEqual(background.summary(background.snapshot(1)), '0')
        self.ps.assert_not_called()

    def test_lookup_failure_does_not_trigger_system_scan(self):
        with patch.object(background, 'mac_children', side_effect=PermissionError()):
            self.assertIsNone(background.snapshot(1))
            self.assertIsNone(background.snapshot(1, tree=collections.defaultdict(list)))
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

    def test_popup_only_requests_metrics_for_known_pids(self):
        job = background.Process(12, 1, 42, '01:10', 'Python')
        self.ps.return_value = (
            '12 1 4.5 2048 S Sat Dec 19 17:00:00 2026 python3 -m http.server 7777\n'
            '13 1 0 2048 S Sat Dec 19 17:00:00 2026 unrelated\n'
        )
        with patch.object(background, 'collect_groups', return_value=([(job, 'Python')], [])):
            rows, _ = background.live_rows(1, None)
        self.assertEqual(len(rows), 1)
        title, _ = next(iter(rows.values()))
        self.assertIn('python3 -m http.server 7777', title)
        self.assertIn('2 MB', title)
        self.assertIn('4.5%', title)
        self.assertEqual(self.ps.call_args.args[0][:4], ['ps', '-ww', '-p', '12'])
        self.ps.return_value = self.ps.return_value.replace('12 1 ', '12 3 ')
        self.assertEqual(background.metrics([job]), {})

    def test_elapsed_time(self):
        self.assertEqual(background.elapsed_time(-1), '00:00')
        self.assertEqual(background.elapsed_time(3601), '01:00:01')
        self.assertEqual(background.elapsed_time(90061), '1-01:01:01')


class PopupTests(unittest.TestCase):
    def test_redact_and_preserve_useful_arguments(self):
        for value in [
            '--token=hidden',
            '--password "hidden value"',
            'OPENAI_API_KEY=hidden',
            'Authorization: Bearer hidden',
            'https://user:hidden@host/path',
            '{"access_token": "hidden"}',
            'curl -u user:hidden',
            'ghp_hidden',
        ]:
            with self.subTest(value=value):
                self.assertNotIn('hidden', background.safe(value))
        text = background.safe('python3 -u run.py --model large\n\x1b[31mReady\x1b[0m')
        self.assertEqual(text, 'python3 -u run.py --model large\nReady')

    def test_log_tail_requires_same_file_and_updates(self):
        with tempfile.NamedTemporaryFile() as log:
            meta = Path(log.name).stat()
            identity = (meta.st_dev, meta.st_ino)
            log.write(b'one\n')
            log.flush()
            self.assertEqual(background.tail(log.name, identity), 'one\n')
            log.write(b'two --password hidden\n')
            log.flush()
            output = background.tail(log.name, identity)
            self.assertIn('two', output)
            self.assertNotIn('hidden', output)
            self.assertNotIn('two', background.tail(log.name, (0, 0)))

    def test_history_uses_structured_commands_only(self):
        item = {
            'type': 'CommandExecution',
            'id': 'first',
            'command': ['sh', '-c', 'run --token hidden'],
            'exit_code': 1,
            'aggregated_output': 'failure\npassword=hidden',
        }
        record = {
            'timestamp': '2026-12-19T10:00:00Z',
            'type': 'event_msg',
            'payload': {'type': 'item_completed', 'item': item},
        }
        lines = [json.dumps(record)]
        item.update(id='second', exit_code=0, aggregated_output='success')
        lines.append(json.dumps(record))
        item.update(id='third', type='AgentMessage')
        lines.extend([json.dumps(record), '{"CommandExecution":'])
        rows = background.recent(io.BytesIO('\n'.join(lines).encode()))
        self.assertEqual(list(rows), ['second', 'first'])
        self.assertIn('код 1', rows['first'][0])
        self.assertIn('failure', rows['first'][1])
        self.assertNotIn('hidden', str(rows))
        self.assertIn('success', rows['second'][1])

    def test_card_keeps_pid_and_start_time(self):
        job = background.Process(10, 2, 1, '00:10', 'python')
        child = background.Process(11, 10, 1, '00:02', 'worker')

        def snapshot(pane_pid, tree):
            tree[10].append(child)
            return [(job, 'python → worker')], []

        stats = {10: ('2%', '4 MB', 'S', 'now', 'python test.py')}
        with patch.object(background, 'snapshot', snapshot), patch.object(background, 'metrics', return_value=stats), \
                patch.object(background, 'files', return_value=('project', {})) as files:
            rows, _ = background.live_rows(1, (10, 'earlier'))
            files.assert_not_called()
            rows, _ = background.live_rows(1, (10, 'now'))
            body = rows[(10, 'now')][1]
            self.assertIn('11  worker', body)
            self.assertIn('project', body)
            self.assertIn('историю', body)

    def test_child_command_and_resource_usage(self):
        tree = collections.defaultdict(list)
        tree[1].append(background.Process(12, 1, 0, '00:20', 'python'))
        stats = {12: ('75%', '32 MB', 'R', 'now', 'python benchmark.py')}
        with patch.object(background, 'metrics', return_value=stats):
            self.assertIn('75%  32 MB  python benchmark.py', next(background.child_rows(tree, 1, False)))
            self.assertNotIn('benchmark.py', next(background.child_rows(tree, 1, True)))

    def test_group_headers_are_not_click_targets(self):
        rows = {1: ('python', ''), 2: ('node', '')}
        lines, targets = background.list_lines(rows, 1)
        self.assertEqual(lines, ['Команды  ·  1', 'python', 'Службы Codex  ·  1', 'node'])
        self.assertEqual(targets, {1: 1, 3: 2})
        lines, targets = background.list_lines(rows, 0)
        self.assertEqual(lines[:2], ['Команды  ·  0', 'Службы Codex  ·  2'])
        self.assertEqual(targets, {2: 1, 3: 2})
        self.assertEqual(background.list_lines(rows, None), (['python', 'node'], {0: 1, 1: 2}))

    def test_arrow_skips_heading_and_click_selects_service(self):
        rows = {1: ('python', 'job details'), 2: ('node', 'service details')}
        screen = Mock()
        screen.getmaxyx.return_value = (12, 90)
        ui = background.curses
        mouse = Mock(side_effect=[
            (0, 3, 4, 0, ui.BUTTON1_PRESSED),
            (0, 3, 5, 0, ui.BUTTON1_PRESSED),
        ])
        screen.getch.side_effect = [ui.KEY_DOWN, 10, 27, ui.KEY_UP, ui.KEY_MOUSE, ui.KEY_MOUSE, ord('q')]
        with patch.multiple(
            ui,
            curs_set=Mock(),
            set_escdelay=Mock(),
            mouseinterval=Mock(),
            mousemask=Mock(),
            getmouse=mouse,
            create=True,
        ), patch.object(background, 'live_rows', return_value=(rows, 1)):
            background.popup(screen, 1)
        rendered = [args[2] for args, _ in screen.addstr.call_args_list]
        self.assertEqual(rendered.count('  service details'), 2)
        self.assertNotIn('  job details', rendered)
