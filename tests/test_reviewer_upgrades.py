import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

BIN = Path(__file__).resolve().parents[1] / 'plugin' / 'bin'
PROMPTS = Path(__file__).resolve().parents[1] / 'plugin' / 'prompts'
sys.path.insert(0, str(BIN))
import bridge
import codex_insideman as cc

EXPECTED_KINDS = [
    'unsupported_claim',
    'dropped_instruction',
    'weakened_test',
    'misread_result',
    'missed_case',
    'reply_quality',
    'ungrounded_caution',
    'misinterpreted_intent',
    'silent_override',
]


class NotesMcpSchemaTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.session = self.base / 'sessions' / 'main'
        self.state = self.session / 'state' / 'codex'
        self.state.mkdir(parents=True)
        (self.state / 'thread.json').write_text(json.dumps({'threadId': 'parent'}))

    def rpc(self, method, params=None, profile_json='', backend='codex', parent_only=False):
        argv = [sys.executable, str(BIN / 'notes_mcp.py'), str(self.session), '/project', profile_json, backend]
        if parent_only:
            argv.append('parent-only')
        request = {'jsonrpc': '2.0', 'id': 1, 'method': method}
        if params is not None:
            request['params'] = params
        result = subprocess.run(argv, input=json.dumps(request) + '\n', text=True, capture_output=True, check=True)
        return json.loads(result.stdout)['result']

    def test_default_schema_exposes_all_nine_kinds_and_matches_output_schema(self):
        tools = self.rpc('tools/list')['tools']
        send_note = next(t for t in tools if t['name'] == 'send_note')
        kinds = send_note['inputSchema']['properties']['kind']['enum']
        self.assertEqual(kinds, EXPECTED_KINDS)

        output_schema = json.loads((PROMPTS / 'output-schema.json').read_text(encoding='utf-8'))
        schema_kinds = output_schema['properties']['notes']['items']['properties']['kind']['enum']
        self.assertEqual(schema_kinds, EXPECTED_KINDS)

    def test_accepts_new_kinds_and_rejects_unknown_kind(self):
        for kind in ('ungrounded_caution', 'misinterpreted_intent', 'silent_override'):
            with self.subTest(kind=kind):
                res = self.rpc(
                    'tools/call',
                    {
                        'name': 'send_note',
                        'arguments': {
                            'kind': kind,
                            'severity': 'concern',
                            'claim': f'Verified material issue for {kind}.',
                            'evidence': 'git diff shows an unmentioned behavioral override in runner.py:42',
                            'about_final_reply': False,
                        },
                    },
                )
                self.assertFalse(res.get('isError'), res)

        bad = self.rpc(
            'tools/call',
            {
                'name': 'send_note',
                'arguments': {
                    'kind': 'invented_kind',
                    'severity': 'concern',
                    'claim': 'Invalid kind test.',
                    'evidence': 'Enough evidence text to pass length validation cleanly.',
                    'about_final_reply': False,
                },
            },
        )
        self.assertTrue(bad.get('isError'), bad)
        self.assertIn('kind must be one of', bad['content'][0]['text'])

    def test_profile_override_replaces_default_nine_kinds(self):
        profile = self.base / 'profile.json'
        profile.write_text(json.dumps({'kinds': [{'name': 'custom_check'}, {'name': 'suggestion', 'wakes': False}]}))
        tools = self.rpc('tools/list', profile_json=str(profile))['tools']
        send_note = next(t for t in tools if t['name'] == 'send_note')
        self.assertEqual(send_note['inputSchema']['properties']['kind']['enum'], ['custom_check', 'suggestion'])

        rejected = self.rpc(
            'tools/call',
            {
                'name': 'send_note',
                'arguments': {
                    'kind': 'silent_override',
                    'severity': 'concern',
                    'claim': 'Should not be valid under custom profile.',
                    'evidence': 'Checked diff at file.py:10 and confirmed.',
                    'about_final_reply': False,
                },
            },
            profile_json=str(profile),
        )
        self.assertTrue(rejected.get('isError'), rejected)

    def test_parent_only_enforcement_blocks_subagent_calls_for_new_kinds(self):
        args = {
            'kind': 'silent_override',
            'severity': 'concern',
            'claim': 'Silent override found.',
            'evidence': 'Diff in train.py:18 added .detach() without reporting it.',
            'about_final_reply': False,
        }
        child = self.rpc('tools/call', {'name': 'send_note', 'arguments': args, '_meta': {'threadId': 'child'}}, parent_only=True)
        self.assertTrue(child.get('isError'), child)
        parent = self.rpc('tools/call', {'name': 'send_note', 'arguments': args, '_meta': {'threadId': 'parent'}}, parent_only=True)
        self.assertFalse(parent.get('isError'), parent)


class RulesHashRolloverTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.session = self.temp.name
        self.state = Path(cc.state_dir(self.session))
        self.inbox = self.state / 'inbox'
        self.sent = self.inbox / 'sent'
        self.sent.mkdir(parents=True)
        (self.state / 'system.md').write_text('Updated review rules.')
        self.record = self.state / 'thread.json'
        self.rules = self.state / 'rules.json'
        env = patch.dict(os.environ, {'INSIDEMAN_CODEX_PARALLEL_REVIEW': '0'})
        env.start()
        self.addCleanup(env.stop)
        servers = patch.object(cc, 'user_mcp_servers', return_value=[])
        servers.start()
        self.addCleanup(servers.stop)

    def write_record(self, **record):
        self.record.write_text(json.dumps(record))

    def write_rules_hash(self, rules_hash):
        self.rules.write_text(json.dumps({'rulesHash': rules_hash}))

    def make_cop(self):
        return bridge.CodexInsideman(self.session, str(self.state), '/project', -1, str(self.sent), str(self.inbox))

    def handshake(self, cop, new_id='replacement', supersede_hash=None):
        cop.parallel_review = cc.target_parallel_review(self.session)
        cop.proc = Mock()

        def answer(method, params, timeout=60):
            if method == 'thread/start':
                if supersede_hash is not None:
                    self.write_rules_hash(supersede_hash)
                return {'result': {'thread': {'id': new_id}}}
            return {'result': {}}

        with patch.object(cop, 'call', side_effect=answer) as call, patch.object(cop, 'write'), patch.object(bridge, 'emit') as emit:
            cop.handshake(cop.proc)
        return [args.args[0] for args in call.call_args_list], emit

    def test_first_thread_records_rules_hash_without_handoff(self):
        self.write_rules_hash('hash-v2')
        cop = self.make_cop()
        methods, emit = self.handshake(cop, new_id='fresh-thread')
        self.assertIn('thread/start', methods)
        self.assertNotIn('thread/resume', methods)
        record = json.loads(self.record.read_text())
        self.assertEqual(record['threadId'], 'fresh-thread')
        self.assertEqual(record['rulesHash'], 'hash-v2')
        self.assertNotIn('handoffPending', record)
        self.assertNotIn('handoffReason', record)
        self.assertFalse(cop.awaiting_handoff)
        emit.assert_called_once_with('ready', session_id='fresh-thread', new=True, fallback=False, parallel_review=False)

    def test_legacy_record_missing_rules_hash_rolls_over_with_rules_reason(self):
        self.write_record(threadId='legacy-thread', parallelReview=False)
        self.write_rules_hash('hash-v2')
        cop = self.make_cop()
        self.assertTrue(cop.switch_pending())
        err = io.StringIO()
        with patch('sys.stderr', err):
            self.assertEqual(cc.check_attach(self.session), 1)
        self.assertIn('updating to the new reviewer rules', err.getvalue())
        methods, emit = self.handshake(cop, new_id='rolled-thread')
        self.assertIn('thread/start', methods)
        self.assertNotIn('thread/resume', methods)
        record = json.loads(self.record.read_text())
        self.assertEqual(record['threadId'], 'rolled-thread')
        self.assertEqual(record['rulesHash'], 'hash-v2')
        self.assertEqual(record['previousThreadId'], 'legacy-thread')
        self.assertTrue(record['handoffPending'])
        self.assertEqual(record['handoffReason'], 'rules')
        ready = emit.call_args.kwargs
        self.assertEqual(ready['handoff'], 'legacy-thread')
        self.assertEqual(ready['handoffReason'], 'rules')
        self.assertEqual(ready['handoffToken'], cop.handoff_token)
        self.assertFalse(cop.switch_pending())

    def test_missing_rules_json_does_not_trigger_rollover(self):
        self.write_record(threadId='existing-thread', parallelReview=False)
        cop = self.make_cop()
        self.assertIsNone(cc.target_rules_hash(self.session))
        self.assertFalse(cc.rules_switch_pending(self.session))
        self.assertFalse(cop.switch_pending())
        self.assertEqual(cc.check_attach(self.session), 0)
        methods, emit = self.handshake(cop)
        self.assertIn('thread/resume', methods)
        self.assertNotIn('thread/start', methods)
        self.assertFalse(cop.awaiting_handoff)
        emit.assert_called_once_with('ready', session_id='existing-thread', new=False, fallback=False, parallel_review=False)

    def test_simultaneous_parallel_and_rules_change_performs_single_rollover(self):
        self.write_record(threadId='old-thread', parallelReview=False, rulesHash='hash-v1')
        (self.state / 'parallel.json').write_text(json.dumps({'enabled': True}))
        self.write_rules_hash('hash-v2')
        cop = self.make_cop()
        self.assertTrue(cop.switch_pending())
        err = io.StringIO()
        with patch('sys.stderr', err):
            self.assertEqual(cc.check_attach(self.session), 1)
        self.assertIn('changing modes', err.getvalue())
        methods, emit = self.handshake(cop, new_id='combined-thread')
        self.assertEqual(methods.count('thread/start'), 1)
        self.assertNotIn('thread/resume', methods)
        record = json.loads(self.record.read_text())
        self.assertEqual(record['threadId'], 'combined-thread')
        self.assertTrue(record['parallelReview'])
        self.assertEqual(record['rulesHash'], 'hash-v2')
        self.assertEqual(record['previousThreadId'], 'old-thread')
        self.assertTrue(record['handoffPending'])
        self.assertEqual(record['handoffReason'], 'parallel')
        self.assertFalse(cop.switch_pending())
        self.assertEqual(emit.call_args.kwargs['handoffReason'], 'parallel')

    def test_matching_rules_hash_resumes_existing_thread(self):
        self.write_record(threadId='current-thread', parallelReview=False, rulesHash='hash-v2')
        self.write_rules_hash('hash-v2')
        cop = self.make_cop()
        self.assertFalse(cop.switch_pending())
        self.assertEqual(cc.check_attach(self.session), 0)
        methods, emit = self.handshake(cop)
        self.assertIn('thread/resume', methods)
        self.assertNotIn('thread/start', methods)
        self.assertFalse(cop.awaiting_handoff)
        emit.assert_called_once_with('ready', session_id='current-thread', new=False, fallback=False, parallel_review=False)

    def test_changed_rules_hash_rolls_over_and_durable_handoff_clears_reason(self):
        self.write_record(threadId='old-thread', parallelReview=False, rulesHash='hash-v1')
        self.write_rules_hash('hash-v2')
        cop = self.make_cop()
        methods, _ = self.handshake(cop, new_id='new-thread')
        self.assertIn('thread/start', methods)
        self.assertEqual(cop.handoff_reason, 'rules')

        path = self.sent / f'handoff-{cop.handoff_token}.json'
        path.write_text('{}')
        cop.sent = [(str(path), 'turn-1')]
        cop.unprocessed = ['turn-1']
        with patch.object(bridge, 'emit'):
            cop.confirm('turn-1')
        record = json.loads(self.record.read_text())
        self.assertEqual(record['threadId'], 'new-thread')
        self.assertEqual(record['rulesHash'], 'hash-v2')
        self.assertNotIn('handoffPending', record)
        self.assertNotIn('handoffReason', record)
        self.assertFalse(cop.awaiting_handoff)
        self.assertIsNone(cop.handoff_reason)

    def test_superseded_rules_hash_during_start_preserves_old_record(self):
        self.write_record(threadId='old-thread', parallelReview=False, rulesHash='hash-v1')
        self.write_rules_hash('hash-v2')
        cop = self.make_cop()
        self.handshake(cop, new_id='stale-thread', supersede_hash='hash-v3')
        self.assertEqual(json.loads(self.record.read_text())['threadId'], 'old-thread')
        self.assertFalse(cop.ready)
        cop.proc.terminate.assert_called_once()

    def test_handoff_text_recognizes_revision_final_header_without_prefix_collision(self):
        msg = {'text': 'context', 'finalId': 'F2', 'finalText': 'FINAL F2'}
        revision_queued = {'type': 'activity', 'text': '## FINAL · final_id F2 · revision of F1 (addressing c1)\nreply'}
        self.assertEqual(bridge.handoff_text(msg, [('queued', revision_queued)]), 'context')
        other_queued = {'type': 'activity', 'text': '## FINAL · final_id F20 · revision of F19 (addressing c9)\nreply'}
        self.assertEqual(bridge.handoff_text(msg, [('queued', other_queued)]), 'context\n\nFINAL F2')


