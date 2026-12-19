"""Opt-in real tmux/PTY tests, using private stand-ins, never user sessions.

CODEX_TOOLS_LIVE_TMUX=1 python3 -m unittest discover -s tests -p test_tmux_lifecycle.py
"""
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import pty
import select
import sqlite3
import shutil
import signal
import struct
import subprocess
import tempfile
import termios
import time
import unittest
import uuid

ROOT = Path(__file__).parents[1]
TMUX = str(Path.home() / '.local/share/codex-tools/tmux/bin/tmux')
if not Path(TMUX).exists():
    TMUX = shutil.which('tmux')


@unittest.skipUnless(os.environ.get('CODEX_TOOLS_LIVE_TMUX') == '1' and TMUX,
                     'opt-in live tmux/PTY integration')
class TmuxLifecycleTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('lifecycle_launcher', ROOT / 'scripts/codex-tools.py')
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.tmp = tempfile.TemporaryDirectory(prefix='codex-tools-lifecycle-')
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name) / uuid.uuid4().hex
        self.directory.mkdir()
        self.prefix = [TMUX, '-L', 'codex-tools-' + self.directory.name, '-f', '/dev/null']
        self.clients = []
        self.addCleanup(self.cleanup_server)
        program = self.directory / 'stand-in.py'
        program.write_text('''import pathlib, signal, sys
root = pathlib.Path(sys.argv[1])
def interrupted(signum, frame):
    if (root / 'active').exists():
        (root / 'active').unlink()
        (root / 'interrupted').touch()
    else:
        (root / 'exit-code').write_text('0')
        sys.exit(0)
signal.signal(signal.SIGINT, interrupted)
(root / 'started').touch()
while True:
    line = sys.stdin.readline().strip()
    if line in ('/quit', '/exit', 'crash'):
        status = 2 if line == 'crash' else 0
        (root / 'exit-code').write_text(str(status))
        sys.exit(status)
''')
        import shlex
        command = shlex.join(['/usr/bin/python3', str(program), str(self.directory)])
        self.command('new-session', '-d', '-s', 'codex', command)
        self.wait_for(lambda: (self.directory / 'started').exists())
        self.module.configure_lifecycle(TMUX, self.directory, grace_seconds=1)

    def command(self, *args, check=True):
        return subprocess.run([*self.prefix, *args], check=check, capture_output=True, text=True)

    def wait_for(self, predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            for _, fd in self.clients:
                try:
                    if select.select([fd], [], [], 0)[0]:
                        os.read(fd, 65536)
                except OSError:
                    pass
            if predicate():
                return
            time.sleep(.025)
        self.fail('tmux lifecycle condition timed out')

    def alive(self):
        return self.command('has-session', '-t', 'codex', check=False).returncode == 0

    def attached_count(self):
        return self.command('display-message', '-p', '-t', 'codex',
                            '#{session_attached}', check=False).stdout.strip()

    def attach(self):
        pid, fd = pty.fork()
        if pid == 0:
            env = dict(os.environ, TERM='xterm-256color')
            env.pop('TMUX', None)
            os.execve(TMUX, [*self.prefix, 'attach-session', '-t', 'codex'], env)
        self.clients.append((pid, fd))
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack('HHHH', 30, 120, 0, 0))
        self.wait_for(lambda: self.attached_count() == '1')
        return fd

    def cleanup_server(self):
        self.command('kill-server', check=False)
        for pid, fd in self.clients:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                if os.waitpid(pid, os.WNOHANG)[0] == 0:
                    os.kill(pid, signal.SIGTERM)
                    os.waitpid(pid, 0)
            except (ChildProcessError, ProcessLookupError):
                pass

    def test_window_close_expires_after_grace(self):
        fd = self.attach()
        os.close(fd)
        self.wait_for(lambda: self.attached_count() == '0')
        self.wait_for(lambda: not self.alive())

    def test_agent_overview_has_own_status_row(self):
        self.module.configure_agent_status(TMUX, self.directory)
        self.assertEqual(self.command('show-options', '-gv', 'status').stdout.strip(), '5')
        row = self.command('show-options', '-gv', 'status-format[1]').stdout
        self.assertIn('--agents', row)
        self.assertIn(self.directory.name, row)
        spec = importlib.util.spec_from_file_location('status_height', ROOT / 'scripts/status.py')
        status = importlib.util.module_from_spec(spec); spec.loader.exec_module(status)
        status.update_agent_height(self.directory.name, 3, Path.home())
        self.assertEqual(self.command('show-options', '-gv', 'status').stdout.strip(), '4')
        status.update_agent_height(self.directory.name, 1, Path.home())
        self.assertEqual(self.command('show-options', '-gv', 'status').stdout.strip(), '2')


    def test_click_background_opens_popup_without_sending_input_to_codex(self):
        home = self.directory
        run = home / '.local/share/codex-tools/runs' / home.name
        run.mkdir(parents=True)
        (run / 'session.json').write_text(json.dumps({'session_id': 'test-thread'}))
        rollout = home / 'commands.jsonl'
        item = {
            'type': 'CommandExecution',
            'id': 'test-call',
            'command': ['python3', 'example.py'],
            'exit_code': 0,
            'aggregated_output': 'example-result',
        }
        record = {
            'timestamp': '2026-12-19T10:00:00Z',
            'type': 'event_msg',
            'payload': {'type': 'item_completed', 'item': item},
        }
        rollout.write_text(json.dumps(record) + '\n')
        with sqlite3.connect(home / 'state_5.sqlite') as db:
            db.execute('CREATE TABLE threads (id TEXT, rollout_path TEXT)')
            db.execute('INSERT INTO threads VALUES (?, ?)', ('test-thread', str(rollout)))
        self.command('set-environment', '-t', 'codex', 'HOME', str(home))
        self.command('set-environment', '-t', 'codex', 'CODEX_HOME', str(home))
        self.module.configure_background(TMUX, self.directory)
        self.command('set', '-g', 'mouse', 'on')
        self.command('set', '-g', 'status', '5')
        fd = self.attach()
        data = bytearray()

        def read_until(text):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if select.select([fd], [], [], .1)[0]:
                    data.extend(os.read(fd, 65536))
                if text.encode() in data:
                    return
            self.fail(bytes(data).decode('utf-8', 'replace')[-6000:])

        self.command('refresh-client', '-S')
        read_until('В фоне')
        os.write(fd, b'\x1b[<0;115;29M\x1b[<0;115;29m')
        read_until('Процессы запуска')
        os.write(fd, b'h')
        read_until('example.py')
        os.write(fd, b'\r')
        read_until('example-result')
        data.clear()
        os.write(fd, b'\x1b')
        read_until('example.py')
        self.assertNotIn(b'example-result', data)
        os.write(fd, b'\x1b')
        self.wait_for(lambda: not self.command('display-message', '-p', '#{window_modal_pane}').stdout.strip())
        self.assertTrue(self.alive())

    def test_click_outside_closes_both_modals_and_preserves_input(self):
        if self.module.popup_command(self.prefix, 'true', 85, 75)[0] != 'new-pane':
            self.skipTest('tmux lacks modal panes')
        self.module.configure_background(TMUX, self.directory)
        self.module.configure_agent_popup(TMUX, self.directory)
        self.command('set', '-g', 'mouse', 'on')
        self.command('set', '-g', 'status', '5')
        self.command('set', '-g', 'status-format[0]', '#[range=right]Agents#[norange]')
        fd = self.attach()

        def click(x, y):
            os.write(fd, f'\x1b[<0;{x};{y}M\x1b[<0;{x};{y}m'.encode())

        def modal():
            return self.command('display-message', '-p', '#{window_modal_pane}').stdout.strip()

        def draft():
            return self.command('capture-pane', '-p', '-t', 'codex').stdout.strip()

        os.write(fd, b'draft')
        self.wait_for(lambda: draft() == 'draft')
        # Alternate locations across cases so tmux does not combine the last
        # dismissal and the next open into a double-click on the same button.
        for button, outside in [
            ((115, 29), (2, 2)),
            ((3, 26), (2, 2)),
            ((115, 29), (3, 26)),
            ((115, 29), (4, 30)),
            ((3, 26), (4, 30)),
            ((3, 26), (115, 29)),
        ]:
            click(*button)
            self.wait_for(modal)
            click(*outside)
            self.wait_for(lambda: not modal())
            self.assertEqual(draft(), 'draft')
            self.assertTrue(self.alive())

    def test_wrapper_observes_window_close_signal(self):
        marker = self.directory / 'normal-close'
        pid, fd = pty.fork()
        if pid == 0:
            self.module.attach_with_close_marker(TMUX, self.directory)
            os._exit(0)
        self.clients.append((pid, fd))
        self.wait_for(lambda: self.attached_count() == '1')
        os.close(fd)
        self.wait_for(lambda: self.attached_count() == '0')
        self.wait_for(lambda: not self.alive())
        self.assertTrue(marker.exists())

    def test_explicit_detach_survives_and_next_window_close_ends_run(self):
        fd = self.attach()
        os.write(fd, b'\x02d')
        self.wait_for(lambda: self.attached_count() == '0')
        time.sleep(1.3)
        self.assertTrue(self.alive())
        fd = self.attach()
        os.close(fd)
        self.wait_for(lambda: self.attached_count() == '0')
        self.wait_for(lambda: not self.alive())

    def test_resume_invalidates_old_deadline_even_after_another_disconnect(self):
        os.close(self.attach())
        self.wait_for(lambda: self.attached_count() == '0')
        time.sleep(.6)
        self.module.configure_lifecycle(TMUX, self.directory, grace_seconds=1)
        os.close(self.attach())
        self.wait_for(lambda: self.attached_count() == '0')
        time.sleep(.6)
        self.assertTrue(self.alive())
        self.wait_for(lambda: not self.alive())

    def test_ctrl_c_interrupts_active_then_exits_idle(self):
        (self.directory / 'active').touch()
        fd = self.attach()
        os.write(fd, b'\x03')
        self.wait_for(lambda: (self.directory / 'interrupted').exists())
        self.assertTrue(self.alive())
        os.write(fd, b'\x03')
        self.wait_for(lambda: not self.alive())
        self.assertEqual((self.directory / 'exit-code').read_text(), '0')

    def test_quit_releases_session(self):
        fd = self.attach()
        os.write(fd, b'/quit\n')
        self.wait_for(lambda: not self.alive())
        self.assertEqual((self.directory / 'exit-code').read_text(), '0')

    def test_exit_releases_session(self):
        fd = self.attach()
        os.write(fd, b'/exit\n')
        self.wait_for(lambda: not self.alive())

    def test_crash_releases_session_and_keeps_status(self):
        fd = self.attach()
        os.write(fd, b'crash\n')
        self.wait_for(lambda: not self.alive())
        self.assertEqual((self.directory / 'exit-code').read_text(), '2')

    def test_unified_saved_choice_starts_exact_native_resume_without_second_picker(self):
        home = Path(self.tmp.name) / 'home'
        cli = home / '.local/bin/codex'
        cli.parent.mkdir(parents=True)
        cli.write_text('''#!/usr/bin/python3
import json, pathlib, sys
pathlib.Path.home().joinpath('selected-arguments.json').write_text(json.dumps(sys.argv[1:]))
''')
        cli.chmod(0o700)
        codex_home = home / '.codex'; codex_home.mkdir()
        native = str(uuid.uuid4())
        rollout = codex_home / (native + '.jsonl'); rollout.touch()
        with sqlite3.connect(codex_home / 'state_5.sqlite') as connection:
            connection.execute('CREATE TABLE threads '
                               '(id TEXT, cwd TEXT, name TEXT, title TEXT, recency_at_ms INTEGER, '
                               'rollout_path TEXT, source TEXT, archived INTEGER)')
            connection.execute('INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, 0)',
                               (native, self.tmp.name, 'Именованный разговор', 'Первый вопрос',
                                1000, str(rollout), 'cli'))
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(self.tmp.name)
            env = dict(os.environ, HOME=str(home), CODEX_HOME=str(codex_home),
                       TERM='xterm-256color', PATH=str(Path(TMUX).parent) + ':' + os.environ.get('PATH', ''))
            env.pop('TMUX', None)
            os.execve('/usr/bin/python3', ['/usr/bin/python3', str(ROOT / 'scripts/codex-tools.py'),
                                         'run', 'resume'], env)
        reaped = False
        try:
            output = b''
            deadline = time.monotonic() + 8
            while 'Открыть разговор'.encode() not in output and time.monotonic() < deadline:
                if select.select([fd], [], [], .1)[0]:
                    output += os.read(fd, 65536)
            self.assertIn('Именованный разговор'.encode(), output)
            os.write(fd, b'1\n')
            selected = home / 'selected-arguments.json'
            self.wait_for(lambda: selected.exists())
            self.assertEqual(json.loads(selected.read_text()), ['--no-daemon', 'resume', native])
            while time.monotonic() < deadline + 8:
                if os.waitpid(pid, os.WNOHANG)[0] == pid:
                    reaped = True
                    break
                time.sleep(.05)
            self.assertTrue(reaped, 'wrapper must finish after the selected fake CLI exits')
        finally:
            for directory in (home / '.local/share/codex-tools/runs').glob('*'):
                if len(directory.name) == 32:
                    subprocess.run([TMUX, '-L', 'codex-tools-' + directory.name, '-f', '/dev/null',
                                    'kill-server'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            os.close(fd)
            if not reaped:
                try:
                    if os.waitpid(pid, os.WNOHANG)[0] == 0:
                        os.kill(pid, signal.SIGTERM)
                        os.waitpid(pid, 0)
                except (ChildProcessError, ProcessLookupError):
                    pass
