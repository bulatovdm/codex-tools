"""Read-only process view for the Codex CLI in one tmux pane."""

import argparse
import collections
import curses
import os
import re
import subprocess


Process = collections.namedtuple('Process', 'pid parent tty elapsed name')


def program_label(name, args):
    # Only emit fixed, known task names. Arguments may contain credentials.
    program = name.lower()
    if re.fullmatch(r'python[0-9.]*', program):
        for module in ('http.server', 'pytest', 'unittest', 'uvicorn'):
            if args[1:3] == ['-m', module]:
                return 'python -m ' + module
    if program in ('npm', 'pnpm', 'yarn'):
        if args[1:2] == ['run']:
            args = args[1:]
        if args[1:2] and args[1] in ('dev', 'start', 'test', 'build', 'lint', 'watch'):
            return program + ' ' + args[1]
    if program == 'node' and len(args) > 1:
        tool = os.path.basename(args[1])
        if tool in ('vite', 'vite.js', 'jest', 'vitest', 'tsc', 'webpack', 'next'):
            return tool
    return name


def command_labels(jobs):
    candidates = {
        proc.pid: proc.name for proc, _ in jobs
        if re.fullmatch(r'python[0-9.]*|node|npm|pnpm|yarn', proc.name, re.I)
    }
    if not candidates:
        return jobs
    try:
        text = subprocess.check_output(
            ['ps', '-ww', '-p', ','.join(map(str, candidates)), '-o', 'pid=,args='],
            text=True,
            errors='replace',
            timeout=1,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return jobs
    labels = {}
    for row in text.splitlines():
        fields = row.split(None, 4)
        if fields and fields[0].isdigit() and int(fields[0]) in candidates:
            pid = int(fields[0])
            labels[pid] = program_label(candidates[pid], fields[1:])
    return [
        (proc, labels.get(proc.pid, proc.name) + names[len(proc.name):])
        for proc, names in jobs
    ]


def process_groups(text, pane_pid):
    """One entry per direct tool process. Keep its subprocesses together."""
    children = collections.defaultdict(list)
    for line in text.splitlines():
        fields = line.split(None, 5)
        if len(fields) != 6:
            continue
        pid, parent, tty, elapsed, state, executable = fields
        if not pid.isdigit() or not parent.isdigit() or state.startswith('Z'):
            continue
        name = os.path.basename(executable)
        name = re.sub(r'[^\w.+ -]', '?', name)[:48]
        children[int(parent)].append(Process(int(pid), int(parent), tty, elapsed, name))

    # launch.py waits for the CLI. Some installations add a node wrapper.
    current = pane_pid
    seen = set()
    while True:
        if current in seen:
            return None
        seen.add(current)
        candidates = children.get(current, [])
        cli = next((p for p in candidates if p.name == 'codex'), None)
        if cli:
            break
        if len(candidates) != 1 or candidates[0].name not in ('node', 'zsh', 'bash', 'sh', 'Python', 'python3'):
            return None
        current = candidates[0].pid

    jobs, services = [], []
    for process in children[cli.pid]:
        # Tool commands have a separate PTY or no controlling terminal.
        # Persistent integrations inherit the CLI terminal.
        group = services if process.tty == cli.tty else jobs
        names = [process.name]
        queue = collections.deque(children[process.pid])
        while queue:
            child = queue.popleft()
            if child.name not in names:
                names.append(child.name)
            queue.extend(children.pop(child.pid, []))
        group.append((process, ' → '.join(names)))
    return jobs, services


def snapshot(pane_pid, *, labels=False):
    try:
        text = subprocess.check_output(
            ['ps', '-ax', '-o', 'pid=,ppid=,tty=,etime=,state=,comm='],
            text=True,
            errors='replace',
            timeout=1,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    groups = process_groups(text, pane_pid)
    if labels and groups:
        return command_labels(groups[0]), groups[1]
    return groups


def summary(groups):
    if groups is None:
        return 'нет данных'
    return str(len(groups[0]))


def details(groups):
    if groups is None:
        return ['Нет данных о процессах этой панели.']
    jobs, services = groups
    rows = []
    for title, entries in [('Команды', jobs), ('Службы Codex', services)]:
        rows.append(f'{title}  ·  {len(entries)}')
        if not entries:
            rows.append('  Нет активных процессов')
        for process, names in entries:
            rows.append(f'  {process.pid:>6}  {process.elapsed:>11}   {names}')
        rows.append('')
    return rows


def popup(screen, pane_pid):
    curses.curs_set(0)
    screen.timeout(1000)
    offset = 0
    while True:
        rows = details(snapshot(pane_pid, labels=True))
        height, width = screen.getmaxyx()
        size = max(1, height - 5)
        limit = max(0, len(rows) - size)
        offset = min(max(0, offset), limit)
        screen.erase()

        def put(y, text, style=0):
            if 0 <= y < height and width > 3:
                screen.addnstr(y, 1, text, width - 3, style)

        put(0, 'Процессы запуска  ·  включая команды, ответа которых ждёт Codex', curses.A_BOLD)
        put(1, '     PID        Время   Программа и дочерние процессы')
        for index, row in enumerate(rows[offset:offset + size]):
            put(index + 3, row, curses.A_BOLD if not row.startswith(' ') else 0)
        put(height - 1, 'Esc / q  закрыть    ↑ ↓  прокрутка    Обновление каждую секунду')
        screen.refresh()
        key = screen.getch()
        if key in (27, ord('q'), ord('Q'), 10):
            return
        if key in (curses.KEY_DOWN, ord('j')):
            offset += 1
        elif key in (curses.KEY_UP, ord('k')):
            offset -= 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('pane_pid', type=int)
    parser.add_argument('--popup', action='store_true')
    args = parser.parse_args()
    if args.popup:
        curses.wrapper(popup, args.pane_pid)
    else:
        print(summary(snapshot(args.pane_pid)))
