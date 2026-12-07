"""Regression coverage for the server registry, shared storage, and recovery."""

import concurrent.futures
import csv
import hashlib
import io
import json
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from contextlib import closing
from email.message import EmailMessage
from http.cookiejar import CookieJar
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener

from bonit.appendices import classify_content, sheet_type, tokens
from bonit.archives import ArchiveError, Budget, checked_path
from bonit.model import MARKER, Register, effective_format, safe_name
from bonit.register_export import atomic_output, export_csv, publish_snapshot
from bonit.rules import suggested_region
from bonit.web import SCHEMA, Workspace
from bonit.web_accounts import load_accounts, new_hash
from bonit.web_registry import RegistryLocation, migrate_registry


class InterruptedMove(BaseException):
    """Simulate interruption without entering the regular I/O cleanup path."""


class FinalRulesTests(unittest.TestCase):
    def test_scoped_region_signals_and_conflicts(self):
        self.assertEqual(suggested_region('Re: 16. Не хватает отчётов', [])[0], '16')
        self.assertEqual(suggested_region('Re: 4 Р. Алтай', [])[0], '04')
        self.assertEqual(suggested_region('Отчёт', [], 'Отдел Минсельхоз УР')[0], '18')
        self.assertEqual(suggested_region('16 регион, архив', ['02_мол_скот_2.7z'])[0], '')
        self.assertEqual(suggested_region('16. Вопрос о файле 2025', ['16_report.xlsx'])[0], '')

    def test_forms_require_matching_content_and_range_is_not_a_form(self):
        self.assertEqual(tokens('КРС 1-7; отчёты'), set())
        self.assertEqual(tokens('КРС-10-2025.xlsx'), {'КРС-10'})
        self.assertEqual(tokens('КРС_4.1 (мол)'), {'КРС-4.1'})
        rows = [['приложение № 1.1'],
                ['технологический уровень менеджмента крупного рогатого скота'],
                ['во всех категориях сельскохозяйственных организаций']]
        self.assertEqual(sheet_type(rows), {'КРС-1.1'})
        self.assertEqual(sheet_type([['приложение № 1.1']]), set())
        rows[1][0] += ' мясного направления продуктивности'
        self.assertEqual(sheet_type(rows), {'КРС-1.2'})

    def test_registry_summary_detected_from_headers_and_disputes_stay_unassigned(self):
        table = [[{0: 'Породный и классный состав'}, {1: 'Племзаводы', 2: 'Племрепродукторы'}]]
        with patch('bonit.appendices.Spreadsheet.sheets', return_value=iter([('Лист1', table[0])])):
            found = classify_content(Path('unused'), '16_report.xlsx', '', '.xlsx')
        self.assertEqual(found.kind, 'Региональный свод')
        milk = [{0: 'Приложение № 4.2 (мяс)'}, {0: 'Отчёт по воспроизводству стада молочного направления продуктивности'}]
        with patch('bonit.appendices.Spreadsheet.sheets', return_value=iter([('КРС-4.2', milk)])):
            found = classify_content(Path('unused'), 'приложение.xlsx', '', '.xlsx')
        self.assertEqual(found.kind, '')
        self.assertIn('противоречит', found.evidence)

    def test_pdf_cover_is_not_reclassified_as_its_enclosures(self):
        with patch('bonit.appendices.pdf_types', side_effect=AssertionError('cover was classified')):
            self.assertIsNone(classify_content(Path('unused'), 'Сопроводительное письмо.pdf', '', '.pdf'))

    def test_archive_path_and_budget_guards(self):
        self.assertEqual(checked_path('папка/отчет.xlsx'), 'папка/отчет.xlsx')
        for name in ('../образец.txt', '/образец.txt', 'C:\\образец.txt', 'папка/пример\u202e.txt'):
            with self.subTest(name=name), self.assertRaises(ArchiveError):
                checked_path(name)
        with patch('bonit.archives.MAX_EXPANDED', 5), patch('bonit.archives.MAX_ENTRIES', 1):
            budget = Budget()
            budget.entry()
            budget.consume(5)
            with self.assertRaises(ArchiveError):
                budget.consume(1)
            with self.assertRaises(ArchiveError):
                budget.entry()

    def test_active_file_detection_survives_windows_filename_normalization(self):
        for name, signature in (('условный.EXE', b''), ('условный.c\u202ehm ', b''),
                                ('условный.xlsx', b'MZ')):
            with self.subTest(name=name):
                self.assertIn('запрещено', effective_format(name, signature)[1])
        self.assertEqual(safe_name('..\\отчёт\u202e.xlsx'), 'отчёт.xlsx')


