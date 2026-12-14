"""Summarize local Codex token metadata without sending any requests."""

import hashlib
import json
import os
import re
import tempfile
import time
from datetime import datetime


TOKEN_FIELDS = ('input_tokens', 'cached_input_tokens', 'cache_write_input_tokens', 'output_tokens')
# USD per million tokens, Standard with a 30-minute cache write, checked 2026-11-18.
# https://developers.openai.com/api/docs/pricing
# https://developers.openai.com/api/docs/models/gpt-6-sol
STANDARD_RATES = {
    'gpt-6.2-astra': (8, .40, 10, 40),
    'gpt-6.2-sol': (2, .10, 2.50, 10),
    'gpt-6.1-sol': (2, .10, 2.50, 10),
    'gpt-6.1-terra': (1, .05, 1.25, 5),
    'gpt-6-astra': (10, 1, 12.50, 50),
    'gpt-6-sol': (2, .20, 2.50, 10),
    'gpt-6-luna': (.10, .01, .125, .50),
}
CACHE_VERSION = 7
MAX_LINE_BYTES = 1024 * 1024
METADATA = re.compile(
    rb'"(?:item_completed|[a-z_]+_call|session_meta|turn_context|token_count|'
    rb'token_usage_record|thread_settings_applied|'
    rb'task_started|task_complete|turn_aborted|task_failed)"'
)
ZERO = (0, 0, 0, 0)
TIERS = {'default': 'Standard', 'priority': 'Fast', 'ultrafast': 'Ultrafast'}


def read_counts(value):
    if not isinstance(value, dict) or not {'input_tokens', 'output_tokens'} <= value.keys():
        return None
    counts = tuple(value.get(field, 0) for field in TOKEN_FIELDS)
    return counts if all(type(count) is int and count >= 0 for count in counts) else None


def add_counts(left, right):
    return [a + b for a, b in zip(left, right)]


def event_time(event):
    try:
        return datetime.fromisoformat(event['timestamp'].replace('Z', '+00:00')).timestamp()
    except (KeyError, ValueError, TypeError, AttributeError):
        return None


def record_pace_boundary(state, event, payload):
    kind = payload.get('type')
    turn = state['turn']
    if kind == 'thread_settings_applied':
        settings = payload.get('thread_settings')
        tier = settings.get('service_tier') if isinstance(settings, dict) else None
        if isinstance(tier, str) and tier != state['tier']:
            state['tier'] = tier
            state.pop('last_generation', None)
            if turn and turn['completed_at'] is None:
                # A request already in flight can finish after a tier switch.
                # Its first new count establishes a baseline for this tier.
                turn.update(
                    since=None,
                    output_tokens=0,
                    sample_at=None,
                    mixed=True,
                    generation=None,
                    steps=[],
                )
            else:
                state['turn'] = None
    elif kind == 'task_started':
        at = event_time(event)
        turn_id = payload.get('turn_id')
        state['turn'] = (
            {
                'id': turn_id,
                'started_at': at,
                'since': at,
                'output_tokens': 0,
                'mixed': False,
                'text_interval': None,
                'step_start': None,
                'call_end': None,
                'steps': [],
                'generation': None,
                'completed_at': None,
                'sample_at': None,
                'recorded_output': None,
                'baseline': 0,
            }
            if at is not None and isinstance(turn_id, str) else None
        )
    elif turn and turn['id'] == payload.get('turn_id'):
        if kind == 'item_completed' and turn['completed_at'] is None:
            item = payload.get('item')
            if not isinstance(item, dict) or item.get('type') not in ('AgentMessage', 'Reasoning'):
                return
            start = payload.get('started_at_ms')
            end = payload.get('completed_at_ms')
            if (
                type(start) is not int
                or type(end) is not int
                or start < turn['started_at'] * 1000 - 1
                or end < start
                or turn['call_end'] is not None
                or turn['text_interval'] is not None
            ):
                turn['mixed'] = True
            elif item['type'] == 'Reasoning':
                # For a tool-only response the end of reasoning approximates the
                # start of argument generation. Do not include reasoning time.
                turn['step_start'] = end
            elif item.get('phase') in ('commentary', 'final_answer'):
                turn['text_interval'] = [start, end, item['phase']]
            else:
                turn['mixed'] = True
        elif kind == 'task_complete':
            turn['completed_at'] = event_time(event)
            if turn['completed_at'] and turn['generation'] is not None:
                fork = state['forked_at']
                if not isinstance(fork, str) or event['timestamp'] >= fork:
                    state['last_generation'] = turn['generation']
            if turn['completed_at'] is None:
                state['turn'] = None
        elif kind in ('turn_aborted', 'task_failed'):
            state['turn'] = None


