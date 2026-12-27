"""Offline OCR, conservative matching and background integration."""
import io
import json
from pathlib import Path
import tempfile
import threading
from contextlib import nullcontext
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bonit import farm_match, ocr
from bonit.model import Register

HEADER = ('Карточка племенного хозяйства\nВологодская область\n'
          'Молочное скотоводство молочных пород\nООО «Луговое»\nРазводимая порода: голштинская')
FARM = dict(id=1, region='35', activity='Молочное скотоводство', name='Общество с ограниченной ответственностью Луговое',
            inn='7707083893', kpp='770701001', breed='голштинская')
FILE = dict(state='stored', source='attached', archive_state='', kind='', file_format='.pdf',
            review='pending', evidence='', name='Скан.pdf', relative_name='Скан.pdf', direction='', form_code='')


class OcrTests(unittest.TestCase):
    def match(self, pages, rows=(FARM,), **kw):
        evidence = ocr.evidence(pages, list(range(1, len(pages)+1)), len(pages))
        return farm_match.Directory(rows).resolve(dict(FILE, **kw), '35', {'ocr':evidence}, [])

    def test_no_credit_before_ocr_or_for_foreign_identifiers(self):
        f = dict(FILE,name='ООО Луговое.pdf',relative_name='ООО Луговое.pdf',review='accepted')
        self.assertNotIn('confirmed',farm_match.Directory([FARM]).resolve(f,'35',{},[]))
        for page in [HEADER+'\nИНН 7736050003', HEADER+'\nКПП 773601001',
                     HEADER.replace('голштинская','герефордская'),
                     HEADER.replace('ООО','Поставщик ООО'), HEADER.replace('ООО','Поставщик\nООО')]:
            with self.subTest(page=page):
                self.assertNotIn('confirmed',self.match([page]))

    def test_strict_header_and_activity(self):
        for fmt in ['.pdf', '.jpg', '.png']:
            match = self.match([HEADER], file_format=fmt)
            self.assertEqual(match['confirmed'], 1)
            self.assertIn('OCR', match['automatic'])
        self.assertNotIn('confirmed', self.match([HEADER], name='АО Луговое.pdf'))
        self.assertNotIn('confirmed', self.match([HEADER], direction='мясной'))
        self.assertNotIn('confirmed', self.match([HEADER], kind='Региональный свод'))
        for page in [HEADER.replace('Вологодская','Ростовская'), HEADER.replace('Луговое','Луговое плюс'),
                     'Сводная таблица\n'+HEADER, 'Информационное письмо\n'+HEADER,
                     'ИНН 7707083893\nООО Луговое', HEADER.replace('молочных','мясных')]:
            self.assertNotIn('confirmed', self.match([page]))

    def test_breed_must_resolve_one_site_and_second_farm_vetoes(self):
        other = dict(FARM, id=2, breed='айрширская')
        self.assertEqual(self.match([HEADER], (FARM,other))['confirmed'], 1)
        self.assertNotIn('confirmed', self.match([HEADER], (FARM,dict(FARM,id=2))))
        self.assertNotIn('confirmed', self.match([HEADER, HEADER.replace('Луговое','Заря')]))
        self.assertNotIn('confirmed', self.match([HEADER,'ООО «Рассвет»'],(FARM,dict(other,name='ООО Рассвет'))))

    def test_names_and_form_pages_are_separate(self):
        title = HEADER.replace('ООО «Луговое»', '')
        pages = [title, '', 'Наименование хозяйства: ООО Луговое', 'ООО Луговое Дата отчёта 01.01.2026']
        match = self.match(pages)
        self.assertEqual(match['sections'], [[1, 'Карточка хозяйства']])
        self.assertEqual(match['owner_pages'], [3, 4])
        self.assertNotIn('confirmed', self.match(pages + ['Организация: ООО Другая']))
        info = ocr.evidence(['ООО Луговое', 'ООО Восход', 'ООО Луговое'], [1,2,3], 3)
        book = farm_match.Directory([FARM, dict(FARM, id=2, name='ООО Восход')])
        self.assertEqual(book.manual_pages('35', {1}, info), [1, 3])
        self.assertEqual(book.manual_pages('35', {2}, info), [2])
        self.assertEqual(book.manual_pages('77', {1}, info), [])
        self.assertNotIn('confirmed', book.resolve(FILE, '35', {'ocr':info}, []))

    def test_form_image_fills_missing_owner_and_caption_below_breed(self):
        empty = HEADER.replace('ООО «Луговое»', '').replace('Разводимая порода: голштинская', '')
        photo = empty + '\n000 Луговое\nЧ/П Голштинская\n(разводимая порода, тип)'
        self.assertTrue(ocr.needs_ocr(empty))
        self.assertFalse(ocr.needs_ocr(HEADER))
        other = dict(FARM, id=2, breed='ярославская')
        self.assertEqual(self.match([ocr.page_text(empty, photo)], (FARM,other))['confirmed'], 1)
        self.assertNotIn('confirmed', self.match(['Уважаемый директор!\nНаправляем документы\n'+HEADER]))
        self.assertNotIn('confirmed', self.match(['Перечень приложений\n'+HEADER]))

    def test_caption_below_address_and_breed_are_read_without_treating_supplier_as_owner(self):
        title = HEADER.replace('ООО «Луговое»', 'офис 211, ООО «Луговое»\n(наименование организации, адрес)')
        title = title.replace('Разводимая порода: голштинская', 'Голштинская порода\n(разводимая порода, тип)')
        self.assertEqual(self.match([title])['confirmed'],1)
        self.assertEqual(self.match([title.replace('Голштинская', 'Ч/т голштинская')])['confirmed'],1)
        self.assertNotIn('confirmed',self.match([title.replace('офис 211','Поставщик')]))
        self.assertNotIn('confirmed',self.match([title.replace('Голштинская','Герефордская')]))
        self.assertEqual(self.match([title.replace('Голштинская','Эйрширская')],
                                    (dict(FARM,breed='айрширская'),))['confirmed'],1)
        merged = HEADER.replace('молочных пород\nООО «Луговое»',
            'скота молочных пород) ООО «Луговое», 160000,\nул. Центральная, 1\n(наименование организации, адрес)')
        self.assertEqual(self.match([merged])['confirmed'],1)
        self.assertNotIn('confirmed',self.match([merged.replace('ООО «Луговое»','Поставщик ООО «Луговое»')]))
        fish = title.replace('Молочное скотоводство молочных пород','По разведению карпа')
        fish = fish.replace('Голштинская порода','Карп Черепетский чешуйчатый')
        self.assertEqual(self.match([fish], (dict(FARM,activity='Рыбоводство',
                                                 breed='черепетский чешуйчатый'),))['confirmed'],1)

    def test_breed_in_zootechnical_report_stays_on_its_own_line(self):
        title = HEADER.replace('Карточка племенного хозяйства','Зоотехнический отчёт')
        title = title.replace('Разводимая порода: голштинская','Породы (типы): Ч/п голштинская\nЗоотехнические показатели')
        other = dict(FARM,id=2,breed='ярославская')
        self.assertEqual(self.match([title],(FARM,other))['confirmed'],1)
        red = title.replace('Ч/п голштинская','кр/пестр.голштинская')
        self.assertEqual(self.match([red],(FARM,other))['confirmed'],1)

    def test_owner_code_requires_identifiable_column_and_matching_filename(self):
        title = ('Шифр\nВологодская область 35\nРайон Северный 33\nХозяйство ООО Луговое 1\n'
                 'Категория Племзавод 22\nЗоотехнический отчёт\nМолочных пород')
        self.assertEqual(self.match([title], name='ООО Луговое.pdf')['confirmed'], 1)
        self.assertNotIn('confirmed', self.match([title]))
        self.assertNotIn('confirmed', self.match([title.replace('Шифр','')], name='ООО Луговое.pdf'))
        self.assertNotIn('confirmed', self.match([title], (FARM,dict(FARM,id=2,name='ООО Луговое 1')),
                                                name='ООО Луговое.pdf'))

    def test_owner_after_cover_and_mixed_text_pages(self):
        for title, pages in [(4, ['Обложка'] * 3 + [HEADER]), (12, [''] * 11 + [HEADER])]:
            result = self.match(pages)
            self.assertEqual(result['confirmed'], 1)
            self.assertIn(f'стр. {title}',result['automatic'])
        info = ocr.evidence(['Обложка', '', '', HEADER], [1], 4)
        match = farm_match.Directory([FARM]).resolve(FILE,'35',{'ocr':info},[])
        self.assertIn('Текст PDF',match['automatic'])
        self.assertEqual(match['owner_page'],4)
        self.assertIn('проверено 4', ocr.status(info))
        self.assertIn('стр. 4',ocr.status(info))
        self.assertNotIn('первые',ocr.status(info))
        self.assertNotIn('confirmed',self.match([HEADER, '', '', HEADER.replace('Луговое','Другое')]))

    def test_late_label_is_checked_even_after_many_other_entries(self):
        empty = HEADER.replace('ООО «Луговое»','')
        match = self.match([empty,'','','Хозяйство: ООО Луговое'])
        self.assertEqual(match['owner_page'],4)
        self.assertIn('заголовок на стр. 1',match['automatic'])
        self.assertNotIn('confirmed',self.match([empty, '', '', 'В списке указано ООО Луговое']))
        rows = (FARM,dict(FARM,id=2,name='ООО Рассвет'))
        conflict = [HEADER] + [f'ООО Поставщик {i}' for i in range(18)] + ['Хозяйство: ООО Рассвет']
        self.assertNotIn('confirmed',self.match(conflict,rows))

    def test_two_forms_one_farm_preserves_page_numbers(self):
        report = HEADER.replace('Карточка племенного хозяйства','Зоотехнический отчёт')
        result = self.match([report]+['']*19+[HEADER],kind='Зоотехнический отчёт')
        self.assertEqual(result['sections'],[[1,'Зоотехнический отчёт'],[21,'Карточка хозяйства']])
        for conflict in [HEADER.replace('Луговое','Другой'),HEADER.replace('Вологодская','Ростовская'),
                         HEADER.replace('молочных','мясных'),HEADER.replace('ООО «Луговое»','')]:
            self.assertNotIn('confirmed',self.match([report, '', '', conflict]))

    def test_failure_does_not_stop_remaining_pages_or_assign_partial_result(self):
        import subprocess
        source = iter([(5,None,HEADER),(5,object(),''),(5,None,None),(5,None,''),(5,object(),'')])
        def pages(*args):
            yield from source
        with patch.object(ocr,'pages',pages), patch.object(ocr,'recognize',
                side_effect=[subprocess.TimeoutExpired('ocr',20),HEADER]) as recognize:
            info=ocr.scan(b'', '.pdf','stub')
        self.assertEqual(recognize.call_count,2)
        self.assertEqual(info['failed'],[2,3])
        self.assertEqual(info['scanned'],[2,5])
        self.assertIn('стр. 2, 3',ocr.status(info))
        self.assertNotIn('confirmed',farm_match.Directory([FARM]).resolve(FILE,'35',{'ocr':info},[]))

    def test_late_digital_form_does_not_depend_on_first_page(self):
        from bonit.appendices import pdf_signatures, pdf_types
        import importlib.util
        if not importlib.util.find_spec('pypdf'):
            self.skipTest('pypdf unavailable')
        import pypdf
        text = 'П рилож ение № 4.1 (мол) Отчет по воспроизводству стада'
        self.assertEqual(pdf_signatures(text),{'КРС-4.1'})
        self.assertFalse(pdf_signatures(text.replace('4.1', '4.2')))
        content = ['Титульный лист', '', '', text]
        pages = [SimpleNamespace(extract_text=lambda x=t:x) for t in content]
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/'sample.pdf'
            path.write_bytes(b'PDF')
            with patch.object(pypdf,'PdfReader',return_value=SimpleNamespace(is_encrypted=False,pages=pages)):
                self.assertEqual(pdf_types(path,set(),set(),{}),{'КРС-4.1'})

    def test_stop_during_text_only_document(self):
        def fake(*args):
            yield 10,None,HEADER
            yield 10,None,''
            self.fail('Should stop before third page')
        with patch.object(ocr,'pages',fake):
            with self.assertRaises(InterruptedError):
                ocr.scan(b'', '.pdf','stub',iter([False,True]).__next__)

    def test_ocr_worker_checks_integrity_and_keeps_source_and_review(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = tmp.name
        data = Path(root)/'profile'
        data.mkdir()
        reg = Register(data,Path(root)/'files')
        self.addCleanup(reg.close)
        from email.message import EmailMessage
        msg = EmailMessage()
        msg.set_content('Данные')
        msg.add_attachment(b'photo',maintype='image',subtype='jpeg',filename='photo.jpg')
        ident = reg.ingest(msg.as_bytes(), 'eml:photo', region='35', period='2025')
        row = reg.db.execute("SELECT * FROM files WHERE email_id=? AND file_format='.jpg'",(ident,)).fetchone()
        server = SimpleNamespace(lock=threading.RLock(), register=lambda:nullcontext(reg),
                                 stop=threading.Event(), updates=SimpleNamespace(maintenance=False))
        with patch.object(ocr,'scan',return_value=ocr.evidence([HEADER],[1],1)) as scan:
            self.assertTrue(ocr.process(server,'dummy'))
            self.assertFalse(ocr.process(server,'dummy'))
            scan.assert_called_once()
        self.assertEqual(reg.file(row['id'])['review'],row['review'])
        self.assertEqual(reg.file_path(row).read_bytes(),b'photo')
        with reg.db:
            reg.db.execute('UPDATE file_ocr SET version=?',(ocr.VERSION-1,))
        with patch.object(ocr,'scan',return_value=ocr.evidence([HEADER],[1],1)) as scan:
            self.assertTrue(ocr.process(server,'dummy'))
            scan.assert_called_once()
        with reg.db:
            reg.db.execute('DELETE FROM file_ocr')
        reg.file_path(row).write_bytes(b'other')
        with self.assertLogs('bonit.ocr'), patch.object(ocr,'scan') as scan:
            ocr.process(server,'dummy')
            scan.assert_not_called()
        self.assertTrue(json.loads(reg.db.execute('SELECT evidence FROM file_ocr').fetchone()[0])['error'])


@unittest.skipUnless(ocr.engine(), 'Local Tesseract, PDFium and Pillow required')
class OcrIntegrationTests(unittest.TestCase):
    def test_real_pdf_rotated_last_page(self):
        from PIL import Image, ImageDraw, ImageFont
        font = self.cyrillic_font()
        blank = Image.new('RGB',(1400,680),'white')
        title = blank.copy()
        ImageDraw.Draw(title).multiline_text((60,65),HEADER,fill='black',font=font,spacing=15)
        pdf = io.BytesIO()
        blank.save(pdf,format='PDF',resolution=160,save_all=True,append_images=[blank,blank,blank,title.rotate(90,expand=True)])
        # Stored PDFs are passed as streams, including files above the photo size limit.
        pdf.seek(0)
        info = ocr.scan(pdf,'.pdf',ocr.engine())
        self.assertEqual(info['pages'],5)
        self.assertEqual(info['scanned'],[1,2,3,4,5])
        self.assertEqual(info['title_page'],5)
        self.assertEqual(farm_match.Directory([FARM]).resolve(FILE,'35',{'ocr':info},[])['owner_page'],5)

    def cyrillic_font(self):
        from PIL import ImageFont
        font = next((p for p in (Path('/System/Library/Fonts/Supplemental/Arial.ttf'),
                    Path('C:/Windows/Fonts/arial.ttf'),Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'))
                    if p.is_file()), None)
        if not font:
            self.skipTest('No Cyrillic font')
        return ImageFont.truetype(str(font),50)

    def test_scan_photo_rotated_and_pdf(self):
        from PIL import Image, ImageDraw
        image = Image.new('RGB',(1480,800),'white')
        ImageDraw.Draw(image).multiline_text((70,100),HEADER,fill='black',font=self.cyrillic_font(),spacing=25)
        for fmt,ext,angle in [('PDF','.pdf',0),('JPEG','.jpg',90),('PNG','.png',0)]:
            data = io.BytesIO()
            image.rotate(angle,expand=True).save(data,format=fmt,resolution=160)
            info = ocr.scan(data.getvalue(),ext,ocr.engine())
            self.assertEqual(info['scanned'],[1])
            self.assertTrue(info['readable'])
            match = farm_match.Directory([FARM]).resolve(dict(FILE,file_format=ext),'35',{'ocr':info},[])
            self.assertEqual(match.get('confirmed'),1, (fmt,info))
