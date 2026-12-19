"""Read-only process view for the Codex CLI in one tmux pane."""

import argparse
import collections
import ctypes
import curses
import datetime
import errno
import functools
import json
import os
from pathlib import Path
import sqlite3
import stat
import unicodedata
import re
import subprocess
import sys
import time


Process = collections.namedtuple('Process', 'pid parent tty elapsed name')


def process_name(executable):
    return re.sub(r'[^\w.+ -]', '?', os.path.basename(executable))[:48]


class BSDInfo(ctypes.Structure):
    """proc_bsdinfo from the macOS sys/proc_info.h header."""

    _fields_ = [
        ('flags', ctypes.c_uint32),
        ('status', ctypes.c_uint32),
        ('exit_status', ctypes.c_uint32),
        ('pid', ctypes.c_uint32),
        ('ppid', ctypes.c_uint32),
        ('_credentials_and_reserved', ctypes.c_uint32 * 7),
        ('comm', ctypes.c_char * 16),
        ('name', ctypes.c_char * 32),
        ('_files_and_group', ctypes.c_uint32 * 3),
        ('tty', ctypes.c_uint32),
        ('_foreground_group_and_nice', ctypes.c_uint32 * 2),
        ('started', ctypes.c_uint64),
        ('microseconds', ctypes.c_uint64),
    ]


PROC_PIDTBSDINFO = 3
SZOMB = 5


@functools.lru_cache(maxsize=1)
def libproc():
    lib = ctypes.CDLL(None, use_errno=True)
    lib.proc_listchildpids.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidinfo.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint64,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    return lib


def elapsed_time(seconds):
    days, rest = divmod(max(0, seconds), 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    prefix = f'{days}-' if days else ''
    if days or hours:
        prefix += f'{hours:02d}:'
    return prefix + f'{minutes:02d}:{seconds:02d}'


def mac_children(parent):
    lib = libproc()
    capacity = 32
    while True:
        pids = (ctypes.c_int * capacity)()
        count = lib.proc_listchildpids(parent, pids, ctypes.sizeof(pids))
        if count < 0:
            raise OSError(ctypes.get_errno(), 'proc_listchildpids')
        if count < capacity:
            break
        capacity *= 2

    now = int(time.time())
    children = []
    for pid in pids[:count]:
        info = BSDInfo()
        size = ctypes.sizeof(info)
        ctypes.set_errno(0)
        read = lib.proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, ctypes.byref(info), size)
        if read != size:
            if read <= 0 and ctypes.get_errno() == errno.ESRCH:
                continue  # The child exited between enumeration and lookup.
            raise OSError(ctypes.get_errno(), 'proc_pidinfo')
        if info.pid != pid or info.ppid != parent or info.status == SZOMB:
            continue
        name = process_name(os.fsdecode(info.name or info.comm))
        children.append(Process(pid, parent, info.tty, elapsed_time(now - info.started), name))
    return children


def process_groups(text, pane_pid, tree=None):
    """Parse the portable ps snapshot on non-macOS platforms."""
    children = collections.defaultdict(list)
    for line in text.splitlines():
        fields = line.split(None, 5)
        if len(fields) != 6:
            continue
        pid, parent, tty, elapsed, state, executable = fields
        if not pid.isdigit() or not parent.isdigit() or state.startswith('Z'):
            continue
        name = process_name(executable)
        children[int(parent)].append(Process(int(pid), int(parent), tty, elapsed, name))
    return collect_groups(pane_pid, children.__getitem__, details=True, tree=tree)


