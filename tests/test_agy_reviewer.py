import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / 'plugin' / 'bin'
sys.path.insert(0, str(BIN))
import agy_insideman as ac
import bridge


def wait_until(predicate, timeout=5.0, interval=0.02):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class AgyModelNormalizationTest(unittest.TestCase):
    def test_defaults_and_normalize_model_effort(self):
        self.assertEqual(ac.MODEL_DEFAULT, 'gemini-4-neon')
        self.assertEqual(ac.EFFORT_DEFAULT, 'xhigh')
        cases = [
            ('gemini-4-neon', 'xhigh', ('gemini-4-neon', 'xhigh')),
            ('gemini-4-neon-xhigh', 'xhigh', ('gemini-4-neon', 'xhigh')),
            ('gemini-4-neon-high', 'xhigh', ('gemini-4-neon', 'xhigh')),
            ('gemini-4-neon-medium', 'LOW', ('gemini-4-neon', 'low')),
            ('gemini-4-neon-high', '', ('gemini-4-neon-high', None)),
            ('gemini-4-neon-high', None, ('gemini-4-neon-high', None)),
            ('gemini-pro-orchestrator', 'xhigh', ('gemini-pro-orchestrator', None)),
            ('gemini-pro-orchestrator-neon', 'high', ('gemini-pro-orchestrator-neon', None)),
            ('claude-opus-5-5-medium', 'high', ('claude-opus-5-5', 'high')),
            ('', 'xhigh', ('gemini-4-neon', 'xhigh')),
        ]
        for raw_model, raw_effort, expected in cases:
            with self.subTest(model=raw_model, effort=raw_effort):
                self.assertEqual(ac.normalize_model_effort(raw_model, raw_effort), expected)

    def test_stream_and_attach_argv_apply_normalization_and_defaults(self):
        with tempfile.TemporaryDirectory() as session:
            with patch.dict(os.environ, {}, clear=True):
                s_argv = ac.stream_argv(session)
                self.assertIn('--input-format', s_argv)
                self.assertIn('stream-json', s_argv)
                self.assertEqual(s_argv[s_argv.index('--model') + 1], 'gemini-4-neon')
                self.assertEqual(s_argv[s_argv.index('--effort') + 1], 'xhigh')
                self.assertEqual(s_argv[s_argv.index('--agent') + 1], 'insideman-reviewer')
                self.assertIn('--sandbox', s_argv)
                self.assertEqual(s_argv[s_argv.index('--settings') + 1], ac.settings_path(session))
                self.assertNotIn('--conversation', s_argv)

                s_resume = ac.stream_argv(session, thread_id='conv-123', model_name='gemini-4-neon-high', effort_name='xhigh')
                self.assertEqual(s_resume[s_resume.index('--model') + 1], 'gemini-4-neon')
                self.assertEqual(s_resume[s_resume.index('--effort') + 1], 'xhigh')
                self.assertEqual(s_resume[s_resume.index('--conversation') + 1], 'conv-123')

                orch_argv = ac.stream_argv(session, model_name='gemini-pro-orchestrator-neon', effort_name='xhigh')
                self.assertEqual(orch_argv[orch_argv.index('--model') + 1], 'gemini-pro-orchestrator-neon')
                self.assertNotIn('--effort', orch_argv)

                a_argv = ac.attach_argv(session, 'conv-123', prompt='hello', model_name='gemini-4-neon-high', effort_name='')
                self.assertEqual(a_argv[a_argv.index('-r') + 1], 'conv-123')
                self.assertEqual(a_argv[a_argv.index('--model') + 1], 'gemini-4-neon-high')
                self.assertNotIn('--effort', a_argv)
                self.assertEqual(a_argv[a_argv.index('-i') + 1], 'hello')

    def test_resolve_env_model_effort_handles_unset_suffixed_and_explicit_empty(self):
        cases = [
            ({}, ('gemini-4-neon', 'xhigh'), True),
            ({'INSIDEMAN_AGY_MODEL': 'gemini-4-carbon-high'}, ('gemini-4-carbon', 'high'), True),
            ({'INSIDEMAN_AGY_MODEL': 'gemini-4-neon-low'}, ('gemini-4-neon', 'low'), True),
            ({'INSIDEMAN_AGY_MODEL': 'gemini-4-carbon'}, ('gemini-4-carbon', 'xhigh'), True),
            ({'INSIDEMAN_AGY_MODEL': 'gemini-4-carbon-high', 'INSIDEMAN_AGY_EFFORT': ''}, ('gemini-4-carbon-high', ''), False),
            ({'INSIDEMAN_AGY_EFFORT': ''}, ('gemini-4-neon', ''), False),
            ({'INSIDEMAN_AGY_MODEL': 'gemini-4-carbon-low', 'INSIDEMAN_AGY_EFFORT': 'xhigh'}, ('gemini-4-carbon', 'xhigh'), True),
            ({'INSIDEMAN_AGY_MODEL': 'gemini-pro-orchestrator-neon'}, ('gemini-pro-orchestrator-neon', ''), False),
            ({'INSIDEMAN_AGY_MODEL': 'gemini-pro-orchestrator-neon', 'INSIDEMAN_AGY_EFFORT': 'xhigh'}, ('gemini-pro-orchestrator-neon', ''), False),
        ]
        with tempfile.TemporaryDirectory() as session:
            for env_vars, expected, expect_effort_flag in cases:
                with self.subTest(env=env_vars), patch.dict(os.environ, env_vars, clear=True):
                    self.assertEqual(ac.resolve_env_model_effort(), expected)
                    self.assertEqual((ac.model(), ac.effort()), expected)
                    s_argv = ac.stream_argv(session)
                    a_argv = ac.attach_argv(session, 'conv-1')
                    self.assertEqual(s_argv[s_argv.index('--model') + 1], expected[0])
                    self.assertEqual(a_argv[a_argv.index('--model') + 1], expected[0])
                    if expect_effort_flag:
                        self.assertEqual(s_argv[s_argv.index('--effort') + 1], expected[1])
                        self.assertEqual(a_argv[a_argv.index('--effort') + 1], expected[1])
                    else:
                        self.assertNotIn('--effort', s_argv)
                        self.assertNotIn('--effort', a_argv)

    def test_env_whitelist_keeps_real_home_and_agy_vars_and_strips_claude_vars(self):
        sample_env = {
            'HOME': '/home/realuser',
            'PATH': '/usr/bin:/bin',
            'USER': 'realuser',
            'LANG': 'C.UTF-8',
            'TERM': 'xterm-256color',
            'TMPDIR': '/tmp',
            'AGY_CLI_MODEL_API_MAX_RETRIES': '5',
            'GEMINI_API_KEY': 'test-key',
            'AGY_ADC_AUTH': '1',
            'GOOGLE_CLOUD_PROJECT': 'proj-1',
            'GOOGLE_CLOUD_LOCATION': 'us-central1',
            'CLAUDECODE': '1',
            'CLAUDE_CODE_MESSAGING_SOCKET': '/tmp/sock',
            'OPENAI_API_KEY': 'should-not-leak',
            'CUDA_VISIBLE_DEVICES': '0,1',
        }
        with patch.dict(os.environ, sample_env, clear=True):
            got = ac.env()
        self.assertEqual(got['HOME'], '/home/realuser')
        self.assertEqual(got['AGY_CLI_MODEL_API_MAX_RETRIES'], '5')
        self.assertEqual(got['GEMINI_API_KEY'], 'test-key')
        self.assertEqual(got['AGY_ADC_AUTH'], '1')
        self.assertEqual(got['GOOGLE_CLOUD_PROJECT'], 'proj-1')
        self.assertEqual(got['GOOGLE_CLOUD_LOCATION'], 'us-central1')
        self.assertEqual(got['CUDA_VISIBLE_DEVICES'], '')
        self.assertEqual(got['INSIDEMAN_CHILD'], '1')
        self.assertEqual(got['AGY_CLI_DISABLE_AUTO_UPDATE'], 'true')
        self.assertNotIn('CLAUDECODE', got)
        self.assertNotIn('CLAUDE_CODE_MESSAGING_SOCKET', got)
        self.assertNotIn('OPENAI_API_KEY', got)

    def test_attach_info_and_session_model_override(self):
        with tempfile.TemporaryDirectory() as session:
            state = Path(ac.state_dir(session))
            state.mkdir(parents=True)
            with patch.dict(os.environ, {'INSIDEMAN_AGY_MODEL': 'gemini-4-carbon', 'INSIDEMAN_AGY_EFFORT': 'medium'}, clear=True):
                bridge.write_attach_info(str(state), 'agy')
                saved = json.loads((state / 'attach.json').read_text())
                self.assertEqual((saved['model'], saved['effort']), ('gemini-4-carbon', 'medium'))
                (state / 'system.md').write_text('System rules.')
                cop = bridge.AgyInsideman(session, str(state), '/project', -1, '/sent', '/inbox')
                (state / 'model.json').write_text(json.dumps({'model': 'gemini-4-neon', 'effort': 'low'}))
                with patch.object(bridge.subprocess, 'Popen', side_effect=OSError('no binary')), patch.object(bridge, 'emit'):
                    cop.start()
                self.assertEqual((ac.model(), ac.effort()), ('gemini-4-neon', 'low'))
                (state / 'model.json').write_text('{}')
                with patch.object(bridge.subprocess, 'Popen', side_effect=OSError('no binary')), patch.object(bridge, 'emit'):
                    cop.start()
                self.assertEqual((ac.model(), ac.effort()), ('gemini-4-carbon', 'medium'))

            # Suffixed INSIDEMAN_AGY_MODEL with unset INSIDEMAN_AGY_EFFORT survives model.json override/reset
            with patch.dict(os.environ, {'INSIDEMAN_AGY_MODEL': 'gemini-4-carbon-high'}, clear=True):
                bridge.write_attach_info(str(state), 'agy')
                saved = json.loads((state / 'attach.json').read_text())
                self.assertEqual((saved['model'], saved['effort']), ('gemini-4-carbon', 'high'))
                cop = bridge.AgyInsideman(session, str(state), '/project', -1, '/sent', '/inbox')
                (state / 'model.json').write_text(json.dumps({'model': 'gemini-4-neon', 'effort': 'low'}))
                with patch.object(bridge.subprocess, 'Popen', side_effect=OSError('no binary')), patch.object(bridge, 'emit'):
                    cop.start()
                self.assertEqual((ac.model(), ac.effort()), ('gemini-4-neon', 'low'))
                (state / 'model.json').write_text('{}')
                with patch.object(bridge.subprocess, 'Popen', side_effect=OSError('no binary')), patch.object(bridge, 'emit'):
                    cop.start()
                self.assertEqual((ac.model(), ac.effort()), ('gemini-4-carbon', 'high'))

            # Explicit empty INSIDEMAN_AGY_EFFORT="" is preserved across attach.json and model.json reset
            with patch.dict(os.environ, {'INSIDEMAN_AGY_EFFORT': ''}, clear=True):
                bridge.write_attach_info(str(state), 'agy')
                saved = json.loads((state / 'attach.json').read_text())
                self.assertEqual((saved['model'], saved['effort']), ('gemini-4-neon', ''))
                cop = bridge.AgyInsideman(session, str(state), '/project', -1, '/sent', '/inbox')
                (state / 'model.json').write_text(json.dumps({'model': 'gemini-4-carbon', 'effort': 'medium'}))
                with patch.object(bridge.subprocess, 'Popen', side_effect=OSError('no binary')), patch.object(bridge, 'emit'):
                    cop.start()
                self.assertEqual((ac.model(), ac.effort()), ('gemini-4-carbon', 'medium'))
                (state / 'model.json').write_text('{}')
                with patch.object(bridge.subprocess, 'Popen', side_effect=OSError('no binary')), patch.object(bridge, 'emit'):
                    cop.start()
                self.assertEqual((ac.model(), ac.effort()), ('gemini-4-neon', ''))


