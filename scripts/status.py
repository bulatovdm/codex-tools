#!/usr/bin/python3
import argparse
import contextlib
import datetime
import hashlib
import json
import math
import os
import pathlib
import re
import sqlite3
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.parse

FIELDS = ['project', 'session_name', 'environment', 'address', 'listener', 'scope', 'browser']

def clean(value):
    return ''.join(character for character in str(value) if not unicodedata.category(character).startswith('C'))[:500]

def project_root(cwd):
    path = pathlib.Path(cwd).resolve()
    for parent in [path, *path.parents]:
        if (parent / 'devops/project.conf').is_file() and (parent / 'devops/support/listeners.sh').is_file():
            return parent
    return path

def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError, ValueError, OverflowError):
        return False

def read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return ''

def session_name(session, environment, home):
    if not session:
        return ''
    directory = pathlib.Path(environment.get('CODEX_HOME') or home / '.codex')
    database = directory / 'state_5.sqlite'
    if database.is_file():
        connection = None
        try:
            connection = sqlite3.connect('file:' + str(database) + '?mode=ro', uri=True, timeout=0.2)
            row = connection.execute('SELECT name FROM threads WHERE id = ?', (session,)).fetchone()
            if row and isinstance(row[0], str) and row[0].strip():
                return row[0].strip()
        except sqlite3.Error:
            pass
        finally:
            if connection is not None:
                connection.close()
    name = ''
    try:
        with (directory / 'session_index.jsonl').open('rb') as stream:
            stream.seek(0, 2)
            offset = max(0, stream.tell() - 5_000_000)
            stream.seek(offset)
            if offset:
                stream.readline()
            for line in stream:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get('id') == session and isinstance(entry.get('thread_name'), str):
                    name = entry['thread_name'].strip()
    except OSError:
        pass
    return name

class AgentStyle(str):
    def __new__(cls, value, native, running=False, finished=None):
        item = super().__new__(cls, value)
        item.native = native
        item.running = running
        item.finished = finished
        return item

def latest_agent_status(rollout, fallback, recorded_at=0):
    return agent_activity(rollout, fallback, recorded_at)[0]


def agent_activity(rollout, fallback, recorded_at=0, completed_at=None):
    """Read lifecycle metadata that may reach the rollout before the history index."""
    previous = (fallback, completed_at if fallback == 'completed' else None)
    if not rollout:
        return previous
    states = {'task_started': 'inProgress', 'task_complete': 'completed',
              'turn_aborted': 'interrupted', 'task_failed': 'failed'}
    try:
        with pathlib.Path(rollout).open('rb') as source:
            source.seek(0, 2)
            source.seek(max(0, source.tell() - 262144))
            lines = source.read().splitlines()
        for line in reversed(lines):
            try:
                event = json.loads(line)
                payload = event.get('payload', {})
                if event.get('type') != 'event_msg' or payload.get('type') not in states:
                    continue
                at = datetime.datetime.fromisoformat(event['timestamp'].replace('Z', '+00:00')).timestamp()
                # History timestamps have second precision. A recorded terminal
                # state wins ties against an earlier start within that second.
                boundary = recorded_at + (1 if fallback in ('completed', 'interrupted', 'failed') else 0)
                if at < boundary:
                    return previous
                status = states[payload['type']]
                return status, at if status == 'completed' else None
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
    except (OSError, ValueError):
        pass
    return previous

def agent_overview(session, environment, home, structured=False, selected=None, show_selection=False):
    """Read only explicit spawn edges and persisted turn states, never messages."""
    if not session:
        return ''
    directory = pathlib.Path(environment.get('CODEX_HOME') or home / '.codex')
    connection = history = None
    try:
        connection = sqlite3.connect((directory / 'state_5.sqlite').as_uri() + '?mode=ro', uri=True, timeout=0.2)
        root = session
        seen = set()
        for _ in range(32):
            if root in seen:
                return 'Агенты: данные недоступны'
            seen.add(root)
            parent = connection.execute('SELECT parent_thread_id FROM thread_spawn_edges WHERE child_thread_id = ?', (root,)).fetchone()
            if not parent:
                break
            root = parent[0]
        else:
            return 'Агенты: данные недоступны'
        name = connection.execute('SELECT name FROM threads WHERE id = ?', (root,)).fetchone()
        if not name:
            return ''
        label = name[0] or 'Без названия'
        navigation = [('⌥←/→: переключить · /subagents: список', False)] if show_selection else []
        columns = {row[1] for row in connection.execute('PRAGMA table_info(threads)')}
        rollout_column = 't.rollout_path' if 'rollout_path' in columns else 'NULL'
        order = 't.created_at_ms, t.id' if 'created_at_ms' in columns else 't.created_at, t.id' if 'created_at' in columns else 't.rowid'
        children = connection.execute('''WITH RECURSIVE family(id) AS (
            SELECT ? UNION SELECT e.child_thread_id FROM thread_spawn_edges e JOIN family f ON e.parent_thread_id = f.id
        ) SELECT t.id, t.agent_nickname, t.name, e.status, ''' + rollout_column + ''' FROM family f
          JOIN threads t ON t.id = f.id JOIN thread_spawn_edges e ON e.child_thread_id = t.id
          WHERE t.id != ? ORDER BY ''' + order, (root, root)).fetchall()
        selected = resolve_visible_agent(selected, [root] + [child[0] for child in children])
        main_part = (('▶ ' if selected == root else '') + 'Основной: ' + label,
                     AgentStyle('selected' if selected == root else 'main', root))
        if not children:
            parts = [main_part] + navigation + [('Субагенты: нет', False)]
            if show_selection and selected != root:
                parts.append(('Выбранный: неизвестен; /statusline → thread-id', False))
            return parts if structured else ' · '.join(text for text, _ in parts)
        try:
            history = sqlite3.connect((directory / 'thread_history_1.sqlite').as_uri() + '?mode=ro', uri=True, timeout=0.2)
            turn_columns = {row[1] for row in history.execute('PRAGMA table_info(thread_turns)')}
        except sqlite3.Error:
            pass
        active = []
        finished = {}
        closed = 0
        states = {'inProgress': 'работает', 'completed': 'готов', 'failed': 'ошибка', 'interrupted': 'прерван'}
        for native, nickname, title, edge, rollout in children:
            if edge == 'closed':
                closed += 1
                active.append(('закрыт', nickname or title or 'Без названия', native))
                continue
            status = None
            recorded_at = 0
            completed_at = None
            if history is not None:
                try:
                    has_times = {'started_at', 'completed_at'} <= turn_columns
                    times = ', started_at, completed_at' if has_times else ''
                    ordering = 'started_at DESC, rowid DESC' if has_times else 'rollout_ordinal DESC'
                    row = history.execute('SELECT status' + times + ' FROM thread_turns WHERE thread_id = ? ORDER BY ' + ordering + ' LIMIT 1', (native,)).fetchone()
                    status = row[0] if row else None
                    if row and has_times:
                        recorded_at = row[2] or row[1] or 0
                        completed_at = row[2]
                except sqlite3.Error:
                    pass
            status, finished[native] = agent_activity(rollout, status, recorded_at, completed_at)
            active.append((states.get(status, 'статус неизвестен'), nickname or title or 'Без названия', native))
        # Working agents stay first. Group finished batches by recency.
        def priority(agent):
            state, _, native = agent
            if state == 'работает':
                return 0, 0
            if state == 'закрыт':
                return 3, 0
            if state != 'готов':
                return 1, 0
            return 2, -(finished.get(native) or 0)

        active.sort(key=priority)
        parts = [main_part] + navigation
        for state, name, native in active:
            style = {'работает': 'working', 'закрыт': 'closed'}.get(state, '')
            if selected == native:
                name = '▶ ' + name
                style = 'selected'
            marker = AgentStyle(style, native, running=state == 'работает', finished=finished.get(native))
            parts.append((name + ' — ' + state, marker))
        if show_selection and selected not in {root, *(native for _, _, native in active)}:
            parts.insert(1, ('Выбранный: неизвестен; /statusline → thread-id', False))
        if closed:
            parts.append(('закрыты: ' + str(closed), False))
        return parts if structured else ' · '.join(text for text, _ in parts)
    except (OSError, ValueError, sqlite3.Error):
        return 'Агенты: данные недоступны'
    finally:
        if history is not None:
            history.close()
        if connection is not None:
            connection.close()

