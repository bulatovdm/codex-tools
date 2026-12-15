"""Select a visible thread by UUID in the native Codex /subagents picker."""

import fcntl
import json
import os
import pathlib
import re
import subprocess
import sys
import time
from typing import NamedTuple

from status import agent_key, footer_thread_id, session_family


class Blocked(Exception):
    pass


class Screen(NamedTuple):
    lines: list
    x: int
    y: int

    def composer(self, text):
        return (
            self.x == 2 + len(text)
            and max(0, len(self.lines) - 7) <= self.y < len(self.lines)
            and self.lines[self.y] == '› ' + (text or 'Ask Codex to do anything')
            and self.y > 0
            and not self.lines[self.y - 1].strip(' ─')
            and self.y + 1 < len(self.lines)
            and not self.lines[self.y + 1].strip(' ─')
        )

    def picker(self):
        return (
            self.lines
            and self.lines[-1].strip() == 'enter select · esc back'
            and '  Subagents' in self.lines
            and any(line.startswith('  Select an agent to watch.') for line in self.lines)
        )

    def entries(self):
        if not self.picker():
            raise Blocked('Меню /subagents закрыто')
        rows = []
        for line in reversed(self.lines):
            if line.startswith('  Select an agent to watch.'):
                break
            match = re.fullmatch(
                r'(›| ) +(?:([1-9])\. +)?• .+? +([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})',
                line,
            )
            if match:
                rows.append((match[3], match[2], match[1] == '›'))
            elif line.strip() not in ('', '↑', '↓', 'enter select · esc back'):
                raise Blocked('Не виден полный ID. Выберите агента в меню вручную')
        digits = [digit for _, digit, _ in rows if digit]
        if (
            len(set(row[0] for row in rows)) != len(rows)
            or len(set(digits)) != len(digits)
            or sum(row[2] for row in rows) != 1
        ):
            raise Blocked('Не удалось однозначно определить выбор в меню')
        return list(reversed(rows))


class Terminal:
    def __init__(self, tmux, run, after_popup=False):
        self.prefix = [tmux, '-L', 'codex-tools-' + run, '-f', '/dev/null']
        if after_popup:
            deadline = time.monotonic() + 1
            while self.call('display-message', '-p', '-t', 'codex', '#{window_modal_pane}').strip():
                if time.monotonic() >= deadline:
                    raise Blocked('Окно ещё открыто')
                time.sleep(.025)
        self.pane = self.call('display-message', '-p', '-t', 'codex', '#{pane_id}').strip()
        if not re.fullmatch(r'%[0-9]+', self.pane):
            raise Blocked('Панель Codex не найдена')

    def call(self, *args):
        return subprocess.check_output(
            [*self.prefix, *args],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=1,
        )

    def screen(self):
        meta = self.call(
            'display-message',
            '-p',
            '-t',
            self.pane,
            '#{session_attached} #{window_panes} #{pane_in_mode} #{pane_dead} #{cursor_x} #{cursor_y}',
        ).split()
        if len(meta) != 6 or meta[:4] != ['1', '1', '0', '0']:
            raise Blocked('Для перехода нужен один клиент и одна активная панель Codex')
        lines = self.call('capture-pane', '-p', '-t', self.pane).splitlines()
        return Screen(lines, int(meta[4]), int(meta[5]))

    def send(self, *keys, composer_x=None):
        # Recheck at dispatch in tmux, including when a second client just attached.
        cursor = '#{==:#{cursor_flag},0}'
        if composer_x is not None:
            cursor = '#{&&:#{cursor_flag},#{==:#{cursor_x},' + str(composer_x) + '}}'
        guard = '#{&&:#{==:#{session_attached},1},#{&&:#{==:#{pane_in_mode},0},' + cursor + '}}'
        self.call(
            'if-shell',
            '-t',
            self.pane,
            '-F',
            guard,
            'send-keys -t ' + self.pane + ' ' + ' '.join(keys),
            'display-message "Ввод изменился. Переход отменён"',
        )

    def wait(self, check, message):
        deadline = time.monotonic() + 1.2
        while time.monotonic() < deadline:
            screen = self.screen()
            if check(screen):
                return screen
            time.sleep(.035)
        raise Blocked(message)