class SystemPromptVerificationGuidanceTest(unittest.TestCase):
    def test_subagent_and_external_source_verification_guidance_placement(self):
        text = (PROMPTS / 'insideman-system.md').read_text(encoding='utf-8')
        before_idx = text.index('## Before you write a note')
        code_idx = text.index('## Code changes')
        severity_idx = text.index('## Severity')
        final_idx = text.index('## The final reply')
        goal_idx = text.index("## The user's goal")

        before_section = text[before_idx:code_idx]
        code_section = text[code_idx:severity_idx]
        final_section = text[final_idx:goal_idx]

        # Promoted out of ## Code changes into ## Before you write a note so it covers plans, surveys, and code alike
        self.assertIn('subagents/agent-*.jsonl', before_section)
        self.assertIn('primary files it saved on disk', before_section)
        self.assertIn('When web search is available, spot-check high-stakes external claims', before_section)

        self.assertNotIn('subagents/agent-*.jsonl', code_section)
        self.assertIn('actual diff, surrounding code, and any relevant subagent transcripts', code_section)

        # Final-reply checklist covers material factual claims from delegated subagents or external references
        self.assertIn(
            'material factual claims drawn from delegated subagents or external references that justify a recommendation or user decision',
            final_section,
        )

    def test_ungrounded_caution_and_misinterpreted_intent_refinements(self):
        text = (PROMPTS / 'insideman-system.md').read_text(encoding='utf-8')
        kinds_section = text[text.index('## When to write a note'):text.index('## Materiality bar')]
        final_section = text[text.index('## The final reply'):text.index("## The user's goal")]

        caution_line = next(line for line in kinds_section.splitlines() if line.startswith('- `ungrounded_caution`:'))
        self.assertIn('carrying over an obsolete or artificial constraint from a different context', caution_line)
        self.assertIn('unverified "we should not try" refusals not backed by a real hazard', caution_line)
        self.assertIn('Do not flag justified workspace safety checks backed by real evidence, or valid engineering trade-offs.', caution_line)

        intent_line = next(line for line in kinds_section.splitlines() if line.startswith('- `misinterpreted_intent`:'))
        self.assertIn('catching and printing an error so a command exits 0 instead of fixing the root bug', intent_line)
        self.assertIn("reading a user's casual phrasing or scope narrowing so literally that it drops an essential piece of what the user wants or warns of a non-existent conflict", intent_line)
        self.assertIn('Distinguish **grounded intent inference**', intent_line)
        self.assertIn('Tie-breaker with `dropped_instruction`:', intent_line)

        self.assertNotIn('- whether the reply reflects `ungrounded_caution` or `misinterpreted_intent`.', final_section)
        self.assertIn(
            'whether the main agent imposed an unnecessary defensive constraint, carried over an obsolete limit, refused without a verified hazard (`ungrounded_caution`), '
            "or read the user's words so literally that it dropped an essential piece or invented a conflict (`misinterpreted_intent`) — "
            "checking against the user's ledger and actual environment limits, not only whether the reply matches the main agent's own script.",
            final_section,
        )

    def test_backend_replacement_anchors_remain_intact(self):
        text = (PROMPTS / 'insideman-system.md').read_text(encoding='utf-8')
        anchors = (
            'First write down every problem you suspect: in a file in your working directory, with Bash (the Write and Edit tools cannot write there), or, without Bash, in your own reply text (weaker: a compaction of your context may drop it).',
            'You may write only inside your own working directory (your cwd), with Bash, for your own notes and research.',
            'Without git or without Bash, read the changed files.',
        )
        for anchor in anchors:
            with self.subTest(anchor=anchor[:40]):
                self.assertIn(anchor, text)


if __name__ == '__main__':
    unittest.main()