def cell_width(text):
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in ('W', 'F') else 1 for c in text)

def merged_seconds(intervals, since=0):
    total = 0
    end = 0
    for start, stop in sorted(intervals):
        start = max(start, since, end)
        if stop > start:
            total += stop - start
            end = stop
    return total

def work_duration(seconds):
    minutes = max(0, int(seconds)) // 60
    hours, minutes = divmod(minutes, 60)
    return (str(hours) + 'ч ' if hours else '') + str(minutes) + 'м'

def session_family(session, directory):
    if not session:
        return None
    try:
        with contextlib.closing(sqlite3.connect(
                (directory / 'state_5.sqlite').as_uri() + '?mode=ro', uri=True, timeout=0.2)) as db:
            root = session
            seen = set()
            while root not in seen:
                seen.add(root)
                parent = db.execute('SELECT parent_thread_id FROM thread_spawn_edges WHERE child_thread_id=?', (root,)).fetchone()
                if not parent: break
                root = parent[0]
            else:
                return None
            if not db.execute('SELECT 1 FROM threads WHERE id=?', (root,)).fetchone(): return None
            if not re.fullmatch(r'[a-f0-9-]{36}', root): return None
            members = db.execute('''WITH RECURSIVE family(id) AS (
                SELECT ? UNION SELECT e.child_thread_id FROM thread_spawn_edges e JOIN family f ON e.parent_thread_id=f.id
            ) SELECT t.id, t.rollout_path, COALESCE(e.status, 'open') FROM family f
              JOIN threads t ON t.id=f.id LEFT JOIN thread_spawn_edges e ON e.child_thread_id=t.id''', (root,)).fetchall()
        return root, members
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return None

def session_work_time(session, environment, home, live_since=None, reset_task=False, now=None, family=None):
    """Union of recorded turn intervals, including descendants, without idle gaps."""
    now = time.time() if now is None else now
    directory = pathlib.Path(environment.get('CODEX_HOME') or home / '.codex')
    family = family if family is not None else session_family(session, directory)
    if family is None:
        return None
    root, members = family
    try:
        intervals, ongoing = [], []
        with sqlite3.connect((directory / 'thread_history_1.sqlite').as_uri() + '?mode=ro', uri=True, timeout=0.2) as history:
            for native, rollout, edge in members:
                turns = history.execute('SELECT status, started_at, completed_at, duration_ms FROM thread_turns WHERE thread_id=? ORDER BY started_at, rowid', (native,)).fetchall()
                for index, (state, start, complete, duration) in enumerate(turns):
                    if not isinstance(start, (int, float)) or start <= 0: continue
                    stop = start + max(0, duration) / 1000 if isinstance(duration, (int, float)) else complete
                    # Only a current turn from this live run can advance a clock.
                    # Old unfinished turns never grow through days of inactivity.
                    if (state == 'inProgress' and index == len(turns) - 1 and edge != 'closed'
                            and live_since is not None and start >= int(live_since)
                            and latest_agent_status(rollout, state, start) == 'inProgress'):
                        stop = now
                        ongoing.append(start)
                    if isinstance(stop, (int, float)) and stop >= start:
                        intervals.append((start, min(stop, now)))
        marker = home / '.local/share/codex-tools/timers' / (root + '.json')
        since = None
        if reset_task:
            marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            temporary = marker.with_name(marker.name + '.' + str(os.getpid()))
            try:
                temporary.write_text(json.dumps({'task_started_at': now}))
                temporary.chmod(0o600)
                os.replace(temporary, marker)
            finally:
                temporary.unlink(missing_ok=True)
        try:
            since = json.loads(marker.read_text()).get('task_started_at')
        except (OSError, ValueError, AttributeError):
            pass
        return {'session_id': root, 'total_seconds': merged_seconds(intervals), 'live': live_since is not None,
                'run_seconds': merged_seconds(intervals, live_since) if live_since is not None else None,
                'current_seconds': max(0, now - min(ongoing)) if ongoing else None,
                'task_seconds': merged_seconds(intervals, since) if isinstance(since, (int, float)) else None}
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return None

