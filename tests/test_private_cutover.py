"""Exercise the timer transition without contacting GitHub, Docker or systemd."""
from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from deploy import private_cutover as migrate
from deploy import pull_cd as cd
if __package__:
    from .test_private_pull import PrivateSource
    from .test_pull_cd import FakeRuntime, NEW
else:
    from test_private_pull import PrivateSource
    from test_pull_cd import FakeRuntime, NEW


@unittest.skipUnless(os.name == 'posix', 'Linux timer migration')
class MigrationTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.object(Path, 'home', return_value=home))
        self.config = home / '.config/slack-auto-mention/cd.json'
        self.config.parent.mkdir(parents=True, mode=0o700)
        cd.write_metadata(self.config, dict(enabled=True, python_base='python@sha256:' + '1' * 64,
                                            profile_sha256='2' * 64))
        self.before = self.config.read_bytes()
        self.root = cd.Settings.load(self.config).root
        self.root.mkdir(parents=True, mode=0o700)
        self.agent = self.root / 'agent/pull_cd.py'
        self.agent.parent.mkdir(mode=0o700)
        self.agent.write_bytes(b'legacy')
        self.agent.chmod(0o600)
        stack.enter_context(patch.object(migrate, 'PREVIOUS', hashlib.sha256(b'legacy').hexdigest()))
        self.http = PrivateSource()
        self.http.repo['private'] = False
        self.http.branch['protected'] = True
        self.runtime = FakeRuntime()
        self.runtime.current['revision'] = NEW
        stack.enter_context(patch.object(cd, 'PrivateHTTP', return_value=self.http))
        stack.enter_context(patch.object(migrate, 'provision', return_value=self.http))
        stack.enter_context(patch.object(cd, 'DockerRuntime', return_value=self.runtime))
        self.timer = 'active'
        self.operations = []
        stack.enter_context(patch.object(migrate, 'system', side_effect=self.system))

    def system(self, op, unit, *flags):
        if op == 'show':
            if flags[0] == '--property=ExecStart':
                return ('{ path=/usr/bin/python3 ; argv[]=/usr/bin/python3 -B ' + str(self.agent)
                        + ' --config ' + str(self.config) + ' --apply ; ignore_errors=no ; }')
            return self.timer if unit == migrate.TIMER else 'inactive'
        self.assertEqual(unit, migrate.TIMER)
        self.assertIn(op, ['start', 'stop'])
        self.operations.append(op)
        self.timer = 'active' if op == 'start' else 'inactive'

    def test_preview_install_and_private_resume_without_application_restart(self):
        result = migrate.cutover('prepare', [41, 42])
        self.assertEqual(result['status'], 'public_preview_ok')
        self.assertEqual(self.timer, 'inactive')
        self.assertEqual(cd.Settings.load(self.config).private_pushers, [41, 42])
        self.assertEqual((self.root / 'before-private/cd.json').read_bytes(), self.before)
        self.assertEqual((self.root / 'before-private/pull_cd.py').read_bytes(), b'legacy')
        with self.assertRaises(cd.Hold):
            migrate.cutover('resume', None)
        self.assertEqual(self.timer, 'inactive')
        self.http.repo['private'] = True
        self.http.branch['protected'] = False
        self.assertEqual(migrate.cutover('resume', None)['status'], 'private_preflight_ok')
        self.assertEqual(self.operations, ['stop', 'start'])
        self.assertEqual(self.runtime.switches, [])

    def test_wrong_unit_or_extra_command_refused_before_stop(self):
        original = self.system('show', migrate.SERVICE, '--property=ExecStart')
        for value in (original + original, original.replace(' --apply', ' --apply extra'),
                      original.replace('path=/usr/bin/python3', 'path=/bin/sh')):
            with patch.object(migrate, 'system', return_value=value), self.assertRaisesRegex(cd.Hold, 'review_existing_service'):
                migrate.cutover('prepare', [41, 42])
        self.assertEqual(self.operations, [])

    def test_rejected_preview_and_changed_agent_preserve_live_timer(self):
        with self.assertRaises(cd.Hold):
            migrate.cutover('prepare', [42])
        self.agent.write_bytes(b'unknown-version')
        with self.assertRaises(cd.Hold):
            migrate.cutover('prepare', [41, 42])
        self.assertEqual(self.operations, [])
        self.assertEqual(self.config.read_bytes(), self.before)
        self.assertEqual(self.agent.read_bytes(), b'unknown-version')

    def test_interrupted_save_restores_previous_configuration(self):
        with patch.object(cd, 'write_metadata', side_effect=OSError):
            with self.assertRaises(OSError):
                migrate.cutover('prepare', [41, 42])
        self.assertEqual(self.config.read_bytes(), self.before)
        self.assertEqual(self.agent.read_bytes(), b'legacy')
        self.assertEqual(self.operations, ['stop', 'start'])

    def test_private_auth_failure_does_not_start_timer_or_touch_bot(self):
        migrate.cutover('prepare', [41, 42])
        with patch.object(migrate, 'provision', side_effect=cd.Hold('invalid_token')):
            with self.assertRaises(cd.Hold):
                migrate.cutover('resume', None)
        self.assertEqual(self.operations, ['stop'])
        self.assertEqual(self.runtime.switches, [])
