import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    scope = runpy.run_path(str(ROOT / name))
    return scope['print_status'].__globals__


class StatuslineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, TMPDIR=self.tmp.name)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.g = load('dot_tmux/executable_codex-statusline')
        self.a = load('dot_tmux/executable_agy-statusline')
        self.now = int(time.time())

    def test_weekly_selection_and_invalid_values(self):
        for value in [None, True, '20', float('nan'), float('inf'), -1, 101]:
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                self.g['extract_state']({'rateLimits': {'secondary': {
                    'windowDurationMins': 10080, 'usedPercent': value, 'resetsAt': self.now + 1000}}})
        state = self.g['extract_state']({'rateLimits': {
            'primary': {'windowDurationMins': 10080, 'usedPercent': 80, 'resetsAt': self.now + 1000},
            'secondary': {'windowDurationMins': 300, 'usedPercent': 10, 'resetsAt': self.now + 1000}}})
        self.assertEqual(state['remaining_percent'], 20)
        with self.assertRaises(RuntimeError):
            self.g['extract_state']({'rateLimits': {'secondary': {'windowDurationMins': 300}}})

    def test_expired_and_missing_context_are_not_available_credit(self):
        for timestamp, fetched in [(self.now - 1, self.now), (self.now + 1000, self.now - 10000)]:
            state = dict(remaining_percent=88, resets_at=timestamp, fetched_at=fetched)
            for render, args in [(self.g['render_line'], ('CODEX', state, None)),
                                 (self.a['render'], (None, state, 140, ''))]:
                text = render(*args)
                self.assertNotIn('88%', text)
                self.assertNotIn('0%', text)

    def test_rpc_batched_and_split_frames(self):
        fake = Path(self.tmp.name) / 'fake-agent'
        for split in [False, True]:
            fake.write_text('#!' + sys.executable + '\nimport os,time\n' +
                            'os.write(1,b\'{"id":0,"result":{}}\\n{"id":1,"res\')\n' +
                            ('time.sleep(.03)\n' if split else '') +
                            'os.write(1,b\'ult":{"valid":true}}\\n\')\ntime.sleep(2)\n')
            fake.chmod(0o700)
            with patch.dict(self.g, codex_binary=lambda: str(fake), FETCH_TIMEOUT_SECONDS=1):
                self.assertEqual(self.g['app_server_request'](), {'valid': True})

    def test_failed_refresh_is_throttled(self):
        owner = dict(pid=1, started='birth', home=self.tmp.name, tool='codex')
        with patch.dict(self.g, owner_for_pane=lambda *a: owner,
                        read_cache=lambda: dict(fetched_at=self.now-500, error_at=self.now, line='error'),
                        rollout_for_pid=lambda *a: None, latest_context_state=lambda *a: None), \
             patch.dict(self.g, start_background_refresh=unittest.mock.Mock()) as scope, \
             patch.object(sys, 'argv', ['status', 'codex', '/tmp', '140', '1']), \
             contextlib.redirect_stdout(io.StringIO()):
            self.g['print_status']()
            self.g['print_status']()
            scope['start_background_refresh'].assert_not_called()

    def test_primary_agent_wins_over_tool_children_and_one_snapshot(self):
        rows = {1: dict(pid=1, ppid=0, started='a', command='zsh'),
                2: dict(pid=2, ppid=1, started='b', command='codex'),
                3: dict(pid=3, ppid=2, started='c', command='claude')}
        snapshot = unittest.mock.Mock(return_value=rows)
        with patch.dict(self.g, process_snapshot=snapshot, process_home=lambda *a: self.tmp.name):
            self.assertEqual(self.g['owner_for_pane'](1)['tool'], 'codex')
            self.assertIsNone(self.g['claude_pid_for_pane'](1))
            self.assertEqual(self.g['codex_pid_for_pane'](1), 2)
            snapshot.assert_called_once()
        self.assertIsNone(self.g['agent_kind']('/bin/echo claude'))
        self.assertEqual(self.g['agent_kind']('node /bin/codex.js'), 'codex')

    def test_process_environment_failure_does_not_choose_default_account(self):
        with patch.object(subprocess, 'run', side_effect=OSError), \
             patch.object(Path, 'read_bytes', side_effect=OSError):
            self.assertIsNone(self.g['process_home'](123, 'claude'))

    def test_context_cache_skips_unchanged_rollout(self):
        path = Path(self.tmp.name) / 'rollout.jsonl'
        def event(tokens):
            return json.dumps(dict(type='event_msg', payload=dict(type='token_count', info=dict(
                model_context_window=1000, last_token_usage=dict(total_tokens=tokens))))) + '\n'
        path.write_text(event(100) + event(550))
        expected = self.g['latest_context_state']('/irrelevant', str(path))
        with patch.dict(self.g, tail_lines=unittest.mock.Mock(side_effect=AssertionError('rescanned'))):
            self.assertEqual(self.g['latest_context_state']('/irrelevant', str(path)), expected)
        path.write_text(event(20))
        self.assertEqual(self.g['latest_context_state'](None, str(path))['tokens'], 20)
        self.assertIsNone(self.g['latest_context_state']('/same-directory'))

    def test_claude_sessions_are_bound_to_process_birth_and_home(self):
        writer = ROOT / 'dot_claude/executable_tmux-status-cache.py'
        home = Path(self.tmp.name) / 'claude'
        def write(pid, sid, used):
            payload = dict(session_id=sid, cwd='/same-directory', context_window=dict(used_percentage=used),
                           rate_limits=dict(seven_day=dict(used_percentage=30, resets_at=self.now+1000)))
            result = subprocess.CompletedProcess([], 0, f'{pid} 1 Wed Oct 21 12:00:00 2026 claude\n')
            with patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(home), STATUSLINE_OWNER_PID=str(pid)), \
                 patch.object(subprocess, 'run', return_value=result), \
                 patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))), \
                 contextlib.redirect_stdout(io.StringIO()):
                runpy.run_path(str(writer))
        write(101, 'session-a', 10)
        write(102, 'session-b', 80)
        with patch.dict(self.g, ACTIVE_CLAUDE_CONFIG_DIR=home):
            for pid, expected in [(101, 10), (102, 80)]:
                owner = dict(pid=pid, started='Wed Oct 21 12:00:00 2026')
                self.assertEqual(self.g['latest_claude_state'](owner)['context_used_percent'], expected)
            self.assertIsNone(self.g['latest_claude_state'](dict(pid=101, started='new birth')))
            self.assertIsNone(self.g['latest_claude_state'](dict(pid=103, started='Wed Oct 21 12:00:00 2026')))
        with patch.dict(self.g, ACTIVE_CLAUDE_CONFIG_DIR=home / 'other'):
            self.assertIsNone(self.g['latest_claude_state'](dict(pid=101, started='Wed Oct 21 12:00:00 2026')))
        write(101, 'session-a', None)
        with patch.dict(self.g, ACTIVE_CLAUDE_CONFIG_DIR=home):
            self.assertIsNone(self.g['latest_claude_state'](dict(pid=101, started='Wed Oct 21 12:00:00 2026'))['context_used_percent'])

    def test_agy_uses_supplied_owner_and_never_directory_fallback(self):
        with patch.dict(os.environ, STATUSLINE_AGENT_PID='42'), \
             patch.dict(self.a, agy_pid_for_pane=unittest.mock.Mock(side_effect=AssertionError('extra scan')),
                        conversation_for_pid=lambda pid: None,
                        conversation_for_cwd=unittest.mock.Mock(side_effect=AssertionError('wrong session')),
                        read_cache=lambda: dict(fetched_at=self.now), account_label=lambda: ''), \
             patch.object(sys, 'argv', ['status', 'agy', '/same', '140', '1']), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.a['print_status']()
            self.assertIn('—', output.getvalue())

    def test_agy_invalid_quota_is_not_clamped_to_free_credit(self):
        for value in [None, True, '0', float('nan'), -1, 2]:
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                self.a['extract_state']({'command': {'data': {'groups': [{'name': 'Gemini', 'buckets': [
                    {'window': 'weekly', 'remaining_fraction': value, 'reset_time': '2030-01-01T00:00:00Z'}]}]}}})
        state = self.a['extract_state']({'command': {'data': {'groups': [
            {'name': 'Gemini Models', 'buckets': [
                {'window': 'weekly', 'remaining_fraction': 0.98, 'reset_time': '2030-01-01T00:00:00Z'}]},
            {'name': 'Claude and GPT models', 'buckets': [
                {'window': 'weekly', 'remaining_fraction': 0.10, 'reset_time': '2030-01-01T00:00:00Z'}]},
            {'name': 'Gemini 4 Argon', 'buckets': [
                {'window': 'weekly', 'remaining_fraction': 0.77, 'reset_time': '2030-01-01T00:00:00Z'}]},
        ]}}})
        self.assertEqual(state['remaining_percent'], 77)

    def test_claude_weekly_quota_reconciles_across_panes_of_same_home(self):
        writer = ROOT / 'dot_claude/executable_tmux-status-cache.py'
        home = Path(self.tmp.name) / 'claude-shared'
        reset = self.now + 3600
        def write(pid, sid, ctx_used, weekly_used):
            payload = dict(session_id=sid, cwd='/dir', context_window=dict(used_percentage=ctx_used),
                           rate_limits=dict(seven_day=dict(used_percentage=weekly_used, resets_at=reset)))
            result = subprocess.CompletedProcess([], 0, f'{pid} 1 Wed Oct 21 12:00:00 2026 claude\n')
            with patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(home), STATUSLINE_OWNER_PID=str(pid)), \
                 patch.object(subprocess, 'run', return_value=result), \
                 patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))), \
                 contextlib.redirect_stdout(io.StringIO()):
                runpy.run_path(str(writer))
        write(201, 'fresh-pane', 44, 43)  # 57% remaining
        write(202, 'idle-pane', 14, 40)   # 60% remaining (stale in-memory rate limit)
        with patch.dict(self.g, ACTIVE_CLAUDE_CONFIG_DIR=home):
            s1 = self.g['latest_claude_state'](dict(pid=201, started='Wed Oct 21 12:00:00 2026'))
            s2 = self.g['latest_claude_state'](dict(pid=202, started='Wed Oct 21 12:00:00 2026'))
            self.assertEqual(s1['context_used_percent'], 44)
            self.assertEqual(s2['context_used_percent'], 14)
            self.assertEqual(s1['weekly_remaining_percent'], 57)
            self.assertEqual(s2['weekly_remaining_percent'], 57)

    def test_claude_weekly_reset_ticket_refill_wins_over_idle_pane(self):
        # A weekly-limit reset ticket refills quota but keeps resets_at, so a newer
        # higher value must win over an idle pane still showing the old 0%.
        writer = ROOT / 'dot_claude/executable_tmux-status-cache.py'
        home = Path(self.tmp.name) / 'claude-ticket'
        reset = self.now + 3 * 86400
        def write(pid, sid, ctx_used, weekly_used, at):
            payload = dict(session_id=sid, cwd='/dir', context_window=dict(used_percentage=ctx_used),
                           rate_limits=dict(seven_day=dict(used_percentage=weekly_used, resets_at=reset)))
            result = subprocess.CompletedProcess([], 0, f'{pid} 1 Wed Oct 21 12:00:00 2026 claude\n')
            with patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(home), STATUSLINE_OWNER_PID=str(pid)), \
                 patch.object(subprocess, 'run', return_value=result), \
                 patch.object(time, 'time', return_value=at), \
                 patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))), \
                 contextlib.redirect_stdout(io.StringIO()):
                runpy.run_path(str(writer))
        t = self.now - 600
        write(301, 'old-pane', 20, 100, t)        # exhausted before the ticket
        write(302, 'fresh-pane', 30, 3, t + 60)   # ticket used: 97% remaining
        for k in range(1, 4):                     # idle pane re-renders its frozen turn
            write(301, 'old-pane', 20, 100, t + 60 + k)
        latest = json.loads(next((Path(self.tmp.name) / 'claude-tmux-statusline').glob('latest-*.json')).read_text())
        self.assertEqual(latest['weekly_remaining_percent'], 97)
        with patch.dict(self.g, ACTIVE_CLAUDE_CONFIG_DIR=home):
            for pid in (301, 302):
                s = self.g['latest_claude_state'](dict(pid=pid, started='Wed Oct 21 12:00:00 2026'))
                self.assertEqual(s['weekly_remaining_percent'], 97)

    def test_idle_pane_cache_invalidates_on_command_change(self):
        with patch.dict(self.g, process_snapshot=unittest.mock.Mock(return_value={})) as scope:
            self.assertIsNone(self.g['owner_for_pane'](123, 'zsh'))
            self.g['_owner_bindings'] = {}
            self.assertIsNone(self.g['owner_for_pane'](123, 'zsh'))
            scope['process_snapshot'].assert_called_once()
            self.g['_owner_bindings'] = {}
            self.assertIsNone(self.g['owner_for_pane'](123, 'codex'))
            self.assertEqual(scope['process_snapshot'].call_count, 2)

    def test_absent_rollout_and_unchanged_empty_transcripts_are_cached(self):
        empty = subprocess.CompletedProcess([], 0, '')
        with patch.object(subprocess, 'run', return_value=empty) as run:
            self.assertIsNone(self.g['rollout_for_pid'](123, 'birth'))
            self.assertIsNone(self.g['rollout_for_pid'](123, 'birth'))
            run.assert_called_once()
        path = Path(self.tmp.name)/'empty.jsonl'
        path.write_text('{}\n')
        for scope, function, args in [(self.g, 'latest_context_state', (None, str(path))),
                                       (self.a, 'context_used_percent', (path,))]:
            self.assertIsNone(scope[function](*args))
            with patch.dict(scope, tail_lines=unittest.mock.Mock(side_effect=AssertionError('rescanned'))):
                self.assertIsNone(scope[function](*args))
        with patch.dict(os.environ, STATUSLINE_AGENT_STARTED='birth'), \
             patch.object(subprocess, 'run', return_value=empty) as run:
            self.assertIsNone(self.a['conversation_for_pid'](123))
            self.assertIsNone(self.a['conversation_for_pid'](123))
            run.assert_called_once()

    def test_timer_does_not_force_seconds_redraw(self):
        for scope in [self.g, self.a]:
            self.assertEqual(scope['countdown_text'](3601), scope['countdown_text'](3605))

    def test_agy_untouched_full_weekly_bucket_and_stale_render(self):
        # Untouched 100% buckets report epoch 0 (1970-01-01T00:00:00Z) as reset_time.
        extracted = self.a['extract_state']({'command': {'data': {'groups': [
            {'name': 'Gemini Models', 'buckets': [
                {'window': 'weekly', 'remaining_fraction': 1, 'reset_time': '1970-01-01T00:00:00Z'}]},
        ]}}})
        self.assertEqual(extracted['remaining_percent'], 100)
        self.assertEqual(extracted['resets_at'], 0)
        rendered = self.a['render'](None, extracted, 140, '')
        self.assertIn('100%', rendered)
        self.assertNotIn('unavailable', rendered)

        # Stale cache without an error shows the stale notice rather than red unavailable.
        stale = dict(remaining_percent=88, resets_at=self.now + 3600, fetched_at=self.now - 10000, error=None)
        stale_text = self.a['render'](None, stale, 140, '')
        self.assertIn('관측 오래됨', stale_text)
        self.assertNotIn('unavailable', stale_text)

        errored = dict(fetched_at=self.now - 10000, error='agy /usage exited 1')
        self.assertIn('unavailable', self.a['render'](None, errored, 140, ''))

    def test_agy_conversation_prefers_conversations_db_over_brain_dir(self):
        old_id = '63f2ae49-1bff-4b46-b54e-86bb607feb67'
        cur_id = '2ad8d070-b4a5-4f5c-87bd-62fe37612443'
        lsof_out = (
            f'p29212\n'
            f'f10\nn/Users/yb/.gemini/antigravity-cli/brain/{old_id}\n'
            f'f12\nn/Users/yb/.gemini/antigravity-cli/conversations/{cur_id}.db\n'
        )
        completed = subprocess.CompletedProcess([], 0, lsof_out)
        with patch.dict(os.environ, STATUSLINE_AGENT_STARTED='birth'), \
             patch.object(subprocess, 'run', return_value=completed):
            self.assertEqual(self.a['conversation_for_pid'](29212), cur_id)

    def test_agy_conversation_picks_newest_brain_dir_when_db_closed(self):
        old_id = '63f2ae49-1bff-4b46-b54e-86bb607feb67'
        cur_id = '2ad8d070-b4a5-4f5c-87bd-62fe37612443'
        agy_home = Path(self.tmp.name) / 'agy-home'
        brain_dir = agy_home / 'brain'
        old_t = brain_dir / old_id / '.system_generated' / 'logs' / 'transcript.jsonl'
        cur_t = brain_dir / cur_id / '.system_generated' / 'logs' / 'transcript.jsonl'
        old_t.parent.mkdir(parents=True)
        cur_t.parent.mkdir(parents=True)
        old_t.write_text('{}\n')
        cur_t.write_text('{}\n')
        os.utime(old_t, (1_700_000_100, 1_700_000_100))
        os.utime(cur_t, (1_700_000_900, 1_700_000_900))
        lsof_out = (
            f'p29212\n'
            f'f10\nn{brain_dir}/{old_id}\n'
            f'f11\nn{brain_dir}/{cur_id}\n'
        )
        completed = subprocess.CompletedProcess([], 0, lsof_out)
        with patch.dict(os.environ, STATUSLINE_AGENT_STARTED='birth'), \
             patch.dict(self.a, AGY_HOME=agy_home, BRAIN_DIR=brain_dir), \
             patch.object(subprocess, 'run', return_value=completed), \
             patch.object(time, 'time', return_value=1_700_001_000.0):
            self.assertEqual(self.a['conversation_for_pid'](29212), cur_id)

    def test_agy_account_survives_failed_log_flood_and_falls_back_to_cache(self):
        log_dir = Path(self.tmp.name) / 'agy-logs'
        log_dir.mkdir()
        auth_log = log_dir / 'cli-000.log'
        auth_log.write_text('OAuth: authenticated successfully as alice@example.com\n')
        os.utime(auth_log, (1_700_000_000, 1_700_000_000))
        for i in range(1, 10):
            p = log_dir / f'cli-{i:03d}.log'
            p.write_text('Print mode: silent auth failed\n')
            os.utime(p, (1_700_000_000 + i, 1_700_000_000 + i))
        with patch.dict(self.a, LOG_DIR=log_dir):
            self.assertEqual(self.a['account_label'](), 'alice')
        empty_dir = Path(self.tmp.name) / 'agy-logs-empty'
        empty_dir.mkdir()
        with patch.dict(os.environ, STATUSLINE_AGENT_PID='42'), \
             patch.dict(self.a, LOG_DIR=empty_dir, conversation_for_pid=lambda pid: None,
                        read_cache=lambda: dict(fetched_at=1_700_000_000, remaining_percent=90,
                                                resets_at=1_700_003_600, account='bob@example.com'),
                        start_background_refresh=unittest.mock.Mock()), \
             patch.object(time, 'time', return_value=1_700_000_050.0), \
             patch.object(sys, 'argv', ['status', 'agy', '/same', '140', '1']), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.a['print_status']()
            self.assertIn('bob', output.getvalue())

    def test_agy_probe_cache_suppresses_redundant_refresh_and_ssh_false_alarm(self):
        fixed_now = 1_700_000_000
        probe_state = dict(
            remaining_percent=91,
            resets_at=fixed_now + 3600,
            fetched_at=fixed_now - 300,
            account='alice',
            source='probe',
            error='Please sign in',
        )
        with patch.object(time, 'time', return_value=float(fixed_now)):
            rendered = self.a['render'](25, probe_state, 140, 'alice')
            self.assertIn('91%', rendered)
            self.assertNotIn('갱신 실패', rendered)
        with patch.dict(os.environ, STATUSLINE_AGENT_PID='42'), \
             patch.dict(self.a, conversation_for_pid=lambda pid: None,
                        read_cache=lambda: dict(probe_state),
                        account_label=lambda: 'alice',
                        start_background_refresh=unittest.mock.Mock()) as scope, \
             patch.object(time, 'time', return_value=float(fixed_now)), \
             patch.object(sys, 'argv', ['status', 'agy', '/same', '140', '1']), \
             contextlib.redirect_stdout(io.StringIO()):
            self.a['print_status']()
            scope['start_background_refresh'].assert_not_called()

    def test_agy_fetch_usage_prefers_usage_subcommand_and_retries_without_ssh(self):
        payload = {'groups': [{'name': 'Gemini Models', 'buckets': [
            {'window': 'weekly', 'remaining_fraction': 0.85, 'reset_time': '2030-01-01T00:00:00Z'}]}]}
        seen_envs = []
        def fake_run(cmd, env):
            seen_envs.append((cmd, 'SSH_CONNECTION' in env, 'ANTIGRAVITY_AGENT' in env, 'BROWSER' in env))
            if 'SSH_CONNECTION' in env:
                return subprocess.CompletedProcess(cmd, 1, '', 'Error: Please sign in to view account usage.\n')
            return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), '')
        with patch.dict(os.environ, {'SSH_CONNECTION': 'remote-host 1 local-host 22', 'ANTIGRAVITY_AGENT': '1'}), \
             patch.object(self.a['socket'], 'getaddrinfo', return_value=[]), \
             patch.dict(self.a, agy_binary=lambda: '/fake/agy', _run_usage_command=fake_run):
            result = self.a['fetch_usage']()
            state = self.a['extract_state'](result)
        self.assertEqual(state['remaining_percent'], 85)
        self.assertEqual(len(seen_envs), 2)
        self.assertEqual(seen_envs[0], (['/fake/agy', 'usage', '--json'], True, False, True))
        self.assertEqual(seen_envs[1], (['/fake/agy', 'usage', '--json'], False, False, True))


if __name__ == '__main__':
    unittest.main()