def pick(terminal, screen, target):
    # Scroll the picker only. Never cycle through actual threads.
    visited = set()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        rows = screen.entries()
        position = next(i for i, row in enumerate(rows) if row[2])
        for index, (native, digit, _) in enumerate(rows):
            if native != target:
                continue
            if terminal.screen().entries() != rows:
                raise Blocked('Список изменился. Выберите агента вручную')
            if digit:
                terminal.send(digit)
                return
            if index != position:
                direction = 'Down' if index > position else 'Up'
                terminal.send(*([direction] * abs(index - position)))
                terminal.wait(
                    lambda view: any(row[0] == target and row[2] for row in view.entries()),
                    'Не удалось выделить агента',
                )
            if not any(row[0] == target and row[2] for row in terminal.screen().entries()):
                raise Blocked('Выбор изменился. Переход отменён')
            terminal.send('Enter')
            return

        if not visited and '↑' in screen.lines:
            key = 'Home'
        elif '↓' in screen.lines:
            key = 'PageDown'
        else:
            break
        # After Home, a forward scan can legitimately revisit the initial
        # page. Stop only if we would repeat the same move on that page.
        move = (key, tuple(rows))
        if move in visited:
            break
        visited.add(move)
        terminal.send(key)
        screen = terminal.wait(
            lambda view: view.entries() != rows,
            'Не удалось прокрутить меню /subagents',
        )
    raise Blocked('Агент не найден. Выберите поток в меню /subagents вручную')


def navigate(terminal, family, key):
    matches = [native for native in family if agent_key(native) == key]
    if len(matches) != 1:
        raise Blocked('Агент не найден однозначно')
    target = matches[0]
    screen = terminal.screen()
    if not screen.picker():
        current = footer_thread_id('\n'.join(screen.lines[-4:]))
        if current == target:
            return
        if (
            current not in family
            or not screen.composer('')
            or 'for shortcuts' not in screen.lines[-1]
        ):
            raise Blocked('Для перехода нужен пустой ввод Codex и видимый Thread ID')
        terminal.send('/subagents', composer_x=screen.x)

        def ready(view):
            return (
                view.composer('/subagents')
                and any('› /subagents  switch between' in line for line in view.lines[-12:])
                and footer_thread_id('\n'.join(view.lines[-4:])) == current
            )

        typed = terminal.wait(ready, 'Команда не подтверждена. Проверьте ввод Codex')
        if not ready(terminal.screen()):
            raise Blocked('Ввод изменился. Переход отменён')
        terminal.send('Enter', composer_x=typed.x)
        screen = terminal.wait(Screen.picker, 'Не удалось подтвердить меню /subagents')

    pick(terminal, screen, target)
    terminal.wait(
        lambda view: footer_thread_id('\n'.join(view.lines[-4:])) == target,
        'Переход не подтверждён. Проверьте Thread ID',
    )


def main(tmux, run, key, mode=None):
    if not re.fullmatch('[a-f0-9]{32}', run) or not re.fullmatch('a[a-f0-9]{14}', key):
        return
    home = pathlib.Path.home()
    directory = home / '.local/share/codex-tools/runs' / run
    terminal = Terminal(tmux, run, after_popup=mode == '--after-popup')
    with (directory / 'agent-nav.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            session = json.loads((directory / 'session.json').read_text())['session_id']
            database = pathlib.Path(os.environ.get('CODEX_HOME') or home / '.codex')
            family = session_family(session, database)
            if not family:
                raise Blocked('Список агентов недоступен')
            navigate(terminal, [row[0] for row in family[1]], key)
        except Blocked as error:
            terminal.call('display-message', '-d', '2000', str(error))
        except (OSError, KeyError, ValueError, subprocess.SubprocessError):
            terminal.call('display-message', '-d', '2000', 'Не удалось проверить состояние Codex')


if __name__ == '__main__':
    try:
        main(*sys.argv[1:])
    except (OSError, Blocked, subprocess.SubprocessError):
        pass
