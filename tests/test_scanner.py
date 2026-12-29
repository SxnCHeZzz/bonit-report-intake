import json
import os
import tempfile
import threading
import unittest
from contextlib import nullcontext
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from bonit import breeding, scanner, web_scans
from bonit.web import OperatorRegister, SCHEMA, detail
from bonit.web_accounts import Operator


def sample(count=12):
    return {'version': 1, 'type': 'SELEX', 'nhoz': 42, 'nobl': 12, 'farm': 'СПК «Рассвет»',
            'region': 'Марий Эл', 'metrics': {'calving': '2025-12-10', 'milk': '2025-12-09',
                                               'breeds': {'12': count, '43': 8}}}


class ScanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.lock = threading.Lock()
        self.reg = OperatorRegister(self.data, self.data/'store', Operator('admin', admin=True, full_name='А Б В'))
        self.reg.db.executescript(SCHEMA)
        self.addCleanup(self.reg.close)
        self.num = 0

    def register(self):
        return nullcontext(self.reg)

    def temporary_capacity(self, size):
        return nullcontext()

    def add(self, payload, region='12', period='2025', name='SELEX.FDB'):
        self.num += 1
        mail = EmailMessage()
        mail['Subject'] = 'Отчёт ' + str(self.num)
        mail.set_content('Данные')
        mail.add_attachment(payload, maintype='application', subtype='octet-stream', filename=name)
        letter = self.reg.ingest(mail.as_bytes(), 'eml:'+str(self.num), region=region, period=period)
        return self.reg.db.execute("SELECT id FROM files WHERE email_id=? AND file_format='.fdb'", (letter,)).fetchone()[0]

    def scan(self, data):
        def read(path):
            self.assertTrue(path.is_file())
            self.assertNotEqual(path.parent, self.reg.storage)
            return data
        with patch.dict(os.environ, BONIT_FB_USER='test', BONIT_FB_PASSWORD='test', BONIT_FB_TEMP=str(self.data)), \
                patch.object(scanner, 'run_worker', read):
            self.assertTrue(scanner.scan_one(self))
        self.assertFalse(list(self.data.glob('bonit-scan-*')))

    def listing(self):
        return web_scans.listing(self.reg)

    def test_hash_across_letters_and_permissions(self):
        a = self.add(b'a')
        b = self.add(b'a', name='OTHER.fdb')
        c = self.add(b'a', region='16')
        self.assertEqual(len(self.listing()['pairs']), 3)
        self.reg.operator = Operator('test', frozenset({'12'}))
        result = self.listing()
        self.assertEqual(set(result['files']), {a,b})
        self.assertEqual(len(result['pairs']), 1)
        self.assertEqual(result['pairs'][0]['status'], 'Точная копия')
        with self.assertRaises(LookupError):
            web_scans.change(self.reg, dict(action='retry', a=c))
        with self.assertRaises(LookupError):
            web_scans.change(self.reg, dict(action='choose', a=a, b=c, selected=c))

    def test_pair_decisions_and_audit(self):
        a = self.add(b'a')
        b = self.add(b'b')
        c = self.add(b'c')
        for n in (12,12,15):
            self.scan(sample(n))
        result = self.listing()
        self.assertEqual(len(result['pairs']), 3)
        p = next(p for p in result['pairs'] if p['b'] == b)
        self.assertEqual(p['status'], 'Возможная копия')
        web_scans.change(self.reg, dict(p, action='choose', selected=b))
        with self.assertRaises(ValueError):
            web_scans.change(self.reg, dict(p, action='choose', selected=a))
        p = next(p for p in self.listing()['pairs'] if p['a']==b)
        self.assertEqual(p['status'], 'Разные версии')
        web_scans.change(self.reg, dict(p, action='choose', selected=c))
        files = self.listing()['files']
        self.assertEqual([x for x in files if files[x]['current']], [c])
        self.assertTrue(all(f['review']=='pending' for f in files.values()))
        choice = next(p for p in self.listing()['pairs'] if p['a']==b)
        self.assertEqual(choice['actor']['full_name'], 'А Б В')
        self.reg.operator = Operator('worker', frozenset({'12'}), full_name='Иван Иванов')
        self.assertNotIn('actor',next(p for p in self.listing()['pairs'] if p['a']==b))
        payload = self.reg.db.execute("SELECT payload FROM audit WHERE event='Сравнение баз' ORDER BY id DESC").fetchone()[0]
        self.assertEqual(json.loads(payload)['ФИО'], 'А Б В')
        p = next(p for p in self.listing()['pairs'] if p['a']==b)
        web_scans.change(self.reg, dict(p, action='separate'))
        self.assertTrue(next(p for p in self.listing()['pairs'] if p['a']==b)['separate'])
        self.assertEqual(self.reg.db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_errors_retry_recovery_and_same_file(self):
        a = self.add(b'x')
        self.add(b'x')
        with patch.dict(os.environ, BONIT_FB_USER=''):
            self.assertTrue(scanner.scan_one(self))
        f = self.listing()['files'][a]
        self.assertEqual(f['status'], 'error')
        self.assertEqual(self.listing()['pairs'][0]['status'], 'Точная копия')
        web_scans.change(self.reg, dict(action='retry',a=a,attempt=f['attempt']))
        with self.reg.db:
            self.reg.db.execute("UPDATE database_scans SET status='running' WHERE status='queued'")
            scanner.initialize(self.reg.db)
        self.scan(sample())
        self.scan(sample())
        self.assertFalse(scanner.scan_one(self))
        self.assertEqual(len(self.listing()['pairs']), 1)
        self.assertEqual(self.reg.db.execute('SELECT COUNT(*) FROM database_scans').fetchone()[0], 3)
        self.assertEqual(self.reg.file_path(self.reg.file(a)).read_bytes(), b'x')
        mail = detail(self.reg, f['email_id'])
        self.assertEqual(next(i['scan'] for i in mail['files'] if i['id']==a), 'Проверено')

    def test_bulls_and_partial_data(self):
        a = self.add(b'bulls', name='BULLS.FDB')
        self.assertEqual(self.reg.file(a)['kind'], scanner.BULLS)
        self.add(b'bulls2', name='other.fdb')
        self.add(b'milk')
        data = dict(sample(),type='BULLS',metrics={'semen_date':'2025-02-01','semen':{'2025':100},'bulls':12})
        self.scan(data)
        self.scan(dict(data,metrics=dict(data['metrics'],bulls=None)))
        self.scan(sample())
        result = self.listing()
        self.assertEqual(len(result['pairs']),1)
        self.assertEqual(result['pairs'][0]['status'],'Недостаточно данных')
        self.assertFalse(result['pairs'][0]['selectable'])

    def test_selex_direction_uses_scan_and_year_book_without_accepting(self):
        fid = self.add(b'farm', name='report_2025.fdb')
        mail = self.reg.file(fid)['email_id']
        row = (1, '12', 'Мясное скотоводство', '7707083893', '770701001',
               'СПК «Рассвет»', 'Зольский район', 'Калмыцкая', '')
        scan = dict(sample(), inn=row[3], kpp=row[4], district='Зольский',
                    breedNames={'12': row[7], '43': 'Другая'})
        scan['metrics']['milk'] = None
        self.scan(scan)
        self.reg.update_email(mail, '12', '2025')
        self.assertEqual(self.reg.file(fid)['kind'], '')
        breeding.import_book(self.reg, 'first', [row])
        file = self.reg.file(fid)
        self.assertEqual((file['kind'], file['direction'], file['review']),
                         (scanner.BEEF, 'мясной', 'pending'))
        self.assertEqual(self.listing()['files'][fid]['status'], 'ok')
        other = (2, row[1], 'Молочное скотоводство', *row[3:])
        breeding.import_book(self.reg, 'second', [row, other])
        self.assertEqual(self.reg.file(fid)['kind'], '')
        self.assertEqual(self.listing()['files'][fid]['status'], 'partial')
        self.reg.edit(fid, scanner.DAIRY, 'молочный', '', '')
        breeding.import_book(self.reg, 'third', [row])
        self.assertEqual(self.reg.file(fid)['kind'], scanner.DAIRY)

    def test_selex_needs_confirmed_region_and_consistent_evidence(self):
        row = (1, '12', 'Молочное скотоводство', '7707083893', '770701001',
               'СПК «Рассвет»', 'Зольский район', 'Калмыцкая', '')
        breeding.import_book(self.reg, 'first', [row])
        fid = self.add(b'farm', name='report.fdb')
        mail = self.reg.file(fid)['email_id']
        scan = dict(sample(), inn=row[3], kpp=row[4])
        self.scan(scan)
        self.assertEqual(self.reg.file(fid)['kind'], '')
        self.reg.update_email(mail, '12', '2025')
        with self.reg.db:
            scanner.refresh_selex(self.reg, email_id=mail)
        self.assertEqual(self.reg.file(fid)['kind'], scanner.DAIRY)
        for changes in ({'region': 'Ростовская область'}, {'kpp': '770702001'}):
            web_scans.change(self.reg, dict(action='retry', a=fid, attempt=self.listing()['files'][fid]['attempt']))
            self.scan(dict(scan, **changes))
            self.assertEqual(self.reg.file(fid)['kind'], '')

    def test_selex_district_and_breed_aliases(self):
        for district, address in [('Вурнарский м.о.', 'Вурнарский район'),
                                  ('г. Казань', 'город Казань')]:
            row = dict(kpp='770701001', breed='айрширская (карельский тип)', address=address)
            checks = breeding.comparison(row, row['kpp'], breeding.address_key(district), 'айрширская')
            self.assertEqual(set(checks.values()), {'match'})
            row['address'] = 'Другой район'
            self.assertEqual(breeding.comparison(row, row['kpp'], breeding.address_key(district),
                                                 'айрширская')['district'], 'different')

    def test_owner_period_direction_and_region_boundaries(self):
        self.add(b'1')
        self.add(b'2', region='16')
        self.add(b'3', period='2026')
        self.add(b'4', name='beef.fdb')
        self.add(b'5')
        for _ in range(4):
            self.scan(sample())
        self.scan(dict(sample(), nobl=16))
        self.assertFalse(self.listing()['pairs'])

    def test_hash_conflict_and_reclassification(self):
        a = self.add(b'a')
        b = self.add(b'a',period='2026')
        p = self.listing()['pairs'][0]
        self.assertEqual(p['status'],'Конфликт')
        self.assertFalse(p['selectable'])
        self.scan(sample())
        self.scan(sample())
        with self.reg.db:
            self.reg.db.execute("UPDATE emails SET period='2025' WHERE id=?", (self.reg.file(b)['email_id'],))
        p = self.listing()['pairs'][0]
        web_scans.change(self.reg, dict(p, action='choose',selected=a))
        with self.reg.db:
            self.reg.db.execute("UPDATE emails SET region='16' WHERE id=?", (self.reg.file(a)['email_id'],))
        self.assertIsNone(self.listing()['files'][a]['current'])
        with self.assertRaises(ValueError):
            web_scans.change(self.reg, dict(p,action='separate'))

    def test_upload_and_tamper(self):
        mail = self.reg.ingest(b'Subject: report\n\ntest', 'eml:upload',region='12',period='2025')
        path = self.data/'test.fdb'
        path.write_bytes(b'abc')
        ident = self.reg.add_manual(mail,path)
        self.reg.file_path(self.reg.file(ident)).write_bytes(b'xyz')
        with patch.dict(os.environ,BONIT_FB_USER='test',BONIT_FB_PASSWORD='test',BONIT_FB_TEMP=str(self.data)), \
                patch.object(scanner,'run_worker') as worker:
            self.assertTrue(scanner.scan_one(self))
            worker.assert_not_called()
        self.assertIn('Контрольная сумма',self.listing()['files'][ident]['issue'])

    def test_existing_database_backfill_and_undo(self):
        a = self.add(b'a')
        self.add(b'b')
        with self.reg.db:
            self.reg.db.execute('DELETE FROM database_scans')
            scanner.initialize(self.reg.db)
            scanner.initialize(self.reg.db)
        self.scan(sample())
        self.scan(sample(15))
        p = self.listing()['pairs'][0]
        web_scans.change(self.reg,dict(p,action='choose',selected=a))
        p = self.listing()['pairs'][0]
        web_scans.change(self.reg,dict(p,action='undo'))
        self.assertFalse(self.listing()['pairs'][0]['linked'])
        self.assertFalse(scanner.scan_one(self))

    def test_scanner_csv_layout_codes_and_visibility(self):
        a = self.add(b'a')
        b = self.add(b'b', name='BULLS.fdb')
        c = self.add(b'c', region='16')
        self.scan(sample(4))
        self.scan(dict(sample(), type='BULLS', metrics={'semen_date':'2025-11-28',
                                                       'semen':{'2025':100}, 'bulls':0}))
        with patch.dict(os.environ, BONIT_FB_USER=''):
            scanner.scan_one(self)
        result = self.listing()
        self.assertEqual(len(result['columns']),14)
        exported_path = Path(result['files'][a]['cells'][0])
        self.assertTrue(exported_path.is_absolute())
        self.assertTrue(exported_path.samefile(self.reg.file_path(self.reg.file(a))))
        self.assertEqual(result['files'][a]['cells'][1:], [
            'Успешно','42','12_42_43_12','СПК «Рассвет»',
            'Марий Эл','SELEX','2025-12-10','2025-12-09','43 - 8 | 12 - 4','Н/Д','Н/Д','Н/Д',''])
        self.assertEqual(result['files'][b]['cells'][3], '12_42_BULLS')
        self.assertEqual(result['files'][b]['cells'][7:],
                         ['Н/Д','Н/Д','Н/Д','2025-11-28','2025 - 100','0',''])
        self.assertEqual(result['files'][c]['cells'][1],'Ошибка')
        self.assertTrue(result['files'][c]['cells'][13])
        self.reg.operator = Operator('worker', frozenset({'12'}))
        result = self.listing()
        self.assertNotIn(c,result['files'])
        self.assertEqual(result['files'][a]['cells'][0], self.reg.file(a)['storage_path'])

    def test_recommendations_conflict_later_events_and_unchanged_dates(self):
        self.add(b'a')
        self.add(b'b')
        self.scan(sample())
        data = sample(17)
        data['metrics'].update(calving='2025-12-29',milk='2025-12-26')
        self.scan(data)
        pair = self.listing()['pairs'][0]
        self.assertIn('версии Б',pair['advice'])
        self.assertIn('19 дн.',pair['notes'][0])
        self.assertIn('17 дн.',pair['notes'][1])
        self.assertIn('+5',pair['notes'][2])
        self.assertIsNone(pair['current'])
        f = list(self.listing()['files'].values())
        self.assertIn('версии А',web_scans.advice(f[1],f[0],pair)[0])
        f[1]['scan']['metrics']['milk']='2025-12-01'
        self.assertIn('вручную',web_scans.advice(*f,pair)[0])
        f[1]['scan']=sample(17)
        self.assertIn('нельзя определить',web_scans.advice(*f,pair)[0])

    def test_bulls_advice_and_missing_metrics(self):
        for raw in (b'a',b'b',b'c'):
            self.add(raw,name='BULLS.fdb')
        for year,day in [('2024','2024-12-10'),('2025','2025-01-10'),('2025',None)]:
            self.scan(dict(sample(),type='BULLS', metrics={'semen_date':day,'semen':{year:10},'bulls':4}))
        result=self.listing()
        self.assertTrue(any('разные годы' in p['advice'] for p in result['pairs']))
        self.assertEqual(sum('Повторите' in p['advice'] for p in result['pairs']),2)