def work_time_label(value):
    if value is None: return 'Работа: история недоступна'
    parts = ['Работа: ' + work_duration(value['total_seconds'])]
    if value['task_seconds'] is not None: parts.append('задача: ' + work_duration(value['task_seconds']))
    if value['live']:
        parts.append('за запуск: ' + work_duration(value['run_seconds']))
        parts.append('ход: ' + work_duration(value['current_seconds']) if value['current_seconds'] is not None else 'ход: пауза')
    return ' · '.join(parts)

def compact_tokens(count):
    for threshold, suffix in ((1_000_000_000, 'B'), (1_000_000, 'M'), (1000, 'K')):
        if count >= threshold:
            return f'{count / threshold:.1f}'.rstrip('0').rstrip('.').replace('.', ',') + suffix
    return str(count)

def pace_label(pace):
    pace = pace or {}
    mode = pace.get('tier')
    state = pace.get('state')
    speed = pace.get('output_tokens_per_second')
    label = 'Прошлый ход' if state == 'completed' else 'Темп хода'
    if speed is not None:
        rate = f'{speed:.1f}'.replace('.', ',') + ' ток/с с инструментами'
    elif state == 'running':
        rate = 'замер…'
    else:
        rate = '—'
    return label + (f' ({mode})' if mode else '') + ': ' + rate

def generation_label(pace):
    sample = pace.get('generation_tokens_per_second')
    if sample is None:
        steps = pace.get('step_generation_tokens_per_second')
        if steps is not None:
            return f'≈ {steps:.1f} ток/с (шаги)'.replace('.', ',')
        sample = pace.get('last_generation_tokens_per_second')
        if sample is None:
            return '—'
        return f'≈ {sample:.1f} ток/с (пред.)'.replace('.', ',', 1)
    return f'≈ {sample:.1f} ток/с'.replace('.', ',')


def usage_label(value, compact=False, width=None):
    if value is None:
        return 'Токены: нет данных'
    if value.get('pending'):
        return 'Токены: читаю историю…'
    total = value['total_tokens']
    def format_count(count):
        return compact_tokens(count) if compact else f'{count:,}'.replace(',', ' ')

    tokens = format_count(total)
    if value['missing_rollouts']:
        tokens = '≥' + tokens
    groups = (('вход', 'input_tokens'), ('из кэша', 'cached_input_tokens'), ('выход', 'output_tokens'))
    details = (f'{label} {format_count(value[key])}' for label, key in groups)
    tokens += ' (' + ', '.join(details) + ')'
    speed = value.get('output_tokens_per_work_second')
    rate = f'{speed:.1f}'.replace('.', ',') + ' ток/с' if speed is not None else '—'
    usd = value['api_standard_usd']
    if usd is None:
        cost = 'API Std —'
    else:
        cost = 'API Std < $0.01' if 0 < usd < .01 else f'API Std ≈ ${usd:,.2f}'
    if usd is not None and (value['missing_rollouts'] or value['api_priced_tokens'] < total):
        cost += ' (часть)'
    pace = value.get('turn_pace') or {}
    estimate = generation_label(pace)
    speeds = f'Генерация {estimate} · {pace_label(pace)}'
    if compact:
        if pace.get('state') == 'idle':
            speeds = pace_label(pace)
        full = f'{speeds} · Токены: {tokens} · {cost}'
        if width is None or cell_width(full) + 2 <= width:
            return full
        if cell_width(speeds) + 2 > width:
            speed = pace.get('output_tokens_per_second')
            short = f'{speed:.1f}'.replace('.', ',') if speed is not None else '—'
            speeds = f'Текст {estimate} · Ход {short} ток/с'
        for part in ('Токены: ' + tokens.split(' ')[0], cost):
            if cell_width(speeds + ' · ' + part) + 2 <= width:
                speeds += ' · ' + part
        return speeds
    return f'{speeds} · Токены: {tokens} · темп сессии: {rate} · {cost}'

def agent_key(native):
    # A tmux user range is limited to 15 bytes. Resolve it against this family at click time.
    return 'a' + hashlib.blake2s(native.encode(), digest_size=7).hexdigest()


def panel_line(width, label, parts, right=()):
    """Bound and escape data before inserting trusted tmux styles."""
    width = max(8, min(width, 1000))
    bg = 234 if label else 235
    left = [(248, '  ' + (label.ljust(11) if label else ''))] + parts

    def draw(items, budget):
        output = ''
        used = 0
        for color, value, *target in items:
            text = clean(value)
            clipped = cell_width(text) > budget - used
            if clipped:
                while text and cell_width(text) + 1 > budget - used:
                    text = text[:-1]
                text += '…' if used < budget else ''
            weight = 'bold' if color in (215, 210) or (not label and color == 255) else 'nobold'
            output += f'#[bg=colour{bg},fg=colour{color},{weight}]'
            if target and not clipped:
                area = 'right' if target[0] is None else 'user|' + agent_key(target[0])
                output += f'#[range={area}]'
            output += text.replace('#', '##')
            if target and not clipped:
                output += '#[norange]'
            used += cell_width(text)
            if clipped:
                break
        return output, used

    tail, size = draw(right, max(0, width - (24 if label else 18)))
    body, used = draw(left, width - size - (4 if size else 2))
    gap = ' ' * max(0, width - used - size - 2)
    return body + gap + tail + '#[nobold]  '


