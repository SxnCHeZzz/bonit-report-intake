import io
import tempfile
import unittest
import zipfile
from email.message import EmailMessage
from pathlib import Path

from bonit.model import Register


def message():
    mail = EmailMessage()
    mail['Subject'] = 'Удмуртская Республика отчет за 2025 год часть 3'
    mail['Date'] = 'Wed, 4 Feb 2026 14:32:45 +0400'
    mail['Message-ID'] = '<test@example.test>'
    mail.set_content('Смотрите также https://disk.yandex.ru/d/reference')
    mail.add_attachment(
        '<a class="narod-attachment" href="https://yadi.sk/d/test1">'
        '18_мол_скот_3_от_04.02.2026.zip (100)</a>'
        '<a class="narod-attachment" href="https://yadi.sk/d/test2">'
        '18_мол_скот_4_от_04.02.2026.zip (200)</a>',
        subtype='html', filename='narod_attachment_links.html', disposition='inline',
    )
    mail.add_attachment(b'%PDF-test', maintype='application', subtype='pdf',
                        filename='Исх. письмо.pdf')
    return mail.as_bytes()


class Intake(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.register = Register(self.root / 'db', self.root / 'storage')
        self.addCleanup(self.register.close)

    def test_mixed_mail_is_idempotent_and_manual_archive_keeps_origin(self):
        raw = message()
        ident = self.register.ingest(raw, 'test', '18')
        self.assertEqual(self.register.ingest(raw, 'test', '18'), ident)
        mail, files, links = self.register.detail(ident)
        self.assertEqual(mail['period'], '2025')
        self.assertEqual(mail['region'], '18')
        self.assertEqual(len(files), 2)
        cards = [link for link in links if link['name']]
        self.assertEqual(len(cards), 2)
        self.assertEqual(cards[0]['size'], 100)
        archive = self.root / cards[0]['name']
        with zipfile.ZipFile(archive, 'w') as stream:
            stream.writestr('Зоотехнические отчеты/Хозяйство ПР.pdf', b'%PDF-report')
        parent = self.register.add_manual(ident, archive, cards[0]['id'])
        self.assertEqual(self.register.add_manual(ident, archive, cards[0]['id']), parent)
        _, files, links = self.register.detail(ident)
        child = next(f for f in files if f['parent_id'] == parent)
        self.assertEqual(child['kind'], 'Зоотехнический отчёт')
        self.assertEqual(child['state'], 'stored')
        self.assertEqual(sum(link['status'] == 'added' for link in links), 1)

    def test_archive_paths_and_conflicting_publication_are_preserved(self):
        ident = self.register.ingest(message(), 'test', '18')
        archive = self.root / 'archive.zip'
        with zipfile.ZipFile(archive, 'w') as stream:
            stream.writestr('../outside.pdf', b'blocked')
            stream.writestr('inside.pdf', b'%PDF-ok')
        parent = self.register.add_manual(ident, archive)
        files = self.register.detail(ident)[1]
        stored = next(f for f in files if f['id'] == parent)
        self.assertIn('путь', stored['archive_issue'])
        self.assertEqual(sum(f['parent_id'] == parent for f in files), 1)
        path = self.register.file_path(stored)
        path.write_bytes(b'changed outside the program')
        self.register.recover()
        self.assertEqual(path.read_bytes(), b'changed outside the program')
        self.assertEqual(next(f for f in self.register.detail(ident)[1] if f['id'] == parent)['state'], 'conflict')

    def test_revisions_require_confirmation_and_old_files_remain(self):
        ident = self.register.ingest(message(), 'test', '18')
        source = self.root / 'bonmilk0302261928.mdb'
        source.write_bytes(b'first')
        first = self.register.add_manual(ident, source)
        self.register.accept(first)
        new_source = self.root / 'bonmilk0402261934.mdb'
        new_source.write_bytes(b'second')
        second = self.register.add_manual(ident, new_source)
        with self.assertRaises(ValueError):
            self.register.accept(second)
        self.register.accept(second, replace=True)
        files = {f['id']: f for f in self.register.detail(ident)[1]}
        self.assertEqual(files[first]['review'], 'previous')
        self.assertEqual(files[second]['review'], 'accepted')
        self.assertEqual(self.register.file_path(files[first]).read_bytes(), b'first')
        self.assertTrue(self.register.backup().is_file())

    def test_krs_form_has_underscore_delimiters_and_tracks_subdivision(self):
        from bonit.rules import classify
        cases = [
            ('КРС-8_16_ООО_Макс-Ойл_ПР.xlsx', 'ООО Макс-Ойл', ''),
            ('КРС-8 Красный Восток Агро(жк макулово) ПР.xlsx', 'Красный Восток Агро', 'жк макулово'),
            ('крс-8_16_ ООО Орсис-Агро ПР (джерси).xlsx', 'ООО Орсис-Агро', 'джерси'),
        ]
        for name, farm, qualifier in cases:
            with self.subTest(name=name):
                self.assertEqual(classify(name, name)[:4], ('КРС-8', 'молочный', farm, qualifier))

    def test_waiting_file_is_published_after_storage_returns(self):
        ident = self.register.ingest(message(), 'test', '18')
        storage = self.root / 'storage'
        offline = self.root / 'offline'
        storage.rename(offline)
        path = self.root / 'bonmilk.mdb'
        path.write_bytes(b'pending')
        file_id = self.register.add_manual(ident, path)
        self.assertEqual(self.register.file(file_id)['state'], 'pending')
        offline.rename(storage)
        self.register.recover()
        row = self.register.file(file_id)
        self.assertEqual(row['state'], 'stored')
        self.assertEqual(self.register.file_path(row).read_bytes(), b'pending')

    def test_same_bytes_are_reported_as_repeat_without_switching_current(self):
        ident = self.register.ingest(message(), 'test', '18')
        source = self.root / 'bonmilk0302261928.mdb'
        source.write_bytes(b'identical')
        first = self.register.add_manual(ident, source)
        self.register.accept(first)
        new_source = self.root / 'bonmilk0402261934.mdb'
        new_source.write_bytes(b'identical')
        second = self.register.add_manual(ident, new_source)
        self.register.accept(second)
        self.assertEqual(self.register.file(second)['review'], 'duplicate')
        self.assertEqual(self.register.file(first)['review'], 'accepted')

    def test_inconsistent_region_requires_explicit_letter_confirmation(self):
        ident = self.register.ingest(message(), 'test', '18')
        archive = self.root / 'bundle.zip'
        with zipfile.ZipFile(archive, 'w') as stream:
            stream.writestr('19_мол_скот_1_от 04.02.2026/bonmilk.mdb', b'mdb')
        parent = self.register.add_manual(ident, archive)
        child = next(f for f in self.register.detail(ident)[1] if f['parent_id'] == parent)
        with self.assertRaisesRegex(ValueError, 'Подтвердите регион'):
            self.register.accept(child['id'])
        self.register.update_email(ident, '18', '2025')
        self.register.accept(child['id'])
        self.assertEqual(self.register.file(child['id'])['review'], 'accepted')

    def test_backup_restores_to_a_new_profile_without_replacing_existing_db(self):
        from bonit.settings import restore_db, saved_storage
        ident = self.register.ingest(message(), 'test', '18')
        backup = self.register.backup()
        target = self.root / 'restored'
        target.mkdir()
        restore_db(backup, target)
        restored = Register(target, saved_storage(target))
        self.addCleanup(restored.close)
        self.assertEqual(restored.detail(ident)[0]['subject'], self.register.detail(ident)[0]['subject'])
        self.assertEqual(restored.detail(ident)[1][1]['state'], 'stored')
        with self.assertRaisesRegex(ValueError, 'пустой'):
            restore_db(backup, target)