class AgyWorkspaceConfigTest(unittest.TestCase):
    def test_settings_json_enforces_sandbox_and_denies_credentials_and_user_mcp_servers(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / 'home'
            gemini_cfg = home / '.gemini' / 'config'
            gemini_cfg.mkdir(parents=True)
            (gemini_cfg / 'mcp_config.json').write_text(json.dumps({
                'mcpServers': {
                    'github': {'command': 'npx', 'args': ['github']},
                    'postgres': {'command': 'npx', 'args': ['pg']},
                    'notes': {'command': 'python3', 'args': ['ignore-me']},
                }
            }))
            session = Path(tmp) / 'session'
            state = Path(ac.state_dir(str(session)))
            state.mkdir(parents=True)
            (state / 'system.md').write_text('# Rules\nVerify independently.\n')
            main_cwd = '/work/demo-repo'
            with patch.dict(os.environ, {'HOME': str(home), 'INSIDEMAN_WEB_SEARCH': '0'}, clear=True):
                ac.write_workspace_config(str(session), main_cwd, '', parallel=False)

            settings = json.loads((state / 'settings.json').read_text())
            self.assertEqual(settings['agentMode'], 'accept-edits')
            self.assertEqual(settings['toolPermission'], 'proceed-in-sandbox')
            self.assertIs(settings['enableTerminalSandbox'], True)
            self.assertIs(settings['allowNonWorkspaceAccess'], False)
            self.assertIs(settings['disableSlashCommands'], True)
            self.assertEqual(settings['permissions']['allow'], ['read_file(*)', 'mcp(notes/*)'])
            for rule in settings['permissions']['allow']:
                self.assertFalse(rule.startswith('command('), f'command(*) must not be allowed: {rule}')

            deny = settings['permissions']['deny']
            for expected in [
                f'write_file({main_cwd})',
                f'write_file({ac.work_dir(str(session))}/.agents)',
                f'write_file({session}/state)',
                'read_url(*)',
                'execute_url(*)',
                f'read_file({home}/.ssh)',
                f'read_file({home}/.aws)',
                f'read_file({home}/.codex/auth.json)',
                f'read_file({home}/.gemini/antigravity-cli/antigravity-oauth-token)',
                f'read_file({main_cwd}/.env)',
                'mcp(github/*)',
                'mcp(postgres/*)',
            ]:
                self.assertIn(expected, deny)
            self.assertNotIn('mcp(notes/*)', deny)

    def test_agents_and_mcp_config_reflect_parallel_and_web_search_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = Path(tmp) / 'session'
            state = Path(ac.state_dir(str(session)))
            state.mkdir(parents=True)
            (state / 'system.md').write_text('# Reviewer prompt\nCheck everything.\n')
            work = Path(ac.work_dir(str(session)))
            reviewer_md = work / '.agents' / 'agents' / 'insideman-reviewer' / 'agent.md'
            worker_md = work / '.agents' / 'agents' / 'reviewer-worker' / 'agent.md'
            mcp_path = work / '.agents' / 'mcp_config.json'

            with patch.dict(os.environ, {'HOME': tmp, 'INSIDEMAN_WEB_SEARCH': '0'}, clear=True):
                ac.write_workspace_config(str(session), '/work/app', '', parallel=False)

            text_off = reviewer_md.read_text()
            self.assertIn('name: insideman-reviewer', text_off)
            self.assertIn('mainAgent: true', text_off)
            self.assertIn('subagent: false', text_off)
            self.assertIn('inheritCustomizations: false', text_off)
            self.assertIn('inheritMcp: true', text_off)
            self.assertIn('commandExecutionPolicy: sandbox', text_off)
            self.assertIn('  - read_file', text_off)
            self.assertIn('  - run_command', text_off)
            self.assertIn('  - manage_task', text_off)
            self.assertNotIn('  - search_web', text_off)
            self.assertNotIn('  - invoke_subagent', text_off)
            self.assertNotIn('  - edit_file', text_off)
            self.assertNotIn('  - write_file', text_off)
            self.assertNotIn(ac.AGY_PARALLEL_REVIEW_GUIDANCE, text_off)
            self.assertNotIn(ac.AGY_PARALLEL_WEB_SEARCH_GUIDANCE, text_off)
            self.assertFalse(worker_md.exists())

            mcp_off = json.loads(mcp_path.read_text())
            notes_off = mcp_off['mcpServers']['notes']
            self.assertEqual(notes_off['args'][-1], 'agy')
            self.assertNotIn('parent-only', notes_off['args'])
            self.assertEqual(set(notes_off['tools'].keys()), set(ac.NOTE_TOOL_NAMES))
            for tool_name in ac.NOTE_TOOL_NAMES:
                self.assertEqual(notes_off['tools'][tool_name], {'eager': True})

            # parallel=False with search=True adds search_web tool without parallel guidance
            with patch.dict(os.environ, {'HOME': tmp, 'INSIDEMAN_WEB_SEARCH': '1'}, clear=True):
                ac.write_workspace_config(str(session), '/work/app', '', parallel=False)
            text_search_only = reviewer_md.read_text()
            self.assertIn('  - search_web', text_search_only)
            self.assertNotIn('  - invoke_subagent', text_search_only)
            self.assertNotIn(ac.AGY_PARALLEL_REVIEW_GUIDANCE, text_search_only)
            self.assertNotIn(ac.AGY_PARALLEL_WEB_SEARCH_GUIDANCE, text_search_only)

            # parallel=True with search=False includes parallel guidance (multi-subagent syntheses + worker cleanup)
            # but omits web-search parallel guidance and search_web tool
            with patch.dict(os.environ, {'HOME': tmp, 'INSIDEMAN_WEB_SEARCH': '0'}, clear=True):
                ac.write_workspace_config(str(session), '/work/app', '', parallel=True)
            text_parallel_no_search = reviewer_md.read_text()
            self.assertNotIn('  - search_web', text_parallel_no_search)
            self.assertIn(ac.AGY_PARALLEL_REVIEW_GUIDANCE, text_parallel_no_search)
            self.assertIn('multi-subagent syntheses', text_parallel_no_search)
            self.assertIn('saved primary sources', text_parallel_no_search)
            self.assertIn('manage_subagents', text_parallel_no_search)
            self.assertNotIn(ac.AGY_PARALLEL_WEB_SEARCH_GUIDANCE, text_parallel_no_search)
            self.assertNotIn('search_web', text_parallel_no_search)

            # Seed a legacy static reviewer-worker/agent.md to verify write_workspace_config cleans it up
            worker_md.parent.mkdir(parents=True, exist_ok=True)
            worker_md.write_text('legacy static worker\n')

            with patch.dict(os.environ, {'HOME': tmp, 'INSIDEMAN_WEB_SEARCH': '1'}, clear=True):
                ac.write_workspace_config(str(session), '/work/app', '', parallel=True)

            text_on = reviewer_md.read_text()
            for expected in ('  - search_web', '  - invoke_subagent', '  - define_subagent', '  - manage_subagents', '  - send_message'):
                self.assertIn(expected, text_on)
            self.assertIn(ac.AGY_PARALLEL_REVIEW_GUIDANCE, text_on)
            self.assertIn(ac.AGY_PARALLEL_WEB_SEARCH_GUIDANCE, text_on)
            self.assertIn('define_subagent', text_on)
            self.assertIn('reviewer_worker', text_on)
            self.assertFalse(worker_md.exists())
            self.assertFalse(worker_md.parent.exists())

            # Idempotency: re-rendering an already-decorated body does not duplicate guidance blocks
            rerendered = ac.render_reviewer_agent(text_on.split('---\n\n', 1)[1], parallel=True, search=True)
            self.assertEqual(rerendered.count(ac.AGY_PARALLEL_REVIEW_GUIDANCE), 1)
            self.assertEqual(rerendered.count(ac.AGY_PARALLEL_WEB_SEARCH_GUIDANCE), 1)

            mcp_on = json.loads(mcp_path.read_text())
            self.assertEqual(mcp_on['mcpServers']['notes']['args'][-2:], ['agy', 'parent-only'])

            # Switching back to parallel=off removes subagent tools and strips parent-only
            with patch.dict(os.environ, {'HOME': tmp, 'INSIDEMAN_WEB_SEARCH': '0'}, clear=True):
                ac.write_workspace_config(str(session), '/work/app', '', parallel=False)
            self.assertFalse(worker_md.exists())
            text_off_again = reviewer_md.read_text()
            self.assertNotIn('  - invoke_subagent', text_off_again)
            self.assertNotIn('  - define_subagent', text_off_again)
            mcp_off_again = json.loads(mcp_path.read_text())
            self.assertEqual(mcp_off_again['mcpServers']['notes']['args'][-1], 'agy')
            self.assertNotIn('parent-only', mcp_off_again['mcpServers']['notes']['args'])

    def test_user_mcp_servers_fails_closed_on_corrupt_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / 'home'
            gemini_cfg = home / '.gemini' / 'config'
            gemini_cfg.mkdir(parents=True)
            cfg_file = gemini_cfg / 'mcp_config.json'

            # 0-byte or whitespace-only mcp_config.json (created by agy by default) has no user servers
            for empty_payload in ('', '   \n'):
                cfg_file.write_text(empty_payload)
                self.assertEqual(ac.user_mcp_servers(str(home)), [])

            for bad_payload in ('{invalid json', '[]', json.dumps({'mcpServers': ['not-a-dict']})):
                with self.subTest(payload=bad_payload):
                    cfg_file.write_text(bad_payload)
                    with self.assertRaises(RuntimeError):
                        ac.user_mcp_servers(str(home))

            # AgyInsideman.start() catches the fail-closed RuntimeError and records a start failure without launching agy
            session = Path(tmp) / 'session'
            state = Path(ac.state_dir(str(session)))
            state.mkdir(parents=True)
            (state / 'system.md').write_text('# Rules\n')
            cfg_file.write_text('{corrupt')
            events = []
            with (
                patch.dict(os.environ, {'HOME': str(home)}, clear=True),
                patch.object(bridge.subprocess, 'Popen') as mock_popen,
                patch.object(bridge, 'emit', side_effect=lambda ev, **kw: events.append((ev, kw))),
            ):
                cop = bridge.AgyInsideman(str(session), str(state), '/work/app', -1, '/sent', '/inbox')
                cop.start()
            mock_popen.assert_not_called()
            self.assertEqual(cop.start_failures, 1)
            self.assertTrue(any(ev == 'log' and 'workspace config failed:' in kw.get('text', '') for ev, kw in events), events)
            self.assertTrue(any(ev == 'exit' and kw.get('ready') is False for ev, kw in events), events)


class AgyNotesMcpParentOnlyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.session = self.base / 'sessions' / 'main'
        self.state = self.session / 'state' / 'agy'
        self.state.mkdir(parents=True)
        (self.state / 'thread.json').write_text(json.dumps({'threadId': 'agy-parent-1'}))

    def call_notes(self, name, args, metadata=None, parent_only=True):
        params = {'name': name, 'arguments': args}
        if metadata is not None:
            params['_meta'] = metadata
        argv = [sys.executable, str(BIN / 'notes_mcp.py'), str(self.session), '/project', '', 'agy']
        if parent_only:
            argv.append('parent-only')
        request = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': params}
        result = subprocess.run(argv, input=json.dumps(request) + '\n', text=True, capture_output=True, check=True)
        return json.loads(result.stdout)['result']

    def test_agy_lane_dir_and_parent_only_meta_enforcement(self):
        text = 'Always verify diff outputs before answering.'
        permit = 'agy-permit-token'
        grant = {
            'sha256': hashlib.sha256(permit.encode()).hexdigest(),
            'until': time.time() + 60,
            'words': text,
            'scope': 'global',
        }
        grant_file = self.state / 'remember-grant.json'
        grant_file.write_text(json.dumps(grant))

        bad_metas = [
            None,
            {},
            {'antigravity.google/conversation_id': 'child-1', 'antigravity.google/root_conversation_id': 'agy-parent-1', 'antigravity.google/parent_conversation_id': 'agy-parent-1'},
            {'antigravity.google/conversation_id': 'agy-parent-1', 'antigravity.google/root_conversation_id': 'agy-parent-1', 'antigravity.google/parent_conversation_id': 'other-root'},
            {'antigravity.google/conversation_id': 'agy-parent-1', 'antigravity.google/root_conversation_id': 'other-root'},
            {'antigravity.google/conversation_id': 'other-conv', 'antigravity.google/root_conversation_id': 'agy-parent-1'},
            {'threadId': 'agy-parent-1'},  # Codex-only field must NOT authorize agy calls
        ]
        for meta in bad_metas:
            with self.subTest(meta=meta):
                res = self.call_notes('remember_instruction', {'text': text, 'permit': permit, 'scope': 'global'}, metadata=meta)
                self.assertTrue(res.get('isError'), res)
                err_text = res['content'][0]['text']
                self.assertIn('only the parent insideman session', err_text)
                self.assertNotIn('Codex', err_text)
                self.assertEqual(json.loads(grant_file.read_text()), grant)
                self.assertFalse((self.base / 'charter.json').exists())

        good_meta = {
            'antigravity.google/conversation_id': 'agy-parent-1',
            'antigravity.google/root_conversation_id': 'agy-parent-1',
        }
        res = self.call_notes('remember_instruction', {'text': text, 'permit': permit, 'scope': 'global'}, metadata=good_meta)
        self.assertFalse(res.get('isError'), res)
        entries = json.loads((self.base / 'charter.json').read_text())
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['text'], text)
        self.assertEqual(json.loads(grant_file.read_text()), {'until': 0})
        self.assertTrue((self.state / 'kept.json').exists())

        # Successful remember_instruction spooled untruncated args with one-time permit stripped
        spooled = sorted((self.state / 'tool-calls').glob('*.json'))
        self.assertEqual(len(spooled), 1)
        spool_payload = json.loads(spooled[0].read_text())
        self.assertEqual(spool_payload['name'], 'remember_instruction')
        self.assertEqual(spool_payload['input'], {'text': text, 'scope': 'global'})
        self.assertNotIn('permit', spool_payload['input'])

    def test_agy_spools_untruncated_tool_args_and_bridge_consumes_them(self):
        long_evidence = 'file.py:10 ' + ('A' * 1100) + ' END_MARKER'
        good_meta = {
            'antigravity.google/conversation_id': 'agy-parent-1',
            'antigravity.google/root_conversation_id': 'agy-parent-1',
        }
        # Error call must NOT create a spool file
        err_res = self.call_notes(
            'send_note',
            {'kind': 'missed_case', 'severity': 'concern', 'claim': 'Short', 'evidence': 'too short', 'about_final_reply': False},
            metadata=good_meta,
        )
        self.assertTrue(err_res.get('isError'))
        self.assertFalse((self.state / 'tool-calls').exists())

        # Valid >512-char call writes a spool file with the full untruncated evidence
        res = self.call_notes(
            'send_note',
            {'kind': 'missed_case', 'severity': 'concern', 'claim': 'Long evidence test', 'evidence': long_evidence, 'about_final_reply': False},
            metadata=good_meta,
        )
        self.assertFalse(res.get('isError'), res)
        spooled = sorted((self.state / 'tool-calls').glob('*.json'))
        self.assertEqual(len(spooled), 1)

        # Bridge receives agy 1.5.21's 512-char truncated step_update and recovers full args from spool
        events = []
        cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', -1, '/sent', '/inbox')
        cop.thread_id = 'agy-parent-1'
        truncated_evidence = long_evidence[:512] + '…'
        with patch.object(bridge, 'emit', side_effect=lambda ev, **kw: events.append((ev, kw))):
            cop._handle_step_update({
                'event': 'step_update',
                'step_update': {
                    'conversation_id': 'agy-parent-1',
                    'step_index': 7,
                    'state': 'DONE',
                    'step_type': 'tool',
                    'tool_name': 'mcp_notes_send_note',
                    'tool_info': {
                        'name': 'mcp_notes_send_note',
                        'parameters': {
                            'kind': 'missed_case',
                            'severity': 'concern',
                            'claim': 'Long evidence test',
                            'evidence': truncated_evidence,
                            'about_final_reply': False,
                        },
                        'output': 'Sent.',
                    },
                },
            })
        tool_events = [kw for ev, kw in events if ev == 'tool']
        self.assertEqual(len(tool_events), 1)
        self.assertEqual(tool_events[0]['name'], 'send_note')
        self.assertEqual(tool_events[0]['input']['evidence'], long_evidence)
        self.assertTrue(tool_events[0]['input']['evidence'].endswith('END_MARKER'))
        self.assertEqual(list((self.state / 'tool-calls').glob('*.json')), [])

        # Interactive attach (state/agy/attached present) skips spooling
        attached_marker = self.state / 'attached'
        attached_marker.write_text('99999\n')
        try:
            attach_res = self.call_notes(
                'send_note',
                {'kind': 'missed_case', 'severity': 'concern', 'claim': 'Attach note', 'evidence': long_evidence, 'about_final_reply': False},
                metadata=good_meta,
            )
            self.assertFalse(attach_res.get('isError'), attach_res)
            self.assertEqual(list((self.state / 'tool-calls').glob('*')), [])
        finally:
            attached_marker.unlink()

        # Stale .json and .tmp spool files are cleared unconditionally on resumed start (thread.json populated with tid)
        (self.state / 'system.md').write_text('# Rules\n')
        self.assertTrue((self.state / 'thread.json').exists())
        stale_json = self.state / 'tool-calls' / '000000000000001-000001-1.json'
        stale_tmp = self.state / 'tool-calls' / '.000000000000002-000002-1.json.tmp'
        stale_json.write_text(json.dumps({'name': 'send_note', 'input': {'claim': 'stale'}}))
        stale_tmp.write_text('{"partial": ')
        with (
            patch.dict(os.environ, {'HOME': str(self.base)}, clear=True),
            patch.object(bridge.subprocess, 'Popen', side_effect=OSError('no binary')) as mock_popen,
            patch.object(bridge, 'emit'),
        ):
            cop.start()
        self.assertIn('--conversation', mock_popen.call_args.args[0])
        self.assertFalse(stale_json.exists())
        self.assertFalse(stale_tmp.exists())


class AgyBridgeStubTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.session = self.root / 'session'
        self.state = Path(ac.state_dir(str(self.session)))
        self.inbox = self.state / 'inbox'
        self.sent = self.inbox / 'sent'
        self.sent.mkdir(parents=True)
        (self.state / 'system.md').write_text('# Agy rules\nCheck carefully.\n')
        (self.state / 'rules.json').write_text(json.dumps({'rulesHash': 'aaaa1111bbbb2222'}))
        self.lock_file = open(self.state / 'bridge.lock', 'a+')
        self.addCleanup(self.lock_file.close)
        self.log_file = self.root / 'stub-stdin.jsonl'
        self.argv_file = self.root / 'stub-argv.json'
        self.stub = self.root / 'mock-agy'
        self._write_stub()

    def _write_stub(self):
        script = textwrap.dedent(f"""\
            #!{sys.executable}
            import json, os, sys, time
            argv = sys.argv[1:]
            with open({str(self.argv_file)!r}, "w", encoding="utf-8") as f:
                json.dump(argv, f)
            conv = None
            if "--conversation" in argv:
                conv = argv[argv.index("--conversation") + 1]
            else:
                conv = os.environ.get("MOCK_AGY_CONV_ID", "agy-conv-1")
            def out(obj):
                sys.stdout.write(json.dumps(obj) + "\\n")
                sys.stdout.flush()
            out({{"event": "init", "conversation_id": conv, "init": {{"cwd": os.getcwd(), "tools": ["read_file", "mcp_notes_send_note"]}}}})
            step = 0
            for raw in sys.stdin:
                raw = raw.strip()
                if not raw:
                    continue
                msg = json.loads(raw)
                with open({str(self.log_file)!r}, "a", encoding="utf-8") as f:
                    f.write(json.dumps(msg) + "\\n")
                content = ((msg.get("message") or {{}}).get("content") or "")
                if "SLOW_TURN" in content:
                    time.sleep(0.35)
                if "EMIT_NOTE" in content:
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "ACTIVE", "step_type": "tool", "tool_name": "mcp_notes_send_note", "tool_info": {{"name": "mcp_notes_send_note", "parameters": {{"kind": "missed_case"}}}}}}}})
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "tool", "tool_name": "mcp_notes_send_note", "tool_info": {{"name": "mcp_notes_send_note", "parameters": {{"kind": "missed_case", "severity": "concern", "claim": "Bug found", "evidence": "file.py:10 fails", "about_final_reply": False}}, "output": "Sent."}}}}}})
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "ERROR", "step_type": "tool", "tool_name": "mcp_notes_send_note", "tool_info": {{"name": "mcp_notes_send_note", "parameters": {{"kind": "missed_case", "claim": "Errored"}}, "error": {{"type": "mcp_error", "message": "Not done"}}}}}}}})
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": "subagent-conv", "step_index": step, "state": "DONE", "step_type": "tool", "tool_name": "mcp_notes_send_note", "tool_info": {{"name": "mcp_notes_send_note", "parameters": {{"kind": "missed_case", "claim": "Subagent note"}}}}}}}})
                if "EMIT_CHECKPOINT" in content:
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "checkpoint"}}}})
                status = "ERROR" if "FAIL_TURN" in content else "SUCCESS"
                res = {{"conversation_id": conv, "status": status, "response": "ok", "usage": {{"input_tokens": 500, "total_tokens": 600}}}}
                if status == "ERROR":
                    res["error"] = "simulated turn failure"
                out({{"event": "result", "result": res}})
        """)
        self.stub.write_text(script, encoding='utf-8')
        self.stub.chmod(self.stub.stat().st_mode | stat.S_IXUSR)

    def test_stream_json_lifecycle_wire_format_tools_checkpoint_and_busy_queuing(self):
        events = []

        def record_emit(event, **fields):
            events.append((event, fields))

        env = {
            'HOME': str(self.root),
            'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
            'INSIDEMAN_AGY_BIN': str(self.stub),
            'INSIDEMAN_AGY_PARALLEL_REVIEW': '0',
        }
        with patch.dict(os.environ, env, clear=True), patch.object(bridge, 'emit', side_effect=record_emit):
            cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
            try:
                cop.start()
                self.assertTrue(wait_until(lambda: cop.ready), f'events={events}')

                # Verify init persisted thread.json with threadId, rulesHash, parallelReview
                record = json.loads((self.state / 'thread.json').read_text())
                self.assertEqual(record['threadId'], 'agy-conv-1')
                self.assertEqual(record['rulesHash'], 'aaaa1111bbbb2222')
                self.assertIs(record['parallelReview'], False)
                self.assertEqual(events[0][0], 'ready')
                self.assertEqual(events[0][1]['session_id'], 'agy-conv-1')
                self.assertTrue(events[0][1]['new'])

                # Send a slow turn that emits DONE note, ERROR note, subagent note, and checkpoint
                m1 = self.inbox / '001.json'
                m1.write_text('{}')
                m2 = self.inbox / '002.json'
                m2.write_text('{}')
                m3 = self.inbox / '003.json'
                m3.write_text('{}')

                self.assertTrue(cop.send(str(m1), 'SLOW_TURN EMIT_NOTE EMIT_CHECKPOINT'))
                self.assertTrue(cop.busy)
                # While busy, sequential send MUST return False and leave files untouched in inbox
                self.assertFalse(cop.send(str(m2), 'QUEUED_A'))
                self.assertTrue(m2.exists())
                self.assertFalse(cop.send_batch([(str(m2), 'QUEUED_A'), (str(m3), 'QUEUED_B')]))
                self.assertTrue(m2.exists() and m3.exists())

                # Wait for turn 1 to finish
                self.assertTrue(wait_until(lambda: not cop.busy))
                self.assertEqual(cop.unprocessed, [])
                self.assertFalse((self.sent / '001.json').exists())

                tool_events = [f for e, f in events if e == 'tool']
                self.assertEqual(len(tool_events), 1, tool_events)
                self.assertEqual(tool_events[0]['name'], 'send_note')
                self.assertEqual(tool_events[0]['input']['claim'], 'Bug found')

                compacted_events = [f for e, f in events if e == 'compacted']
                self.assertEqual(len(compacted_events), 1)

                turn_ends = [f for e, f in events if e == 'turn_end']
                self.assertEqual(len(turn_ends), 1)
                self.assertFalse(turn_ends[0]['is_error'])
                self.assertEqual(turn_ends[0]['tokens'], 600)

                # Now idle: drain coalesced batch of m2 + m3 in one sequential turn
                self.assertTrue(cop.send_batch([(str(m2), 'QUEUED_A'), (str(m3), 'QUEUED_B')]))
                self.assertTrue(wait_until(lambda: not cop.busy and len([e for e, _ in events if e == 'turn_end']) == 2))
                self.assertFalse(m2.exists())
                self.assertFalse(m3.exists())

                # Verify exact stdin wire format: {"event": "user", "message": {"content": "..."}}
                wire_lines = [json.loads(line) for line in self.log_file.read_text().splitlines()]
                self.assertEqual(len(wire_lines), 2)
                self.assertEqual(wire_lines[0]['event'], 'user')
                self.assertIn('SLOW_TURN', wire_lines[0]['message']['content'])
                self.assertEqual(wire_lines[1], {'event': 'user', 'message': {'content': 'QUEUED_A\n\n---\n\nQUEUED_B'}})
            finally:
                cop.close()

    def test_cache_read_tokens_do_not_trigger_false_compaction_and_missing_cid_fails_closed(self):
        events = []
        cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
        with patch.object(bridge, 'emit', side_effect=lambda ev, **kw: events.append((ev, kw))):
            # Before thread_id is set, step_update with missing conversation_id fails closed
            cop._handle_step_update({
                'event': 'step_update',
                'step_update': {
                    'step_index': 1,
                    'state': 'DONE',
                    'step_type': 'tool',
                    'tool_name': 'mcp_notes_send_note',
                    'tool_info': {'name': 'mcp_notes_send_note', 'parameters': {'claim': 'missing cid'}},
                },
            })
            self.assertEqual(events, [])

            cop.thread_id = 'agy-conv-1'
            # Missing or mismatched conversation_id is ignored
            cop._handle_step_update({
                'event': 'step_update',
                'step_update': {'step_index': 2, 'state': 'DONE', 'step_type': 'checkpoint'},
            })
            cop._handle_step_update({
                'event': 'step_update',
                'step_update': {'conversation_id': 'other-conv', 'step_index': 3, 'state': 'DONE', 'step_type': 'checkpoint'},
            })
            self.assertEqual(events, [])

            # Step 1: cold prompt (30k uncached input tokens)
            cop._handle_step_update({
                'event': 'step_update',
                'step_update': {'conversation_id': 'agy-conv-1', 'step_index': 4, 'state': 'DONE', 'step_type': 'agent_response',
                                'usage': {'input_tokens': 30000, 'cache_read_tokens': 0}},
            })
            self.assertEqual(cop.last_prompt_tokens, 30000)
            self.assertEqual(events, [])

            # Step 2: warm cache hit (500 uncached + 29500 cached = 30000 total) must NOT trigger compaction
            cop._handle_step_update({
                'event': 'step_update',
                'step_update': {'conversation_id': 'agy-conv-1', 'step_index': 5, 'state': 'DONE', 'step_type': 'agent_response',
                                'usage': {'input_tokens': 500, 'cache_read_tokens': 29500}},
            })
            self.assertEqual(cop.last_prompt_tokens, 30000)
            self.assertEqual(events, [])

            # Step 3: genuine compaction (4000 + 2000 = 6000 < 50% of 30000) emits compacted once
            cop._handle_step_update({
                'event': 'step_update',
                'step_update': {'conversation_id': 'agy-conv-1', 'step_index': 6, 'state': 'DONE', 'step_type': 'agent_response',
                                'usage': {'input_tokens': 4000, 'cache_read_tokens': 2000}},
            })
            self.assertEqual([ev for ev, _ in events], ['compacted'])

    def test_pre_ready_error_result_and_missing_conversation_self_healing(self):
        # Mode 1: error in stdout `result` before `init` (no turn_end, planned=True, _force_new=True, then fresh fallback start)
        missing_stub = self.root / 'mock-agy-missing'
        missing_stub.write_text(textwrap.dedent(f"""\
            #!{sys.executable}
            import json, sys, time
            argv = sys.argv[1:]
            if "--conversation" in argv:
                cid = argv[argv.index("--conversation") + 1]
                if cid == "agy-missing-stdout":
                    sys.stdout.write(json.dumps({{"event": "result", "result": {{"status": "ERROR", "error": f"conversation {{cid}} not found"}}}}) + "\\n")
                    sys.stdout.flush()
                    sys.exit(1)
                if cid == "agy-missing-stderr":
                    time.sleep(0.15)
                    sys.stderr.write(f"fatal: conversation {{cid}} does not exist\\n")
                    sys.stderr.flush()
                    sys.exit(1)
            sys.stdout.write(json.dumps({{"event": "init", "conversation_id": "agy-fresh-1", "init": {{}}}}) + "\\n")
            sys.stdout.flush()
            for _ in sys.stdin:
                pass
        """), encoding='utf-8')
        missing_stub.chmod(missing_stub.stat().st_mode | stat.S_IXUSR)

        for old_cid in ('agy-missing-stdout', 'agy-missing-stderr'):
            with self.subTest(old_cid=old_cid):
                events = []
                (self.state / 'thread.json').write_text(json.dumps({
                    'threadId': old_cid,
                    'parallelReview': False,
                    'rulesHash': 'aaaa1111bbbb2222',
                }))
                env = {
                    'HOME': str(self.root),
                    'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
                    'INSIDEMAN_AGY_BIN': str(missing_stub),
                    'INSIDEMAN_AGY_PARALLEL_REVIEW': '0',
                }
                with patch.dict(os.environ, env, clear=True), patch.object(bridge, 'emit', side_effect=lambda ev, **kw: events.append((ev, kw))):
                    cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
                    try:
                        cop.start()
                        self.assertTrue(wait_until(lambda: any(ev == 'exit' for ev, _ in events)), f'events={events}')
                        self.assertFalse(any(ev == 'turn_end' for ev, _ in events), events)
                        exit_ev = next(kw for ev, kw in events if ev == 'exit')
                        self.assertIs(exit_ev.get('ready'), False)
                        self.assertIs(exit_ev.get('planned'), True)
                        self.assertTrue(cop._force_new)
                        self.assertEqual(cop.retry_at, 0.0)
                        if old_cid == 'agy-missing-stdout':
                            self.assertTrue(any(ev == 'log' and 'agy: init failed:' in kw.get('text', '') for ev, kw in events), events)
                        self.assertTrue(any(ev == 'log' and 'is gone; starting a new conversation' in kw.get('text', '') for ev, kw in events), events)

                        # Subsequent start self-heals with a fresh conversation and fallback=True
                        cop.start()
                        self.assertTrue(wait_until(lambda: cop.ready), f'events={events}')
                        ready_ev = next(kw for ev, kw in events if ev == 'ready')
                        self.assertEqual(ready_ev['session_id'], 'agy-fresh-1')
                        self.assertTrue(ready_ev['new'])
                        self.assertTrue(ready_ev['fallback'])
                    finally:
                        cop.close()

    def test_startup_and_silent_turn_timeout_watchdogs(self):
        hang_stub = self.root / 'mock-agy-hang'
        hang_stub.write_text(textwrap.dedent(f"""\
            #!{sys.executable}
            import json, os, sys, time
            if os.environ.get("MOCK_HANG_MODE") == "init":
                time.sleep(30)
                sys.exit(0)
            sys.stdout.write(json.dumps({{"event": "init", "conversation_id": "agy-hang-1", "init": {{}}}}) + "\\n")
            sys.stdout.flush()
            for raw in sys.stdin:
                if raw.strip():
                    time.sleep(30)
        """), encoding='utf-8')
        hang_stub.chmod(hang_stub.stat().st_mode | stat.S_IXUSR)

        # 1. Startup timeout watchdog
        events_init = []
        env_init = {
            'HOME': str(self.root),
            'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
            'INSIDEMAN_AGY_BIN': str(hang_stub),
            'INSIDEMAN_AGY_START_TIMEOUT': '0.2',
        }
        with patch.dict(os.environ, env_init, clear=True), patch.object(bridge, 'emit', side_effect=lambda ev, **kw: events_init.append((ev, kw))):
            cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
            orig_env = cop.cc.env
            try:
                with patch.object(cop.cc, 'env', side_effect=lambda: {**orig_env(), 'MOCK_HANG_MODE': 'init'}):
                    cop.start()
                self.assertTrue(wait_until(lambda: cop.check_timeouts(), timeout=3.0), f'events={events_init}')
                self.assertTrue(wait_until(lambda: not cop.alive(), timeout=3.0))
                self.assertTrue(any(ev == 'log' and 'timed out waiting for init' in kw.get('text', '') for ev, kw in events_init), events_init)
            finally:
                cop.close()

        # 2. Silent active-turn timeout watchdog requeues the unconfirmed inbox file
        events_turn = []
        env_turn = {
            'HOME': str(self.root),
            'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
            'INSIDEMAN_AGY_BIN': str(hang_stub),
            'INSIDEMAN_AGY_TURN_TIMEOUT': '0.2',
        }
        with patch.dict(os.environ, env_turn, clear=True), patch.object(bridge, 'emit', side_effect=lambda ev, **kw: events_turn.append((ev, kw))):
            cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
            try:
                cop.start()
                self.assertTrue(wait_until(lambda: cop.ready), f'events={events_turn}')
                m1 = self.inbox / '001-hang.json'
                m1.write_text('{}')
                self.assertTrue(cop.send(str(m1), 'hang forever'))
                self.assertTrue(cop.busy)
                self.assertFalse(m1.exists())
                self.assertTrue(wait_until(lambda: cop.check_timeouts(), timeout=3.0), f'events={events_turn}')
                self.assertTrue(wait_until(lambda: not cop.alive() and not cop.busy and m1.exists(), timeout=3.0), f'events={events_turn}')
                self.assertTrue(any(ev == 'log' and 'turn silent for' in kw.get('text', '') for ev, kw in events_turn), events_turn)
            finally:
                cop.close()

    def test_coalesce_activity_batch_preserves_permit_isolation_and_char_cap(self):
        a1 = ('/inbox/1.json', {'type': 'activity', 'text': 'first'})
        a2 = ('/inbox/2.json', {'type': 'activity', 'text': 'second'})
        perm = ('/inbox/3.json', {'type': 'activity', 'text': 'user msg', 'permit': {'words': 'user msg', 'scope': 'project'}})
        a3 = ('/inbox/4.json', {'type': 'activity', 'text': 'third'})

        self.assertEqual(
            bridge.coalesce_activity_batch([a1, a2, perm, a3]),
            [('/inbox/1.json', 'first'), ('/inbox/2.json', 'second')],
        )
        self.assertEqual(bridge.coalesce_activity_batch([perm, a1]), [])
        self.assertEqual(
            bridge.coalesce_activity_batch([a1, a2, a3], max_chars=8),
            [('/inbox/1.json', 'first')],
        )
        self.assertEqual(
            bridge.coalesce_activity_batch([('/inbox/big.json', {'type': 'activity', 'text': 'x' * 20}), a1], max_chars=10),
            [('/inbox/big.json', 'x' * 20)],
        )

    def test_rules_hash_and_parallel_rollover_handoff_and_check_attach(self):
        events = []

        def record_emit(event, **fields):
            events.append((event, fields))

        # Seed an existing conversation with old rulesHash
        (self.state / 'thread.json').write_text(json.dumps({
            'threadId': 'agy-old-1',
            'parallelReview': False,
            'rulesHash': '0000000000000000',
        }))
        env = {
            'HOME': str(self.root),
            'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
            'INSIDEMAN_AGY_BIN': str(self.stub),
            'INSIDEMAN_AGY_PARALLEL_REVIEW': '0',
        }
        with patch.dict(os.environ, env, clear=True), patch.object(bridge, 'emit', side_effect=record_emit):
            # check_attach refuses while rules rollover is pending
            err = io.StringIO()
            with patch('sys.stderr', err):
                self.assertEqual(ac.check_attach(str(self.session)), 1)
            self.assertIn('updating to the new reviewer rules', err.getvalue())

            cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
            try:
                self.assertTrue(cop.switch_pending())
                cop.start()
                self.assertTrue(wait_until(lambda: cop.ready), f'events={events}')

                argv_used = json.loads(self.argv_file.read_text())
                self.assertNotIn('--conversation', argv_used)  # rolled over to fresh conversation

                record = json.loads((self.state / 'thread.json').read_text())
                self.assertEqual(record['threadId'], 'agy-conv-1')
                self.assertEqual(record['previousThreadId'], 'agy-old-1')
                self.assertTrue(record['handoffPending'])
                self.assertEqual(record['handoffReason'], 'rules')
                self.assertEqual(record['rulesHash'], 'aaaa1111bbbb2222')
                self.assertTrue(cop.awaiting_handoff)

                ready = next(f for e, f in events if e == 'ready')
                self.assertEqual(ready['handoff'], 'agy-old-1')
                self.assertEqual(ready['handoffReason'], 'rules')
                token = ready['handoffToken']

                # Failed handoff turn keeps handoffPending=True
                bad_handoff = self.inbox / f'handoff-{token}.json'
                bad_handoff.write_text('{}')
                self.assertTrue(cop.send(str(bad_handoff), 'FAIL_TURN handoff context'))
                self.assertTrue(wait_until(lambda: not cop.busy))
                self.assertTrue(cop.awaiting_handoff)
                self.assertTrue(json.loads((self.state / 'thread.json').read_text()).get('handoffPending'))

                # Successful handoff turn clears handoffPending and allows check_attach -> 0
                ok_handoff = self.inbox / f'handoff-{token}.json'
                ok_handoff.write_text('{}')
                self.assertTrue(cop.send(str(ok_handoff), 'SUCCESS handoff context'))
                self.assertTrue(wait_until(lambda: not cop.busy and not cop.awaiting_handoff))
                cleared = json.loads((self.state / 'thread.json').read_text())
                self.assertNotIn('handoffPending', cleared)
                self.assertNotIn('handoffReason', cleared)
                self.assertEqual(ac.check_attach(str(self.session)), 0)

                # Toggling parallel mode makes switch_pending True and check_attach say changing modes
                (self.state / 'parallel.json').write_text(json.dumps({'enabled': True}))
                self.assertTrue(cop.switch_pending())
                err2 = io.StringIO()
                with patch('sys.stderr', err2):
                    self.assertEqual(ac.check_attach(str(self.session)), 1)
                self.assertIn('changing modes', err2.getvalue())
            finally:
                cop.close()

    def test_insideman_attach_script_preflight_for_agy(self):
        with tempfile.TemporaryDirectory() as cfg:
            sess = Path(cfg) / 'insideman' / 'sessions' / 'abcd1234-test'
            agy_state = sess / 'state' / 'agy'
            agy_state.mkdir(parents=True)
            (sess / 'state' / 'meta.json').write_text(json.dumps({
                'mainId': 'abcd1234-test',
                'insidemanId': 'claude-id',
                'started': False,
                'mainCwd': '/project',
                'insidemen': ['agy'],
            }))
            (agy_state / 'thread.json').write_text(json.dumps({
                'threadId': 'agy-conv-1',
                'parallelReview': False,
                'rulesHash': 'oldhash',
            }))
            (agy_state / 'rules.json').write_text(json.dumps({'rulesHash': 'newhash'}))

            env = dict(os.environ, CLAUDE_CONFIG_DIR=cfg)
            res = subprocess.run(
                ['/bin/bash', str(BIN / 'insideman-attach'), 'abcd1234', 'agy'],
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn('updating to the new reviewer rules', res.stderr)

            # Parallel mode pending -> changing modes
            (agy_state / 'parallel.json').write_text(json.dumps({'enabled': True}))
            res2 = subprocess.run(
                ['/bin/bash', str(BIN / 'insideman-attach'), 'abcd1234', 'agy'],
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(res2.returncode, 1)
            self.assertIn('changing modes', res2.stderr)

            # Unknown backend -> exit 2
            res3 = subprocess.run(
                ['/bin/bash', str(BIN / 'insideman-attach'), 'abcd1234', 'unknown'],
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(res3.returncode, 2)
            self.assertIn('claude, codex or agy', res3.stdout)

            # Successful attach preserves explicit empty effort "" from attach.json (omits --effort)
            (agy_state / 'parallel.json').unlink()
            (agy_state / 'rules.json').write_text(json.dumps({'rulesHash': 'oldhash'}))
            (agy_state / 'system.md').write_text('# Rules\n')
            captured_argv = Path(cfg) / 'attach-agy-argv.json'
            stub_attach_agy = Path(cfg) / 'stub-agy'
            stub_attach_agy.write_text(
                f'#!{sys.executable}\n'
                f'import json, sys\n'
                f'with open({str(captured_argv)!r}, "w", encoding="utf-8") as f:\n'
                f'    json.dump(sys.argv[1:], f)\n',
                encoding='utf-8',
            )
            stub_attach_agy.chmod(stub_attach_agy.stat().st_mode | stat.S_IXUSR)
            (agy_state / 'attach.json').write_text(json.dumps({
                'profile': '',
                'model': 'gemini-4-carbon-high',
                'effort': '',
                'agyBin': str(stub_attach_agy),
                'webSearch': '',
            }))
            env_attach = dict(os.environ, CLAUDE_CONFIG_DIR=cfg, HOME=cfg)
            env_attach.pop('INSIDEMAN_AGY_EFFORT', None)
            res4 = subprocess.run(
                ['/bin/bash', str(BIN / 'insideman-attach'), 'abcd1234', 'agy'],
                env=env_attach,
                text=True,
                capture_output=True,
            )
            self.assertEqual(res4.returncode, 0, res4.stderr + res4.stdout)
            argv_passed = json.loads(captured_argv.read_text())
            self.assertEqual(argv_passed[argv_passed.index('-r') + 1], 'agy-conv-1')
            self.assertEqual(argv_passed[argv_passed.index('--model') + 1], 'gemini-4-carbon-high')
            self.assertNotIn('--effort', argv_passed)


class AgyRunawayGuardTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.session = self.root / 'session'
        self.state = Path(ac.state_dir(str(self.session)))
        self.inbox = self.state / 'inbox'
        self.sent = self.inbox / 'sent'
        self.sent.mkdir(parents=True)
        (self.state / 'system.md').write_text('# Agy rules\nCheck carefully.\n')
        (self.state / 'rules.json').write_text(json.dumps({'rulesHash': 'aaaa1111bbbb2222'}))
        self.lock_file = open(self.state / 'bridge.lock', 'a+')
        self.addCleanup(self.lock_file.close)
        self.counter_file = self.root / 'conv-counter.txt'
        self.argv_log = self.root / 'argv-log.jsonl'
        self.stub = self.root / 'mock-agy-runaway'
        self._write_stub()

    def _write_stub(self):
        script = textwrap.dedent(f"""\
            #!{sys.executable}
            import json, os, sys, time
            argv = sys.argv[1:]
            with open({str(self.argv_log)!r}, "a", encoding="utf-8") as f:
                f.write(json.dumps(argv) + "\\n")
            if "--conversation" in argv:
                conv = argv[argv.index("--conversation") + 1]
            else:
                cnt = 0
                try:
                    with open({str(self.counter_file)!r}, encoding="utf-8") as f:
                        cnt = int(f.read().strip())
                except (OSError, ValueError):
                    cnt = 0
                cnt += 1
                with open({str(self.counter_file)!r}, "w", encoding="utf-8") as f:
                    f.write(str(cnt))
                conv = f"agy-conv-{{cnt}}"
            def out(obj):
                sys.stdout.write(json.dumps(obj) + "\\n")
                sys.stdout.flush()
            out({{"event": "init", "conversation_id": conv, "init": {{"cwd": os.getcwd()}}}})
            step = 0
            for raw in sys.stdin:
                raw = raw.strip()
                if not raw:
                    continue
                msg = json.loads(raw)
                content = ((msg.get("message") or {{}}).get("content") or "")
                step += 1
                out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "user_input"}}}})
                if "RUNAWAY_SPLIT_USER_REQUEST" in content:
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "ok\\n<USER_"}}}})
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "REQUEST>\\nsimulated turn"}}}})
                    time.sleep(30)
                    continue
                if "RUNAWAY_ACTIVITY_HEADER" in content:
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "ok\\n# Main session activity · steps 10-11 · it is idle\\n"}}}})
                    time.sleep(30)
                    continue
                if "LONG_THINKING_AND_TOOLS_OK" in content:
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "ACTIVE", "step_type": "thinking", "text_delta": "<USER_REQUEST> " + ("T" * 400)}}}})
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "thinking"}}}})
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "ACTIVE", "step_type": "agent_response", "thinking_delta": "<USER_REQUEST> " + ("R" * 400)}}}})
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "agent_response", "usage": {{"input_tokens": 100, "output_tokens": 200, "thinking_tokens": 190}}}}}})
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "ACTIVE", "step_type": "tool", "tool_name": "read_file", "tool_info": {{"name": "read_file", "parameters": {{"Path": "/tmp/a.txt", "note": "<USER_REQUEST> " + ("P" * 400)}}}}}}}})
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "tool", "tool_name": "read_file", "tool_info": {{"name": "read_file", "parameters": {{"Path": "/tmp/a.txt"}}, "output": "# Main session activity · steps 1-2\\n<USER_REQUEST>\\n" + ("O" * 400)}}}}}})
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "A" * 60}}}})
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "agent_response", "text_delta": ""}}}})
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command", "tool_info": {{"name": "run_command", "parameters": {{"CommandLine": "echo ok"}}}}}}}})
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "tool", "tool_name": "run_command", "tool_info": {{"name": "run_command", "output": "ok"}}}}}})
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "B" * 60}}}})
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "agent_response", "text_delta": ""}}}})
                    out({{"event": "result", "result": {{"conversation_id": conv, "status": "SUCCESS", "response": ("A" * 60) + ("B" * 60)}}}})
                    continue
                if "LONG_PLAIN_TEXT" in content:
                    step += 1
                    for _ in range(5):
                        out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "X" * 20}}}})
                    time.sleep(30)
                    continue
                if "LONG_PLAIN_FINISH" in content:
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "Z" * 120}}}})
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "agent_response", "text_delta": ""}}}})
                    out({{"event": "result", "result": {{"conversation_id": conv, "status": "SUCCESS", "response": "Z" * 120}}}})
                    continue
                if "SHORT_HALLUCINATION_AFTER_FINAL" in content:
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "tool", "tool_name": "mcp_notes_final_review_done", "tool_info": {{"name": "mcp_notes_final_review_done", "parameters": {{"final_id": "F1", "goal_status": "none"}}, "output": "Done."}}}}}})
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "agent_response", "text_delta": "Done.\\n<USER_REQUEST>\\nfake next prompt"}}}})
                    out({{"event": "result", "result": {{"conversation_id": conv, "status": "SUCCESS", "response": "Done.\\n<USER_REQUEST>\\nfake next prompt"}}}})
                    continue
                if "ACTIVE_HALLUCINATION_AFTER_NOTE" in content:
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "tool", "tool_name": "mcp_notes_send_note", "tool_info": {{"name": "mcp_notes_send_note", "parameters": {{"kind": "missed_case", "severity": "concern", "claim": "Bug", "evidence": "file.py:1 fails", "about_final_reply": False}}, "output": "Sent."}}}}}})
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "<USER_REQUEST>\\nrambling forever"}}}})
                    time.sleep(30)
                    continue
                if "SLOW_STREAMING_STALL" in content:
                    step += 1
                    for _ in range(100):
                        out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "a"}}}})
                        time.sleep(0.04)
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "agent_response", "text_delta": ""}}}})
                    out({{"event": "result", "result": {{"conversation_id": conv, "status": "SUCCESS", "response": "a" * 100}}}})
                    continue
                if "SLOW_STREAMING_SHORT" in content:
                    step += 1
                    for _ in range(10):
                        out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "a"}}}})
                        time.sleep(0.04)
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "agent_response", "text_delta": ""}}}})
                    out({{"event": "result", "result": {{"conversation_id": conv, "status": "SUCCESS", "response": "a" * 10}}}})
                    continue
                if "LONG_TOOL_ACTIVE" in content or "LONG_TOOL_RUNNING" in content:
                    st = "RUNNING" if "LONG_TOOL_RUNNING" in content else "ACTIVE"
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": st, "step_type": "tool", "tool_name": "run_command", "tool_info": {{"name": "run_command", "parameters": {{"CommandLine": "pytest"}}}}}}}})
                    time.sleep(0.45)
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "tool", "tool_name": "run_command", "tool_info": {{"name": "run_command", "output": "passed"}}}}}})
                    out({{"event": "result", "result": {{"conversation_id": conv, "status": "SUCCESS", "response": "ok"}}}})
                    continue
                if "CHILD_SUBAGENT_UPDATES" in content:
                    for i in range(6):
                        out({{"event": "step_update", "step_update": {{"conversation_id": "child-worker-1", "step_index": i + 1, "state": "DONE", "step_type": "tool", "tool_name": "read_file"}}}})
                        time.sleep(0.08)
                    out({{"event": "result", "result": {{"conversation_id": conv, "status": "SUCCESS", "response": "ok"}}}})
                    continue
                if "BACKGROUND_SUBAGENT_WAIT" in content:
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "ACTIVE", "step_type": "subagent", "tool_name": "invoke_subagent"}}}})
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "subagent", "tool_name": "invoke_subagent", "subagent_info": {{"subagents": [{{"type_name": "reviewer_worker", "conversation_id": "bg-sub-1"}}]}} }}}})
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "agent_response", "text_delta": "Waiting for worker.\\n"}}}})
                    time.sleep(0.45)
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "system_message"}}}})
                    step += 1
                    out({{"event": "step_update", "step_update": {{"conversation_id": conv, "step_index": step, "state": "DONE", "step_type": "tool", "tool_name": "manage_subagents", "tool_info": {{"name": "manage_subagents", "parameters": {{"Action": "kill", "ConversationIds": ["bg-sub-1"]}}, "output": "killed"}}}}}})
                    out({{"event": "result", "result": {{"conversation_id": conv, "status": "SUCCESS", "response": "ok"}}}})
                    continue
                out({{"event": "result", "result": {{"conversation_id": conv, "status": "SUCCESS", "response": "ok"}}}})
        """)
        self.stub.write_text(script, encoding='utf-8')
        self.stub.chmod(self.stub.stat().st_mode | stat.S_IXUSR)

    def _base_env(self, **extra):
        env = {
            'HOME': str(self.root),
            'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
            'INSIDEMAN_AGY_BIN': str(self.stub),
            'INSIDEMAN_AGY_PARALLEL_REVIEW': '0',
        }
        env.update(extra)
        return env

    def _read_argvs(self):
        return [json.loads(line) for line in self.argv_log.read_text().splitlines() if line.strip()]

    def test_mid_turn_runaway_markers_abort_rotate_and_requeue_without_start_failure(self):
        for trigger, marker_label in (
            ('RUNAWAY_SPLIT_USER_REQUEST', '<USER_REQUEST>'),
            ('RUNAWAY_ACTIVITY_HEADER', '# Main session activity'),
        ):
            with self.subTest(trigger=trigger):
                events = []
                # Fresh counter and thread record per subtest
                if self.counter_file.exists():
                    self.counter_file.unlink()
                if self.argv_log.exists():
                    self.argv_log.unlink()
                thread_file = self.state / 'thread.json'
                if thread_file.exists():
                    thread_file.unlink()

                with patch.dict(os.environ, self._base_env(), clear=True), patch.object(
                    bridge, 'emit', side_effect=lambda ev, **kw: events.append((ev, kw))
                ):
                    cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
                    try:
                        cop.start()
                        self.assertTrue(wait_until(lambda: cop.ready), f'events={events}')
                        self.assertEqual(cop.thread_id, 'agy-conv-1')

                        m1 = self.inbox / '001-act.json'
                        m1.write_text(json.dumps({'type': 'activity', 'text': trigger}))
                        self.assertTrue(cop.send(str(m1), trigger))

                        # Mid-turn abort: exits promptly (far under the stub's 30s sleep), requeues m1, no start_failure
                        self.assertTrue(wait_until(lambda: not cop.alive() and not cop.busy and m1.exists(), timeout=3.0), f'events={events}')
                        self.assertEqual(cop.start_failures, 0)
                        self.assertEqual(cop.retry_at, 0.0)
                        self.assertTrue(cop.switch_pending())
                        self.assertEqual(cop.runaway_rotations, 1)
                        self.assertTrue(any(ev == 'exit' and kw.get('planned') is True for ev, kw in events), events)
                        self.assertTrue(
                            any(ev == 'log' and 'runaway output detected' in kw.get('text', '') and marker_label in kw.get('text', '') for ev, kw in events),
                            events,
                        )

                        # Next start() rotates to a fresh conversation with handoffReason='runaway'
                        cop.start()
                        self.assertTrue(wait_until(lambda: cop.ready), f'events={events}')
                        self.assertEqual(cop.thread_id, 'agy-conv-2')
                        self.assertFalse(cop.switch_pending())
                        self.assertTrue(cop.awaiting_handoff)
                        self.assertEqual(cop.handoff_reason, 'runaway')

                        argvs = self._read_argvs()
                        self.assertEqual(len(argvs), 2)
                        self.assertNotIn('--conversation', argvs[1])

                        record = json.loads(thread_file.read_text())
                        self.assertEqual(record['threadId'], 'agy-conv-2')
                        self.assertEqual(record['previousThreadId'], 'agy-conv-1')
                        self.assertTrue(record['handoffPending'])
                        self.assertEqual(record['handoffReason'], 'runaway')

                        ready2 = [kw for ev, kw in events if ev == 'ready'][-1]
                        self.assertEqual(ready2['handoff'], 'agy-conv-1')
                        self.assertEqual(ready2['handoffReason'], 'runaway')
                        token = ready2['handoffToken']

                        err = io.StringIO()
                        with patch('sys.stderr', err):
                            self.assertEqual(ac.check_attach(str(self.session)), 1)
                        self.assertIn('resetting its conversation after a runaway or stalled turn', err.getvalue())

                        # Complete handoff turn -> clears handoffPending, allows check_attach -> 0
                        hf = self.inbox / f'handoff-{token}.json'
                        hf.write_text('{}')
                        self.assertTrue(cop.send(str(hf), 'clean handoff context'))
                        self.assertTrue(wait_until(lambda: not cop.busy and not cop.awaiting_handoff))
                        self.assertEqual(ac.check_attach(str(self.session)), 0)
                        # Clean handoff ack alone does NOT reset runaway_rotations (prevents poison-pill loop)
                        self.assertEqual(cop.runaway_rotations, 1)

                        # Clean ordinary turn resets runaway_rotations back to 0
                        self.assertTrue(cop.send(str(m1), 'CLEAN_TURN'))
                        self.assertTrue(wait_until(lambda: not cop.busy))
                        self.assertEqual(cop.runaway_rotations, 0)
                        self.assertFalse(m1.exists())
                    finally:
                        cop.close()

    def test_max_text_chars_guard_excludes_thinking_and_tool_payloads_and_resets_across_tools(self):
        events = []
        with patch.dict(os.environ, self._base_env(INSIDEMAN_AGY_MAX_TEXT_CHARS='80'), clear=True), patch.object(
            bridge, 'emit', side_effect=lambda ev, **kw: events.append((ev, kw))
        ):
            cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
            try:
                cop.start()
                self.assertTrue(wait_until(lambda: cop.ready), f'events={events}')

                # Long thinking + long tool params/outputs (with markers!) + two 60-char text segments split by a tool -> OK
                m1 = self.inbox / '001-safe.json'
                m1.write_text('{}')
                self.assertTrue(cop.send(str(m1), 'LONG_THINKING_AND_TOOLS_OK'))
                self.assertTrue(wait_until(lambda: not cop.busy, timeout=3.0), f'events={events}')
                self.assertTrue(cop.alive())
                self.assertFalse(cop.switch_pending())
                self.assertEqual(cop.runaway_rotations, 0)
                self.assertFalse(m1.exists())

                # Single non-tool plain assistant text segment exceeding 80 chars -> aborts and rotates
                m2 = self.inbox / '002-long.json'
                m2.write_text('{}')
                self.assertTrue(cop.send(str(m2), 'LONG_PLAIN_TEXT'))
                self.assertTrue(wait_until(lambda: not cop.alive() and not cop.busy and m2.exists(), timeout=3.0), f'events={events}')
                self.assertTrue(cop.switch_pending())
                self.assertEqual(cop.start_failures, 0)
                self.assertTrue(
                    any(ev == 'log' and 'plain assistant text exceeded 80 chars' in kw.get('text', '') for ev, kw in events),
                    events,
                )
            finally:
                cop.close()

        # INSIDEMAN_AGY_MAX_TEXT_CHARS=0 and -1 disable the character cap while markers still trigger
        for disable_val in ('0', '-1'):
            with self.subTest(disable_val=disable_val):
                events_dis = []
                with patch.dict(os.environ, self._base_env(INSIDEMAN_AGY_MAX_TEXT_CHARS=disable_val), clear=True), patch.object(
                    bridge, 'emit', side_effect=lambda ev, **kw: events_dis.append((ev, kw))
                ):
                    cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
                    try:
                        cop.start()
                        self.assertTrue(wait_until(lambda: cop.ready))
                        m3 = self.inbox / '003-disabled.json'
                        m3.write_text('{}')
                        self.assertTrue(cop.send(str(m3), 'LONG_PLAIN_FINISH'))
                        self.assertTrue(wait_until(lambda: not cop.busy, timeout=3.0), f'events={events_dis}')
                        self.assertTrue(cop.alive())
                        self.assertFalse(cop.switch_pending())
                    finally:
                        cop.close()

    def test_completed_short_hallucination_after_final_review_done_rotates_without_replay(self):
        events = []
        with patch.dict(os.environ, self._base_env(), clear=True), patch.object(
            bridge, 'emit', side_effect=lambda ev, **kw: events.append((ev, kw))
        ):
            cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
            try:
                cop.start()
                self.assertTrue(wait_until(lambda: cop.ready), f'events={events}')
                self.assertEqual(cop.thread_id, 'agy-conv-1')

                m1 = self.inbox / '001-final.json'
                m1.write_text('{}')
                self.assertTrue(cop.send(str(m1), 'SHORT_HALLUCINATION_AFTER_FINAL'))

                # Turn emits final_review_done and turn_end, confirms m1 (NO replay!), and terminates/rotates
                self.assertTrue(wait_until(lambda: not cop.alive() and not cop.busy, timeout=3.0), f'events={events}')
                self.assertFalse(m1.exists(), 'completed FINAL must NOT be requeued')
                self.assertFalse((self.sent / '001-final.json').exists())
                self.assertEqual(cop.unprocessed, [])
                self.assertEqual(cop.start_failures, 0)
                self.assertTrue(cop.switch_pending())
                self.assertTrue(any(ev == 'tool' and kw.get('name') == 'final_review_done' for ev, kw in events), events)
                self.assertTrue(any(ev == 'turn_end' and not kw.get('is_error') for ev, kw in events), events)
                self.assertTrue(any(ev == 'exit' and kw.get('planned') is True for ev, kw in events), events)

                # Subsequent start() opens a fresh conversation with handoffReason='runaway'
                cop.start()
                self.assertTrue(wait_until(lambda: cop.ready), f'events={events}')
                self.assertEqual(cop.thread_id, 'agy-conv-2')
                self.assertTrue(cop.awaiting_handoff)
                self.assertEqual(cop.handoff_reason, 'runaway')
                token = [kw for ev, kw in events if ev == 'ready'][-1]['handoffToken']
                hf = self.inbox / f'handoff-{token}.json'
                hf.write_text('{}')
                self.assertTrue(cop.send(str(hf), 'clean handoff'))
                self.assertTrue(wait_until(lambda: not cop.busy and not cop.awaiting_handoff))

                # Mid-turn ACTIVE hallucination AFTER send_note also confirms without replaying and rotates
                m2 = self.inbox / '002-note.json'
                m2.write_text('{}')
                self.assertTrue(cop.send(str(m2), 'ACTIVE_HALLUCINATION_AFTER_NOTE'))
                self.assertTrue(wait_until(lambda: not cop.alive() and not cop.busy, timeout=3.0), f'events={events}')
                self.assertFalse(m2.exists(), 'already-acted turn must NOT be requeued')
                self.assertTrue(cop.switch_pending())
                self.assertTrue(any(ev == 'tool' and kw.get('name') == 'send_note' for ev, kw in events), events)
            finally:
                cop.close()

    def test_non_tool_wall_clock_cap_fires_during_streaming_and_pauses_for_tools_and_subagents(self):
        # 1. Active stdout text streaming resets silence timer, yet non-tool wall-clock cap fires and rotates
        events = []
        env_cap = self._base_env(
            INSIDEMAN_AGY_NON_TOOL_TIMEOUT='0.25',
            INSIDEMAN_AGY_TURN_TIMEOUT='900',
            INSIDEMAN_AGY_MAX_TEXT_CHARS='0',
        )
        with patch.dict(os.environ, env_cap, clear=True), patch.object(
            bridge, 'emit', side_effect=lambda ev, **kw: events.append((ev, kw))
        ):
            cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
            try:
                cop.start()
                self.assertTrue(wait_until(lambda: cop.ready), f'events={events}')
                m1 = self.inbox / '001-stall.json'
                m1.write_text('{}')
                self.assertTrue(cop.send(str(m1), 'SLOW_STREAMING_STALL'))
                self.assertTrue(wait_until(lambda: cop.check_timeouts(), timeout=3.0), f'events={events}')
                self.assertTrue(wait_until(lambda: not cop.alive() and not cop.busy and m1.exists(), timeout=3.0), f'events={events}')
                self.assertEqual(cop.start_failures, 0)
                self.assertTrue(cop.switch_pending())
                self.assertTrue(
                    any(ev == 'log' and 'non-tool generation exceeded' in kw.get('text', '') for ev, kw in events),
                    events,
                )

                # Rotate and complete handoff
                cop.start()
                self.assertTrue(wait_until(lambda: cop.ready), f'events={events}')
                self.assertEqual(cop.handoff_reason, 'runaway')
                token = [kw for ev, kw in events if ev == 'ready'][-1]['handoffToken']
                hf = self.inbox / f'handoff-{token}.json'
                hf.write_text('{}')
                self.assertTrue(cop.send(str(hf), 'clean handoff'))
                self.assertTrue(wait_until(lambda: not cop.busy and not cop.awaiting_handoff))

                # 2. Active parent tools (ACTIVE and RUNNING), child subagent step_updates, and background subagent wait
                # must NOT be falsely killed by the 0.25s non-tool cap even though each runs > 0.45s.
                for idx, scenario in enumerate(('LONG_TOOL_ACTIVE', 'LONG_TOOL_RUNNING', 'CHILD_SUBAGENT_UPDATES', 'BACKGROUND_SUBAGENT_WAIT'), start=2):
                    with self.subTest(scenario=scenario):
                        msg_file = self.inbox / f'00{idx}-{scenario}.json'
                        msg_file.write_text('{}')
                        self.assertTrue(cop.send(str(msg_file), scenario))
                        while cop.busy:
                            self.assertFalse(cop.check_timeouts(), f'{scenario} should not trip non-tool cap; events={events}')
                            time.sleep(0.03)
                        self.assertTrue(cop.alive(), f'{scenario} unexpectedly terminated')
                        self.assertFalse(cop.switch_pending())
                        self.assertFalse(msg_file.exists())
            finally:
                cop.close()

        # 3. INSIDEMAN_AGY_NON_TOOL_TIMEOUT=0 disables the non-tool cap
        events_off = []
        env_off = self._base_env(
            INSIDEMAN_AGY_NON_TOOL_TIMEOUT='0',
            INSIDEMAN_AGY_TURN_TIMEOUT='900',
            INSIDEMAN_AGY_MAX_TEXT_CHARS='0',
        )
        with patch.dict(os.environ, env_off, clear=True), patch.object(
            bridge, 'emit', side_effect=lambda ev, **kw: events_off.append((ev, kw))
        ):
            cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
            try:
                cop.start()
                self.assertTrue(wait_until(lambda: cop.ready))
                m_off = self.inbox / '010-off.json'
                m_off.write_text('{}')
                self.assertTrue(cop.send(str(m_off), 'SLOW_STREAMING_SHORT'))
                while cop.busy:
                    self.assertFalse(cop.check_timeouts())
                    time.sleep(0.03)
                self.assertTrue(cop.alive())
                self.assertFalse(cop.switch_pending())
            finally:
                cop.close()

    def test_runaway_circuit_breaker_stops_infinite_rotation_and_resets_after_clean_turn(self):
        # Part 1: Poison-pill activity message triggers runaway across 3 rotations (even with clean intermediate handoff acks);
        # the 4th consecutive runaway trips the circuit breaker and halts automatic rotation.
        events = []
        with patch.dict(os.environ, self._base_env(), clear=True), patch.object(
            bridge, 'emit', side_effect=lambda ev, **kw: events.append((ev, kw))
        ):
            cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
            try:
                cop.start()
                self.assertTrue(wait_until(lambda: cop.ready), f'events={events}')
                poison = self.inbox / '001-poison.json'
                poison.write_text('{}')

                for expected_rot in range(1, bridge.AGY_MAX_RUNAWAY_ROTATIONS + 1):
                    self.assertTrue(cop.send(str(poison), 'RUNAWAY_SPLIT_USER_REQUEST'))
                    self.assertTrue(wait_until(lambda: not cop.alive() and not cop.busy and poison.exists(), timeout=3.0))
                    self.assertEqual(cop.runaway_rotations, expected_rot)
                    self.assertEqual(cop.start_failures, 0)
                    self.assertTrue(cop.switch_pending())

                    # Rotate to fresh conversation and complete handoff ack cleanly
                    cop.start()
                    self.assertTrue(wait_until(lambda: cop.ready))
                    token = [kw for ev, kw in events if ev == 'ready'][-1]['handoffToken']
                    hf = self.inbox / f'handoff-{token}.json'
                    hf.write_text('{}')
                    self.assertTrue(cop.send(str(hf), 'clean handoff'))
                    self.assertTrue(wait_until(lambda: not cop.busy and not cop.awaiting_handoff))
                    self.assertEqual(cop.runaway_rotations, expected_rot)

                # 4th consecutive runaway trips the circuit breaker
                self.assertTrue(cop.send(str(poison), 'RUNAWAY_SPLIT_USER_REQUEST'))
                self.assertTrue(wait_until(lambda: not cop.alive() and not cop.busy and poison.exists(), timeout=3.0))
                self.assertEqual(cop.runaway_rotations, bridge.AGY_MAX_RUNAWAY_ROTATIONS + 1)
                self.assertFalse(cop.switch_pending())
                self.assertEqual(cop.start_failures, bridge.MAX_START_FAILURES)
                self.assertTrue(
                    any(ev == 'log' and 'circuit breaker reached after 3 consecutive runaway rotations' in kw.get('text', '') for ev, kw in events),
                    events,
                )
            finally:
                cop.close()

        # Part 2: Runaways during handoff turns themselves also respect AGY_MAX_RUNAWAY_ROTATIONS and discard stale handoff files
        events_hf = []
        if self.counter_file.exists():
            self.counter_file.unlink()
        (self.state / 'thread.json').write_text(json.dumps({
            'threadId': 'agy-seed-1',
            'parallelReview': False,
            'rulesHash': 'aaaa1111bbbb2222',
            'previousThreadId': 'agy-orig-0',
            'handoffPending': True,
            'handoffReason': 'runaway',
        }))
        with patch.dict(os.environ, self._base_env(), clear=True), patch.object(
            bridge, 'emit', side_effect=lambda ev, **kw: events_hf.append((ev, kw))
        ):
            cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
            try:
                cop.start()
                self.assertTrue(wait_until(lambda: cop.ready), f'events={events_hf}')
                for rot in range(1, bridge.AGY_MAX_RUNAWAY_ROTATIONS + 2):
                    token = [kw for ev, kw in events_hf if ev == 'ready'][-1]['handoffToken']
                    hf = self.inbox / f'handoff-{token}.json'
                    hf.write_text('{}')
                    self.assertTrue(cop.send(str(hf), 'RUNAWAY_SPLIT_USER_REQUEST'))
                    self.assertTrue(wait_until(lambda: not cop.alive() and not cop.busy, timeout=3.0))
                    # Stale handoff file is discarded rather than requeued with an obsolete token
                    self.assertFalse(hf.exists())
                    if rot <= bridge.AGY_MAX_RUNAWAY_ROTATIONS:
                        self.assertTrue(cop.switch_pending())
                        cop.start()
                        self.assertTrue(wait_until(lambda: cop.ready))
                        # Preserves original context reference agy-orig-0 across failed handoff attempts
                        self.assertEqual([kw for ev, kw in events_hf if ev == 'ready'][-1]['handoff'], 'agy-orig-0')
                    else:
                        self.assertFalse(cop.switch_pending())
                        self.assertEqual(cop.start_failures, bridge.MAX_START_FAILURES)
            finally:
                cop.close()

    def test_handle_result_runaway_keeps_busy_until_exit_and_never_drops_unrelated_sent_messages(self):
        class FakeProc:
            def __init__(self):
                self.terminated = False
                self.planned = False

            def poll(self):
                return None

            def terminate(self):
                self.terminated = True

        events = []
        with patch.dict(os.environ, self._base_env(), clear=True), patch.object(
            bridge, 'emit', side_effect=lambda ev, **kw: events.append((ev, kw))
        ):
            cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
            fake_proc = FakeProc()
            turn1_sent = self.sent / '001-acted.json'
            other_sent = self.sent / '002-other.json'
            new_inbox = self.inbox / '003-new.json'
            turn1_sent.write_text('{}')
            other_sent.write_text('{}')
            new_inbox.write_text('{}')

            cop.proc = fake_proc
            cop.ready = True
            cop.busy = True
            cop.thread_id = 'agy-conv-1'
            cop.active_turn = 'agy-turn-1'
            cop.turn_acted = True
            cop._turn_runaway_reason = "runaway output detected (marker '<USER_REQUEST>' in plain assistant text)"
            cop.non_tool_since = time.time() - 5.0
            cop.sent = [(str(turn1_sent), 'agy-turn-1'), (str(other_sent), 'agy-turn-other')]
            cop.unprocessed = ['agy-turn-1', 'agy-turn-other']

            aborted = cop._handle_result(fake_proc, {'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'ok'}})
            self.assertTrue(aborted)
            self.assertTrue(fake_proc.terminated)
            self.assertTrue(fake_proc.planned)
            # busy stays True until on_exit so no new inbox message can enter the dying process
            self.assertTrue(cop.busy)
            self.assertTrue(cop.ready)
            self.assertEqual(cop.non_tool_since, 0.0)
            self.assertFalse(cop.send(str(new_inbox), 'should wait'))
            self.assertTrue(new_inbox.exists())
            self.assertFalse(cop.check_timeouts())
            # turn 1 was confirmed/removed, while unrelated sent file was NOT wiped
            self.assertFalse(turn1_sent.exists())
            self.assertTrue(other_sent.exists())

            # on_exit reports was_ready=True, clears busy, and requeues the unrelated sent file
            was_ready = cop.on_exit(fake_proc)
            self.assertTrue(was_ready)
            self.assertFalse(cop.busy)
            self.assertTrue((self.inbox / '002-other.json').exists())

    def test_check_timeouts_toctou_guard_skips_abort_when_tool_starts_or_turn_ends(self):
        class FakeProc:
            def __init__(self):
                self.terminated = False

            def poll(self):
                return None

            def terminate(self):
                self.terminated = True

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

        for race_kind in ('tool_started', 'turn_completed', 'subagent_refreshed'):
            with self.subTest(race_kind=race_kind):
                events = []
                env = self._base_env(INSIDEMAN_AGY_NON_TOOL_TIMEOUT='1.0', INSIDEMAN_AGY_TURN_TIMEOUT='900')
                with patch.dict(os.environ, env, clear=True), patch.object(
                    bridge, 'emit', side_effect=lambda ev, **kw: events.append((ev, kw))
                ):
                    cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
                    fake_proc = FakeProc()
                    cop.proc = fake_proc
                    cop.ready = True
                    cop.busy = True
                    cop.thread_id = 'agy-conv-1'
                    cop.last_output = time.time()
                    cop.non_tool_since = time.time() - 10.0

                    orig_abort = cop._abort_runaway

                    def racing_abort(*args, **kwargs):
                        if race_kind == 'tool_started':
                            cop.active_tool_steps.add(7)
                        elif race_kind == 'turn_completed':
                            cop.busy = False
                        elif race_kind == 'subagent_refreshed':
                            cop.non_tool_since = time.time()
                        return orig_abort(*args, **kwargs)

                    with patch.object(cop, '_abort_runaway', side_effect=racing_abort):
                        self.assertFalse(cop.check_timeouts())
                    self.assertFalse(fake_proc.terminated)
                    self.assertEqual(cop.runaway_rotations, 0)
                    self.assertFalse(getattr(fake_proc, '_runaway_handled', False))
                    self.assertEqual(events, [])

    def test_unrecognized_non_active_tool_state_clears_active_tool_steps(self):
        cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
        cop.thread_id = 'agy-conv-1'
        for idx, terminal_state in ((3, 'DENIED'), (4, 'REJECTED')):
            cop._handle_step_update({
                'event': 'step_update',
                'step_update': {'conversation_id': 'agy-conv-1', 'step_index': idx, 'state': 'ACTIVE', 'step_type': 'tool', 'tool_name': 'run_command'},
            })
            self.assertIn(idx, cop.active_tool_steps)
            cop._handle_step_update({
                'event': 'step_update',
                'step_update': {'conversation_id': 'agy-conv-1', 'step_index': idx, 'state': terminal_state, 'step_type': 'tool', 'tool_name': 'run_command'},
            })
            self.assertNotIn(idx, cop.active_tool_steps)
        self.assertEqual(cop.active_tool_steps, set())

    def test_thinking_clears_waiting_for_subagents_once_and_stringified_manage_subagents_params_parsed(self):
        cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
        cop.thread_id = 'agy-conv-1'
        cop.active_subagents = {'sub-a', 'sub-b'}
        cop.waiting_for_subagents = True
        cop.non_tool_since = 100.0

        # First parent thinking step clears waiting_for_subagents and resets non_tool_since
        cop._handle_step_update({
            'event': 'step_update',
            'step_update': {'conversation_id': 'agy-conv-1', 'step_index': 1, 'state': 'ACTIVE', 'step_type': 'thinking'},
        })
        self.assertFalse(cop.waiting_for_subagents)
        self.assertGreater(cop.non_tool_since, 100.0)

        # Subsequent thinking steps when not waiting must NOT reset non_tool_since
        earlier = cop.non_tool_since - 50.0
        cop.non_tool_since = earlier
        cop._handle_step_update({
            'event': 'step_update',
            'step_update': {'conversation_id': 'agy-conv-1', 'step_index': 2, 'state': 'ACTIVE', 'step_type': 'thinking'},
        })
        self.assertEqual(cop.non_tool_since, earlier)

        # Stringified JSON parameters on manage_subagents kill and kill_all are parsed cleanly
        cop._handle_step_update({
            'event': 'step_update',
            'step_update': {
                'conversation_id': 'agy-conv-1',
                'step_index': 3,
                'state': 'DONE',
                'step_type': 'tool',
                'tool_name': 'manage_subagents',
                'tool_info': {
                    'name': 'manage_subagents',
                    'parameters': json.dumps({'Action': 'kill', 'ConversationIds': ['sub-a']}),
                },
            },
        })
        self.assertEqual(cop.active_subagents, {'sub-b'})

        cop._handle_step_update({
            'event': 'step_update',
            'step_update': {
                'conversation_id': 'agy-conv-1',
                'step_index': 4,
                'state': 'DONE',
                'step_type': 'tool',
                'tool_name': 'manage_subagents',
                'tool_info': {
                    'name': 'manage_subagents',
                    'parameters': json.dumps({'Action': 'kill_all'}),
                },
            },
        })
        self.assertEqual(cop.active_subagents, set())

    def test_circuit_breaker_failed_message_and_terminate_proc_reaps_after_kill(self):
        cop = bridge.AgyInsideman(str(self.session), str(self.state), '/project', self.lock_file.fileno(), str(self.sent), str(self.inbox))
        cop.start_failures = bridge.MAX_START_FAILURES
        cop.runaway_rotations = 0
        self.assertEqual(bridge.failed_message(cop), f'the insideman failed to start {bridge.MAX_START_FAILURES} times in a row')

        cop.runaway_rotations = bridge.AGY_MAX_RUNAWAY_ROTATIONS + 1
        self.assertEqual(
            bridge.failed_message(cop),
            'the Antigravity insideman hit consecutive runaway turns; restart or resume to retry',
        )

        # _terminate_proc calls wait() again after kill() to reap stubborn child processes
        calls = []

        class StubbornProc:
            def terminate(self):
                calls.append('terminate')

            def wait(self, timeout=None):
                calls.append(('wait', timeout))
                if len([c for c in calls if isinstance(c, tuple) and c[0] == 'wait']) == 1:
                    raise subprocess.TimeoutExpired('agy', timeout)
                return -9

            def kill(self):
                calls.append('kill')

        bridge.AgyInsideman._terminate_proc(StubbornProc())
        self.assertEqual(calls, ['terminate', ('wait', 5), 'kill', ('wait', 5)])


if __name__ == '__main__':
    unittest.main()
