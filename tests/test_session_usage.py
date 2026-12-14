import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone


SCRIPTS = pathlib.Path(__file__).parents[1] / 'scripts'
ROOT = '00000000-0000-0000-0000-000000000001'
CHILD = '00000000-0000-0000-0000-000000000002'


def event(kind, payload, at=None):
    record = {'type': kind, 'payload': payload}
    if at is not None:
        record['timestamp'] = datetime.fromtimestamp(at, timezone.utc).isoformat()
    return json.dumps(record) + '\n'


def metadata(model, fork=False):
    return event('session_meta', {
        'model_provider': 'openai',
        'forked_from_id': ROOT if fork else None,
        'timestamp': '2026-11-18T00:00:00Z',
    }) + event('turn_context', {'model': model})


def usage(last, total=None, at=None):
    fields = ('input_tokens', 'cached_input_tokens', 'cache_write_input_tokens', 'output_tokens')
    return event('event_msg', {'type': 'token_count', 'info': {
        'last_token_usage': dict(zip(fields, last)),
        'total_token_usage': dict(zip(fields, total if total is not None else last)),
    }}, at)


class SessionUsageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = pathlib.Path(temporary.name)
        self.directory = self.home / '.codex'
        self.directory.mkdir()
        self.rollout = self.directory / 'main.jsonl'
        self.child = self.directory / 'child.jsonl'
        with sqlite3.connect(self.directory / 'state_5.sqlite') as db:
            db.execute('CREATE TABLE threads (id TEXT, rollout_path TEXT)')
            db.execute('INSERT INTO threads VALUES (?, ?)', (ROOT, str(self.rollout)))
            db.execute('CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT, status TEXT)')
        with sqlite3.connect(self.directory / 'thread_history_1.sqlite') as db:
            db.execute('CREATE TABLE thread_turns (thread_id TEXT, status TEXT, started_at INTEGER, completed_at INTEGER, duration_ms INTEGER)')
            db.execute('INSERT INTO thread_turns VALUES (?, ?, ?, ?, ?)', (ROOT, 'completed', 100, 120, 20000))

    def status(self, *args):
        env = {**os.environ, 'HOME': str(self.home), 'CODEX_HOME': str(self.directory)}
        return subprocess.run([sys.executable, str(SCRIPTS / 'status.py'), *args],
                              env=env, capture_output=True, text=True, check=True).stdout

    def report(self, session=ROOT):
        return json.loads(self.status('--session', session, '--usage', '--json'))

    def live_run(self, started):
        run = 'a' * 32
        installed = self.home / '.local/share/codex-tools'
        state = installed / 'runs' / run
        state.mkdir(parents=True)
        launch = state / 'launch.json'
        launch.write_text(json.dumps({'cwd': str(self.home), 'environment': {}}))
        os.utime(launch, (started - 1, started - 1))
        (state / 'session.json').write_text(json.dumps({'session_id': ROOT}))
        tmux = installed / 'tmux/bin/tmux'
        tmux.parent.mkdir(parents=True)
        tmux.write_text('#!/bin/sh\ncase "$*" in *list-panes*) echo 0 ;; esac\n')
        tmux.chmod(0o700)
        return run

    def test_family_uses_request_model_cache_and_long_context_rates(self):
        first = usage((4000, 2000, 1000, 200))
        second = usage((300000, 250000, 0, 400), (304000, 252000, 1000, 600))
        self.rollout.write_text(metadata('gpt-6.2-sol') + first + first
                                + event('turn_context', {'model': 'gpt-6.2-astra'}) + second)
        self.child.write_text(metadata('gpt-6.1-sol') + usage((3000, 2000, 0, 100)))
        with sqlite3.connect(self.directory / 'state_5.sqlite') as db:
            db.execute('INSERT INTO threads VALUES (?, ?)', (CHILD, str(self.child)))
            db.execute('INSERT INTO thread_spawn_edges VALUES (?, ?, ?)', (ROOT, CHILD, 'closed'))
        with sqlite3.connect(self.directory / 'thread_history_1.sqlite') as db:
            db.execute('INSERT INTO thread_turns VALUES (?, ?, ?, ?, ?)', (CHILD, 'completed', 110, 130, 20000))
        report = self.report(CHILD)
        self.assertEqual(report['session_id'], ROOT)
        self.assertEqual(report['total_tokens'], 307700)
        self.assertEqual(report['api_priced_tokens'], 307700)
        self.assertAlmostEqual(report['api_standard_usd'], .0067 + 1.024 + .0032)
        self.assertAlmostEqual(report['output_tokens_per_work_second'], 700 / 30)
        row = self.status('--session', ROOT, '--agents', '--agent-row', '0', '--width', '100')
        self.assertIn('Токены: 307,7K (вход 307K, из кэша 254K, выход 700)', row)
        self.assertIn('Темп хода: —', row)
        self.assertIn('API Std ≈ $1.03', row)

    def test_generation_is_timed_separately_and_requires_an_isolated_answer(self):
        started = event('event_msg', {'type': 'task_started', 'turn_id': 'a'}, 100)
        message = {
            'type': 'item_completed',
            'turn_id': 'a',
            'item': {'type': 'AgentMessage', 'phase': 'final_answer'},
            'started_at_ms': 116000,
            'completed_at_ms': 120000,
        }
        response = {
            'turn_id': 'a',
            'usage': {'output_tokens': 200, 'reasoning_output_tokens': 0},
            'turn_token_usage': {'input_tokens': 100, 'output_tokens': 400},
        }
        completed = event('event_msg', {'type': 'task_complete', 'turn_id': 'a'}, 121)
        self.rollout.write_text(started + event('event_msg', message, 120))
        self.assertIsNone(self.report()['turn_pace']['generation_tokens_per_second'])
        with self.rollout.open('a') as output:
            output.write(event('token_usage_record', response, 120) + completed)
        pace = self.report()['turn_pace']
        self.assertEqual(pace['generation_tokens_per_second'], 50)
        self.assertEqual(pace['output_tokens_per_second'], 20)
        row = self.status('--session', ROOT, '--agents', '--agent-row', '0', '--width', '80')
        self.assertIn('Генерация ≈ 50,0 ток/с', row)
        self.assertIn('20,0 ток/с с инструментами', row)
        for changes, extra, counts in [
            ({'turn_id': 'b'}, '', {}),
            ({'started_at_ms': 120000}, '', {}),
            ({'completed_at_ms': 121000}, '', {}),
            ({}, event('response_item', {'type': 'custom_tool_call'}), {}),
            ({}, '', {'reasoning_output_tokens': 110}),
            ({}, '', {'output_tokens': 30}),
        ]:
            record = dict(response, usage={**response['usage'], **counts})
            self.rollout.write_text(
                started + extra + event('event_msg', {**message, **changes}, 120)
                + event('token_usage_record', record, 120) + completed
            )
            self.assertIsNone(self.report()['turn_pace']['generation_tokens_per_second'])

    def test_step_speed_updates_during_tools_and_yields_to_final_text(self):
        run = self.live_run(100)

        def item(start, end, phase=None):
            content = {'type': 'AgentMessage', 'phase': phase} if phase else {'type': 'Reasoning'}
            payload = {
                'type': 'item_completed',
                'turn_id': 'a',
                'item': content,
                'started_at_ms': start * 1000,
                'completed_at_ms': end * 1000,
            }
            return event('event_msg', payload, end)

        def response(at, output, reasoning, total):
            payload = {
                'turn_id': 'a',
                'usage': {'output_tokens': output, 'reasoning_output_tokens': reasoning},
                'turn_token_usage': {'input_tokens': 100, 'output_tokens': total},
            }
            return event('token_usage_record', payload, at)

        def append(records):
            with self.rollout.open('a') as stream:
                stream.write(records)
            return self.status('--run', run, '--grouped', '--agents', '--agent-row', '0')

        append(
            metadata('gpt-6.3-astra')
            + event('event_msg', {'type': 'task_started', 'turn_id': 'a'}, 100)
            + item(102, 103, 'commentary')
        )
        row = append(event('response_item', {'type': 'custom_tool_call'}, 105) + response(105, 120, 0, 120))
        self.assertIn('≈ 40,0 ток/с (шаги)', row)
        # 60 seconds of tool execution must not dilute the speed estimate.
        row = append(
            usage((100, 0, 0, 120), at=165)
            + item(167, 170)
            + event('response_item', {'type': 'function_call'}, 172)
            + response(172, 150, 30, 270)
        )
        self.assertIn('≈ 48,0 ток/с (шаги)', row)
        # Without a known start, do not mix the whole request duration into the average.
        row = append(event('response_item', {'type': 'function_call'}, 180) + response(180, 400, 0, 670))
        self.assertIn('≈ 48,0 ток/с (шаги)', row)
        row = append(item(182, 185, 'final_answer') + response(185, 150, 0, 820))
        self.assertIn('≈ 50,0 ток/с', row)
        self.assertNotIn('(шаги)', row)

    def test_previous_text_speed_survives_short_answer_but_not_model_change(self):
        message = {
            'type': 'item_completed',
            'turn_id': 'a',
            'item': {'type': 'AgentMessage', 'phase': 'final_answer'},
            'started_at_ms': 116000,
            'completed_at_ms': 120000,
        }
        response = {
            'turn_id': 'a',
            'usage': {'output_tokens': 206, 'reasoning_output_tokens': 6},
            'turn_token_usage': {'input_tokens': 100, 'output_tokens': 206},
        }
        self.rollout.write_text(
            metadata('gpt-6.3-astra')
            + event('event_msg', {'type': 'task_started', 'turn_id': 'a'}, 100)
            + event('response_item', {'type': 'reasoning'}, 115)
            + event('event_msg', message, 120)
            + event('token_usage_record', response, 120)
            + event('event_msg', {'type': 'task_complete', 'turn_id': 'a'}, 121)
        )
        self.assertEqual(self.report()['turn_pace']['generation_tokens_per_second'], 50)
        with self.rollout.open('a') as output:
            output.write(event('event_msg', {'type': 'task_started', 'turn_id': 'b'}, 122))
            output.write(event('event_msg', {'type': 'task_complete', 'turn_id': 'b'}, 123))
        pace = self.report()['turn_pace']
        self.assertIsNone(pace['generation_tokens_per_second'])
        self.assertEqual(pace['last_generation_tokens_per_second'], 50)
        self.assertIn('50,0 ток/с (пред.)', self.status('--session', ROOT, '--usage'))
        with self.rollout.open('a') as output:
            output.write(event('turn_context', {'model': 'gpt-6.2-astra'}))
        self.assertNotIn('last_generation_tokens_per_second', self.report()['turn_pace'])

    def test_resume_skips_inherited_fork_totals_and_finishes_partial_append(self):
        first = usage((100, 25, 0, 50), (100100, 25025, 0, 10050))
        second = usage((200, 100, 0, 25), (100300, 25125, 0, 10075))
        self.rollout.write_text(metadata('gpt-6.2-sol', fork=True) + first + second[:-5])
        self.assertEqual(self.report()['total_tokens'], 150)
        with self.rollout.open('a') as output:
            output.write(second[-5:])
        self.assertEqual(self.report()['total_tokens'], 375)
        self.assertEqual(self.report()['total_tokens'], 375)

    def test_rewritten_file_replaces_counters_and_marks_unpriced_usage(self):
        self.rollout.write_text(metadata('gpt-6.2-sol') + usage((4000, 1000, 0, 10)))
        self.assertEqual(self.report()['total_tokens'], 4010)
        self.rollout.write_text(metadata('other-model') + usage((10, 0, 0, 1))
                                + event('response_item', {'text': 'fixture output ' * 200}))
        report = self.report()
        self.assertEqual(report['total_tokens'], 11)
        self.assertIsNone(report['api_standard_usd'])

    def test_pace_resets_on_switch_excludes_inflight_batch_and_freezes_at_completion(self):
        now = int(time.time())
        started = now - 120
        run = self.live_run(started)

        def lifecycle(kind, seconds, **payload):
            return event('event_msg', {'type': kind, **payload}, started + seconds)

        def mode(tier, seconds):
            return lifecycle('thread_settings_applied', seconds,
                             thread_settings={'service_tier': tier})

        def append(records):
            with self.rollout.open('a') as output:
                output.write(records)

        old = (100, 0, 0, 600)
        inflight = usage((100, 0, 0, 200), (300, 0, 0, 1000), started + 30)
        self.rollout.write_text(metadata('gpt-6.2-sol') + usage(old)
                                + mode('default', 0) + lifecycle('task_started', 0, turn_id='new')
                                + usage((100, 0, 0, 200), (200, 0, 0, 800), started + 10)
                                + mode('priority', 20)
                                + inflight + inflight)
        args = ('--run', run)
        self.assertIn('Темп хода (Fast): замер…', self.status(*args, '--agents', '--agent-row', '0'))

        append(mode('priority', 32)
               + usage((100, 0, 0, 300), (400, 0, 0, 1300), started + 40)
               + lifecycle('task_complete', 45, turn_id='new'))
        report = self.report()
        self.assertEqual(report['output_tokens'], 1300)
        self.assertEqual(report['turn_pace'], {
            'tier': 'Fast', 'state': 'completed', 'output_tokens_per_second': 30,
            'generation_tokens_per_second': None,
        })
        row = self.status(*args, '--agents', '--agent-row', '0')
        self.assertIn('Прошлый ход (Fast): 30,0 ток/с с инструментами', row)

        append(mode('ultrafast', 60) + lifecycle('task_started', 65, turn_id='next'))
        self.assertIn('Темп хода (Ultrafast): замер…', self.status(*args, '--agents', '--agent-row', '0'))
        self.assertEqual(self.report()['turn_pace']['state'], 'idle')

        # The response usage arrives before the tool finishes.
        response = event('token_usage_record', {
            'turn_id': 'next', 'turn_token_usage': {'input_tokens': 100, 'output_tokens': 500},
        }, started + 75)
        append(response)
        row = self.status(*args, '--agents', '--agent-row', '0')
        self.assertIn('Темп хода (Ultrafast): 50,0 ток/с с инструментами', row)
        append(usage((100, 0, 0, 500), (500, 0, 0, 1800), started + 100)
               + lifecycle('task_complete', 105, turn_id='next'))
        report = self.report()
        self.assertEqual(report['output_tokens'], 1800)
        self.assertEqual(report['turn_pace'], {
            'tier': 'Ultrafast', 'state': 'completed', 'output_tokens_per_second': 50,
            'generation_tokens_per_second': None,
        })


if __name__ == '__main__':
    unittest.main()
