import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / 'plugin' / 'bin'
sys.path.insert(0, str(BIN))
import bridge
import codex_insideman as cc


class ModelDefaultsTest(unittest.TestCase):
    def test_resident_and_attach_agree_on_defaults_and_environment_overrides(self):
        for env, model, effort in [
            ({}, 'gpt-6.2-astra', 'high'),
            ({'INSIDEMAN_CODEX_MODEL': '', 'INSIDEMAN_CODEX_EFFORT': ''}, 'gpt-6.2-astra', 'high'),
            ({'INSIDEMAN_CODEX_MODEL': 'gpt-6.2-sol'}, 'gpt-6.2-sol', 'high'),
            ({'INSIDEMAN_CODEX_EFFORT': 'xhigh'}, 'gpt-6.2-astra', 'xhigh'),
            ({'INSIDEMAN_CODEX_MODEL': 'gpt-6.2-sol', 'INSIDEMAN_CODEX_EFFORT': 'medium'}, 'gpt-6.2-sol', 'medium'),
        ]:
            with self.subTest(env=env), tempfile.TemporaryDirectory() as session, patch.dict(os.environ, env, clear=True), patch.object(cc, 'user_mcp_servers', return_value=[]):
                state = Path(cc.state_dir(session))
                state.mkdir(parents=True)
                params = cc.thread_params(session, '/project', '')
                self.assertEqual(params['model'], model)
                self.assertEqual(params['config']['model_reasoning_effort'], effort)
                bridge.write_attach_info(str(state), 'codex')
                saved = json.loads((state / 'attach.json').read_text())
                self.assertEqual((saved['model'], saved['effort']), (model, effort))
                argv = cc.attach_argv(session, '/project', '', 'parent', '')
                self.assertEqual(argv[argv.index('-m') + 1], model)
                self.assertIn(f'model_reasoning_effort={json.dumps(effort)}', argv)

    def test_session_override_and_reset_restore_the_bridge_environment_or_defaults(self):
        for env, model, effort in [
            ({}, 'gpt-6.2-astra', 'high'),
            ({'INSIDEMAN_CODEX_MODEL': 'gpt-6.2-sol', 'INSIDEMAN_CODEX_EFFORT': 'medium'}, 'gpt-6.2-sol', 'medium'),
        ]:
            with self.subTest(env=env), tempfile.TemporaryDirectory() as session, patch.dict(os.environ, env, clear=True):
                state = Path(cc.state_dir(session))
                state.mkdir(parents=True)
                cop = bridge.CodexInsideman(session, str(state), '/project', -1, '/sent', '/inbox')
                other_model = 'gpt-6.2-sol' if model == 'gpt-6.2-astra' else 'gpt-6.2-astra'
                for choice, expected in [
                    ({'effort': 'low'}, (model, 'low')),
                    ({'model': other_model}, (other_model, effort)),
                    ({'model': other_model, 'effort': 'xhigh'}, (other_model, 'xhigh')),
                    ({}, (model, effort)),
                ]:
                    (state / 'model.json').write_text(json.dumps(choice))
                    # The bridge reads settings before starting its process. Do not launch a real Codex session.
                    with patch.object(bridge.subprocess, 'Popen', side_effect=OSError('test')), patch.object(bridge, 'emit'):
                        cop.start()
                    self.assertEqual((cc.model(), cc.effort()), expected)


if __name__ == '__main__':
    unittest.main()