def panel_header(width, info, options, overview):
    fields = options.get('fields', FIELDS)
    data = {key: info[key] for key in FIELDS if key in fields and info.get(key)}
    parts = [(255, data.get('project', ''))]
    if data.get('session_name'):
        parts.append((250, ('  /  ' if parts[0][1] else '') + data['session_name']))
    agents = []
    if isinstance(overview, list):
        agents = [(name, style) for name, style in overview if isinstance(style, AgentStyle)]
    right = []
    stand = data.get('environment')
    if stand:
        right.append((215 if stand == 'бой' else 117, stand.upper() + '  '))
    if data.get('address'):
        right.append((250, data['address'] + '   '))
    listener = data.get('listener')
    if listener == 'слушатель шины жив':
        right.append((151, '● Шина: ' + data.get('scope', 'активна').replace(' · ', ' / ')))
    elif listener:
        right.append((210, '● Шина отключена' if listener == 'слушателя шины нет' else listener))
    elif data.get('scope'):
        right.append((151, data['scope']))
    browser = data.get('browser')
    if browser and (not right or width >= 120):
        ok = browser == 'браузер: CLI проверен'
        right.append((151 if ok else 210, ('    ' if right else '') + ('✓ браузер' if ok else browser)))
    if len(agents) > 1:
        running = sum(style.running for _, style in agents[1:])
        unknown = sum(name.endswith(' — статус неизвестен') for name, _ in agents[1:])
        available = max(12, width - sum(cell_width(text) for _, text in right) - 6)
        count = f'Субагенты в работе: {running}' if available >= 100 else f'В работе: {running}'
        if unknown:
            count += f'   неизвестно: {unknown}'
        if sum(cell_width(text) for _, text in parts) + len(count) + 35 > available:
            parts = parts[:1]
        if cell_width(parts[0][1]) + len(count) + 19 > available:
            parts = []
        if available < len(count) + 2:
            count = f'● {running}'
        if parts:
            parts.append((250, '   '))
        parts.append((117 if running else 250, count + ' ▸', None))
        remaining = available - sum(cell_width(part[1]) for part in parts)
        for index, (label, style) in enumerate(agents):
            name, _, state = label.removeprefix('▶ ').rpartition(' — ')
            if not index:
                name = 'Основной'
            if style == 'selected':
                name = '▶ ' + name
            if style.running:
                name += ' ●'
            elif index:
                mark = {'закрыт': '×', 'готов': '✓', 'ошибка': '!', 'прерван': '■'}.get(state, '?')
                name += ' ' + mark
            color = 117 if style in ('selected', 'working') else 246 if style == 'closed' else 252
            space = 3 + cell_width(name)
            reserve = len(f'   +{len(agents) - index - 1}') if index + 1 < len(agents) else 0
            if space + reserve > remaining:
                parts.append((117, f'   +{len(agents) - index}', None))
                break
            parts.append((250, '   '))
            parts.append((color, name, style.native))
            remaining -= space
            if style.finished and available >= 100:
                stamp = datetime.datetime.fromtimestamp(style.finished)
                fmt = '%H:%M' if stamp.date() == datetime.date.today() else '%d.%m %H:%M'
                clock = ' ' + stamp.strftime(fmt)
                if len(clock) + reserve <= remaining:
                    parts.append((248, clock))
                    remaining -= len(clock)
    return panel_line(width, '', parts, right)


def panel_usage_line(width, usage, row):
    title = 'Скорость' if row == 0 else 'Токены'
    if not usage or usage.get('pending'):
        return panel_line(width, title, [(250, 'читаю историю…' if usage else 'нет данных')])
    if row == 0:
        pace = usage.get('turn_pace') or {}
        speed = pace.get('output_tokens_per_second')
        estimate = generation_label(pace)
        rate = f'{speed:.1f} ток/с'.replace('.', ',') if speed is not None else '—'
        parts = [
            (249, 'Генерация '),
            (117, estimate),
            (249, '    Ход с инструментами ' if width >= 95 else '   Ход '),
            (255, rate),
        ]
        return panel_line(width, title, parts, [(248, pace.get('tier') or '')] if width >= 76 else [])

    def short(count):
        if width < 90:
            return compact_tokens(count)
        for unit, name in [(10**9, 'млрд'), (10**6, 'млн'), (1000, 'тыс.')]:
            if count >= unit:
                number = f'{count / unit:.2f}'.rstrip('0').rstrip('.')
                return number.replace('.', ',') + ' ' + name
        return str(count)

    total = ('≥' if usage['missing_rollouts'] else '') + short(usage['total_tokens'])
    parts = [(255, total)]
    for name, key in [('вход', 'input_tokens'), ('кэш', 'cached_input_tokens'), ('выход', 'output_tokens')]:
        parts.extend([(248, '    ' + name + '  '), (253, short(usage[key]))])
    cost = usage['api_standard_usd']
    right = []
    if cost is not None and width >= 110:
        price = '< $0.01' if 0 < cost < .01 else f'≈ ${cost:,.2f}'
        partial = usage['missing_rollouts'] or usage['api_priced_tokens'] < usage['total_tokens']
        right.append((248, 'API Std ' + price + (' (часть)' if partial else '')))
    return panel_line(width, title, parts, right)