def sample_generation(turn, payload, at):
    usage = payload.get('usage')
    interval = turn['text_interval']
    start = turn['step_start']
    call_end = turn['call_end']
    mixed = turn['mixed']
    turn.update(text_interval=None, step_start=None, call_end=None, mixed=False)
    if mixed or not isinstance(usage, dict):
        return
    final = False
    if interval:
        start, end, phase = interval
        final = phase == 'final_answer'
        if call_end is not None and (final or call_end < end):
            return
    elif start is None or call_end is None:
        return
    if call_end is not None:
        end = call_end

    duration = end - start
    output = usage.get('output_tokens')
    reasoning = usage.get('reasoning_output_tokens')
    if (
        type(output) is not int
        or type(reasoning) is not int
        or not 0 <= reasoning < output
        or duration < 1000
        or end > at * 1000 + 1
        or (turn['sample_at'] is not None and start < turn['sample_at'] * 1000 - 1)
    ):
        return
    visible = output - reasoning
    if final:
        if visible >= 100:
            turn['generation'] = visible * 1000 / duration
    else:
        # Keep a bounded, duration-weighted window, never the tool execution time.
        turn['steps'] = (turn['steps'] + [[visible, duration]])[-5:]


def step_speed(turn):
    tokens = sum(count for count, _ in turn['steps'])
    if tokens < 100:
        return None
    return tokens * 1000 / sum(duration for _, duration in turn['steps'])


