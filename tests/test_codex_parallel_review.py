import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

BIN = Path(__file__).resolve().parents[1] / 'plugin' / 'bin'
sys.path.insert(0, str(BIN))
import bridge
import codex_insideman as cc


class ParallelConfigTest(unittest.TestCase):
    def test_only_exact_opt_in_enables_agents_and_changes_note_server(self):
        for value, enabled in [(None, False), ('0', False), ('true', False), ('1', True)]:
            with self.subTest(value=value), patch.dict(os.environ, {}, clear=True), patch.object(cc, 'user_mcp_servers', return_value=['unrelated']):
                if value is not None:
                    os.environ['INSIDEMAN_CODEX_PARALLEL_REVIEW'] = value
                params = cc.thread_params('/session', '/project', '')
                config = params['config']
                self.assertEqual(config['agents']['enabled'], enabled)
                self.assertEqual(params['sandbox'], 'workspace-write')
                self.assertEqual(params['approvalPolicy'], 'never')
                self.assertEqual(config['sandbox_workspace_write'], {
                    'writable_roots': [cc.tmp_root()], 'exclude_slash_tmp': True,
                    'exclude_tmpdir_env_var': True, 'network_access': False,
                })
                self.assertEqual(config['features'], {f: False for f in cc.FEATURES_OFF})
                self.assertFalse(config['features']['multi_agent_v2'])
                self.assertFalse(config['mcp_servers']['unrelated']['enabled'])
                notes = config['mcp_servers']['notes']
                self.assertEqual(notes['default_tools_approval_mode'], 'approve')
                self.assertEqual('parent-only' in notes['args'], enabled)
                server = cc.app_server_argv()
                attached = cc.attach_argv('/session', '/project', '', 'parent', 'Attached prompt')
                for argv in (server, attached):
                    self.assertIn(f'agents.enabled={json.dumps(enabled)}', argv)
                    for feature in cc.FEATURES_OFF:
                        self.assertIn(feature, argv)
                self.assertEqual(cc.PARALLEL_REVIEW_GUIDANCE in attached[-1], enabled)
                self.assertIn('Attached prompt', attached[-1])
                self.assertIn('workspace-write', attached)
                self.assertIn('never', attached)

    def test_resident_resume_and_attach_keep_saved_mode_over_new_environment(self):
        with tempfile.TemporaryDirectory() as session, patch.dict(os.environ, {}, clear=True), patch.object(cc, 'user_mcp_servers', return_value=[]):
            state = Path(cc.state_dir(session))
            state.mkdir(parents=True)
            record = state / 'thread.json'
            for saved, requested, enabled in [
                ({'threadId': 'parent'}, '1', False),  # old threads were serial
                ({'threadId': 'parent', 'parallelReview': False}, '1', False),
                ({'threadId': 'parent', 'parallelReview': True}, '0', True),
            ]:
                with self.subTest(saved=saved, requested=requested):
                    record.write_text(json.dumps(saved))
                    os.environ['INSIDEMAN_CODEX_PARALLEL_REVIEW'] = requested
                    params = cc.thread_params(session, '/project', '')
                    self.assertEqual(params['config']['agents']['enabled'], enabled)
                    self.assertEqual('parent-only' in params['config']['mcp_servers']['notes']['args'], enabled)
                    server = cc.app_server_argv(session)
                    attached = cc.attach_argv(session, '/project', '', 'parent', 'Attached prompt')
                    self.assertIn(f'agents.enabled={json.dumps(enabled)}', server)
                    self.assertIn(f'agents.enabled={json.dumps(enabled)}', attached)
                    self.assertEqual(cc.PARALLEL_REVIEW_GUIDANCE in attached[-1], enabled)
            record.write_text('invalid json')
            os.environ['INSIDEMAN_CODEX_PARALLEL_REVIEW'] = '1'
            self.assertFalse(cc.parallel_review(session))

    def test_first_thread_records_effective_mode(self):
        with tempfile.TemporaryDirectory() as session, patch.dict(os.environ, {'INSIDEMAN_CODEX_PARALLEL_REVIEW': '1'}), patch.object(cc, 'user_mcp_servers', return_value=[]):
            state = Path(cc.state_dir(session))
            state.mkdir(parents=True)
            (state / 'system.md').write_text('Review independently.')
            cop = bridge.CodexInsideman(session, str(state), '/project', -1, '/sent', '/inbox')
            proc = object()
            cop.proc = proc
            def answer(method, params, timeout=60):
                if method == 'thread/start':
                    self.assertTrue(params['config']['agents']['enabled'])
                    return {'result': {'thread': {'id': 'parent'}}}
                return {'result': {}}
            with patch.object(cop, 'call', side_effect=answer), patch.object(cop, 'write'), patch.object(bridge, 'emit') as emit:
                cop.handshake(proc)
                emit.assert_called_once_with('ready', session_id='parent', new=True, fallback=False, parallel_review=True)
            record = json.loads((state / 'thread.json').read_text())
            self.assertEqual(record['threadId'], 'parent')
            self.assertIs(record['parallelReview'], True)

    def test_activity_includes_guidance_for_parallel_parent_on_resume(self):
        with tempfile.TemporaryDirectory() as session, patch.dict(os.environ, {'INSIDEMAN_CODEX_PARALLEL_REVIEW': '0'}):
            state = Path(cc.state_dir(session))
            sent = state / 'inbox' / 'sent'
            sent.mkdir(parents=True)
            (state / 'thread.json').write_text(json.dumps({'threadId': 'parent', 'parallelReview': True}))
            path = state / 'inbox' / 'activity.json'
            path.write_text('{}')
            cop = bridge.CodexInsideman(session, str(state), '/project', -1, str(sent), str(sent.parent))
            cop.ready = True
            cop.thread_id = 'parent'
            with patch.object(cop, 'alive', return_value=True), patch.object(cop, 'call', return_value={'result': {'turn': {'id': 'turn'}}}) as call:
                self.assertTrue(cop.send(str(path), 'Current review evidence'))
                text = call.call_args.args[1]['input'][0]['text']
                self.assertIn(cc.PARALLEL_REVIEW_GUIDANCE, text)
                self.assertIn('multi-subagent syntheses', text)
                self.assertIn('saved primary sources', text)
                self.assertIn('delegation is optional', text)
                self.assertTrue(text.startswith('Current review evidence'))
                self.assertTrue((sent / 'activity.json').exists())


class ModeSwitchTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.session = self.temp.name
        self.state = Path(cc.state_dir(self.session))
        self.inbox = self.state / 'inbox'
        self.sent = self.inbox / 'sent'
        self.sent.mkdir(parents=True)
        (self.state / 'system.md').write_text('Review verified evidence.')
        self.request = self.state / 'parallel.json'
        self.record = self.state / 'thread.json'
        env = patch.dict(os.environ, {'INSIDEMAN_CODEX_PARALLEL_REVIEW': '0'})
        env.start()
        self.addCleanup(env.stop)
        servers = patch.object(cc, 'user_mcp_servers', return_value=[])
        servers.start()
        self.addCleanup(servers.stop)

    def write_record(self, **record):
        self.record.write_text(json.dumps(record))

    def choose(self, enabled):
        self.request.write_text(json.dumps({'enabled': enabled}))

    def make_cop(self):
        return bridge.CodexInsideman(self.session, str(self.state), '/project', -1, str(self.sent), str(self.inbox))

    def handshake(self, cop, result=None, **kwargs):
        cop.parallel_review = cc.target_parallel_review(self.session)  # as start() sets the app-server settings
        cop.proc = Mock()
        def answer(method, params, timeout=60):
            if method == 'thread/start':
                self.assertEqual(params['config']['agents']['enabled'], cop.parallel_review)
                self.assertEqual('parent-only' in params['config']['mcp_servers']['notes']['args'], cop.parallel_review)
                if kwargs.get('superseded'):
                    self.choose(not cop.parallel_review)
                return result or {'result': {'thread': {'id': 'replacement'}}}
            return {'result': {}}
        with patch.object(cop, 'call', side_effect=answer) as call, patch.object(cop, 'write'), patch.object(bridge, 'emit') as emit:
            cop.handshake(cop.proc)
        return [args.args[0] for args in call.call_args_list], emit

    def test_mode_before_first_turn_and_pending_request_do_not_change_attach_authority(self):
        self.choose(True)
        self.assertTrue(cc.parallel_review(self.session))
        self.assertTrue(cc.target_parallel_review(self.session))
        self.write_record(threadId='old', parallelReview=False)
        self.assertFalse(cc.parallel_review(self.session))
        self.assertTrue(cc.target_parallel_review(self.session))
        self.assertTrue(self.make_cop().switch_pending())
        self.assertIn('agents.enabled=false', cc.attach_argv(self.session, '/project', '', 'old', ''))
        with patch('sys.stderr'):
            self.assertEqual(cc.check_attach(self.session), 1)
        self.choose(False)
        self.assertFalse(self.make_cop().switch_pending())
        self.assertEqual(cc.check_attach(self.session), 0)

    def test_changed_mode_starts_new_thread_and_same_mode_resumes(self):
        self.write_record(threadId='old', parallelReview=False)
        self.choose(True)
        cop = self.make_cop()
        methods, emit = self.handshake(cop)
        self.assertIn('thread/start', methods)
        self.assertNotIn('thread/resume', methods)
        record = json.loads(self.record.read_text())
        self.assertEqual(record['threadId'], 'replacement')
        self.assertTrue(record['parallelReview'])
        self.assertTrue(record['handoffPending'])
        self.assertEqual(record['previousThreadId'], 'old')
        ready = emit.call_args.kwargs
        self.assertEqual(ready['handoff'], 'old')
        self.assertEqual(ready['handoffToken'], cop.handoff_token)
        self.assertTrue(cop.awaiting_handoff)
        self.assertFalse(cop.switch_pending())

        resumed = self.make_cop()
        methods, emit = self.handshake(resumed)
        self.assertIn('thread/resume', methods)
        self.assertNotIn('thread/start', methods)
        self.assertTrue(resumed.awaiting_handoff)
        self.assertEqual(emit.call_args.kwargs['handoff'], 'old')
        self.assertNotEqual(resumed.handoff_token, cop.handoff_token)

    def test_fast_second_switch_preserves_original_context_reference(self):
        self.write_record(threadId='empty-replacement', parallelReview=True, previousThreadId='original', handoffPending=True)
        self.choose(False)
        cop = self.make_cop()
        self.handshake(cop)
        record = json.loads(self.record.read_text())
        self.assertEqual(record['previousThreadId'], 'original')
        self.assertFalse(record['parallelReview'])

    def test_failed_and_superseded_start_leave_old_record_authoritative(self):
        self.write_record(threadId='old', parallelReview=False)
        self.choose(True)
        cop = self.make_cop()
        self.handshake(cop, {'error': {'message': 'temporary failure'}})
        self.assertEqual(json.loads(self.record.read_text())['threadId'], 'old')
        self.assertFalse(cop.ready)
        cop = self.make_cop()
        self.handshake(cop, superseded=True)
        self.assertEqual(json.loads(self.record.read_text())['threadId'], 'old')
        self.assertFalse(cop.ready)
        cop.proc.terminate.assert_called_once()

    def test_handoff_final_already_in_legacy_or_new_queue_is_not_replayed(self):
        msg = {'text': 'context', 'finalId': 'F1', 'finalText': 'FINAL F1'}
        self.assertEqual(bridge.handoff_text(msg, []), 'context\n\nFINAL F1')
        for queued in [{'type': 'activity', 'finalId': 'F1'}, {'type': 'activity', 'text': '## FINAL · final_id F1\nreply'}]:
            self.assertEqual(bridge.handoff_text(msg, [('queued', queued)]), 'context')
        self.assertEqual(bridge.handoff_text(msg, [('queued', {'type': 'activity', 'text': '## FINAL · final_id F10\nreply'})]), 'context\n\nFINAL F1')

    def test_handoff_requires_durable_success_and_refreshes_failed_snapshot(self):
        self.write_record(threadId='replacement', parallelReview=True, previousThreadId='old', handoffPending=True)
        self.choose(True)
        cop = self.make_cop()
        cop.thread_id = 'replacement'
        cop.ready = True
        cop.handoff_token = 'token'
        for failed, storage_error in [(True, False), (False, True), (False, False)]:
            with self.subTest(failed=failed, storage_error=storage_error):
                path = self.sent / 'handoff-token.json'
                path.write_text('{}')
                cop.sent = [(str(path), 'turn')]
                cop.unprocessed = ['turn']
                cop.failed_turns = {'turn'} if failed else set()
                with patch.object(bridge, 'emit'), patch.object(cop, 'write_thread_record', wraps=cop.write_thread_record) as write:
                    if storage_error:
                        write.side_effect = OSError('disk unavailable')
                    cop.confirm('turn')
                self.assertFalse(path.exists())  # a retry requests fresh notes and FINAL state, not its old snapshot
                self.assertEqual(cop.awaiting_handoff, failed or storage_error)
                self.assertEqual(bool(json.loads(self.record.read_text()).get('handoffPending')), failed or storage_error)


class ParentRoutingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)
        self.inbox = self.state / 'inbox'
        self.sent = self.inbox / 'sent'
        self.sent.mkdir(parents=True)
        self.cop = bridge.CodexInsideman(str(self.state), str(self.state), '/project', -1, str(self.sent), str(self.inbox))
        self.cop.ready = True
        self.cop.thread_id = 'parent'
        self.cop.turn_id = 'parent-turn'
        self.cop.busy = True
        self.cop.last_output = 12
        self.cop.tokens = 42
        self.cop.start_failures = 2
        self.pending = self.sent / 'activity.json'
        self.pending.write_text('{}')
        self.cop.sent = [(str(self.pending), 'parent-turn')]
        self.cop.unprocessed = ['parent-turn']

    def note(self, name='send_note', **item):
        return {'item': {'type': 'mcpToolCall', 'server': 'notes', 'status': 'completed', 'tool': name,
                         'arguments': {'claim': 'example'}, **item}}

    def test_child_and_unknown_notifications_cannot_change_parent_state(self):
        # Even a child/unknown event claiming the parent's turn id is ignored.
        with patch.object(bridge, 'emit') as emit:
            for identity in ({'threadId': 'child'}, {}, {'threadId': None}):
                self.cop.notification('turn/started', {**identity, 'turn': {'id': 'child-turn'}})
                self.cop.notification('turn/completed', {**identity, 'turn': {'id': 'parent-turn', 'status': 'completed'}})
                self.cop.notification('thread/tokenUsage/updated', {**identity, 'tokenUsage': {'total': {'totalTokens': 999}}})
                self.cop.notification('item/completed', {**identity, 'item': {'type': 'contextCompaction'}})
                for name in bridge.NOTE_TOOLS.values():
                    self.cop.notification('item/completed', {**identity, **self.note(name)})
            self.cop.thread_id = None  # early event before the resumed/started parent is known
            self.cop.notification('item/completed', {'threadId': 'parent', **self.note()})
            emit.assert_not_called()
        self.assertTrue(self.cop.busy)
        self.assertEqual(self.cop.turn_id, 'parent-turn')
        self.assertEqual(self.cop.last_output, 12)
        self.assertEqual(self.cop.tokens, 42)
        self.assertEqual(self.cop.start_failures, 2)
        self.assertEqual(self.cop.unprocessed, ['parent-turn'])
        self.assertTrue(self.pending.exists())

    def test_only_parent_successful_actions_and_completion_are_forwarded(self):
        with patch.object(bridge, 'emit') as emit:
            self.cop.notification('item/completed', {'threadId': 'parent', **self.note(result={'isError': True})})
            emit.assert_not_called()
            for name in bridge.NOTE_TOOLS.values():
                self.cop.notification('item/completed', {'threadId': 'parent', **self.note(name)})
                emit.assert_called_with('tool', name=name, input={'claim': 'example'})
            self.cop.notification('item/completed', {'threadId': 'parent', 'item': {'type': 'contextCompaction'}})
            emit.assert_called_with('compacted')
            self.cop.notification('thread/tokenUsage/updated', {'threadId': 'parent', 'tokenUsage': {'total': {'totalTokens': 99}}})
            self.cop.notification('turn/completed', {'threadId': 'parent', 'turn': {'id': 'parent-turn', 'status': 'completed'}})
            emit.assert_called_with('turn_end', cost=None, is_error=False, subtype='completed', tokens=99)
        self.assertFalse(self.cop.busy)
        self.assertIsNone(self.cop.turn_id)
        self.assertEqual(self.cop.unprocessed, [])
        self.assertEqual(self.cop.start_failures, 0)
        self.assertFalse(self.pending.exists())
        self.assertGreater(self.cop.last_output, 12)


class ParentNoteToolsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.session = self.base / 'sessions' / 'main'
        self.state = self.session / 'state' / 'codex'
        self.state.mkdir(parents=True)
        (self.state / 'thread.json').write_text(json.dumps({'threadId': 'parent'}))

    def call_notes(self, args, metadata=None, backend='codex', parent_only=True):
        params = {'name': 'remember_instruction', 'arguments': args}
        if metadata is not None:
            params['_meta'] = metadata
        argv = [sys.executable, str(BIN / 'notes_mcp.py'), str(self.session), '/project', '', backend]
        if parent_only:
            argv.append('parent-only')
        request = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': params}
        result = subprocess.run(argv, input=json.dumps(request) + '\n', text=True, capture_output=True, check=True)
        return json.loads(result.stdout)['result']

    def test_child_cannot_consume_valid_permit_or_write_charter(self):
        import hashlib
        text = 'Verify the reported evidence.'
        permit = 'fixture-permit'
        args = {'text': text, 'permit': permit, 'scope': 'global'}
        grant = {'sha256': hashlib.sha256(permit.encode()).hexdigest(), 'until': time.time() + 60,
                 'words': text, 'scope': 'global'}
        grant_file = self.state / 'remember-grant.json'
        grant_file.write_text(json.dumps(grant))
        # Metadata absent, wrong or malformed must fail closed even for valid tool arguments.
        for metadata in (None, {}, {'threadId': 'child'}, {'sessionId': 'parent'}, 'parent'):
            result = self.call_notes(args, metadata)
            self.assertTrue(result.get('isError'), result)
            self.assertEqual(json.loads(grant_file.read_text()), grant)
            self.assertFalse((self.base / 'charter.json').exists())
        result = self.call_notes(args, {'threadId': 'parent'})
        self.assertFalse(result.get('isError'), result)
        entries = json.loads((self.base / 'charter.json').read_text())
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['text'], text)
        self.assertEqual(json.loads(grant_file.read_text()), {'until': 0})
        # A replay cannot keep the same instruction twice.
        self.assertTrue(self.call_notes(args, {'threadId': 'parent'}).get('isError'))
        self.assertEqual(json.loads((self.base / 'charter.json').read_text()), entries)

    def test_missing_parent_file_refuses_parent_only_mode(self):
        (self.state / 'thread.json').unlink()
        result = self.call_notes({'text': 'x', 'permit': 'x'}, {'threadId': 'parent'})
        self.assertIn('only the parent insideman session may call this tool', result['content'][0]['text'])


if __name__ == '__main__':
    unittest.main()