def panel_duration(seconds):
    if seconds is None:
        return 'пауза'
    if seconds < 60:
        return '< 1 мин'
    hours, minutes = divmod(int(seconds) // 60, 60)
    return (f'{hours} ч ' if hours else '') + f'{minutes} мин'


def panel_time(width, work):
    if not work:
        return panel_line(width, 'Время', [(250, 'история недоступна')])
    parts = [(255, panel_duration(work['total_seconds']))]
    if work['live']:
        parts.extend([
            (248, '    запуск  ' if width >= 70 else '  запуск '),
            (253, panel_duration(work['run_seconds'])),
            (248, '    ход  ' if width >= 70 else '  ход '),
            (253, panel_duration(work['current_seconds'])),
        ])
    if work['task_seconds'] is not None:
        parts.extend([(248, '    задача  '), (253, panel_duration(work['task_seconds']))])
    return panel_line(width, 'Время', parts)


def panel_limits(width, rates):
    parts = []
    now = time.time()
    for key in ('secondary', 'primary'):
        rate = rates.get(key)
        if not isinstance(rate, dict):
            continue
        minutes = rate.get('window_minutes')
        used = rate.get('used_percent')
        if not isinstance(minutes, int) or not isinstance(used, (int, float)):
            continue
        title = {10080: 'Неделя', 300: '5 ч'}.get(minutes, f'{minutes} мин')
        compact = width < 110
        gap = '   ' if compact else '        '
        parts.append((249, (gap if parts else '') + title + (' ' if compact else '  ')))
        reset = rate.get('resets_at')
        if isinstance(reset, (int, float)) and reset > 0 and reset <= now:
            parts.append((250, 'ожидает данных'))
            continue
        left = round(max(0, min(100, 100 - used)))
        parts.append((117 if left > 10 else 210, ('' if compact else 'осталось ') + f'{left}%'))
        if isinstance(reset, (int, float)) and math.isfinite(reset) and reset > now:
            days, remainder = divmod(math.ceil((reset - now) / 60), 1440)
            duration = f'{days} д {remainder // 60} ч' if days else panel_duration(remainder * 60)
            parts.append((250, ('  ' if compact else '    ') + 'сброс через ' + duration))
    return panel_line(width, 'Лимиты', parts or [(248, 'нет данных')])


def quota_metrics(text, rates, now):
    parts = [text] if text else []
    for key in ('primary', 'secondary'):
        rate = rates.get(key)
        if not isinstance(rate, dict):
            continue
        used, minutes = rate.get('used_percent'), rate.get('window_minutes')
        if not isinstance(used, (int, float)) or not isinstance(minutes, int) or minutes <= 0:
            continue
        label = {10080: 'неделя', 300: '5ч'}.get(minutes, f'{minutes}мин')
        value = f'осталось {round(max(0, min(100, 100 - used)))}%'
        reset = rate.get('resets_at')
        if isinstance(reset, (int, float)) and math.isfinite(reset) and reset > 0:
            left = reset - now
            if left <= 0:
                value = 'ожидает данных'
            else:
                fraction = left / (minutes * 60)
                icon = next(symbol for threshold, symbol in (
                    (.875, '●'), (.625, '◕'), (.375, '◑'), (.125, '◔'), (0, '○')
                ) if fraction > threshold)
                remaining = math.ceil(left / 60)
                days, remainder = divmod(remaining, 1440)
                if days:
                    hours = remainder // 60
                    duration = f'{days}д' + (f' {hours}ч' if hours else '')
                else:
                    duration = work_duration(remaining * 60)
                value += f' {icon} {duration}'
        parts.append(label + ': ' + value)
    return ' · '.join(parts)

def session_metrics(session, environment, home, run=None, *, limits_only=False):
    """Use only persisted token metadata; never infer current quota after a reset."""
    cache = None
    now = time.time()
    if run and re.fullmatch(r'[a-f0-9]{32}', run):
        cache = home / '.local/share/codex-tools/runs' / run / 'panel-metrics.json'
    text, rates = '', {}
    revision = None
    directory = pathlib.Path(environment.get('CODEX_HOME') or home / '.codex')
    connection = None
    try:
        connection = sqlite3.connect((directory / 'state_5.sqlite').as_uri() + '?mode=ro', uri=True, timeout=0.2)
        columns = {item[1] for item in connection.execute('PRAGMA table_info(threads)')}
        model_column = 'model' if 'model' in columns else 'NULL'
        effort_column = 'reasoning_effort' if 'reasoning_effort' in columns else 'NULL'
        row = connection.execute('SELECT rollout_path, ' + model_column + ', ' + effort_column + ' FROM threads WHERE id = ?', (session,)).fetchone()
        if row:
            with pathlib.Path(row[0]).open('rb') as stream:
                stat = os.fstat(stream.fileno())
                revision = [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, row[1], row[2]]
                if cache is not None:
                    try:
                        saved = json.loads(cache.read_text())
                        if saved.get('format') == 5 and saved.get('session') == session and saved.get('revision') == revision:
                            if limits_only:
                                return saved.get('rates', {})
                            return quota_metrics(saved.get('text', ''), saved.get('rates', {}), now)
                    except (OSError, ValueError, TypeError, AttributeError):
                        pass
                stream.seek(0, 2)
                start = max(0, stream.tell() - 1_500_000)
                stream.seek(start)
                if start: stream.readline()
                lines = stream.readlines()
            info = rates = None
            for raw in reversed(lines):
                if b'"token_count"' not in raw[:256]:
                    continue
                try: event = json.loads(raw)
                except ValueError: continue
                if not isinstance(event, dict): continue
                payload = event.get('payload')
                if event.get('type') != 'event_msg' or not isinstance(payload, dict) or payload.get('type') != 'token_count':
                    continue
                if info is None and isinstance(payload.get('info'), dict): info = payload['info']
                if rates is None and isinstance(payload.get('rate_limits'), dict): rates = payload['rate_limits']
                if info is not None and rates is not None: break
            info, rates = info or {}, rates or {}
            usage = (info.get('last_token_usage') or {}).get('total_tokens')
            window = info.get('model_context_window')
            model = clean(row[1]) if isinstance(row[1], str) else ''
            effort = clean(row[2]) if isinstance(row[2], str) else ''
            parts = [' '.join(value for value in (model, effort) if value)] if model or effort else []
            if isinstance(usage, (int, float)) and isinstance(window, (int, float)) and window > 0:
                parts.append('контекст: ' + str(round(usage / 1000)) + 'K / ' + str(round(window / 1000)) + 'K')
            rates = {key: rates[key] for key in ('primary', 'secondary') if key in rates}
            text = ' · '.join(parts) if parts else ''
    except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error):
        pass
    finally:
        if connection is not None: connection.close()
    if cache is not None and revision is not None:
        temporary = cache.with_name(cache.name + '.' + str(os.getpid()))
        try:
            temporary.write_text(json.dumps({
                'format': 5, 'session': session, 'revision': revision, 'text': text, 'rates': rates,
            }, ensure_ascii=False))
            temporary.chmod(0o600)
            os.replace(temporary, cache)
        except OSError:
            temporary.unlink(missing_ok=True)
    return rates if limits_only else quota_metrics(text, rates, now)