def record_usage(state, raw):
    if not METADATA.search(raw[:256]):
        return
    try:
        event = json.loads(raw)
    except ValueError:
        return
    if not isinstance(event, dict) or not isinstance(event.get('payload'), dict):
        return
    payload = event['payload']
    if event.get('type') == 'session_meta':
        state['openai'] = payload.get('model_provider') == 'openai'
        state.pop('last_generation', None)
        if payload.get('forked_from_id'):
            state['forked_at'] = payload.get('timestamp') or event.get('timestamp')
        return
    if event.get('type') == 'turn_context':
        model = payload.get('model')
        model = model if isinstance(model, str) and len(model) <= 128 else ''
        if model != state['model']:
            state.pop('last_generation', None)
            if state['turn']:
                state['turn'].update(steps=[], generation=None, text_interval=None, step_start=None, call_end=None)
        state['model'] = model
        return
    if event.get('type') == 'response_item':
        turn = state['turn']
        kind = payload.get('type')
        if turn and turn['completed_at'] is None and str(kind).endswith('_call'):
            at = event_time(event)
            if at is None:
                turn['mixed'] = True
            else:
                turn['call_end'] = round(at * 1000)
        return
    if event.get('type') == 'token_usage_record':
        turn = state['turn']
        if turn and turn['completed_at'] is None and turn['id'] == payload.get('turn_id'):
            usage = read_counts(payload.get('turn_token_usage'))
            at = event_time(event)
            if usage is not None and at is not None:
                output = usage[3]
                previous = turn['recorded_output']
                if previous is None or output > previous:
                    sample_generation(turn, payload, at)
                    turn['recorded_output'] = output
                    if turn['since'] is None or (previous is None and turn['since'] != turn['started_at']):
                        turn.update(since=at, baseline=output)
                    turn.update(output_tokens=output - turn['baseline'], sample_at=at)
        return
    if event.get('type') != 'event_msg':
        return
    if payload.get('type') != 'token_count':
        record_pace_boundary(state, event, payload)
        return
    info = payload.get('info')
    if not isinstance(info, dict):
        return
    total = read_counts(info.get('total_token_usage'))
    if total is None:
        return

    previous = state['previous']
    state['previous'] = total
    timestamp = event.get('timestamp')
    forked_at = state['forked_at']
    if isinstance(forked_at, str) and isinstance(timestamp, str) and timestamp < forked_at:
        return
    last = read_counts(info.get('last_token_usage'))
    delta = tuple(a - b for a, b in zip(total, previous or ZERO))
    if any(count < 0 for count in delta) or (forked_at and previous is None):
        # A fork can start with its parent's cumulative counters. The last
        # request is local to the fork, whereas the inherited baseline is not.
        delta = last if last is not None else (ZERO if forked_at and previous is None else total)
    if not any(delta):
        return
    state['counts'] = add_counts(state['counts'], delta)
    turn = state['turn']
    # Older Codex releases only persist token_count, after delivering tool outputs.
    if turn and turn['completed_at'] is None and turn['recorded_output'] is None and last == delta:
        at = event_time(event)
        if at is not None and delta[3]:
            if turn['since'] is None:
                turn['since'] = at
            else:
                turn['output_tokens'] += delta[3]
                turn['sample_at'] = at
    if state['openai'] and last == delta and delta[1] + delta[2] <= delta[0]:
        length = 'long' if delta[0] > 272_000 else 'short'
        bucket = state['model'] + ':' + length
        state['priced'][bucket] = add_counts(state['priced'].get(bucket, ZERO), delta)


def read_checkpoint(cache):
    try:
        if cache.stat().st_size <= 2_000_000:
            state = json.loads(cache.read_text())
            if (isinstance(state, dict) and state.get('version') == CACHE_VERSION
                    and type(state.get('offset')) is int and type(state.get('size')) is int
                    and isinstance(state.get('counts'), list) and len(state['counts']) == 4
                    and isinstance(state.get('priced'), dict)):
                return state
    except (OSError, ValueError):
        pass
    return {}


def save_checkpoint(cache, state):
    temporary = None
    try:
        cache.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(mode='w', dir=cache.parent, delete=False) as output:
            temporary = output.name
            json.dump(state, output, separators=(',', ':'))
        os.replace(temporary, cache)
    except OSError:
        pass
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def checkpoint_digest(source, offset):
    length = min(128, offset)
    source.seek(offset - length)
    return hashlib.blake2s(source.read(length)).hexdigest()


def scan_rollout(path, cache, deadline):
    """Scan complete lines once. Leave an in-flight line for the next refresh."""
    state = read_checkpoint(cache)
    with path.open('rb') as source:
        stat = os.fstat(source.fileno())
        identity = [stat.st_dev, stat.st_ino]
        offset = state.get('offset', 0)
        if (
            state.get('identity') != identity
            or not 0 <= offset <= stat.st_size
            or (stat.st_size <= state.get('size', 0) and state.get('mtime') != stat.st_mtime_ns)
            or (offset and state.get('digest') != checkpoint_digest(source, offset))
        ):
            state = {
                'version': CACHE_VERSION, 'identity': identity, 'offset': 0,
                'previous': None, 'counts': ZERO, 'priced': {}, 'openai': False,
                'model': '', 'forked_at': None, 'skip_line': False, 'tier': None, 'turn': None,
            }
        start = offset = state['offset']
        source.seek(offset)
        pending = False
        while offset < stat.st_size:
            if deadline is not None and time.monotonic() >= deadline:
                pending = True
                break
            raw = source.readline(min(MAX_LINE_BYTES, stat.st_size - offset))
            if raw.endswith(b'\n'):
                if not state['skip_line']:
                    record_usage(state, raw)
                state['skip_line'] = False
            elif len(raw) == MAX_LINE_BYTES:
                # Some tool records contain embedded images or large outputs.
                state['skip_line'] = True
            else:
                break
            offset += len(raw)
        if offset != start:
            state.update(offset=offset, size=stat.st_size, mtime=stat.st_mtime_ns,
                         digest=checkpoint_digest(source, offset))
            save_checkpoint(cache, state)
    return state, pending