def collect_groups(pane_pid, children, *, details, tree=None):
    """One entry per direct tool process. Only expand descendants in the popup."""
    # launch.py waits for the CLI. Some installations add a node wrapper.
    current = pane_pid
    seen = set()
    while True:
        if current in seen:
            return None
        seen.add(current)
        candidates = children(current)
        cli = next((p for p in candidates if p.name == 'codex'), None)
        if cli:
            break
        if len(candidates) != 1 or candidates[0].name not in ('node', 'zsh', 'bash', 'sh', 'Python', 'python3'):
            return None
        current = candidates[0].pid

    jobs, services = [], []
    seen.add(cli.pid)
    for process in children(cli.pid):
        # Tool commands have a separate PTY or no controlling terminal.
        # Persistent integrations inherit the CLI terminal.
        group = services if process.tty == cli.tty else jobs
        names = [process.name]
        if details:
            queue = collections.deque([process.pid])
            while queue:
                parent = queue.popleft()
                if parent in seen:
                    continue
                seen.add(parent)
                for child in children(parent):
                    if tree is not None:
                        tree[parent].append(child)
                    if child.name not in names:
                        names.append(child.name)
                    queue.append(child.pid)
        group.append((process, ' → '.join(names)))
    return jobs, services


def snapshot(pane_pid, *, tree=None):
    try:
        if sys.platform == 'darwin':
            # Never fall back to a full system scan on a failed lookup.
            groups = collect_groups(pane_pid, mac_children, details=tree is not None, tree=tree)
        else:
            text = subprocess.check_output(
                ['ps', '-ax', '-o', 'pid=,ppid=,tty=,etime=,state=,comm='],
                text=True,
                errors='replace',
                timeout=1,
                stderr=subprocess.DEVNULL,
            )
            groups = process_groups(text, pane_pid, tree)
    except (AttributeError, OSError, subprocess.SubprocessError):
        return None
    return groups


def summary(groups):
    if groups is None:
        return 'нет данных'
    return str(len(groups[0]))


SECRET = re.compile(
    r'''(?ix)(?<![\w])((?:--?)?(?:[\w.-]*[_-])?'''
    r'''(?:password|passwd|pwd|token|secret|api[_-]?key|access[_-]?key|authorization|cookie|credentials?|auth)'''
    r'''["']?\s*(?:[:=]\s*|\s+)|(?:bearer|basic|--user)\s+)'''
    r'''(?:"[^"\n]*"|'[^'\n]*'|[^\n]+)'''
)


def safe(value):
    text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', value)
    text = ''.join(c if c == '\n' or c.isprintable() else ' ' for c in text)
    text = re.sub(r'(://)[^/\s@]+@', r'\1•••@', text)
    text = re.sub(r'\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-)[\w-]+', '•••', text)
    text = re.sub(r'(-u\s+)[^\s:]+:[^\s]+', r'\1•••', text)
    text = re.sub(r'(?s)-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\Z)', '•••', text)
    return SECRET.sub(r'\1•••', text)


