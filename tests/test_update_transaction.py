import json
import shutil
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from http.cookiejar import CookieJar
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener

from bonit import update_transaction as transaction
from bonit.launch import probe_update
from bonit.model import MARKER
from bonit.update_feed import UpdateOffer
from bonit.updates import UpdateManager
from bonit.web import Workspace
from bonit.web_accounts import Operator, new_hash


class UpdateTransactionTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.data = self.root / 'profile'
        self.documents = self.root / 'documents'
        self.database = self.root / 'database' / 'register.sqlite3'
        self.app = self.root / 'install'
        for path in (self.data, self.documents, self.database.parent, self.app):
            path.mkdir()
        (self.documents / MARKER).write_text('fixture', encoding='ascii')
        (self.documents / 'report.csv').write_bytes(b'test document')
        (self.documents / '.bonit-files.lock').touch()
        (self.database.parent / '.bonit-db.lock').touch()
        (self.app / transaction.EXE).write_bytes(b'old executable')
        (self.app / '_internal').mkdir()
        (self.app / '_internal' / 'runtime.dll').write_bytes(b'previous runtime')
        (self.data / 'local-reserve.bin').write_bytes(b'pending original')
        self.key = self.root / 'test-key.pem'
        self.key.write_bytes(b'synthetic certificate key')
        transaction.write_json(self.data / 'server.json', {'port': 8765, 'tls_key': str(self.key)})
        transaction.write_json(self.data / 'server.pending.json', {'port': 8766})
        with closing(sqlite3.connect(self.database)) as database, database:
            database.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            database.executemany('INSERT INTO metadata VALUES (?,?)', [
                ('uuid', 'fixture'), ('storage', str(self.documents)), ('mail_folder', 'fixture-mail')])
            database.execute('CREATE TABLE import_queue(id TEXT PRIMARY KEY)')
            database.execute("INSERT INTO import_queue VALUES ('pending-original')")
        self.access = self.data / 'web-access.sqlite3'
        with closing(sqlite3.connect(self.access)) as database, database:
            database.execute('CREATE TABLE users(login TEXT PRIMARY KEY, regions TEXT)')
            database.execute("INSERT INTO users VALUES ('operator', '12,13')")
        self.ident = 'a' * 32
        self.job = transaction.job_directory(self.data, self.ident)
        self.job.mkdir(parents=True)
        installer = self.job / transaction.INSTALLER
        installer.write_bytes(b'test installer')
        self.plan = {'app': str(self.app), 'storage': str(self.documents), 'database': str(self.database),
                     'identity': 'fixture', 'version': '2.0.0', 'size': installer.stat().st_size,
                     'sha256': transaction.file_hash(installer)}
        transaction.prepare_runner(self.data, self.job, self.plan)

    def run_installer(self, successful_health):
        candidate = Mock(pid=321)
        candidate.poll.return_value = None
        candidate.wait.return_value = 0

        def fake_setup(job, plan):
            (self.app / transaction.EXE).write_bytes(b'new executable')
            (self.app / '_internal' / 'only-new.dll').write_bytes(b'new runtime')

        def fake_health(*args):
            if not successful_health:
                # Simulate an incompatible migration during trial startup.
                with closing(sqlite3.connect(self.database)) as database, database:
                    database.execute('DROP TABLE import_queue')
                with closing(sqlite3.connect(self.access)) as database, database:
                    database.execute('DELETE FROM users')
                transaction.write_json(self.data / 'server.json', {'port': 9999})
                raise TimeoutError('Проверка запуска не прошла.')

        transaction.phase(self.data, self.ident, 'queued', 'Тестовое обновление.')
        with patch.object(transaction.sys, 'executable', str(self.job / 'previous' / transaction.EXE)), patch.object(
                transaction, 'install', side_effect=fake_setup), patch.object(
                transaction, 'spawn', return_value=candidate) as launch, patch.object(
                transaction, 'wait_trial', side_effect=fake_health):
            self.assertTrue(transaction.run(self.data, self.ident))
        return candidate, launch

    def test_backup_copies_external_database_documents_reserve_and_tls(self):
        self.run_installer(True)
        backup = self.job / 'backup'
        self.assertEqual((backup / 'documents' / 'report.csv').read_bytes(), b'test document')
        self.assertEqual((backup / 'profile' / 'local-reserve.bin').read_bytes(), b'pending original')
        self.assertEqual((backup / 'certificates' / '0' / self.key.name).read_bytes(), self.key.read_bytes())
        with closing(sqlite3.connect(backup / 'registry.sqlite3')) as database:
            self.assertEqual(database.execute('SELECT id FROM import_queue').fetchone(), ('pending-original',))
        self.assertTrue((backup / 'complete.json').is_file())
        self.assertEqual((self.app / transaction.EXE).read_bytes(), b'new executable')
        self.assertEqual(transaction.state(self.data)['phase'], 'restarted')

    def test_failed_health_restores_old_runtime_databases_and_network_configuration(self):
        candidate, launch = self.run_installer(False)
        candidate.terminate.assert_called_once()
        self.assertIn('--update-trial', launch.call_args_list[0].args[0])
        self.assertIn('--update-restart', launch.call_args_list[1].args[0])
        self.assertEqual((self.app / transaction.EXE).read_bytes(), b'old executable')
        self.assertFalse((self.app / '_internal' / 'only-new.dll').exists())
        self.assertEqual((self.app / '_internal' / 'runtime.dll').read_bytes(), b'previous runtime')
        self.assertEqual(transaction.read_json(self.data / 'server.json')['port'], 8765)
        self.assertEqual(transaction.read_json(self.data / 'server.pending.json')['port'], 8766)
        with closing(sqlite3.connect(self.access)) as database:
            self.assertEqual(database.execute('SELECT * FROM users').fetchone(), ('operator', '12,13'))
        with closing(sqlite3.connect(self.database)) as database:
            self.assertEqual(database.execute('SELECT * FROM import_queue').fetchone(), ('pending-original',))
            self.assertEqual(database.execute('PRAGMA quick_check').fetchone(), ('ok',))
        self.assertEqual((self.documents / 'report.csv').read_bytes(), b'test document')
        self.assertEqual(transaction.state(self.data)['phase'], 'failed')

    def test_bad_installer_and_low_space_stop_before_setup(self):
        (self.job / transaction.INSTALLER).write_bytes(b'damaged')
        with patch.object(transaction, 'spawn') as launch:
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                transaction.install(self.job, self.plan)
            launch.assert_not_called()
        with patch.object(shutil, 'disk_usage', return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(OSError, 'Недостаточно места'):
                transaction.snapshot(self.data, self.job, self.database, self.documents)
        self.assertFalse((self.job / 'backup' / 'complete.json').exists())
        self.assertEqual((self.app / transaction.EXE).read_bytes(), b'old executable')

    def test_drain_waits_for_existing_request_and_refuses_new_work(self):
        manager = UpdateManager(SimpleNamespace(data=self.data, mail_busy=False, import_lock=threading.Lock()))
        finished = threading.Event()
        with patch('bonit.updates.NOTICE_BEFORE_SHUTDOWN', 0):
            with manager.request() as admitted:
                self.assertTrue(admitted)
                manager.maintenance = True
                with manager.request() as blocked:
                    self.assertFalse(blocked)
                thread = threading.Thread(target=lambda: (manager._wait_until_quiet(), finished.set()))
                thread.start()
                self.assertFalse(finished.wait(0.15))
            self.assertTrue(finished.wait(2))
            thread.join()

    def test_trial_http_probe_keeps_background_workers_stopped(self):
        profile = self.root / 'trial-profile'
        docs = self.root / 'trial-documents'
        profile.mkdir()
        with Workspace(0, profile, docs, update_trial=True) as server:
            listener = threading.Thread(target=server.serve_forever)
            listener.start()
            try:
                probe_update(server, {})
                self.assertTrue(server.updates.maintenance)
                self.assertIsNone(server.worker)
            finally:
                server.shutdown()
                listener.join()

    def test_operator_can_see_maintenance_but_cannot_manage_updates(self):
        profile = self.root / 'api-profile'
        profile.mkdir()
        salt, digest = new_hash('fixture-password')
        accounts = {name: (Operator(name, admin=admin), salt, digest)
                    for name, admin in [('admin', True), ('operator', False)]}
        with Workspace(0, profile, self.root / 'api-docs', accounts=accounts) as server:
            listener = threading.Thread(target=server.serve_forever)
            listener.start()
            base = f'http://127.0.0.1:{server.server_port}'
            server.updates.offer = UpdateOffer('2.0.0', 'v2.0.0', False, '0' * 64, 1, '', '', 'Release notes')

            def client(login):
                cookies = build_opener(HTTPCookieProcessor(CookieJar()))

                def request(path, data=None):
                    body = json.dumps(data).encode() if data is not None else None
                    try:
                        response = cookies.open(Request(base + path, body, {'X-Bonit-Request': 'workspace'}), timeout=5)
                    except HTTPError as error:
                        response = error
                    with response:
                        return response.code, json.load(response)

                self.assertEqual(request('/api/login', {'email': login, 'password': 'fixture-password'})[0], 200)
                if login == 'operator':
                    self.assertEqual(request('/api/account/profile', {'full_name': 'Иванов Иван Иванович'})[0], 200)
                return request

            try:
                admin, operator = client('admin'), client('operator')
                self.assertEqual(admin('/api/update-status')[1]['available']['version'], '2.0.0')
                self.assertIsNone(operator('/api/update-status')[1]['available'])
                self.assertEqual(operator('/api/admin/update/install', {'version': '2.0.0'})[0], 403)
                self.assertEqual(operator('/api/admin/update/channel', {'channel': 'preview'})[0], 403)
                self.assertEqual(admin('/api/admin/update/later', {'version': '2.0.0'})[0], 200)
                self.assertTrue(admin('/api/update-status')[1]['available']['dismissed'])
                server.updates.maintenance = True
                server.updates._status('draining')
                self.assertTrue(operator('/api/update-status')[1]['maintenance'])
                self.assertEqual(operator('/api/inbox')[0], 503)
                self.assertTrue(operator('/api/health')[1]['maintenance'])
            finally:
                server.shutdown()
                listener.join()
