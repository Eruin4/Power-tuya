"""Offline rule fixtures and the checker CLI contract."""
import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location('antislop', ROOT / 'tools/antislop.py')
antislop = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(antislop)
FIXTURES = Path(__file__).with_name('fixtures')


class CheckerTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads(antislop.CONFIG.read_text())

    def scan(self, text, suffix='.py', config=None):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ('sample' + suffix)
            path.write_text(text)
            return antislop.Checker(config or self.config).scan(path)

    def test_one_fixture_per_rule(self):
        fixtures = list((FIXTURES / 'flag').iterdir())
        self.assertEqual({p.stem for p in fixtures}, set(self.config['rules']))
        for fixture in fixtures:
            with self.subTest(rule=fixture.stem):
                findings = self.scan(fixture.read_text(), fixture.suffix)
                self.assertIn(fixture.stem, [f['rule'] for f in findings])

    def test_clean_license_abstract_and_annotated_hooks(self):
        for fixture in (FIXTURES / 'clean').iterdir():
            with self.subTest(file=fixture.name):
                self.assertEqual(self.scan(fixture.read_text(), fixture.suffix), [])

    def test_shell_rules(self):
        cases = {
            'obvious-comment': '# Print result\nprintf "%s" "$result"\n',
            'step-comment': '# Step 2: send request\nsend\n',
            'narrator-comment': '# This script handles requests\nrun\n',
            'hedging-comment': '# probably fine\nrun\n',
            'todo-marker': '# FIXME: retry\nrun\n',
            'stub-body': 'unfinished() { :; }\n',
            'commented-code': '# echo old\necho current\n',
            'silent-fallback': 'read_state || true\n',
            'generic-error': 'echo "error" >&2\n',
            'dead-code': 'if false; then\n  run\nfi\n',
            'hardcoded-secret': 'API_KEY="FAKE_SHELL_CREDENTIAL_123456"\n',
        }
        for rule, text in cases.items():
            with self.subTest(rule=rule):
                self.assertIn(rule, [f['rule'] for f in self.scan(text, '.sh')])

    def test_embedded_python_and_line_numbers(self):
        findings = self.scan("#!/bin/sh\npython3 -c '\ntry:\n    read()\nexcept OSError:\n    pass\n'\n", '.sh')
        self.assertEqual([(f['line'], f['rule']) for f in findings], [(5, 'empty-except')])

    def test_python_structural_variants(self):
        cases = {
            'stub-body': ['def f():\n    ...\n', 'def f():\n    "Description only"\n', 'def f():\n    return None\n',
                          'def f():\n    raise NotImplementedError()\n',
                          'def f():\n    return "not implemented"\n'],
            'silent-fallback': ['with contextlib.suppress(OSError):\n    read()\n',
                                'try:\n    read()\nexcept OSError:\n    raise SystemExit(0)\n',
                                'try:\n    read()\nexcept OSError:\n    result = {}\n'],
            'dead-code': ['if False:\n    read()\n'],
        }
        for rule, samples in cases.items():
            for text in samples:
                with self.subTest(rule=rule, text=text):
                    self.assertIn(rule, [f['rule'] for f in self.scan(text)])

    def test_config_exclusion_generated_and_severity(self):
        self.assertEqual(self.scan('# @generated; do not edit\ndef f():\n    pass\n'), [])
        config = copy.deepcopy(self.config)
        config['exclude'].append('sample.py')
        self.assertEqual(self.scan('def f():\n    pass\n', config=config), [])
        config['exclude'].remove('sample.py')
        config['rules']['stub-body']['severity'] = 'off'
        self.assertEqual(self.scan('def f():\n    pass\n', config=config), [])
        config['rules']['step-comment']['pattern'] = '^phase:'
        self.assertEqual(self.scan('# Step 1: read\nread()\n', config=config), [])
        self.assertEqual(self.scan('# phase: read\nread()\n', config=config)[0]['rule'], 'step-comment')

    def test_secret_kind_only_and_inline_ignore(self):
        fake = 'FAKE_TEST_SECRET_123456'
        samples = [f'password = "{fake}"\n', f'data = {{"local_key": "{fake}"}}\n',
                   f'client(api_key="{fake}")\n', f'config["token"] = "{fake}"\n']
        for text in samples:
            with self.subTest(text=text):
                findings = self.scan(text)
                self.assertEqual(findings[0]['message'], 'credential')
                self.assertNotIn(fake, json.dumps(findings))
                self.assertEqual(self.scan(text.rstrip() + ' # antislop: ignore -- fake fixture\n'), [])
        self.assertEqual(self.scan("password = 'FAKE$PASSWORD123'\n")[0]['rule'], 'hardcoded-secret')
        self.assertEqual(self.scan("API_KEY='FAKE$PASSWORD123'\n", '.sh')[0]['rule'], 'hardcoded-secret')
        self.assertEqual(self.scan("token = os.environ['API_TOKEN']\n"), [])
        self.assertEqual(self.scan('API_KEY=${API_KEY:?required}\n', '.sh'), [])

    def test_config_ignore_is_specific_to_file_line_and_rule(self):
        config = copy.deepcopy(self.config)
        config['ignores'] = [{'file': 'sample.json', 'line': 1, 'rule': 'hardcoded-secret',
                             'reason': 'antislop: ignore -- fake JSON fixture'}]
        text = '{"api_key": "FAKE_JSON_CREDENTIAL_123456"}\n'
        self.assertEqual(self.scan(text, '.json', config), [])
        self.assertEqual(len(self.scan('\n' + text, '.json', config)), 1)

    def test_abstract_hooks_still_scan_for_credentials(self):
        text = ('from abc import abstractmethod\n'
                '@abstractmethod\ndef f():\n'
                '    api_key = "FAKE_ABSTRACT_CREDENTIAL_123456"\n'
                '    raise NotImplementedError()\n')
        self.assertEqual([f['rule'] for f in self.scan(text)], ['hardcoded-secret'])

    def test_env_and_signature_secrets(self):
        self.assertEqual(self.scan('API_KEY="FAKE FIXTURE PASSWORD"\n', '.env')[0]['message'],
                         'credential')
        self.assertEqual(self.scan('API_KEY="FAKE FIXTURE PASSWORD" # antislop: ignore -- fixture\n', '.env'), [])
        findings = self.scan('text = "-----BEGIN PRIVATE KEY-----"\n')  # antislop: ignore -- fake key-header fixture
        self.assertEqual(findings[0]['message'], 'private-key')

    def test_cli_exit_json_and_text(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'sample.py'
            for text, expected in [('# Step 1: read\nread()\n', 0),
                                   ('def f():\n    pass\n', 1), ('read()\n', 0)]:
                path.write_text(text)
                for json_mode in (False, True):
                    command = [sys.executable, str(ROOT / 'tools/antislop.py'), str(path)]
                    if json_mode:
                        command.append('--json')
                    proc = subprocess.run(command, text=True, capture_output=True)
                    self.assertEqual(proc.returncode, expected, proc.stderr)
                    if json_mode:
                        self.assertIsInstance(json.loads(proc.stdout), list)
                    elif text.startswith('def'):
                        self.assertIn(f'{path}:2:stub-body:', proc.stdout)

    def test_invalid_python_is_not_a_clean_scan(self):
        self.assertEqual(self.scan('def (\n')[0]['severity'], 'error')


if __name__ == '__main__':
    unittest.main()