def metrics(processes):
    """Fetch resource usage only for PIDs in this pane's tree."""
    parents = {p.pid: p.parent for p in processes}
    if not parents:
        return {}
    try:
        data = subprocess.check_output(
            ['ps', '-ww', '-p', ','.join(map(str, parents)), '-o', 'pid=,ppid=,%cpu=,rss=,state=,lstart=,args='],
            env=dict(os.environ, LC_ALL='C'),
            text=True,
            errors='replace',
            timeout=1,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    result = {}
    for line in data.split('\n'):
        fields = line.split(None, 10)
        if len(fields) != 11:
            continue
        pid, parent, cpu, rss, state = fields[:5]
        if not pid.isdigit() or str(parents.get(int(pid))) != parent or not rss.isdigit():
            continue
        mb = int(rss) / 1024
        memory = f'{mb / 1024:.1f} GB' if mb >= 1024 else f'{mb:.0f} MB'
        result[int(pid)] = (cpu + '%', memory, state, ' '.join(fields[5:10]), safe(fields[10]))
    return result


def files(pid):
    """Only regular files are eligible for independent reads. Never consume a pipe or PTY."""
    try:
        result = subprocess.run(
            ['lsof', '-nP', '-a', '-p', str(pid), '-d', 'cwd,1,2', '-FftDin'],
            capture_output=True,
            text=True,
            errors='replace',
            timeout=1,
        )
    except (OSError, subprocess.SubprocessError):
        return '', {}
    cwd = ''
    logs = {}
    for record in result.stdout.split('\nf')[1:]:
        if not record:
            continue
        fd, *fields = record.splitlines()
        info = {field[0]: field[1:] for field in fields if field}
        path = info.get('n', '')
        if fd == 'cwd':
            cwd = safe(path)
        elif fd in ('1', '2') and info.get('t') == 'REG' and path.startswith('/'):
            try:
                logs[path] = (int(info['D'], 0), int(info['i']))
            except (KeyError, ValueError):
                continue
    return cwd, logs


def tail(path, identity):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            meta = os.fstat(stream.fileno())
            if not stat.S_ISREG(meta.st_mode) or (meta.st_dev, meta.st_ino) != identity:
                return 'Файл изменился'
            skip = max(0, meta.st_size - 32768)
            stream.seek(skip)
            data = stream.read(32768)
            if b'\0' in data:
                return 'Двоичный файл'
            if skip:
                data = data.partition(b'\n')[2]
            return safe(data.decode(errors='replace')) or 'Пока нет вывода'
    except OSError:
        return 'Файл недоступен'


def history_path():
    socket = os.environ.get('TMUX', '').split(',')[0]
    run = Path(socket).name.removeprefix('codex-tools-')
    if not re.fullmatch('[a-f0-9]{32}', run):
        return None
    directory = Path.home() / '.local/share/codex-tools/runs' / run
    home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    session = json.loads((directory / 'session.json').read_text())['session_id']
    db = sqlite3.connect((home / 'state_5.sqlite').as_uri() + '?mode=ro', uri=True, timeout=0.2)
    try:
        row = db.execute('SELECT rollout_path FROM threads WHERE id=?', (session,)).fetchone()
        return Path(row[0]) if row else None
    finally:
        db.close()


def recent(stream):
    stream.seek(0, os.SEEK_END)
    start = max(0, stream.tell() - 8 * 1024 * 1024)
    stream.seek(start)
    if start:
        stream.readline()
    rows = {}
    for line in reversed(stream.read(8 * 1024 * 1024).splitlines()):
        if b'CommandExecution' not in line:
            continue
        try:
            event = json.loads(line)
            payload = event['payload']
            if event['type'] != 'event_msg' or payload['type'] != 'item_completed':
                continue
            item = payload['item']
            if item['type'] != 'CommandExecution':
                continue
            key = item['id']
            stamp = datetime.datetime.fromisoformat(event['timestamp'].replace('Z', '+00:00'))
            when = stamp.astimezone().strftime('%d.%m %H:%M:%S')
            args = item['command']
            if not isinstance(args, list) or not isinstance(key, str):
                continue
            shell = len(args) == 3 and args[1] in ('-c', '-lc')
            command = safe(args[-1] if shell else ' '.join(args))
            status = item.get('exit_code')
            result = f'код {status}' if isinstance(status, int) else safe(item['status'])
            output = safe(item.get('aggregated_output') or '') or 'В журнале нет вывода'
            cwd = safe(item.get('cwd') or '—')
            preview = command.replace('\n', ' ')
            title = f'{when}  {result:>8}   {preview}'
            body = f'{when}  ·  {result}\nПапка  {cwd}\n\n{command}\n\nВывод Codex\n{output}'
            rows.setdefault(key, (title, body))
            if len(rows) == 50:
                break
        except (ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError):
            continue
    return rows


def child_rows(tree, pid, service):
    stack = [(child, 0) for child in reversed(tree[pid])]
    visited = {pid}
    children = []
    while stack:
        child, depth = stack.pop()
        if child.pid in visited:
            continue
        visited.add(child.pid)
        children.append((child, depth))
        stack.extend((item, depth + 1) for item in reversed(tree[child.pid]))
    stats = {} if service else metrics(child for child, _ in children)
    for child, depth in children:
        label = f'{child.name}  {child.elapsed}'
        if child.pid in stats:
            cpu, memory, _, _, command = stats[child.pid]
            label = f'{child.elapsed}  {cpu}  {memory}  {command}'
        yield '  ' * depth + f'↳ {child.pid}  {label}'


def live_rows(pane_pid, selected, compact=False):
    tree = collections.defaultdict(list)
    groups = snapshot(pane_pid, tree=tree)
    if groups is None:
        return {}, None
    jobs, services = groups
    stats = metrics(p for p, _ in jobs + services)
    rows = {}
    service_ids = {p.pid for p, _ in services}
    for process, names in jobs + services:
        pid = process.pid
        cpu, memory, state, started, command = stats.get(pid, ('—', '—', '—', '—', names))
        service = pid in service_ids
        if service:
            command = names
        executable, _, args = command.partition(' ')
        preview = (os.path.basename(executable) + ' ' + args).rstrip()
        title = f'{pid:>6} {process.elapsed:>11} {cpu:>7} {memory:>8}   {preview}'
        if compact:
            title = f'{pid:>6}  {preview}'
        key = (pid, started)
        body = ''
        if key == selected:
            cwd, logs = files(pid)
            label = {
                'R': 'выполняется',
                'S': 'ожидание',
                'I': 'бездействует',
                'T': 'приостановлен',
                'D': 'ожидание ввода-вывода',
                'U': 'непрерываемое ожидание',
            }.get(state[0], 'нет данных')
            lines = [
                f'{process.name}  ·  PID {pid}  ·  {label} ({state})',
                f'CPU {cpu}    RAM {memory}    Время {process.elapsed}',
                f'Запуск  {started}',
                f'Папка   {cwd or "—"}',
                '',
                command,
            ]
            if tree[pid]:
                lines.extend(['', 'Дочерние процессы'])
                lines.extend(child_rows(tree, pid, service))
            if not service:
                lines.extend(['', 'Вывод'])
                for path, identity in logs.items():
                    lines.extend([safe(path), tail(path, identity)])
                if not logs:
                    lines.append('Нет доступного файла вывода. После завершения проверьте историю (H).')
            body = '\n'.join(lines)
        rows[key] = (title, body)
    return rows, len(jobs)


def list_lines(rows, job_count):
    # Keep headings out of keyboard selection and map mouse clicks to process keys.
    lines = []
    targets = {}
    keys = list(rows)
    if job_count is None:
        groups = [('', keys)]
    else:
        groups = [('Команды', keys[:job_count]), ('Службы Codex', keys[job_count:])]
    for label, entries in groups:
        if label:
            lines.append(f'{label}  ·  {len(entries)}')
        for key in entries:
            targets[len(lines)] = key
            lines.append(rows[key][0])
    return lines, targets


class History:
    revision = None
    rows = None

    def load(self):
        try:
            path = history_path()
            if path:
                meta = path.stat()
                revision = (path, meta.st_ino, meta.st_size, meta.st_mtime_ns)
                if self.revision != revision:
                    with path.open('rb') as stream:
                        self.rows = recent(stream)
                    self.revision = revision
                message = 'Завершённые команды сессии' if self.rows else 'В конце журнала пока нет команд'
                return self.rows, message
        except (OSError, sqlite3.Error, TypeError, KeyError, ValueError):
            pass
        return {}, 'Журнал сессии недоступен'


def wrap(text, width, truncate=False):
    for line in text.split('\n'):
        start = used = 0
        for index, char in enumerate(line):
            cells = 2 if unicodedata.east_asian_width(char) in ('W', 'F') else 1
            if used + cells > width:
                if truncate:
                    yield line[:max(0, index - 1)] + '…'
                    return
                yield line[start:index]
                start, used = index, 0
            used += cells
        yield line[start:]


def popup(screen, pane_pid):
    curses.curs_set(0)
    if hasattr(curses, 'set_escdelay'):
        curses.set_escdelay(50)
    screen.timeout(1000)
    screen.keypad(True)
    curses.mouseinterval(0)
    curses.mousemask(curses.ALL_MOUSE_EVENTS)
    history = History()
    archived = opened = follow = False
    offset = refresh = 0
    selected = None
    while True:
        height, width = screen.getmaxyx()
        if time.monotonic() >= refresh:
            job_count = None
            if archived:
                rows, message = history.load()
            else:
                rows, job_count = live_rows(pane_pid, selected if opened else None, compact=width < 68)
                message = 'Нет данных о процессах этой панели.' if job_count is None else ''
            keys = list(rows)
            if not opened and selected not in rows:
                selected = next(iter(rows), None)
            refresh = time.monotonic() + 1
        size = max(1, height - 4)
        room = max(2, width - 5)
        index = keys.index(selected) if selected in rows else 0
        switch = 'процессы' if archived else 'история'
        if opened:
            missing = 'Запись вне истории' if archived else 'Процесс больше не виден. Проверьте историю (H).'
            body = rows[selected][1] if selected in rows else missing
            lines = list(wrap(body, room))
            header = 'Вывод из журнала' if archived else 'Сведения о процессе'
            footer = f'Esc  назад   ↑ ↓  прокрутка   F  следить    H  {switch}    Q  закрыть'
            if follow:
                header += '   ·   слежение'
        else:
            lines, targets = list_lines(rows, job_count)
            header = '  Завершение          Статус   Команда'
            if not archived:
                header = '     PID       Время     CPU      RAM   Команда'
                if width < 68:
                    header = '     PID  Команда'
            footer = f'H  {switch}    ↑ ↓  выбор   Enter / клик  детали   Esc / Q  закрыть'
            cursor = list(targets)[index] if keys else 0
            top = cursor if cursor - 1 in targets else max(0, cursor - 1)
            offset = max(cursor - size + 1, min(offset, top))
        limit = max(0, len(lines) - size)
        offset = limit if follow else max(0, min(limit, offset))
        screen.erase()

        def put(y, text, style=0):
            if 0 <= y < height and width > 6:
                screen.addstr(y, 1, next(wrap(text, width - 3, truncate=True)), style)

        title = 'История' if archived else 'Процессы запуска'
        put(0, title + '    ' + message, curses.A_BOLD)
        put(1, header)
        visible = lines[offset:offset + size]
        for number, line in enumerate(visible):
            position = offset + number
            if not opened and position not in targets:
                put(number + 2, line, curses.A_BOLD)
                continue
            active = not opened and position == cursor
            put(number + 2, ('▶ ' if active else '  ') + line, curses.A_REVERSE if active else 0)
        put(height - 1, footer)
        screen.refresh()
        key = screen.getch()
        if key == curses.KEY_RESIZE:
            refresh = 0
            continue
        if key in (ord('q'), ord('Q')) or (key == 27 and not opened):
            return
        if key == 27 or key in (ord('h'), ord('H'), 9):
            if key != 27:
                archived = not archived
                selected = None
            opened = follow = False
            offset = refresh = 0
            continue
        if key == curses.KEY_MOUSE:
            try:
                _, x, y, _, buttons = curses.getmouse()
            except curses.error:
                continue
            if buttons & curses.BUTTON4_PRESSED:
                key = curses.KEY_UP
            elif buttons & getattr(curses, 'BUTTON5_PRESSED', 0):
                key = curses.KEY_DOWN
            elif not opened and buttons & (curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED):
                if y == height - 1 and 1 <= x <= 3 + len(switch):
                    archived = not archived
                    selected = None
                    offset = refresh = 0
                    continue
                position = offset + y - 2
                if 2 <= y < 2 + len(visible) and position in targets:
                    selected = targets[position]
                    key = 10
        if not opened and selected is not None and key in (10, 13, curses.KEY_ENTER):
            opened = True
            offset = refresh = 0
        elif opened and key in (ord('f'), ord('F')):
            follow = not follow
        else:
            step = {
                curses.KEY_DOWN: 1,
                ord('j'): 1,
                curses.KEY_UP: -1,
                ord('k'): -1,
                curses.KEY_NPAGE: size,
                curses.KEY_PPAGE: -size,
                curses.KEY_HOME: -len(lines),
                curses.KEY_END: len(lines),
            }.get(key)
            if step is not None:
                follow = False
                if opened:
                    offset += step
                elif keys:
                    selected = keys[min(len(keys) - 1, max(0, index + step))]


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('pane_pid', type=int)
    parser.add_argument('--popup', action='store_true')
    args = parser.parse_args()
    if args.popup:
        try:
            curses.wrapper(popup, args.pane_pid)
        except KeyboardInterrupt:
            pass
    else:
        print(summary(snapshot(args.pane_pid)))
