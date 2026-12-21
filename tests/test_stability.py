"""Regression coverage for the server registry, shared storage, and recovery."""

import concurrent.futures
import csv
import errno
import hashlib
import io
import json
import sqlite3
import ssl
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import closing, contextmanager
from email.message import EmailMessage
from http.cookiejar import CookieJar
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener

from bonit.appendices import classify_content, sheet_type, tokens
from bonit.archives import ArchiveError, Budget, checked_path
from bonit.layout import extended_windows_path
from bonit.model import MARKER, Register, effective_format, safe_name
from bonit.register_export import atomic_output, export_csv, publish_snapshot
from bonit.rules import classify, reporting_period, suggested_region
from bonit.web import SCHEMA, Handler, OperatorRegister, Workspace, detail, diagnostics
from bonit.web_accounts import Operator, load_accounts, new_hash
from bonit.web_completeness import periods, region_files, set_online_receipt
from bonit.web_registry import RegistryLocation, migrate_registry


class InterruptedMove(BaseException):
    """Simulate interruption without entering the regular I/O cleanup path."""


class FinalRulesTests(unittest.TestCase):
    def test_windows_names_remain_safe_after_truncation(self):
        self.assertEqual(safe_name('я' * 64 + ' ещё'), 'я' * 64)
        self.assertEqual(safe_name('я' * 64 + '.ещё')[-1], 'я')
        self.assertEqual(safe_name('CON.txt'), '_CON.txt')
        self.assertEqual(safe_name('LPT¹'), '_LPT¹')
        self.assertEqual(safe_name('документ?.pdf'), 'документ_.pdf')

    def test_parent_folders_and_known_database_names_are_conservative(self):
        self.assertEqual(classify('лист.xls', 'Пакет/Коды районов/лист.xls')[0], 'Коды районов')
        self.assertEqual(classify('лист.pdf', 'Пакет/Коды районов/Коды хозяйств/лист.pdf')[0], '')
        self.assertEqual(classify('справка о БД.pdf', 'Пакет/Коды районов/справка о БД.pdf')[0], '')
        self.assertEqual(classify('Селекс-2025-12-01.fdb', 'Пакет/Селекс-2025-12-01.fdb')[0],
                         'Селэкс — молочный скот')
        self.assertEqual(classify('неизвестно.fdb', 'Пакет/неизвестно.fdb')[0], '')
        self.assertTrue(extended_windows_path(r'\\server\share').endswith(r'UNC\server\share'))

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

    def test_appendix_workbook_preserves_individual_forms_and_mixed_directions(self):
        sheets = [
            ('Главная', [{0: 'Опись приложений к бонитировке'}]),
            ('КРС-3.1', [{0: 'Отчёт о постановке быков-производителей молочного направления',
                         1: 'Дата завоза семени'}]),
            ('КРС-5.2', [{0: 'Отчёт о наличии племенных быков-производителей мясного направления',
                         1: 'Наличие быков на отчётную дату'}]),
        ]
        with patch('bonit.appendices.Spreadsheet.sheets', return_value=iter(sheets)):
            result = classify_content(Path('unused'), 'Приложения.xlsx', '', '.xlsx')
        self.assertEqual(result.kind, 'Комплект приложений')
        self.assertEqual(result.direction, '')
        self.assertEqual(result.sheets, (('КРС-3.1', 'КРС-3.1'), ('КРС-5.2', 'КРС-5.2')))
        wrong_name = ('КРС-5.1', sheets[-1][1])
        with patch('bonit.appendices.Spreadsheet.sheets', return_value=iter([*sheets[:2], wrong_name])):
            result = classify_content(Path('unused'), 'Приложения.xlsx', '', '.xlsx')
        self.assertEqual(result.kind, '')
        self.assertEqual(result.sheets, (('КРС-3.1', 'КРС-3.1'),))
        with patch('bonit.appendices.Spreadsheet.sheets', return_value=iter([*sheets, wrong_name])):
            result = classify_content(Path('unused'), 'Приложения.xlsx', '', '.xlsx')
        self.assertEqual(result.kind, 'Комплект приложений')
        self.assertIn('неподтверждённым номером', result.evidence)
        self.assertEqual(result.sheets, (('КРС-3.1', 'КРС-3.1'), ('КРС-5.2', 'КРС-5.2')))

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

    def test_completeness_offers_2025_and_keeps_online_receipts_separate_by_year(self):
        with self.open_register(self.open_location()) as register:
            db = register.db
            operator = SimpleNamespace(sees=lambda region: region == '12')
            self.assertEqual(periods(db, operator, '2026'), ['2026', '2025'])
            files = region_files(db, '12', '2025')['files']
            self.assertTrue(any(file['status'] == 'missing' and file['form_code'] == 'КРС-3.1'
                                for file in files))
            self.assertTrue(any(file['status'] == 'missing' and file['kind'] == 'Региональный свод'
                                for file in files))
            self.assertEqual(region_files(db, '12', '2024')['files'], [])

            def online_status(period):
                return next(file['status'] for file in region_files(db, '12', period)['files']
                            if file['form_code'] == 'КРС-1.1')

            self.assertEqual(online_status('2025'), 'online_missing')
            set_online_receipt(db, '12', '2025', 'КРС-1.1', True)
            self.assertEqual(online_status('2025'), 'online_received')
            self.assertEqual(online_status('2026'), 'online_missing')
            set_online_receipt(db, '12', '2025', 'КРС-1.1', False)
            self.assertEqual(online_status('2025'), 'online_missing')

    def test_manual_directory_paths_preserve_distinct_files_and_retries(self):
        source = self.root / 'supplement.txt'
        source.write_bytes(b'fixture')
        with self.open_register(self.open_location()) as register:
            ident = register.ingest(message(), 'eml:folder-test', region='12', period='2025')
            first = register.add_manual(ident, source, name='лист.txt', relative_name='Пакет/Первая/лист.txt')
            second = register.add_manual(ident, source, name='лист.txt', relative_name='Пакет/Вторая/лист.txt')
            again = register.add_manual(ident, source, name='лист.txt', relative_name='Пакет/Первая/лист.txt')
            self.assertEqual(first, again)
            self.assertNotEqual(first, second)
            one, two = register.file(first), register.file(second)
            self.assertEqual(one['relative_name'], 'Пакет/Первая/лист.txt')
            self.assertNotEqual(one['storage_path'], two['storage_path'])
            self.assertEqual(register.file_path(one).read_bytes(), register.file_path(two).read_bytes())
            with self.assertRaises(ValueError):
                register.add_manual(ident, source, name='лист.txt', relative_name='../лист.txt')

    def test_long_windows_paths_and_case_collisions_keep_unique_documents(self):
        storage = self.root / ('x' * 170)
        location = RegistryLocation(self.profile, storage, SCHEMA)
        self.addCleanup(location.close)
        source = self.root / 'document.txt'
        source.write_bytes(b'fixture')
        with closing(Register(self.profile, storage, database=location.database,
                              expected_identity=location.identity, local_database=True,
                              regional_storage=True, storage_guard=location.guard_storage)) as register:
            mail = EmailMessage()
            mail['Subject'] = '№ исправление длинного пути ' + 'Ж' * 70
            mail.set_content('Данные проверки')
            ident = register.ingest(mail.as_bytes(), 'eml:long-026', region='12', period='2025')
            first = register.add_manual(ident, source, name='Я' * 70 + '.txt', relative_name='первый/'+'Я' * 70 + '.txt')
            second = register.add_manual(ident, source, name='я' * 70 + '.txt', relative_name='второй/'+'я' * 70 + '.txt')
            files = [register.file(first), register.file(second)]
            self.assertTrue(all(row['state'] == 'stored' for row in files))
            self.assertNotEqual(files[0]['storage_path'].casefold(), files[1]['storage_path'].casefold())
            self.assertGreater(len(str(register.file_path(files[0]))), 260)
            self.assertTrue(all(register.file_path(row).read_bytes() == b'fixture' for row in files))

    def test_retry_repairs_legacy_trailing_space_only_after_verified_copy(self):
        location = self.open_location()
        with self.open_register(location) as register:
            for region, subject in [('03', 'Бурятия за 2025 год по'), ('18', 'Удмуртия ссылка на яндекс')]:
                email = EmailMessage()
                prefix = subject + 'я' * (64 - len(subject))
                email['Subject'] = prefix + ' продолжение'
                email.set_content('Данные проверки')
                raw = email.as_bytes()
                ident = register.ingest(raw, 'eml:legacy-'+region, region=region, period='2025')
                original = register.detail(ident, classify=False)[1][0]
                self.assertEqual(original['state'], 'stored')
                existing = register.file_path(original)
                existing.unlink()  # The legacy profile has only its verified copy in the staging area.
                folder = register.db.execute('SELECT name FROM letter_folders WHERE email_id=?', (ident,)).fetchone()[0]
                legacy = original['storage_path'].replace('/'+folder+'/', '/'+folder+' /')
                with register.db:
                    register.db.execute('UPDATE letter_folders SET name=?,name_key=? WHERE email_id=?',
                                        (folder+' ', folder.casefold()+' ', ident))
                    register.db.execute("UPDATE files SET storage_path=?,state='pending' WHERE id=?",
                                        (legacy, original['id']))
                with patch.object(Register, 'copy_to_storage', side_effect=OSError('Пробный отказ записи')):
                    register.retry_file(original['id'])
                    self.assertEqual(register.file(original['id'])['storage_path'], legacy)
                register.retry_file(original['id'])
                repaired = register.file(original['id'])
                self.assertEqual((repaired['email_id'], repaired['sha256']), (ident, original['sha256']))
                self.assertEqual(repaired['state'], 'stored')
                self.assertNotEqual(repaired['storage_path'], legacy)
                self.assertEqual(register.file_path(repaired).read_bytes(), raw)
                self.assertEqual(len(register.detail(ident, classify=False)[1]), 1)
            self.assertEqual(register.db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_eml_records_receipt_only_when_received_header_has_a_date(self):
        dated = self.root / 'dated.eml'
        dated.write_bytes(b'Received: by test; invalid\r\n'
                          b'Received: from local by test; Fri, 4 Dec 2026 10:01:00 +0300\r\n'
                          + message())
        undated = self.root / 'undated.eml'
        undated.write_bytes(b'Date: Fri, 4 Dec 2026 10:00:00 +0300\r\n' + message())
        with self.open_register(self.open_location()) as register:
            first = register.import_eml(dated, period='2025')
            second = register.import_eml(undated, period='2025')
            received = register.db.execute('SELECT received FROM emails WHERE id=?', (first,)).fetchone()[0]
            self.assertEqual(received, '2026-12-04T10:01:00+03:00')
            self.assertEqual(register.db.execute('SELECT received FROM emails WHERE id=?', (second,)).fetchone()[0], '')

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
            self.assertEqual(list(snapshots.iterdir()), [(snapshots / first).parent])
            self.assertEqual(len(list((snapshots / first).parent.glob('*.csv'))), 2)
            self.assertEqual((snapshots / first).read_bytes(), original_bytes)
            with closing(sqlite3.connect(snapshots / first)) as db:
                self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            second = publish_snapshot(register)
            self.assertNotEqual(first, second)
            self.assertEqual(len(list(snapshots.glob('*/*.sqlite3'))), 2)
            self.assertEqual(len(list(snapshots.glob('*/*.csv'))), 4)

    def test_scheduled_snapshot_retries_failure_and_runs_once_for_a_day(self):
        location = self.open_location()
        with self.open_register(location) as register:
            register.ingest(message(), 'eml:scheduled', region='12')
        stop = SimpleNamespace(cycles=0)
        stop.is_set = lambda: stop.cycles >= 3
        stop.wait = lambda _: setattr(stop, 'cycles', stop.cycles + 1)
        server = SimpleNamespace(import_lock=threading.RLock(), stop=stop, lock=threading.RLock(),
                                 register=lambda: self.open_register(location), cleanup_uploads=lambda: None,
                                 updates=SimpleNamespace(maintenance=False))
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
        self.assertEqual(len(list(self.documents.glob('Реестр отчётности/Резервные копии/*/*.sqlite3'))), 1)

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

    def test_information_letter_requires_file_categories_and_records_operators(self):
        location = self.open_location()
        first_actor = Operator('first', frozenset({'12'}), full_name='Иванов Иван Иванович')
        second_actor = Operator('second', frozenset({'12'}), full_name='Петров Пётр Петрович')

        def open_operator(actor):
            return closing(OperatorRegister(self.profile, self.documents, actor, database=location.database,
                                            expected_identity=location.identity, local_database=True,
                                            regional_storage=True, storage_guard=location.guard_storage))

        with open_operator(first_actor) as register:
            ident = register.ingest(message(b'first', b'second'), 'eml:information', region='12', period='2025')
            _, first, second = register.detail(ident, classify=False)[1]
            # Reproduce an informational letter closed by the previous version.
            with register.db:
                register.db.execute('UPDATE emails SET region_confirmed=1 WHERE id=?', (ident,))
                register.db.execute('INSERT INTO web_letters VALUES (?,1,1)', (ident,))
            register.db.executescript(SCHEMA)
            row = detail(register, ident)
            self.assertTrue(row['informational'])
            self.assertFalse(row['completed'])
            self.assertEqual(register.db.execute('SELECT completed FROM web_letters WHERE email_id=?', (ident,)).fetchone()[0], 0)
            with self.assertRaises(ValueError):
                Handler.complete_letter(None, register, row)
            register.edit(first['id'], 'Информация', '', '', '', web=True)
            register.accept(first['id'])
            register.edit(second['id'], 'Информация', '', '', '', web=True)

        with open_operator(second_actor) as register:
            Handler.complete_letter(None, register, detail(register, ident))
            row = detail(register, ident, include_audit=True)
            self.assertTrue(row['informational'])
            self.assertTrue(row['completed'])
            self.assertEqual(row['approval']['operator'], 'second')
            self.assertEqual(row['approval']['full_name'], second_actor.full_name)
            self.assertTrue(row['approval']['created'])
            files = {file['id']: file for file in row['files'] if file['document']}
            self.assertEqual(files[first['id']]['approval']['operator'], 'first')
            self.assertEqual(files[first['id']]['approval']['full_name'], first_actor.full_name)
            self.assertEqual(files[first['id']]['last_change']['full_name'], first_actor.full_name)
            self.assertEqual(files[second['id']]['approval']['operator'], 'second')
            self.assertEqual({file['review'] for file in files.values()}, {'accepted'})
            self.assertEqual({file['kind'] for file in files.values()}, {'Информация'})
            regional = region_files(register.db, '12', '2025')['files']
            self.assertEqual({file['id'] for file in regional if file.get('kind') == 'Информация'}, set(files))
            self.assertFalse(any(file.get('kind') == 'Информация'
                                 for file in region_files(register.db, '13', '2025')['files']))

    def test_complete_confirms_ready_documents_without_partial_acceptance(self):
        salt, digest = new_hash('fixture-password')
        actor = 'operator@example.test'
        accounts = self.profile / 'accounts.json'
        accounts.write_text(json.dumps({actor: {'admin': True, 'password_hash': f'{salt.hex()}:{digest}'}}))
        with Workspace(0, self.profile, self.documents, accounts=load_accounts(accounts)) as server:
            with server.lock, server.register() as register:
                ident = register.ingest(message(b'first', b'second'), 'eml:complete', region='12', period='2025')
                original, first, second = register.detail(ident, classify=False)[1]
                register.edit(first['id'], 'Дополнительный материал', '', '', '', web=True)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            connection = build_opener(HTTPCookieProcessor(CookieJar()))
            base = f'http://127.0.0.1:{server.server_port}'
            endpoint = f'/api/letters/{ident}'

            def request(path, data=None):
                body = None if data is None else json.dumps(data).encode()
                try:
                    response = connection.open(Request(base + path, body, {'X-Bonit-Request': 'workspace'}), timeout=5)
                except HTTPError as error:
                    response = error
                with response:
                    return response.code, json.load(response)

            try:
                self.assertEqual(request('/api/login', {'email': actor, 'password': 'fixture-password'})[0], 200)
                row = request(endpoint)[1]
                self.assertEqual(request(endpoint + '/complete', {'revision': row['revision']})[0], 400)
                with server.lock, server.register() as register:
                    self.assertFalse(register.detail(ident, classify=False)[0]['region_confirmed'])
                    self.assertEqual(register.file(first['id'])['review'], 'pending')
                    register.edit(second['id'], 'Дополнительный материал', '', '', '', web=True)
                row = request(endpoint)[1]
                self.assertFalse(row['region_confirmed'])
                payload = {'revision': row['revision']}
                record_acceptance = OperatorRegister.record_acceptance

                def fail_on_second(register, file, key):
                    if file['id'] == second['id']:
                        raise OSError('Тестовый сбой при записи второго документа')
                    record_acceptance(register, file, key)

                with patch.object(OperatorRegister, 'record_acceptance', fail_on_second):
                    self.assertEqual(request(endpoint + '/complete', payload)[0], 400)
                unchanged = request(endpoint)[1]
                self.assertEqual(unchanged['revision'], row['revision'])
                self.assertFalse(unchanged['completed'])
                self.assertFalse(unchanged['region_confirmed'])
                self.assertEqual([file['review'] for file in unchanged['files'] if file['document']],
                                 ['pending', 'pending'])

                self.assertEqual(request(endpoint + '/complete', payload)[0], 200)
                self.assertEqual(request(endpoint + '/complete', payload)[0], 200)
                completed = request(endpoint)[1]
                self.assertTrue(completed['completed'])
                self.assertTrue(completed['region_confirmed'])
                self.assertEqual([file['review'] for file in completed['files'] if file['document']],
                                 ['accepted', 'accepted'])
                with server.lock, server.register() as register:
                    self.assertEqual(register.file(original['id'])['review'], 'pending')
                    self.assertEqual(register.db.execute('PRAGMA foreign_key_check').fetchall(), [])
                    audit = register.db.execute("SELECT payload FROM audit WHERE event='Письмо обработано' AND object_id=?",
                                                (ident,)).fetchall()
                    self.assertEqual([json.loads(item['payload'])['оператор'] for item in audit], [actor])
            finally:
                server.shutdown()
                thread.join()

    def test_managed_users_revoke_sessions_and_protect_last_admin(self):
        from bonit.web_accounts import SessionStore

        access = SessionStore(self.profile, None)
        admin = access.create_admin('admin@example.test', 'abcdef')
        args = {'login': 'operator', 'admin': False, 'all_regions': False,
                'enabled': True, 'regions': ['12'], 'password': 'abcdef'}
        with self.assertRaises(ValueError):
            access.save_user({**args, 'password': 'abcde'}, {'12'})
        access.save_user(args, {'12'})
        operator = access.sign_in('operator', 'abcdef')
        self.assertTrue(operator.sees('12'))
        self.assertFalse(operator.sees('13'))
        self.assertTrue(operator.needs_profile)
        token, _ = access.issue(operator, False)
        with self.assertRaises(ValueError):
            access.set_full_name('operator', 'Иванов')
        access.set_full_name('operator', ' Иванов   Иван Иванович ')
        self.assertFalse(access.operator(token).needs_profile)
        self.assertEqual(access.operator(token).full_name, 'Иванов Иван Иванович')
        with self.assertRaises(ValueError):
            access.set_full_name('operator', 'Петров Пётр')
        access.save_user({**args, 'password': '', 'all_regions': True}, {'12'})
        self.assertIsNone(access.operator(token))
        self.assertTrue(access.sign_in('operator', 'abcdef').sees('13'))
        access.change_password('operator', 'abcdef', 'uvwxyz')
        self.assertIsNone(access.sign_in('operator', 'abcdef'))
        access.save_user({**args, 'password': '', 'enabled': False}, {'12'})
        self.assertIsNone(access.sign_in('operator', 'uvwxyz'))
        with self.assertRaisesRegex(ValueError, 'последнего администратора'):
            access.save_user({**args, 'login': admin.name, 'enabled': False}, {'12'})
        access.save_user({**args, 'password': ''}, {'12'})
        restored = SessionStore(self.profile, None).sign_in('operator', 'uvwxyz')
        self.assertEqual(restored.full_name, 'Иванов Иван Иванович')

    def test_full_mail_scan_skips_registry_sources_and_retries_missing_mail(self):
        from bonit import web_mail

        raw = {number: message(str(number).encode()) for number in range(1, 26)}
        folder = b'INBOX'
        prefix = f'imap:test:{folder.hex()}:77:'
        with closing(Register(self.profile, self.documents)) as register:
            register.ingest(raw[7], prefix + '7', period='2025')
            register.ingest(raw[8], 'eml:previously-imported', period='2025')
        seen = []
        fail = {3}

        def command(verb, *args):
            if verb == 'SEARCH':
                self.assertEqual(args, (None, 'ALL'))
                return 'OK', [b' '.join(str(number).encode() for number in raw)]
            number = int(args[0])
            return 'OK', [f'1 (UID {number} RFC822.SIZE {len(raw[number])})'.encode()]

        def body(_, uid, size, cancel):
            number = int(uid)
            seen.append(number)
            if number in fail:
                raise ValueError('Условный отказ загрузки')
            return raw[number]

        args = (SimpleNamespace(uid=command), folder, 'test', {'period': '2025'}, self.profile,
                self.documents, threading.RLock(), threading.Event())

        def scan(epoch):
            seen.clear()
            result = web_mail.ScanResult()
            with patch('bonit.web_mail.imap.select_epoch', return_value=epoch), patch(
                    'bonit.web_mail.imap.read_message', side_effect=body):
                web_mail.sync_folder(*args, result)
            return result

        first = scan('77')
        self.assertEqual((first.imported, first.skipped, len(first.issues)), (22, 2, 1))
        self.assertEqual(seen, [number for number in raw if number != 7])
        fail.clear()
        self.assertEqual(scan('77'), web_mail.ScanResult(imported=1, skipped=24))
        self.assertEqual(seen, [3])
        self.assertEqual(scan('80'), web_mail.ScanResult(skipped=25))
        self.assertEqual(seen, list(raw))
        self.assertEqual(scan('80'), web_mail.ScanResult(skipped=25))
        self.assertEqual(seen, [])
        with closing(Register(self.profile, self.documents)) as register:
            self.assertEqual(len(register.inbox()), 25)
            self.assertEqual(register.db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_web_mail_runs_only_on_request_and_does_not_queue_second_click(self):
        from bonit import web_mail

        started = threading.Event()
        release = threading.Event()

        def scan(*args, **kwargs):
            started.set()
            if not release.wait(5):
                raise AssertionError('Тест не разрешил закончить проверку')
            return web_mail.ScanResult(imported=2, skipped=1)

        with patch('bonit.web.web_mail.synchronize', side_effect=scan) as synchronize, patch(
                'bonit.web.web_mail.list_folders', return_value=[]), patch('bonit.web.mail_password'):
            with self.audit_http() as (server, request):
                try:
                    self.assertEqual(request('/api/mail-connection', {'host': 'imap.example.test',
                        'login': 'test@example.test', 'password': 'fixture'})[0], 200)
                    self.assertEqual(request('/api/settings', {'folder': 'INBOX', 'minutes': 1})[0], 200)
                    self.assertEqual(json.loads(request('/api/mail-status')[1])['state'], 'ready')
                    self.assertFalse(started.wait(0.1))
                    with server.lock, server.register() as register:
                        self.assertEqual(register.profile()['minutes'], 0)
                    self.assertEqual(request('/api/mail-check', {})[0], 200)
                    self.assertTrue(started.wait(2))
                    self.assertEqual(json.loads(request('/api/mail-status')[1])['state'], 'running')
                    self.assertEqual(request('/api/mail-check', {})[0], 200)
                    self.assertEqual(request('/api/mail-history', {})[0], 404)
                    release.set()
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline:
                        status = json.loads(request('/api/mail-status')[1])
                        if status['state'] == 'done':
                            break
                        time.sleep(0.01)
                    self.assertEqual(status['state'], 'done')
                    self.assertIn('Новых писем: 2', status['message'])
                    self.assertIn('Уже в реестре: 1', status['message'])
                    self.assertEqual(synchronize.call_count, 1)
                finally:
                    release.set()

    def test_storage_probe_leaves_documents_untouched(self):
        from bonit.web_storage import check_storage

        folder = self.root / 'files'
        folder.mkdir()
        original = folder / 'keep.txt'
        original.write_text('fixture')
        self.assertEqual(check_storage(str(folder), 'expected')['marker'], 'missing')
        self.assertEqual(list(folder.iterdir()), [original])
        self.assertEqual(original.read_text(), 'fixture')
        with self.assertRaisesRegex(ValueError, 'недоступна'):
            check_storage(str(folder / 'missing'), 'expected')
        with patch('tempfile.TemporaryDirectory', side_effect=PermissionError()):
            with self.assertRaisesRegex(ValueError, 'создать'):
                check_storage(str(folder), 'expected')

    def test_first_admin_password_requires_six_characters(self):
        with Workspace(0, self.profile, self.documents) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            base = f'http://127.0.0.1:{server.server_port}'
            connection = build_opener(HTTPCookieProcessor(CookieJar()))
            name = 'admin@example.test'

            def log_in(password, *, setup):
                data = json.dumps({'email': name, 'password': password, 'setup': setup}).encode()
                request = Request(base + '/api/login', data, {'X-Bonit-Request': 'workspace'})
                try:
                    response = connection.open(request, timeout=5)
                except HTTPError as error:
                    response = error
                with response:
                    return response.code, json.load(response)

            try:
                for password in ('abcde', '😀😀😀😀😀'):
                    with self.subTest(password=password):
                        status, payload = log_in(password, setup=True)
                        self.assertEqual(status, 400)
                        self.assertIn('от 6 до 256 символов', payload['error'])
                        self.assertTrue(server.access.needs_setup())
                self.assertEqual(log_in('abcdef', setup=True), (200, {'user': name, 'admin': True}))
                self.assertEqual(log_in('abcdef', setup=False), (200, {'user': name, 'admin': True}))
            finally:
                server.shutdown()
                thread.join()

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

    def test_unassigned_letter_is_shared_until_an_operator_assigns_their_region(self):
        with self.audit_http() as (server, admin):
            base = f'http://127.0.0.1:{server.server_port}'

            def client(login, regions):
                settings = {'login': login, 'password': 'fixture-password', 'regions': regions,
                            'admin': False, 'all_regions': False, 'enabled': True}
                self.assertEqual(admin('/api/admin/users', settings)[0], 200)
                opener = build_opener(HTTPCookieProcessor(CookieJar()))

                def request(path, data=None):
                    body = json.dumps(data).encode() if data is not None else None
                    try:
                        response = opener.open(Request(base + path, body, {'X-Bonit-Request': 'workspace'}), timeout=5)
                    except HTTPError as error:
                        response = error
                    with response:
                        return response.code, response.read()

                self.assertEqual(request('/api/login', {'email': login, 'password': settings['password']})[0], 200)
                self.assertTrue(json.loads(request('/api/session')[1])['needs_profile'])
                self.assertEqual(request('/api/inbox')[0], 403)
                self.assertEqual(request('/api/account/profile', {'full_name': 'Имя'})[0], 400)
                name = 'Иванов Иван Иванович' if login == 'assigned' else 'Петров Пётр Петрович'
                self.assertEqual(request('/api/account/profile', {'full_name': name, 'login': 'audit@example.test'})[0], 200)
                profile = json.loads(request('/api/session')[1])
                self.assertFalse(profile['needs_profile'])
                self.assertEqual(profile['full_name'], name)
                self.assertEqual(request('/api/account/profile', {'full_name': 'Другой Оператор'})[0], 400)
                self.assertEqual(request('/api/logout', {})[0], 200)
                self.assertEqual(request('/api/login', {'email': login, 'password': settings['password']})[0], 200)
                self.assertFalse(json.loads(request('/api/session')[1])['needs_profile'])
                return request

            assigned = client('assigned', ['12', '14'])
            other = client('other', ['13'])
            with server.lock, server.register() as register:
                letter = register.ingest(message(b'unassigned'), 'eml:unassigned', period='2025')
                file = next(row for row in register.detail(letter, classify=False)[1] if row['source'] == 'attachments')
                unrelated = register.ingest(message(b'regional'), 'eml:regional', region='13', period='2025')
            endpoint = f'/api/letters/{letter}'
            download = f"/api/files/{file['id']}/source"
            for operator in (assigned, other):
                self.assertIn(letter, {row['id'] for row in json.loads(operator('/api/inbox')[1])})
                self.assertEqual(operator(endpoint)[0], 200)
                self.assertEqual(operator(download), (200, b'unassigned'))
                self.assertIn(letter.encode(), operator('/api/email-registry.csv')[1])
            self.assertEqual(assigned(f'/api/letters/{unrelated}')[0], 404)
            card = json.loads(assigned(endpoint)[1])
            update = {'revision': card['revision'], 'previous': ['', '2025'], 'region': '13', 'period': '2025'}
            self.assertEqual(card['region'], '')
            self.assertEqual(assigned(endpoint + '/region', update)[0], 403)
            self.assertEqual(assigned(endpoint + '/region', {**update, 'region': '14'})[0], 200)
            card = json.loads(assigned(endpoint)[1])
            self.assertEqual(card['region'], '14')
            self.assertNotIn('last_change', card)
            admin_card = json.loads(admin(endpoint)[1])
            self.assertEqual(admin_card['last_change']['operator'], 'assigned')
            self.assertEqual(admin_card['last_change']['full_name'], 'Иванов Иван Иванович')
            self.assertEqual(assigned(endpoint + '/region',
                {**update, 'revision': card['revision'], 'previous': ['14', '2025'], 'region': ''})[0], 403)
            self.assertEqual(other(endpoint)[0], 404)
            self.assertEqual(other(download)[0], 404)
            self.assertNotIn(letter.encode(), other('/api/inbox')[1])
            self.assertNotIn(letter.encode(), other('/api/email-registry.csv')[1])
            self.assertNotIn(file['id'].encode(), other('/api/file-registry.csv')[1])
            card = json.loads(assigned(endpoint)[1])
            document = next(item for item in card['files'] if item['id'] == file['id'])
            self.assertEqual(assigned(endpoint + '/file', {
                'revision': card['revision'], 'id': file['id'], 'operation': 'edit',
                'previous': [document['kind'], document['direction'], document['qualifier']],
                'kind': 'Информация', 'direction': ''})[0], 200)
            card = json.loads(assigned(endpoint)[1])
            self.assertEqual(assigned(endpoint + '/complete', {'revision': card['revision']})[0], 200)
            card = json.loads(assigned(endpoint)[1])
            self.assertTrue(card['completed'])
            self.assertNotIn('approval', card)
            self.assertNotIn('last_change', card)
            document = next(item for item in card['files'] if item['id'] == file['id'])
            self.assertEqual(document['review'], 'accepted')
            self.assertNotIn('approval', document)
            self.assertNotIn('last_change', document)
            admin_card = json.loads(admin(endpoint)[1])
            self.assertEqual(admin_card['approval']['full_name'], 'Иванов Иван Иванович')
            document = next(item for item in admin_card['files'] if item['id'] == file['id'])
            self.assertEqual(document['approval']['full_name'], 'Иванов Иван Иванович')
            self.assertEqual(document['last_change']['full_name'], 'Иванов Иван Иванович')
            with server.lock, server.register() as register:
                payload = json.loads(register.db.execute(
                    "SELECT payload FROM audit WHERE event='Письмо обработано' AND object_id=?", (letter,)).fetchone()[0])
                self.assertEqual(payload['оператор'], 'assigned')
                self.assertEqual(payload['ФИО'], 'Иванов Иван Иванович')

    def test_confirmed_mail_recovers_from_original_after_interruption(self):
        raw = message()
        location = self.open_location()
        with self.open_register(location) as register:
            def interrupt_before_original(step):
                if step == 'Сохранение исходного письма':
                    raise InterruptedMove()

            with self.assertRaises(InterruptedMove):
                register.ingest(raw, 'eml:interrupted-original', region='12', progress=interrupt_before_original)
            ident = register.db.execute('SELECT id FROM emails').fetchone()[0]
        location.close()

        with self.open_register(self.open_location()) as register:
            register.recover_web()
            row, files, _ = register.detail(ident, classify=False)
            self.assertTrue(row['parsed'])
            self.assertEqual(len(files), 2)
            original = next(row for row in files if row['source'] == 'original')
            self.assertEqual(register.file_path(original).read_bytes(), raw)
            self.assertEqual(register.ingest(raw, 'eml:interrupted-original'), ident)
            self.assertEqual(register.db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_original_survives_rollback_before_imap_letter_is_registered(self):
        raw = message()
        location = self.open_location()
        with self.open_register(location) as register:
            with patch.object(register, 'audit', side_effect=InterruptedMove), self.assertRaises(InterruptedMove):
                register.ingest(raw, 'imap:interrupted-transaction', region='12')
            self.assertEqual(register.db.execute('SELECT count(*) FROM emails').fetchone()[0], 0)
        location.close()
        with self.open_register(self.open_location()) as register:
            register.recover_web()
            mail = register.db.execute('SELECT id,parsed FROM emails').fetchone()
            self.assertTrue(mail['parsed'])
            self.assertEqual(register.ingest(raw, 'imap:interrupted-transaction'), mail['id'])
            self.assertEqual(register.db.execute('SELECT count(*) FROM import_queue').fetchone()[0], 0)

    def test_transient_nested_archive_recovers_and_preserves_children(self):
        raw_zip = io.BytesIO()
        with zipfile.ZipFile(raw_zip, 'w') as archive:
            archive.writestr('kept.csv', b'already extracted')
            archive.writestr('later.csv', b'pending write')
        outer = io.BytesIO()
        with zipfile.ZipFile(outer, 'w') as archive:
            archive.writestr('nested.zip', raw_zip.getvalue())
        mail = EmailMessage()
        mail.set_content('Синтетическое письмо')
        mail.add_attachment(outer.getvalue(), maintype='application', subtype='zip', filename='outer.zip')
        location = self.open_location()
        with self.open_register(location) as register:
            original = register.stage_stream

            def disk_full_once(stream, name, budget=None, **options):
                if name == 'later.csv':
                    raise OSError(errno.ENOSPC, 'full')
                return original(stream, name, budget, **options)

            with patch.object(register, 'stage_stream', side_effect=disk_full_once):
                ident = register.ingest(mail.as_bytes(), 'imap:err28', region='12', period='2025')
            files = {f['name']: f for f in register.detail(ident, classify=False)[1]}
            self.assertEqual(files['nested.zip']['archive_state'], 'pending')
            kept = files['kept.csv']['id']
            pending = register.db.execute('SELECT retry_at FROM archive_retries').fetchall()
            self.assertTrue(pending)
            self.assertTrue(all(entry[0] > time.time() for entry in pending))
            register.recover_web()
            self.assertFalse(any(f['name'] == 'later.csv' for f in register.detail(ident, classify=False)[1]))
        location.close()
        with self.open_register(self.open_location()) as register:
            with patch('time.time', return_value=time.time() + 3600):
                register.recover_web()
            files = {f['name']: f for f in register.detail(ident, classify=False)[1]}
            self.assertEqual(files['kept.csv']['id'], kept)
            self.assertEqual(register.file_path(files['later.csv']).read_bytes(), b'pending write')
            self.assertEqual(files['nested.zip']['archive_state'], 'done')
            self.assertEqual(register.db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_recovery_removes_only_unreferenced_staging_files(self):
        with self.open_register(self.open_location()) as register:
            ident = register.ingest(message(), 'eml:spare', region='12')
            row = register.detail(ident, classify=False)[1][-1]
            (register.stage / row['stage_path']).touch()
            unrelated = register.stage / 'unrelated.txt'
            unrelated.write_bytes(b'leave in place')
            temporary = register.stage / ('f' * 32 + '-stale-original.eml')
            temporary.write_bytes(b'incomplete')
            register.recover_web()
            self.assertFalse(temporary.exists())
            self.assertTrue(unrelated.exists())

    def test_upgrade_requeues_only_known_temporary_archive_errors(self):
        archive = self.root / 'valid.zip'
        with zipfile.ZipFile(archive, 'w') as package:
            package.writestr('kept.csv', b'restored')
        damaged = self.root / 'damaged.zip'
        damaged.write_bytes(b'PK\x03\x04damaged archive')
        with self.open_register(self.open_location()) as register:
            mail = register.ingest(message(), 'eml:legacy-archives', region='12')
            valid = register.add_manual(mail, archive)
            invalid = register.add_manual(mail, damaged)
            saved = register.db.execute('SELECT id FROM files WHERE parent_id=?', (valid,)).fetchone()[0]
            with register.db:
                register.db.execute("UPDATE files SET archive_state='issues',archive_issue=? WHERE id=?",
                                    ('[Errno 28] No space left', valid))
            register.recover_web()
            self.assertEqual(register.file(valid)['archive_state'], 'done')
            self.assertEqual(register.file(invalid)['archive_state'], 'issues')
            self.assertEqual(register.db.execute('SELECT id FROM files WHERE parent_id=?', (valid,)).fetchone()[0], saved)

    def test_cleanup_respects_active_uploads_and_shared_budget(self):
        stale = self.profile / 'bonit-upload-ffffff_3'
        stale.mkdir()
        (stale / 'upload').write_bytes(b'incomplete')
        with Workspace(0, self.profile, self.documents) as server:
            self.assertFalse(stale.exists())
            with patch('bonit.web.TEMPORARY_LIMIT', 8):
                with server.temporary_capacity(5), server.upload_directory() as active:
                    server.cleanup_uploads()
                    self.assertTrue(active.is_dir())
                    with self.assertRaisesRegex(ValueError, 'других передач'), server.temporary_capacity(4):
                        pass
                self.assertFalse(active.exists())
                with server.temporary_capacity(8):
                    self.assertEqual(server.temporary_bytes, 8)

    def test_snapshot_is_committed_as_one_generation(self):
        with self.open_register(self.open_location()) as register:
            register.ingest(message(), 'eml:snapshot-generation', region='12')
            root = self.documents / 'Реестр отчётности' / 'Резервные копии'
            first = publish_snapshot(register)
            def interrupt(target, source):
                atomic_output(target, source)
                raise InterruptedMove()
            with patch('bonit.register_export.atomic_output', side_effect=interrupt):
                with self.assertRaises(InterruptedMove):
                    publish_snapshot(register)
            register.recover_web()
            second = publish_snapshot(register)
            self.assertNotEqual(first, second)
            generations = sorted(path for path in root.iterdir() if not path.name.startswith('.'))
            self.assertEqual(len(generations), 2)
            for generation in generations:
                self.assertEqual(len(list(generation.glob('*.csv'))), 2)
                with closing(sqlite3.connect(next(generation.glob('*.sqlite3')))) as db:
                    self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
                    self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_conflicting_direction_year_and_region_require_operator(self):
        self.assertEqual(classify('лист.txt', 'Молочный скот/Мясной скот/лист.txt')[1], '')
        self.assertEqual(reporting_period('Отчёт за 2024', 'Актуальный отчёт за 2025'), '')
        self.assertEqual(suggested_region('16 регион', [], 'Отдел Минсельхоз УР')[0], '')

    def test_csv_inherits_cloud_link_and_walks_by_parent(self):
        with self.open_register(self.open_location()) as register:
            mail = EmailMessage()
            mail.set_content('https://disk.yandex.ru/d/fixture')
            ident = register.ingest(mail.as_bytes(), 'eml:linked-nested', region='12')
            link = register.detail(ident, classify=False)[2][0]
            contents = self.root / 'cloud.zip'
            child = io.BytesIO()
            with zipfile.ZipFile(child, 'w') as archive:
                archive.writestr('folder/report.csv', b'report')
            with zipfile.ZipFile(contents, 'w') as archive:
                archive.writestr('nested.zip', child.getvalue())
            register.add_manual(ident, contents, link['id'], relative_name='Folder/cloud.zip')
            result = export_csv(register.db, 'files', {'12'}).decode('utf-8-sig')
            rows = list(csv.reader(io.StringIO(result), delimiter=';'))
            nested = next(row for row in rows if row[-2].endswith('/folder/report.csv'))
            self.assertEqual(nested[-1], str(link['id']))
            self.assertEqual(len(list(csv.reader(
                io.StringIO(export_csv(register.db, 'files', {'13'}).decode('utf-8-sig')), delimiter=';'))), 1)
            plan = [r[3] for r in register.db.execute('EXPLAIN QUERY PLAN SELECT * FROM file_registry')]
            self.assertTrue(any('SEARCH child' in step and 'file_parent' in step for step in plan), plan)

    def test_disconnected_client_is_not_sent_a_second_response(self):
        handler = object.__new__(Handler)
        handler.path, handler.command = '/api/health', 'GET'
        handler.allowed = lambda: True
        for error in (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError):
            with self.subTest(error=error):
                handler.reply_headers = Mock(side_effect=error)
                handler.run_request(lambda path: handler.json({'ok': True}))
                handler.reply_headers.assert_called_once()

    @contextmanager
    def audit_http(self):
        with Workspace(0, self.profile, self.documents) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            base = f'http://127.0.0.1:{server.server_port}'
            opener = build_opener(HTTPCookieProcessor(CookieJar()))
            def request(path, data=None, headers=None):
                if isinstance(data, dict):
                    data = json.dumps(data).encode()
                try:
                    response = opener.open(Request(base + path, data,
                        {'X-Bonit-Request': 'workspace', **(headers or {})}), timeout=10)
                except HTTPError as error:
                    response = error
                with response:
                    return response.code, response.read()
            try:
                code, _ = request('/api/login', {'email': 'audit@example.test',
                                                'password': 'fixture-only test', 'setup': True})
                self.assertEqual(code, 200)
                yield server, request
            finally:
                server.shutdown()
                thread.join()

    def test_corrupted_document_is_refused_and_verified_copy_restores_original_id(self):
        original = b'%PDF-1.4\nSynthetic fixture\n'
        mail = EmailMessage()
        mail.set_content('Пример письма за 2025 год')
        mail.add_attachment(original, maintype='application', subtype='pdf', filename='sample.pdf')
        with diagnostics(self.profile), self.audit_http() as (server, request):
            code, response = request('/api/eml', mail.as_bytes(), {'X-File-Name': 'fixture.eml'})
            self.assertEqual(code, 200)
            email_id = json.loads(response)['id']
            with server.import_lock, server.lock, server.register() as register:
                row = register.detail(email_id, classify=False)[1][-1]
                target = register.file_path(row)
                reserve = register.stage / row['stage_path']
                reserve.write_bytes(original)
            route = f"/api/files/{row['id']}"
            send = Handler.send_download
            def damage_after_verification(handler, record, source, copy):
                target.write_bytes(original[:-1] + b'!')
                return send(handler, record, source, copy)
            with patch.object(Handler, 'send_download', damage_after_verification):
                self.assertEqual(request(route + '/source'), (200, original))
            self.assertNotEqual(request(route)[0], 200)
            self.assertNotEqual(request(route + '/source')[0], 200)
            with server.import_lock, server.lock, server.register() as register:
                broken = register.file(row['id'])
                self.assertNotEqual(broken['state'], 'stored')
                self.assertEqual(broken['sha256'], hashlib.sha256(original).hexdigest())
                register.retry_file(row['id'])
                self.assertEqual(register.file(row['id'])['email_id'], email_id)
            self.assertEqual(request(route + '/source'), (200, original))
            self.assertEqual(request(route), (200, original))
            with server.import_lock:
                target.rename(target.with_name('before_missing.pdf'))
                code, payload = request(route)
                self.assertNotEqual(code, 200)
                self.assertIn('отсутствует', json.loads(payload)['error'])
                with server.lock, server.register() as register:
                    self.assertEqual(register.file(row['id'])['state'], 'missing')
                    register.retry_file(row['id'])
                marker = self.documents / MARKER
                offline_marker = marker.rename(marker.with_name(f'{MARKER}.offline'))
                try:
                    code, payload = request(route)
                    self.assertNotEqual(code, 200)
                    self.assertIn('Хранилище недоступно', json.loads(payload)['error'])
                finally:
                    offline_marker.rename(marker)
                with server.lock, server.register() as register:
                    register.retry_file(row['id'])
            self.assertEqual(request(route + '/source'), (200, original))
            log = (self.profile / 'server.log').read_text(encoding='utf-8')
            self.assertIn(f"{row['id']}: conflict", log)
            self.assertIn(f"{row['id']}: missing", log)
            self.assertIn(f"{row['id']}: unavailable", log)
            self.assertNotIn('sample.pdf', log)
