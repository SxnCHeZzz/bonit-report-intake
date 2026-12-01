import io
import tempfile
import unittest
import zipfile
from contextlib import closing
from email.message import EmailMessage
from pathlib import Path

from bonit.filenames import display_name
from bonit.model import Register
from bonit.regions import region_options
from bonit.rules import suggested_region


class OperatorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.reg = Register(self.root / 'db', self.root / 'files')
        self.addCleanup(self.reg.close)

    def test_cyrillic_archive_names_are_kept_in_register(self):
        message = EmailMessage()
        message['Subject'] = 'Отчёт за 2025'
        message.set_content('Данные')
        for codec in ('cp866', 'cp1251'):
            name = 'Зоотехнические отчеты/Карточка хозяйства.pdf'
            raw = name.encode(codec)
            placeholder = 'x' * len(raw)
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, 'w') as archive:
                item = zipfile.ZipInfo(placeholder)
                item.create_system = 0
                archive.writestr(item, b'%PDF-report')
            archive = buffer.getvalue().replace(placeholder.encode(), raw)
            message.add_attachment(archive, maintype='application', subtype='zip',
                                   filename=f'61_мяс_скот_2_{codec}.zip')
        ident = self.reg.ingest(message.as_bytes(), 'fixture')
        header, rows, _ = self.reg.detail(ident)
        self.assertEqual(header['region'], '61')
        self.assertEqual([r['name'] for r in rows if r['parent_id']], ['Карточка хозяйства.pdf'] * 2)
        self.assertEqual(display_name('Карточка хозяйства.pdf'.encode('cp866').decode('cp437')),
                         'Карточка хозяйства.pdf')
        self.assertEqual(display_name('café.pdf'), 'café.pdf')
        original = next(row for row in rows if row['source'] == 'original')
        self.assertEqual(original['evidence'], 'Оригинал письма')
        self.assertEqual(self.reg.inbox()[0]['count_files'], 2)

    def test_region_search_and_consistent_evidence(self):
        self.assertEqual(region_options('ростов'), ('61 — Ростовская область',))
        self.assertEqual(region_options('удмуртия'), ('18 — Удмуртская Республика',))
        self.assertEqual(suggested_region('Отчёт Смоленской области', ['67_мол_скот_1.zip']), ('67', '67'))
        self.assertEqual(suggested_region('Алтайский край', ['04_мол_скот_1.zip']), ('', '04, 22'))
        self.assertEqual(suggested_region('Отчёт', [], body='Госплемслужба Республики Бурятия направляет отчёт'),
                         ('03', '03'))

    def test_group_edits_keep_individual_fields_and_group_accept_guards_revisions(self):
        mail = EmailMessage()
        mail['Subject'] = 'Ростовская область за 2025'
        mail.set_content('Отчёт')
        ident = self.reg.ingest(mail.as_bytes(), 'group')
        ids = []
        for number in range(3):
            path = self.root / f'Документ-{number}.pdf'
            path.write_bytes(b'%PDF-' + str(number).encode())
            ids.append(self.reg.add_manual(ident, path))
        for index, file in enumerate(ids):
            self.reg.edit(file, 'Зоотехнический отчёт', '', f'Хозяйство {index > 0}', '',
                          breed='Красная степная', farm_status='ПР')
        self.assertEqual(self.reg.batch_edit(ident, ids, direction='мясной'), dict.fromkeys(ids, ''))
        self.assertEqual(self.reg.file(ids[0])['farm'], 'Хозяйство False')
        self.assertEqual(self.reg.file(ids[0])['breed'], 'Красная степная')
        self.assertEqual(self.reg.file(ids[0])['farm_status'], 'ПР')
        result = self.reg.batch_accept(ident, ids)
        self.assertEqual(result[ids[0]], '')
        self.assertTrue(all(result[item] for item in ids[1:]))
        self.assertEqual(self.reg.file(ids[0])['review'], 'accepted')
        self.assertEqual(self.reg.file(ids[1])['review'], 'pending')

    def test_reopening_existing_register_keeps_file_path_and_confirmation(self):
        mail = EmailMessage()
        mail['Subject'] = 'Часть отчёта'
        mail.set_content('Данные')
        ident = self.reg.ingest(mail.as_bytes(), 'historical')
        row = self.reg.detail(ident)[1][0]
        self.reg.update_email(ident, '61', '2025')
        with closing(Register(self.root / 'db', self.root / 'files')) as existing:
            existing.refresh_regions()
            header, files, _ = existing.detail(ident)
            self.assertEqual((header['region'], header['region_confirmed']), ('61', 1))
            self.assertEqual(files[0]['storage_path'], row['storage_path'])
