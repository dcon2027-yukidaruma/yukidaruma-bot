"""Offline checks for authenticated, VM-side delivery."""
import base64
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
import urllib.request
from unittest.mock import patch

from deploy import pull_cd as cd

if __package__:
    from .test_pull_cd import FakeHTTP, FakeRuntime, NEW, OLD
else:
    from test_pull_cd import FakeHTTP, FakeRuntime, NEW, OLD


class PrivateSource(FakeHTTP):
    def __init__(self):
        super().__init__()
        self.repo.update(private=True, owner={'id': cd.OWNER_ID})
        self.branch['protected'] = False
        self.runs[0].update(actor={'id': 41}, triggering_actor={'id': 42}, run_attempt=2)
        self.tree = {'truncated': False, 'tree': [
            {'path': cd.WORKFLOW_PATH, 'mode': '100644', 'type': 'blob', 'sha': cd.WORKFLOW_BLOB},
            {'path': 'deploy/pull_cd.py', 'mode': '100644', 'type': 'blob', 'sha': 'f' * 40},
        ]}
        self.blobs = {}
        self.sources = {'bot.py': b'pass\n', 'deploy/container_entrypoint.py': b'# sample\npass\n'}
        for path, data in self.sources.items():
            sha = hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()
            self.tree['tree'].append({'path': path, 'type': 'blob', 'mode': '100644',
                                      'sha': sha, 'size': len(data)})
            self.blobs['/git/blobs/' + sha] = dict(sha=sha, encoding='base64', size=len(data),
                                                   content=base64.encodebytes(data).decode())

    def api(self, path):
        if path == '/git/trees/' + NEW + '?recursive=1':
            self.calls.append(path)
            return copy.deepcopy(self.tree)
        if path in self.blobs:
            self.calls.append(path)
            return copy.deepcopy(self.blobs[path])
        return super().api(path)