def message(payload=b'example', second=None):
    letter = EmailMessage()
    letter['From'] = 'Sender <sender@example.test>'
    letter['Message-ID'] = '<same-id@example.test>'
    letter['Subject'] = 'Отчёт за 2025 год'
    letter.set_content('Данные проверки')
    for data in (payload,) if second is None else (payload, second):
        letter.add_attachment(data, maintype='application', subtype='octet-stream', filename='report.csv')
    return letter.as_bytes()


class RegistryStabilityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.profile = self.root / 'profile'
        self.profile.mkdir()
        self.documents = self.root / 'documents'

    def open_location(self):
        location = RegistryLocation(self.profile, self.documents, SCHEMA)
        self.addCleanup(location.close)
        return location

    def open_register(self, location):
        return closing(Register(self.profile, self.documents, database=location.database,
                                expected_identity=location.identity, local_database=True,
                                regional_storage=True, storage_guard=location.guard_storage))

    def test_exact_imap_eml_match_preserves_sources_and_rejects_mismatched_message_id(self):
        location = self.open_location()
        with self.open_register(location) as register:
            raw = message()
            original = register.ingest(raw, 'eml:first')
            with patch('bonit.model.parse_email', side_effect=AssertionError('Duplicate parsed again')):
                self.assertEqual(register.ingest(raw, 'imap:mailbox:1', received='2026-03-01'), original)
            self.assertNotEqual(register.ingest(message(b'changed'), 'imap:mailbox:2'), original)
            saved = register.db.execute('SELECT origin,received FROM email_sources WHERE email_id=? ORDER BY origin',
                                        (original,)).fetchall()
            self.assertEqual([tuple(row) for row in saved], [('eml:first', ''), ('imap:mailbox:1', '2026-03-01')])

    def test_ambiguous_historical_matches_remain_independent(self):
        location = self.open_location()
        with self.open_register(location) as register:
            raw = message()
            first = register.ingest(raw, 'imap:mailbox:1')
            second = register.ingest(raw, 'imap:mailbox:2')
            third = register.ingest(raw, 'eml:first')
            self.assertEqual(len({first, second, third}), 3)

    def test_resume_after_relocation_interruption_preserves_same_name_files(self):
        location = self.open_location()
        with self.open_register(location) as register:
            ident = register.ingest(message(b'one', b'two'), 'eml:first', region='12')
            previous = [register.file_path(row) for row in register.detail(ident, classify=False)[1]]
            original_copy = register.copy_to_storage

            def stop_after_copy(*parameters):
                original_copy(*parameters)
                raise InterruptedMove()

            with patch.object(register, 'copy_to_storage', side_effect=stop_after_copy):
                with self.assertRaises(InterruptedMove):
                    register.update_email(ident, '13', '2024', web=True)
            self.assertTrue(all(path.is_file() for path in previous))
        location.close()
        with self.open_register(self.open_location()) as register:
            register.recover_web()
            archive = [register.file_path(row) for row in register.detail(ident, classify=False)[1]
                       if row['source'] == 'attachments']
            self.assertEqual({path.read_bytes() for path in archive}, {b'one', b'two'})
            self.assertEqual(len({path.name for path in archive}), 2)
            self.assertTrue(all(not path.exists() for path in previous))
            self.assertEqual(register.db.execute('SELECT count(*) FROM layout_queue').fetchone()[0], 0)

    def test_offline_import_and_restart_refuse_a_different_share(self):
        self.open_location().close()
        moved = self.root / 'detached'
        self.documents.rename(moved)
        location = self.open_location()
        with self.open_register(location) as register:
            ident = register.ingest(message(), 'eml:offline', region='12')
            self.assertIsNotNone(register.db.execute('SELECT 1 FROM files WHERE state=?', ('pending',)).fetchone())
        location.close()
        self.documents.mkdir()
        (self.documents / MARKER).write_text('different', encoding='ascii')
        location = self.open_location()
        with self.open_register(location) as register:
            with self.assertRaisesRegex(ValueError, 'другое хранилище'):
                register.recover_web()
        self.assertEqual(list(self.documents.iterdir()), [self.documents / MARKER])
        self.documents.rename(self.root / 'foreign')
        moved.rename(self.documents)
        with self.open_register(location) as register:
            register.recover_web()
            self.assertTrue(all(row['state'] == 'stored' for row in register.detail(ident, classify=False)[1]))

    def test_admin_resolves_regions_and_reuses_year_and_direction(self):
        for name in ('12 Марий Эл', '12 Республика Марий Эл'):
            (self.documents / name / 'Отчёт за 2025 год' / 'Молочный скот').mkdir(parents=True)
        with self.open_register(self.open_location()) as register:
            ident = register.ingest(message(), 'eml:ambiguous', region='12')
            self.assertIn('Выберите папку региона', register.db.execute('SELECT issue FROM layout_queue').fetchone()[0])
            register.choose_region_folder('12', '12 Марий Эл')
            register.recover_web()
            file = next(row for row in register.detail(ident, classify=False)[1] if row['source'] == 'attachments')
            register.edit(file['id'], 'Приложение', 'молочный', '', 'КРС-10', web=True)
            current = register.file(file['id'])
            self.assertTrue(current['storage_path'].startswith('12 Марий Эл/Отчёт за 2025 год/Молочный скот/'))
            csv_rows = list(csv.DictReader(io.StringIO(export_csv(register.db, 'files').decode('utf-8-sig')), delimiter=';'))
            self.assertEqual(next(row['Номер формы'] for row in csv_rows if row['ID файла'] == file['id']), 'КРС-10')

    def test_existing_archive_waits_for_share_without_marking_it_corrupt(self):
        location = self.open_location()
        fixture = self.root / 'archive.bin'
        with zipfile.ZipFile(fixture, 'w') as archive:
            archive.writestr('compressed.csv', 'fixture')
        with self.open_register(location) as register:
            letter = register.ingest(message(), 'eml:archive')
            file = register.add_manual(letter, fixture)
            register.recover_web()
            self.assertFalse((register.stage / register.file(file)['stage_path']).exists())
            self.assertEqual(register.file_path(register.file(file)).suffix, '.bin')
            self.assertEqual(register.file(file)['file_format'], '.zip')
            with register.db:
                register.db.execute("UPDATE files SET archive_state='pending' WHERE id=?", (file,))
        location.close()
        detached = self.root / 'detached'
        self.documents.rename(detached)
        location = self.open_location()
        with self.open_register(location) as register:
            with self.assertRaises((OSError, ValueError)):
                register.recover_web()
            self.assertEqual(register.file(file)['archive_state'], 'pending')
        detached.rename(self.documents)
        with self.open_register(location) as register:
            register.recover_web()
            self.assertEqual(register.file(file)['archive_state'], 'done')
            self.assertEqual(register.db.execute('SELECT count(*) FROM files WHERE parent_id=?', (file,)).fetchone()[0], 1)

    def test_application_reports_archive_size_limit_without_publishing_member(self):
        fixture = self.root / 'bounded.zip'
        with zipfile.ZipFile(fixture, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('sample.txt', b'fixture' * 8)
        with self.open_register(self.open_location()) as register:
            letter = register.ingest(message(), 'eml:budget')
            with patch('bonit.archives.MAX_EXPANDED', 16):
                archive_id = register.add_manual(letter, fixture)
            archive_row = register.file(archive_id)
            self.assertEqual(archive_row['archive_state'], 'issues')
            self.assertIn('лимит', archive_row['archive_issue'])
            self.assertEqual(register.db.execute('SELECT count(*) FROM files WHERE parent_id=?', (archive_id,))
                             .fetchone()[0], 0)

    def test_failed_snapshot_preserves_previous_generation(self):
        with self.open_register(self.open_location()) as register:
            register.ingest(message(), 'eml:backup', region='12')
            first = publish_snapshot(register)
            snapshots = self.documents / 'Реестр отчётности' / 'Резервные копии'
            original_bytes = (snapshots / first).read_bytes()

            def failure_on_database(target, local):
                if target.suffix == '.sqlite3':
                    raise OSError('simulated unavailable share')
                atomic_output(target, local)

            with patch('bonit.register_export.atomic_output', side_effect=failure_on_database):
                with self.assertRaisesRegex(OSError, 'unavailable'):
                    publish_snapshot(register)
            self.assertEqual(list(snapshots.iterdir()), [snapshots / first])
            self.assertEqual(len(list(snapshots.parent.glob('*.csv'))), 2)
            self.assertEqual((snapshots / first).read_bytes(), original_bytes)
            with closing(sqlite3.connect(snapshots / first)) as db:
                self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            second = publish_snapshot(register)
            self.assertNotEqual(first, second)
            self.assertEqual(len(list(snapshots.glob('*.sqlite3'))), 2)
            self.assertEqual(len(list(snapshots.parent.glob('*.csv'))), 4)

    def test_scheduled_snapshot_retries_failure_and_runs_once_for_a_day(self):
        location = self.open_location()
        with self.open_register(location) as register:
            register.ingest(message(), 'eml:scheduled', region='12')
        stop = SimpleNamespace(cycles=0)
        stop.is_set = lambda: stop.cycles >= 3
        stop.wait = lambda _: setattr(stop, 'cycles', stop.cycles + 1)
        server = SimpleNamespace(stop=stop, lock=threading.RLock(), register=lambda: self.open_register(location))
        attempts = 0

        def first_snapshot_fails(register):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError('simulated outage')
            return publish_snapshot(register)

        with patch('bonit.web.publish_snapshot', side_effect=first_snapshot_fails):
            Workspace.maintenance_loop(server)
        self.assertEqual(attempts, 2)
        self.assertEqual(server.storage_status, '')
        with self.open_register(location) as register:
            self.assertIsNotNone(register.db.execute("SELECT value FROM metadata WHERE key='snapshot_day'").fetchone())
        self.assertEqual(len(list(self.documents.glob('Реестр отчётности/Резервные копии/*.sqlite3'))), 1)

    def test_migration_backfills_form_and_does_not_change_version_three(self):
        from bonit import model
        source = self.root / 'source.sqlite3'
        self.documents.mkdir()
        identity = 'fixture-registry-id'
        (self.documents / MARKER).write_text(identity, encoding='ascii')
        old_schema = Path(model.__file__).with_name('schema.sql').read_text(encoding='utf-8').split(
            'CREATE TABLE IF NOT EXISTS email_sources', 1)[0]
        with closing(sqlite3.connect(source)) as db, db:
            db.executescript(old_schema + '''
                ALTER TABLE emails ADD COLUMN region_confirmed INTEGER NOT NULL DEFAULT 0;
                ALTER TABLE files ADD COLUMN breed TEXT NOT NULL DEFAULT '';
                ALTER TABLE files ADD COLUMN farm_status TEXT NOT NULL DEFAULT '';
                ALTER TABLE files ADD COLUMN content_checked INTEGER NOT NULL DEFAULT 0;
                PRAGMA user_version=3;
            ''')
            db.executemany('INSERT INTO metadata VALUES (?,?)', [('uuid', identity), ('storage', str(self.documents))])
            db.execute('''INSERT INTO emails(id,origin,raw_hash,subject,sender,sent,received,message_id,body)
                          VALUES ('email','imap:old','hash','Title','Sender','','old date','','')''')
            db.execute("""INSERT INTO files(id,email_id,origin,source,name,relative_name,stage_path,storage_path,
               file_format,sha256,size,kind,direction,farm,qualifier,evidence)
               VALUES ('file','email','mime:1','attachments','form.xlsx','form.xlsx','stage','r/form.xlsx',
               '.xlsx','hash',1,'Приложение','молочный','','КРС-10','')""")
        (self.profile / 'web-location.json').write_text(json.dumps({'database': str(source), 'identity': identity}))
        before = hashlib.sha256(source.read_bytes()).digest()
        target = self.root / 'new' / 'register.sqlite3'
        migrate_registry(self.profile, target, SCHEMA)
        self.assertEqual(hashlib.sha256(source.read_bytes()).digest(), before)
        with closing(sqlite3.connect(target)) as db:
            self.assertEqual(db.execute('SELECT form_code FROM file_registry').fetchone()[0], 'КРС-10')
            self.assertEqual(db.execute('SELECT email_id,received FROM email_sources').fetchone(),
                             ('email', 'old date'))
            self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_concurrent_operator_requests_cannot_overwrite_a_newer_revision(self):
        salt, digest = new_hash('Fixture-only password 2026')
        accounts = self.profile / 'accounts.json'
        accounts.write_text(json.dumps({login: {'admin': True, 'password_hash': f'{salt.hex()}:{digest}'}
                                        for login in ('first@example.test', 'second@example.test')}))
        with Workspace(0, self.profile, self.documents, accounts=load_accounts(accounts)) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            self.addCleanup(thread.join)
            base = f'http://127.0.0.1:{server.server_port}'
            try:
                def client(login):
                    connection = build_opener(HTTPCookieProcessor(CookieJar()))
                    def request(path, data=None, headers=None):
                        kwargs = {'X-Bonit-Request': 'workspace', **(headers or {})}
                        body = data if data is None or isinstance(data, bytes) else json.dumps(data).encode()
                        try:
                            result = connection.open(Request(base + path, body, kwargs), timeout=5)
                        except HTTPError as error:
                            result = error
                        with result:
                            return result.code, json.load(result)
                    self.assertEqual(request('/api/login', {
                        'email': login, 'password': 'Fixture-only password 2026'})[0], 200)
                    return request

                first, second = [client(email) for email in ('first@example.test', 'second@example.test')]
                code, payload = first('/api/eml', message(), {'X-File-Name': 'fixture.eml'})
                self.assertEqual(code, 200)
                endpoint = f"/api/letters/{payload['id']}"
                _, card = first(endpoint)
                revision = {'revision': card['revision'], 'previous': [card['region'], card['period']],
                            'region': '12', 'period': '2025'}
                with concurrent.futures.ThreadPoolExecutor(2) as pool:
                    results = [pool.submit(session, endpoint + '/region', revision) for session in (first, second)]
                    self.assertEqual(sorted(job.result()[0] for job in results), [200, 409])
            finally:
                server.shutdown()