def agent_rows(overview, width, tmux=False, max_rows=4):
    """Wrap whole entries where possible; keep trusted styles apart from names."""
    width = max(16, min(width, 1000))
    capacity = width - cell_width(' АГЕНТЫ │ ')
    entries = overview if isinstance(overview, list) else [(overview, False)]
    rows = [[]]
    used = 0
    for text, working in entries:
        text = clean(text)
        if not text:
            continue
        if used and used + 3 + cell_width(text) > capacity:
            rows.append([]); used = 0
        if used:
            rows[-1].append((' · ', False)); used += 3
        for char in text:
            size = cell_width(char)
            if used + size > capacity:
                rows.append([]); used = 0
            rows[-1].append((char, working)); used += size
    if len(rows) > max_rows:
        rows = rows[:max_rows]
        while rows[-1] and sum(cell_width(text) for text, _ in rows[-1]) + cell_width(' · …') > capacity:
            rows[-1].pop()
        rows[-1].append((' · …', False))
    rendered = []
    for index, row in enumerate(rows):
        prefix = ' АГЕНТЫ │ ' if index == 0 else '        │ '
        if not tmux:
            rendered.append(prefix + ''.join(text for text, _ in row))
            continue
        result = '#[bg=colour236,fg=colour250,bold]' + prefix
        previous = None
        for text, working in row:
            if working != previous:
                result += ('#[bg=colour238,fg=colour229,bold]' if working == 'selected' else
                           '#[bg=colour236,fg=colour255,bold]' if working == 'main' else
                           '#[bg=colour236,fg=colour244,nobold]' if working == 'closed' else
                           '#[bg=colour236,fg=colour117,bold]' if working else '#[bg=colour236,fg=colour255,nobold]')
                previous = working
            result += text.replace('#', '##')
        result += '#[norange,bg=colour236,fg=colour255,nobold]'
        rendered.append(result)
    return rendered

def agent_panel_rows(overview, width, tmux=False, metrics="", timing="", usage=""):
    """One compact agent row, padding around the group, and a shared info row."""
    width = max(16, min(width, 1000))
    def clip(text, limit):
        result = ''
        for char in clean(text):
            if cell_width(result + char) > limit: break
            result += char
        return result
    symbols = {'работает': '●', 'готов': '✓', 'закрыт': '×',
               'ошибка': '!', 'прерван': '■', 'статус неизвестен': '?'}
    entries = overview if isinstance(overview, list) else [(overview, False)]
    items = []
    selected = ''
    for text, style in entries:
        text = clean(text)
        if isinstance(overview, list) and not isinstance(style, AgentStyle) and style not in ('main', 'selected', 'working', 'closed', ''):
            continue
        if style == 'selected': selected = text.removeprefix('▶ ').split(' — ')[0]
        name, separator, state = text.rpartition(' — ')
        if separator and state in symbols: text = name + ' ' + symbols[state]
        if text: items.append((text, style))
    capacity = width - 4
    shown = []
    used = 0
    for index, (text, style) in enumerate(items):
        gap = 3 if shown else 0
        reserve = 4 if index < len(items) - 1 else 0
        if shown and used + gap + cell_width(text) + reserve > capacity: break
        text = clip(text, capacity - used - gap - reserve)
        if shown: shown.append((' · ', False)); used += gap
        shown.append((text, style)); used += cell_width(text)
    # Entries with an unknown state may have an empty style; count actual entries separately.
    displayed = sum(text != ' · ' for text, _ in shown)
    if displayed < len(items): shown.append((' · …', False)); used += 4
    def styled(text, style):
        if not tmux: return text
        colors = ('bg=colour238,fg=colour229,bold' if style == 'selected' else
                  'bg=colour237,fg=colour255,bold' if style == 'main' else
                  'bg=colour237,fg=colour117,bold' if style == 'working' else
                  'bg=colour237,fg=colour245,nobold' if style == 'closed' else
                  'bg=colour237,fg=colour250,nobold' if style is not False else
                  'bg=colour236,fg=colour250,nobold')
        return '#[' + colors + ']' + text.replace('#', '##')
    blank = styled(' ' * width, False)
    summary = styled(clip('  ' + usage, width), False) if usage else blank
    line = styled('  ', False) + ''.join(styled(text, style) for text, style in shown)
    line += styled(' ' * max(2, width - 2 - used), False)
    data = clean(metrics)
    for old, new in [('Выбранный · ', ''), ('Основной · ', ''), ('посл. данные · ', ''),
                     ('снимок · ', ''), (' / ', '/')]:
        data = data.replace(old, new)
    who = ('Сейчас: ' + ('основной' if selected.startswith('Основной:') else clip(selected, 20))) if selected else 'Выбор: Codex'
    if not selected and data: who = ''
    details = ' ' + ' · '.join(part for part in (who, data) if part)
    controls = ' /subagents '
    full_controls = ' /subagents · ⌥←/→ '
    if width >= 100 and cell_width(details + full_controls) <= width:
        controls = full_controls
    elif data and cell_width(details + controls) > width:
        controls = ''
    available = max(0, width - cell_width(controls))
    info = clip(details, available)
    info += ' ' * max(0, available - cell_width(info)) + clip(controls, width - cell_width(info))
    if tmux: info = '#[bg=colour234,fg=colour248,nobold]' + info.replace('#', '##')
    clock = clip('  ' + timing, width) if timing else ''
    if tmux and clock: clock = '#[bg=colour236,fg=colour229,bold]' + clock.replace('#', '##') + '#[nobold]'
    return [summary, line, clock or blank, info]