class PrivateGateTests(unittest.TestCase):
    def setUp(self):
        self.http = PrivateSource()
        self.gate = cd.PrivateGate(self.http, [41, 42])

    def test_only_approved_application_blobs_are_fetched(self):
        self.assertEqual(self.gate.verify(NEW, OLD), 10)
        self.assertEqual(self.gate.files(NEW), self.http.sources)
        self.assertIn('/actions/runs/10/attempts/2/jobs?per_page=100', self.http.calls)
        self.assertCountEqual([p for p in self.http.calls if p.startswith('/git/blobs/')], self.http.blobs)
        self.assertEqual(self.http.archive_calls, 0)

    def test_rehearsal_requires_public_protected_main_and_cannot_replace_private_gate(self):
        preview = cd.PrivateGate(self.http, [41, 42], preview=True)
        with self.assertRaises(cd.Hold):
            preview.head()
        self.http.repo['private'] = False
        with self.assertRaises(cd.Hold):
            preview.head()
        self.http.branch['protected'] = True
        self.assertEqual(preview.verify(NEW, OLD), 10)
        with self.assertRaises(cd.Hold):
            self.gate.head()

    def test_rehearsal_cannot_apply_even_if_production_is_enabled(self):
        preview = cd.PrivateGate(self.http, [41, 42], preview=True)
        self.http.repo['private'] = False
        self.http.branch['protected'] = True
        runtime = FakeRuntime()
        with tempfile.TemporaryDirectory() as home:
            settings = cd.Settings(Path(home).resolve(), True, 'python@sha256:' + '0' * 64, '0' * 64)
            with self.assertRaisesRegex(cd.Hold, 'preview_cannot_deploy'):
                cd.deliver(settings, preview, runtime, self.http, apply=True)
        self.assertEqual(self.http.calls, [])
        self.assertEqual(runtime.switches, [])

    def test_owner_change_fails_even_if_repository_id_matches(self):
        self.http.repo['owner']['id'] += 1
        with self.assertRaises(cd.Hold):
            self.gate.verify(NEW, OLD)

    def test_latest_attempt_requires_both_original_and_retry_actor(self):
        for role in ('actor', 'triggering_actor'):
            for actor in ({'id': 98}, {}, {'id': '41'}):
                with self.subTest(role=role, actor=actor), patch.dict(self.http.runs[0], {role: actor}):
                    with self.assertRaises(cd.Hold):
                        self.gate.verify(NEW, OLD)

    def test_private_delivery_still_requires_forward_history_and_successful_jobs(self):
        for record, change in [(self.http.compare, {'status': 'diverged'}),
                               (self.http.runs[0], {'event': 'workflow_dispatch'}),
                               (self.http.jobs[0], {'conclusion': 'skipped'})]:
            with self.subTest(change=change), patch.dict(record, change), self.assertRaises(cd.Hold):
                self.gate.verify(NEW, OLD)

    def test_untrusted_workflow_incomplete_tree_and_nonregular_sources(self):
        entries = self.http.tree['tree']
        for entry, change in [(entries[0], {'sha': '0' * 40}), (entries[0], {'mode': '120000'}),
                              (self.http.tree, {'truncated': True}), (entries[-1], {'mode': '120000'}),
                              (entries[-2], {'type': 'commit', 'mode': '160000'}),
                              (self.http.tree, {'tree': entries[:-1]})]:
            with self.subTest(change=change), patch.dict(entry, change), self.assertRaises(cd.Hold):
                cd.PrivateGate(self.http, [41, 42]).verify(NEW, OLD)

    def test_modified_blob_rejected_even_with_matching_metadata(self):
        self.gate.verify(NEW, OLD)
        next(iter(self.http.blobs.values()))['content'] = base64.b64encode(b'None\n').decode()
        with self.assertRaises(cd.Hold):
            self.gate.files(NEW)

    @unittest.skipUnless(os.name == 'posix', 'Linux delivery')
    def test_preflight_rechecks_both_sources_even_if_running_head_is_unchanged(self):
        for preview, status in [(True, 'public_preview_ok'), (False, 'private_preflight_ok')]:
            with self.subTest(preview=preview), tempfile.TemporaryDirectory() as home:
                settings = cd.Settings(Path(home).resolve(), False, 'python@sha256:' + '0' * 64, '0' * 64)
                settings.root.mkdir(parents=True, mode=0o700)
                runtime = FakeRuntime()
                runtime.current['revision'] = NEW
                http = PrivateSource()
                http.repo['private'] = not preview
                http.branch['protected'] = preview
                gate = cd.PrivateGate(http, [41, 42], preview=preview)
                result = cd.preflight(settings, gate, runtime)
                self.assertEqual((result['status'], result['files_checked'], result['changed']), (status, 2, False))
                self.assertCountEqual([p for p in http.calls if p.startswith('/git/blobs/')], http.blobs)
                self.assertEqual((runtime.builds, runtime.switches), (0, []))
                self.assertFalse((settings.root / 'releases').exists())
                self.assertFalse((settings.root / 'receipt.json').exists())

    @unittest.skipUnless(os.name == 'posix', 'Linux delivery')
    def test_private_apply_delivers_two_sources_using_the_existing_safe_switch(self):
        with tempfile.TemporaryDirectory() as home:
            settings = cd.Settings(Path(home).resolve(), True, 'python@sha256:' + '0' * 64, '0' * 64)
            settings.root.mkdir(parents=True, mode=0o700)
            runtime = FakeRuntime()
            result = cd.deliver(settings, self.gate, runtime, self.http, apply=True)
            self.assertEqual(result['status'], 'deployed')
            self.assertEqual(runtime.current['revision'], NEW)
            self.assertEqual(self.http.archive_calls, 0)
            staged = settings.root / 'releases' / NEW
            for path, expected in self.http.sources.items():
                self.assertEqual((staged / path).read_bytes(), expected)
            self.assertFalse((staged / 'deploy/pull_cd.py').exists())

    @unittest.skipUnless(os.name == 'posix', 'Linux delivery')
    def test_transient_read_failure_before_staging_can_recover_next_tick(self):
        with tempfile.TemporaryDirectory() as home:
            settings = cd.Settings(Path(home).resolve(), True, 'python@sha256:' + '0' * 64, '0' * 64)
            settings.root.mkdir(parents=True, mode=0o700)
            runtime = FakeRuntime()
            with patch.object(self.gate, 'files', side_effect=cd.FetchUnavailable('unavailable')):
                with self.assertRaises(cd.FetchUnavailable):
                    cd.deliver(settings, self.gate, runtime, self.http, apply=True)
            self.assertFalse((settings.root / 'failed.json').exists())
            self.assertFalse(runtime.switches)
            self.assertEqual(cd.deliver(settings, self.gate, runtime, self.http, apply=True)['status'], 'deployed')

    @unittest.skipUnless(os.name == 'posix', 'Linux delivery')
    def test_apply_uses_private_files_and_rechecks_before_switch(self):
        with tempfile.TemporaryDirectory() as home:
            settings = cd.Settings(Path(home).resolve(), True, 'python@sha256:' + '0' * 64, '0' * 64)
            settings.root.mkdir(parents=True, mode=0o700)
            runtime = FakeRuntime()

            def revoke_actor(directory, revision):
                for path, expected in self.http.sources.items():
                    self.assertEqual((directory / path).read_bytes(), expected)
                self.http.runs[0]['actor']['id'] = 77
                return 'sha256:' + '1' * 64

            runtime.build = revoke_actor
            with self.assertRaises(cd.Hold):
                cd.deliver(settings, self.gate, runtime, self.http, apply=True)
            self.assertEqual(self.http.archive_calls, 0)
            self.assertEqual(runtime.switches, [])
            self.assertGreaterEqual(sum('/runs?' in path for path in self.http.calls), 2)