def estimate_usd(bucket, counts):
    model, length = bucket.rsplit(':', 1)
    rates = STANDARD_RATES.get(model)
    if rates is None:
        return None
    if length == 'long':
        rates = (rates[0] * 2, rates[1] * 2, rates[2] * 2, rates[3] * 1.5)
    input_tokens, cached, written, output_tokens = counts
    billable = (input_tokens - cached - written, cached, written, output_tokens)
    return sum(count * rate for count, rate in zip(billable, rates)) / 1_000_000


def turn_pace(data, live_since):
    tier = TIERS.get(data['tier'])
    turn = data['turn']
    if turn is None or (
        turn['completed_at'] is None
        and (live_since is None or turn['started_at'] < live_since)
    ):
        return {
            'tier': tier,
            'state': 'idle',
            'output_tokens_per_second': None,
            'generation_tokens_per_second': None,
        }
    end = turn['completed_at']
    seconds = turn['sample_at'] - turn['since'] if turn['sample_at'] is not None else 0
    speed = turn['output_tokens'] / seconds if seconds > 0 and turn['output_tokens'] else None
    pace = {
        'tier': tier,
        'state': 'completed' if end is not None else 'running',
        'output_tokens_per_second': speed,
        'generation_tokens_per_second': turn['generation'],
    }
    if turn['generation'] is None:
        steps = step_speed(turn)
        if steps is not None:
            pace['step_generation_tokens_per_second'] = steps
        elif data.get('last_generation') is not None:
            pace['last_generation_tokens_per_second'] = data['last_generation']
    return pace


def session_token_usage(members, directory, home, budget=None, *, pace_thread=None, live_since=None):
    """Aggregate the main thread and descendants, each rollout counted once."""
    scope = hashlib.sha256(os.fsencode(directory.resolve())).hexdigest()[:24]
    cache_dir = home / '.cache/codex-tools/session-usage' / scope
    deadline = time.monotonic() + budget if budget is not None else None
    counts = ZERO
    usd = 0.0
    priced_tokens = 0
    missing_rollouts = 0
    pace = None
    for native, rollout, edge in members:
        if not isinstance(rollout, str) or not rollout or not re.fullmatch(r'[a-f0-9-]{36}', native):
            missing_rollouts += 1
            continue
        try:
            data, pending = scan_rollout(directory / rollout, cache_dir / (native + '.json'), deadline)
        except OSError:
            missing_rollouts += 1
            continue
        if pending:
            return {'pending': True}
        counts = add_counts(counts, data['counts'])
        if native == pace_thread:
            pace = turn_pace(data, live_since if edge != 'closed' else None)
        for bucket, tokens in data['priced'].items():
            cost = estimate_usd(bucket, tokens)
            if cost is not None:
                usd += cost
                priced_tokens += tokens[0] + tokens[3]
    if missing_rollouts == len(members):
        return None
    total = counts[0] + counts[3]
    return {
        **dict(zip(TOKEN_FIELDS, counts)),
        'total_tokens': total,
        'api_standard_usd': round(usd, 8) if priced_tokens else None,
        'api_priced_tokens': priced_tokens,
        'missing_rollouts': missing_rollouts,
        'turn_pace': pace,
    }