def footer_thread_id(text):
    # Native footer may put thread-id last and truncate it to the available width.
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for index, line in enumerate(reversed(lines[-3:])):
        line = line.removeprefix('· ')
        match = re.fullmatch(r'([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?:\s+·.*)?', line)
        if match and (index == 0 or ' · ' in line):
            return match[1]
        if not any(marker in line for marker in ('Context ', 'weekly ', 'window', ' · ')) or line.startswith(('›', '•')):
            continue
        match = re.search(r'(?:^| · )([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?= · |$)', line)
        if match:
            return match[1]
        match = re.search(r'(?:^| · )([0-9a-f]{8}-[0-9a-f-]{9,26})…$', line)
        if match and len(match[1].replace('-', '')) >= 16:
            return match[1] + '…'
    return None

def resolve_visible_agent(selected, family):
    if not isinstance(selected, str):
        return None
    if selected.endswith('…'):
        matches = [native for native in set(family) if native.startswith(selected[:-1])]
        return matches[0] if len(matches) == 1 else None
    return selected if selected in family else None

def visible_agent(run, home):
    if not re.fullmatch(r'[a-f0-9]{32}', run):
        return None
    executable = home / '.local/share/codex-tools/tmux/bin/tmux'
    tmux = str(executable) if executable.is_file() else shutil.which('tmux')
    if not tmux:
        return None
    prefix = [tmux, '-L', 'codex-tools-' + run, '-f', '/dev/null']
    try:
        size = subprocess.run(
            [
                *prefix,
                'list-panes',
                '-t',
                'codex',
                '-f',
                '#{!=:#{pane_modal_flag},1}',
                '-F',
                '#{pane_id} #{pane_height} #{cursor_y}',
            ],
            capture_output=True,
            text=True,
            timeout=1,
        )
        fields = size.stdout.strip().split()
        if (
            size.returncode or len(fields) != 3
            or not re.fullmatch(r'%[0-9]+', fields[0])
            or not all(field.isdigit() for field in fields[1:])
        ):
            return None
        height, cursor = map(int, fields[1:])
        captured = subprocess.run(
            [
                *prefix,
                'capture-pane',
                '-p',
                '-t',
                fields[0],
                '-S',
                str(max(0, min(cursor, height - 8))),
                '-E',
                str(height - 1),
            ],
            capture_output=True,
            text=True,
            timeout=1,
        )
        return footer_thread_id(captured.stdout) if captured.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None

def update_agent_height(run, row_count, home):
    if not re.fullmatch(r'[a-f0-9]{32}', run):
        return
    installed = home / '.local/share/codex-tools/tmux/bin/tmux'
    tmux = str(installed) if installed.is_file() else shutil.which('tmux')
    if not tmux:
        return
    prefix = [tmux, '-L', 'codex-tools-' + run, '-f', '/dev/null']
    desired = str(1 + max(1, min(4, row_count)))
    try:
        current = subprocess.run([*prefix, 'show-options', '-gv', 'status'], capture_output=True, text=True, timeout=1)
        if current.returncode == 0 and current.stdout.strip() != desired:
            subprocess.run([*prefix, 'set-option', '-g', 'status', desired],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1)
    except (OSError, subprocess.TimeoutExpired):
        pass

def collect(cwd, session, environment, home):
    root = project_root(cwd)
    result = {'project': root.name}
    name = session_name(session, environment, home)
    if name:
        result['session_name'] = name
    configuration = root / 'devops/project.conf'
    if configuration.is_file() and (root / 'devops/support/listeners.sh').is_file():
        values = dict(re.findall(r'^([A-Z_]+)="([^"\n]*)"\s*$', read(configuration), re.MULTILINE))
        result['project'] = values.get('PROJECT_NAME', root.name)
        url = environment.get('EMPIRIKA_BASE_URL') or 'https://' + values.get('PROD_DOMAIN', '')
        address = urllib.parse.urlsplit(url)
        host = address.hostname or ''
        stand = 'prod' if host == values.get('PROD_DOMAIN') else 'dev' if host == values.get('DEV_DOMAIN') else 'local'
        result['environment'] = {'prod': 'бой', 'dev': 'тестовый', 'local': 'локальный'}[stand]
        result['address'] = host + ((':' + str(address.port)) if address.port else '')
        result['listener'] = 'сессия не определена' if not session else 'слушателя шины нет'
        directory = pathlib.Path(environment.get('EMPIRIKA_LISTENERS_DIR') or home / '.cache/empirika/listeners')
        if session:
            for path in sorted(directory.glob('*.stand')):
                if not path.stem.isdigit() or not alive(int(path.stem)) or read(path) != stand:
                    continue
                theirs = read(path.with_suffix('.session'))
                if theirs != re.sub(r'[^A-Za-z0-9_-]', '_', session):
                    continue
                result['listener'] = 'слушатель шины жив'
                result['scope'] = ' · '.join(part for part in read(path.with_suffix('.filter')).splitlines() if part) or 'все проекты'
                break
    guard = home / '.local/share/codex-browser-guard/state/status.json'
    if guard.exists():
        try:
            health = json.loads(guard.read_text())
            result['browser'] = ('браузер: CLI проверен' if health.get('healthy') else
                                 'проверка браузера: требует обновления' if 'Unsupported cua_repl launcher' in str(health.get('error', '')) else
                                 'браузер: нужна проверка подключения')
        except (ValueError, OSError):
            result['browser'] = 'браузер: статус неизвестен'
    return result