@unittest.skipUnless(os.name == 'posix', 'Linux credential permissions')
class PrivateHTTPTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve() / 'delivery-token'
        self.value = 'github_pat_' + 'a' * 82
        self.path.write_text(self.value + '\n')
        self.path.chmod(0o600)
        clean = patch.dict(os.environ, {'GITHUB_TOKEN': 'unused'}, clear=True)
        self.addCleanup(clean.stop)
        clean.start()
        network = patch('socket.create_connection', side_effect=AssertionError('network must be mocked'))
        self.addCleanup(network.stop)
        network.start()
        opener = patch('urllib.request.build_opener')
        self.addCleanup(opener.stop)
        self.factory = opener.start()
        self.open = self.factory.return_value.open
        self.open.return_value = io.BytesIO(b'{}')

    def test_private_mode_is_explicit_and_invalid_actor_lists_never_select_public(self):
        path = self.path.with_name('settings.json')
        values = dict(enabled=True, python_base='python@sha256:' + '0' * 64, profile_sha256='0' * 64)
        path.write_text(json.dumps(values))
        path.chmod(0o600)
        self.assertFalse(cd.Settings.load(path).private_pushers)
        path.write_text(json.dumps(dict(values, private_pushers=[41])))
        self.assertEqual(cd.Settings.load(path).private_pushers, [41])
        for ids in (None, [], [True], [0], [-1], ['41'], 41):
            path.write_text(json.dumps(dict(values, private_pushers=ids)))
            with self.subTest(ids=ids), self.assertRaises(cd.Hold):
                cd.Settings.load(path)
        path.write_text(json.dumps(dict(values, private_pushers=[41], token=self.value)))
        with self.assertRaises(cd.Hold):
            cd.Settings.load(path)

    def test_token_sent_only_to_canonical_api_without_redirects_or_proxy(self):
        self.assertEqual(cd.PrivateHTTP(self.path).api('/branches/main'), {})
        request = self.open.call_args.args[0]
        self.assertEqual(request.get_method(), 'GET')
        self.assertEqual(request.full_url, 'https://api.github.com/repos/' + cd.REPOSITORY + '/branches/main')
        self.assertEqual(request.get_header('Authorization'), 'Bearer ' + self.value)
        handlers = self.factory.call_args.args
        self.assertTrue(any(h is cd.NoRedirect or isinstance(h, cd.NoRedirect) for h in handlers))
        self.assertTrue(any(isinstance(h, urllib.request.ProxyHandler) and not h.proxies for h in handlers))

    def test_other_origins_and_inherited_proxy_blocked_before_request(self):
        for path in ['https://example.invalid/repo', '//example.invalid/file', '/../other-repo']:
            with self.subTest(path=path), self.assertRaises(cd.Hold):
                cd.PrivateHTTP(self.path).api(path)
        with patch.dict(os.environ, {'HTTPS_PROXY': 'http://example.invalid'}), self.assertRaises(cd.Hold):
            cd.PrivateHTTP(self.path).api('')
        self.open.assert_not_called()

    def test_unsafe_token_file_parent_symlink_and_wrong_credential_rejected(self):
        self.path.chmod(0o644)
        with self.assertRaises(cd.Hold):
            cd.PrivateHTTP(self.path).api('')
        self.path.chmod(0o600)
        self.path.parent.chmod(0o755)
        with self.assertRaises(cd.Hold):
            cd.PrivateHTTP(self.path).api('')
        self.path.parent.chmod(0o700)
        link = self.path.with_name('link')
        link.symlink_to(self.path)
        with self.assertRaises(cd.Hold):
            cd.PrivateHTTP(link).api('')
        self.path.write_text('unrelated-credential')
        with self.assertRaises(cd.Hold):
            cd.PrivateHTTP(self.path).api('')
        self.open.assert_not_called()

    def test_failed_request_never_echoes_token_or_falls_back(self):
        self.open.side_effect = OSError(self.value)
        with self.assertRaises(cd.Hold) as exc:
            cd.PrivateHTTP(self.path).api('')
        self.assertNotIn(self.value, str(exc.exception))
        self.open.assert_called_once()


if __name__ == '__main__':
    unittest.main()
