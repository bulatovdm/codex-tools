"""Browse this run's subagents and reuse the verified native picker for navigation."""

import curses
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import time

import agent_nav
from status import AgentStyle, agent_key, agent_overview, cell_width, clean, visible_agent


def entries(overview):
    rows = []
    if not isinstance(overview, list):
        return rows
    for label, style in overview:
        if not isinstance(style, AgentStyle):
            continue
        name, _, state = label.removeprefix('▶ ').rpartition(' — ')
        if not rows:
            name, state = 'Основной', ''
        if style.finished:
            state += datetime.datetime.fromtimestamp(style.finished).strftime('  %d.%m %H:%M')
        rows.append((style, clean(name), state))
    return rows


def fit(text, limit):
    if limit <= 0:
        return ''
    if cell_width(text) <= limit:
        return text
    width = 0
    for index, char in enumerate(text):
        width += cell_width(char)
        if width >= limit:
            return text[:index] + '…'
    return text


def popup(screen, load):
    curses.curs_set(0)
    screen.timeout(500)
    screen.keypad(True)
    curses.mouseinterval(0)
    curses.mousemask(curses.ALL_MOUSE_EVENTS)
    if curses.has_colors():
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, -1)

    index = offset = 0
    refresh = 0
    rows = []
    while True:
        if time.monotonic() >= refresh:
            previous = rows[index][0].native if rows else None
            rows = load()
            index = next((i for i, row in enumerate(rows) if row[0].native == previous), 0)
            refresh = time.monotonic() + 2
        height, width = screen.getmaxyx()
        size = max(1, height - 4)
        offset = min(max(0, len(rows) - size), max(index - size + 1, min(index, offset)))
        screen.erase()

        def put(y, text, attr=0):
            if 0 <= y < height and width > 4:
                screen.addstr(y, 1, fit(text, width - 3), attr)

        total = max(0, len(rows) - 1)
        running = sum(style.running for style, _, _ in rows)
        title = f'Субагенты: {total}    В работе: {running}' if rows else 'Список субагентов недоступен'
        put(0, title, curses.A_BOLD)
        visible = rows[offset:offset + size]
        for line, (style, name, state) in enumerate(visible):
            marker = '▶ ' if style == 'selected' else '  '
            room = max(6, width - 8 - max(21, len(state)))
            text = marker + fit(name, room)
            text += ' ' * max(2, room + 4 - cell_width(text)) + state
            attr = curses.A_DIM if style == 'closed' else 0
            if style.running:
                attr = curses.A_BOLD | (curses.color_pair(1) if curses.has_colors() else 0)
            if offset + line == index:
                attr |= curses.A_REVERSE
            put(line + 2, text, attr)
        hint = 'Клик / Enter  открыть    ↑ ↓  выбор    Esc / q  закрыть'
        if len(rows) > size:
            hint = f'{index + 1}/{len(rows)}    ' + hint
        put(height - 1, hint)
        screen.refresh()
        key = screen.getch()
        if key in (27, ord('q'), ord('Q')):
            return None
        if not rows:
            continue
        if key == curses.KEY_MOUSE:
            try:
                _, _, y, _, buttons = curses.getmouse()
            except curses.error:
                continue
            if buttons & (curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED) and 2 <= y < 2 + len(visible):
                return visible[y - 2][0].native
            if buttons & curses.BUTTON4_PRESSED:
                index -= 3
            elif buttons & getattr(curses, 'BUTTON5_PRESSED', 0):
                index += 3
        elif key in (10, 13, curses.KEY_ENTER):
            return rows[index][0].native
        elif key in (curses.KEY_DOWN, ord('j')):
            index += 1
        elif key in (curses.KEY_UP, ord('k')):
            index -= 1
        elif key == curses.KEY_NPAGE:
            index += size
        elif key == curses.KEY_PPAGE:
            index -= size
        elif key == curses.KEY_HOME:
            index = 0
        elif key == curses.KEY_END:
            index = len(rows) - 1
        index = min(max(0, index), len(rows) - 1)


def main(tmux, run):
    if not re.fullmatch('[a-f0-9]{32}', run):
        return
    home = pathlib.Path.home()
    directory = home / '.local/share/codex-tools/runs' / run

    def load():
        try:
            session = json.loads((directory / 'session.json').read_text())['session_id']
        except (OSError, ValueError, KeyError, TypeError):
            return []
        selected = visible_agent(run, home)
        overview = agent_overview(session, os.environ, home, structured=True, selected=selected)
        return entries(overview)

    target = curses.wrapper(popup, load)
    if target:
        # The modal pane is still active until this process exits. Let a
        # detached helper wait for it to disappear before navigating.
        subprocess.Popen(
            [sys.executable, agent_nav.__file__, tmux, run, agent_key(target), '--after-popup'],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


if __name__ == '__main__':
    main(*sys.argv[1:])