def render(value, settings, tmux=False):
    fields = settings.get('fields', FIELDS)
    if not isinstance(fields, list) or any(field not in FIELDS for field in fields):
        raise ValueError('fields must be a list of known field names')
    text = clean(settings.get('separator', ' · ')).join(clean(value[field]) for field in fields if value.get(field))
    return text.replace('#', '##') if tmux else text

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--cwd', default=os.getcwd())
    parser.add_argument('--session', default=os.environ.get('CODEX_THREAD_ID', ''))
    parser.add_argument('--run')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--tmux', action='store_true')
    parser.add_argument('--grouped', action='store_true')
    parser.add_argument('--agents', action='store_true')
    parser.add_argument('--agent-row', type=int)
    parser.add_argument('--width', type=int, default=120)
    parser.add_argument('--work-time', action='store_true')
    parser.add_argument('--reset-task', action='store_true')
    parser.add_argument('--usage', action='store_true', help='токены, средний темп и оценка стоимости сессии')
    args = parser.parse_args()
    home = pathlib.Path.home()
    environment = dict(os.environ)
    live_since = None
    panel_usage = args.agents and (args.agent_row == 0 or (args.grouped and args.agent_row == 1))
    if args.run:
        args.session = ''
        if not re.fullmatch(r'[a-f0-9]{32}', args.run):
            raise ValueError('Invalid run identifier')
        state = home / '.local/share/codex-tools/runs' / args.run
        launch = json.loads((state / 'launch.json').read_text())
        live_since = (state / 'launch.json').stat().st_mtime
        if (
            args.work_time
            or args.usage
            or (panel_usage and args.agent_row == 0)
            or (args.agents and args.agent_row == 2)
        ):
            installed_tmux = home / '.local/share/codex-tools/tmux/bin/tmux'
            tmux = str(installed_tmux) if installed_tmux.is_file() else shutil.which('tmux')
            try:
                check = subprocess.run(
                    [
                        tmux,
                        '-L',
                        'codex-tools-' + args.run,
                        'list-panes',
                        '-t',
                        'codex',
                        '-f',
                        '#{!=:#{pane_modal_flag},1}',
                        '-F',
                        '#{pane_dead}',
                    ],
                    capture_output=True,
                    text=True,
                    timeout=1,
                ) if tmux else None
                if (state / 'exit-code').exists() or check is None or check.returncode or check.stdout.strip() != '0':
                    live_since = None
            except (OSError, subprocess.TimeoutExpired):
                live_since = None
        environment.update(launch['environment'])
        args.cwd = launch['cwd']
        if (state / 'session.json').exists():
            session = json.loads((state / 'session.json').read_text())
            args.session = session['session_id']
            args.cwd = session.get('cwd') or args.cwd
    settings = home / '.config/codex-tools/status.json'
    options = json.loads(settings.read_text()) if settings.exists() else {}
    if args.work_time:
        value = session_work_time(args.session, environment, home, live_since, args.reset_task)
        if value is None:
            raise ValueError('История времени недоступна; укажите --session UUID или --run RUN_ID')
        print(json.dumps(value, ensure_ascii=False) if args.json else work_time_label(value))
        return
    if args.reset_task:
        raise ValueError('--reset-task requires --work-time')
    if args.grouped and not panel_usage:
        if args.agent_row == 2:
            work = session_work_time(args.session, environment, home, live_since)
            print(panel_time(args.width, work))
            return
        selected = visible_agent(args.run, home) if args.run else None
        overview = agent_overview(args.session, environment, home, structured=True, selected=selected)
        if args.agent_row == 3:
            native = args.session
            if isinstance(overview, list):
                for _, style in overview:
                    if isinstance(style, AgentStyle) and style == 'selected':
                        native = style.native
                        break
            rates = session_metrics(native, environment, home, args.run, limits_only=True)
            print(panel_limits(args.width, rates or {}))
        else:
            info = collect(args.cwd, args.session, environment, home)
            print(panel_header(args.width, info, options, overview))
        return
    if args.usage or panel_usage:
        from session_usage import session_token_usage

        directory = pathlib.Path(environment.get('CODEX_HOME') or home / '.codex')
        family = session_family(args.session, directory)
        budget = None if args.usage else 0.9
        value = None
        if family:
            members = [native for native, _, _ in family[1]]
            selected = resolve_visible_agent(visible_agent(args.run, home), members) if args.run and panel_usage else None
            pace_thread = selected or resolve_visible_agent(args.session, members) or family[0]
            value = session_token_usage(
                family[1], directory, home, budget=budget, pace_thread=pace_thread, live_since=live_since,
            )
        if args.grouped:
            print(panel_usage_line(args.width, value, args.agent_row))
            return
        if args.usage and value is not None and not value.get('pending'):
            work = session_work_time(args.session, environment, home, live_since, family=family)
            seconds = work['total_seconds'] if work else 0
            speed = value['output_tokens'] / seconds if seconds > 0 and not value['missing_rollouts'] else None
            value.update(
                session_id=family[0], work_seconds=seconds if work else None,
                output_tokens_per_work_second=speed,
            )
        if args.usage:
            print(json.dumps(value, ensure_ascii=False) if args.json else usage_label(value))
        else:
            label = usage_label(value, compact=True, width=args.width) if args.session else ''
            rows = agent_panel_rows('', args.width, args.tmux, usage=label)
            if args.tmux and args.run:
                update_agent_height(args.run, len(rows), home)
            print(rows[0])
        return
    if args.agents:
        if args.agent_row is not None:
            selected = visible_agent(args.run, home) if args.run else None
            overview = agent_overview(args.session, environment, home, structured=True, selected=selected)
            chosen = next((style.native for _, style in overview if isinstance(style, AgentStyle) and style == 'selected'), None) if isinstance(overview, list) else None
            root = next((style.native for _, style in overview if isinstance(style, AgentStyle) and style in ('main', 'selected')), args.session) if isinstance(overview, list) else args.session
            metrics = session_metrics(chosen or root, environment, home, args.run)
            label = ' Выбранный' if chosen else ' Основной'
            timing = work_time_label(session_work_time(args.session, environment, home, live_since)) if args.agent_row == 2 else ''
            rows = agent_panel_rows(overview, args.width, args.tmux, label + ' · ' + metrics if metrics else '', timing)
            print(rows[args.agent_row] if 0 <= args.agent_row < len(rows) else '#[bg=colour236]' if args.tmux else '')
        else:
            text = clean(agent_overview(args.session, environment, home))
            print(text.replace('#', '##') if args.tmux else text)
        return
    value = collect(args.cwd, args.session, environment, home)
    print(json.dumps(value, ensure_ascii=False) if args.json else render(value, options, args.tmux))

if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError) as error:
        print('codex-tools status: ' + clean(error), file=sys.stderr)
        sys.exit(1)
