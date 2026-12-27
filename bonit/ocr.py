"""Offline OCR of report headers. Only short matching hints leave the worker."""
from contextlib import closing
from functools import lru_cache
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time

from .appendices import CAP, pdf_signatures
from .regions import named_regions, normalized

VERSION = 6
IMAGES = {'.png', '.jpeg', '.jpg', '.bmp', '.tif', '.tiff'}
FORMATS = IMAGES | {'.pdf'}
DATA = Path(__file__).with_name('tessdata')
MODEL_HASH = 'e16e5e036cce1d9ec2b00063cf8b54472625b9e14d893a169e2b0dedeb4df225'
LOG = logging.getLogger(__name__)
PDF_LOCK = threading.Lock()  # PDFium cannot run concurrently in one process.


@lru_cache(maxsize=1)
def engine():
    binary = Path(__file__).with_name('native') / 'tesseract.exe'
    if not getattr(sys, 'frozen', False) and not binary.is_file():
        binary = shutil.which('tesseract')
    if not binary or not Path(binary).is_file():
        return None
    try:
        import pypdfium2
        from PIL import Image, ImageOps
        if hashlib.sha256((DATA / 'rus.traineddata').read_bytes()).hexdigest() != MODEL_HASH:
            return None
    except (ImportError, OSError):
        return None
    return str(binary)


TERMS = re.compile(
    r'\b(?:плем|бонит|характеристик|сельск|продукт|хозяй|отчет|пород|год|голов|район|област|организац|форм[аы]|'
    r'результат|работ|животн|молоч|мясн|приложен|наименован|количест|сведени|разведен|коров|сводн|скота|'
    r'республик|министерств|директор|карточк|генетич|ведомост|классиф|общест|показател|подпис|федерац|справк|'
    r'предприят|российск|зоотехнич|стад[ао]|рублей|телефон|согласован|производ|данных|адрес|поголов)')


def quality(text):
    # Upside-down text often generates long nonsense strings in Cyrillic.
    sample = normalized(text[:2400])
    words = len(re.findall(r'\b[а-я]{5,}\b', sample))
    return 10 * len(TERMS.findall(sample)) + min(9, words)


def _read(image, binary, stopped):
    if stopped():
        raise InterruptedError()
    buf = io.BytesIO()
    image.save(buf, format='PPM')
    result = subprocess.run(
        [binary, 'stdin', 'stdout', '--tessdata-dir', str(DATA), '-l', 'rus',
         '--psm', '6', '--dpi', '200'], input=buf.getvalue(), capture_output=True,
        env=dict(os.environ, OMP_THREAD_LIMIT='1'), timeout=20, check=True,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    return result.stdout.decode('utf-8')


def retry_rotation(image, binary, best, first, stopped):
    if quality(best) >= 20 or image.getextrema()[0] == image.getextrema()[1]:
        return best
    for angle in (90, 270, 180):
        rotated = image.rotate(angle, expand=True)
        if not first:
            # Tables full of numbers often score poorly even when upright.
            # Probe just the header before processing a full alternative.
            header = rotated.crop((0, 0, rotated.width, max(1, rotated.height // 3)))
            if quality(_read(header, binary, stopped)) < 10:
                continue
        text = _read(rotated, binary, stopped)
        if quality(text) > quality(best):
            best = text
        if quality(best) >= 20:
            break
    return best


def recognize(image, binary, first, stopped):
    from PIL import ImageOps
    image = ImageOps.autocontrast(image, cutoff=(0, 1))
    return retry_rotation(image, binary, _read(image, binary, stopped), first, stopped)


def pages(data, extension):
    from PIL import Image, ImageOps
    if extension in IMAGES:
        with Image.open(io.BytesIO(data), formats=['JPEG','PNG','TIFF','BMP']) as source:
            total = getattr(source, 'n_frames', 1)
            for i in range(total):
                source.seek(i)
                if source.width * source.height > 32_000_000:
                    raise ValueError('Слишком большое фото')
                image = ImageOps.exif_transpose(source).convert('L')
                image.thumbnail((2100, 2100))
                yield total, image, ''
        return
    import pypdfium2 as pdf
    with PDF_LOCK, pdf.PdfDocument(data) as document:
        for i in range(len(document)):
            try:
                image, text = pdf_page(document, i)
            except (pdf.PdfiumError, ValueError, OSError, OverflowError):
                # A damaged page must not hide a second farm later in the file.
                image, text = None, None
            yield len(document), image, text


def needs_ocr(text):
    if len(re.findall('[А-Яа-я]', text)) < 40:
        return True
    # Some PDFs encode the printed template but omit the filled-in name.
    page = page_header(text)
    return bool(page.get('kind') and not page['fields'] and not page['summary'])


def page_text(layer, recognized):
    # Keep the header and conflicting evidence even if OCR misses the title.
    if len(re.findall('[А-Яа-я]', layer)) >= 40:
        return layer[:1100] + '\n' + recognized[:1100]
    return recognized


def pdf_page(document, i):
    with closing(document[i]) as page:
        with closing(page.get_textpage()) as layer:
            text = layer.get_text_range(count=min(layer.count_chars(), 12000))
        if not needs_ocr(text):
            return None, text
        side = max(page.get_size())
        if side <= 0:
            raise ValueError('Некорректный размер страницы')
        with closing(page.render(scale=min(3, 2100 / side), grayscale=True)) as bitmap:
            return bitmap.to_pil().copy(), text


def scan(data, extension, binary, stopped=lambda: False):
    def read():
        with closing(pages(data, extension)) as source:
            for index, (total, image, text) in enumerate(source):
                if stopped():
                    raise InterruptedError()
                if image is not None:
                    try:
                        text = page_text(text, recognize(image, binary, index == 0, stopped))
                    except (subprocess.SubprocessError, UnicodeError):
                        text = None
                yield total, image is not None, text
    return summarize(read())


def evidence(texts, scanned, total):
    """Analyze the same page stream when text has already been extracted."""
    indices = set(scanned)
    return summarize((total, i in indices, text) for i, text in enumerate(texts, 1))


# Only an owner label or a standalone legal name can identify the farm.
# Ignore counterparties even when their name is printed on the following line.
OTHER_ROLE = re.compile(
    r'\b(?:поставщик\w*|исполнител\w*|получател\w*|отправител\w*|подрядчик\w*|заказчик\w*|'
    r'лаборатори\w*|подготов\w*|составил\w*|выдано|покупател\w*|продавец|банк)\b')
OWNER_LABEL = re.compile(
    r'^(?:(?:полное )?наименование (?:племенного )?(?:хозяйства|организации|предприятия)|'
    r'(?:отчитывающаяся |племенная )?организация|(?:племенное )?хозяйство|предприятие)'
    r'(?: [а-я])?$')
REGISTRATION = re.compile(r'\b(инн|кпп|огрн(?:ип)?)\b\s*[:№.\-]?\s*(\d(?:[ \t-]?\d){7,15})(?!\d)', re.I)
COMBINED_TAX = re.compile(r'\bинн\s*/\s*кпп\s*[:№]?\s*(\d{10,12})\s*[/ ]\s*(\d{9})\b', re.I)


def identifiers(text):
    from . import breeding
    result = {}
    def add(key, value):
        value = re.sub(r'\D', '', value)
        valid = {'inn': breeding.inn, 'kpp': breeding.kpp,
                 'ogrn': lambda v: len(v) in (13, 15) and int(v) and
                 int(v[:-1]) % (11 if len(v)==13 else 13) % 10 == int(v[-1])}
        if valid[key](value):
            result.setdefault(key, set()).add(value)
        else:
            result['uncertain_id'] = True
    for tax, branch in COMBINED_TAX.findall(text):
        add('inn', tax)
        add('kpp', branch)
    for label, value in REGISTRATION.findall(COMBINED_TAX.sub(' ', text)):
        add({'инн':'inn', 'кпп':'kpp'}.get(label.lower(), 'ogrn'), value)
    return result


def page_header(text):
    from .farm_match import canonical, LEGAL, breed_name
    header = normalized(text[:2200])
    first = canonical(header)
    # A cover letter can list these titles in its attachment inventory.
    card = bool(re.search(r'карточка (?:племенного )?хозяйства|количественные и качественные показатели продуктивности', first[:420]))
    report = bool(re.search(r'зоотехнически[ий] отчет|бонитировочная ведомость о результатах племенной работы', first[:550]))
    if re.search(r'\b(?:уважаем(?:ый|ая|ые)|поясняем|сообщаем|направляем|перечень приложений)\b', first[:550]):
        card = report = False
    info = {}
    if card and report:
        info['conflict'] = True
    if card != report:
        info['kind'] = 'Карточка хозяйства' if card else 'Зоотехнический отчёт'
    info['summary'] = bool(re.search(r'\b(?:сводн\w*|информационное письмо|список хозяйств)\b', first[:550]))
    # A district may share its stem with a different oblast.
    location = re.sub(r'\b[а-я]+ск(?:ий|ого|ом)\s+(?:район\w*|муниципальн\w*|р[-. ]+н)\b', ' ', header[:750])
    location = re.sub(r'\bрайон\s+[а-я]+ский\b|\b(?:ул\.|улица)\s+[а-я]+ская\b', ' ', location)
    location = re.sub(r'\bпород[аы]\b[^\n]{0,20}?\b[а-я]+ская\b(?!\s+обл)', ' ', location)
    info['regions'] = sorted(named_regions(location))
    # Read a breed from the labelled field or the value above its caption.
    lines = [canonical(line) for line in header.splitlines() if line.strip()]
    info['breeds'] = []
    for index, line in enumerate(lines):
        label = re.match(r'^разводимая порода(?: тип[аы]?)?\b\s*(.*)', line)
        if not label and report:
            label = re.fullmatch(r'пород[аы](?: тип[аы]?)?\s+(.+)', line)
        if not label:
            continue
        value = label[1] or (lines[index-1] if index else '')
        name = breed_name(value)
        if (len(name) <= 42 and not name.startswith(('разводимая', 'племенная', 'кросс линий'))
                and re.fullmatch(r'[а-я]+(?: [а-я]+){0,3}', name)
                and (re.search(r'(?:ая|ые|ый|ий|ой)\b', name)
                     or name in {'ландрас', 'йоркшир', 'дюрок', 'джерси', 'камлоопс', 'сарлык'})):
            info['breeds'].append(name)
    info['labelled'] = False
    first = first.replace('молочно мясного', 'молочного').replace('молочно мясных', 'молочных')
    info['activity'] = [name for name, pattern in (
        ('Молочное скотоводство', r'молочн\w* (?:пород|направлен|и молочн)|голштинск'),
        ('Мясное скотоводство', r'мясн\w* (?:пород|направлен)|герефордск|абердин ангус'),
        ('Овцеводство', r'\b(?:овец|овцеводств\w*)\b'), ('Коневодство', r'\bлошадей\b'),
        ('Птицеводство', r'\b(?:птиц\w*|кур|гусей|индеек)\b'), ('Свиноводство', r'\bсвиней\b'),
        ('Рыбоводство', r'\b(?:рыб|форел\w*|карпа)\b'), ('Яководство', r'\b(?:яков|сарлык)\b'),
        ('Организация по искусственному осеменению', r'по искусственному осеменению')
    ) if re.search(pattern, first[:750])]
    # A species-specific title takes precedence over a milk/meat trait.
    specialized = [a for a in info['activity'] if 'скотоводство' not in a]
    if specialized:
        info['activity'] = specialized
    # Retain short organization fields only. Never persist full page text or images.
    fields = []
    previous = ''
    header_lines = [line for line in header.splitlines() if line.strip()]
    for index, line in enumerate(header_lines):
        line = ','.join(canonical(part) for part in line.split(','))
        line = re.sub(r'^(хозяйство |организация )?[0о]{3}(?= [а-я])', r'\1ооо', line)
        prefix, previous = previous, line.strip()
        if OTHER_ROLE.search(line) or (OTHER_ROLE.search(prefix) and not LEGAL.search(prefix)):
            continue
        if marker := LEGAL.search(line):
            before = line[:marker.start()].strip(' ,')
            is_card = info.get('kind') == 'Карточка хозяйства'
            caption = re.compile(r'^наименование организации адрес(?: в пределах места нахождения)?$')
            single_name = not LEGAL.search(before)
            # OCR can put the owner on the title's last line and split its address.
            merged = re.search(r'\bскота (?:мясных|молочных) пород$', before)
            nearby = lines[index+1:index+(3 if merged else 2)]
            below = is_card and single_name and any(caption.fullmatch(line) for line in nearby)
            addressed = (is_card and single_name and re.match(r'^\d{6}\b', before)
                         and ',' in before)
            settlement = (is_card and single_name and 'район' in prefix
                          and re.fullmatch(r'(?:с|село|д|деревня|г|город|поселок|хутор) [а-я-]+', before)
                          and line[:marker.start()].rstrip().endswith(',')
                          and any(line.startswith('разводимая порода')
                                  for line in lines[index+1:index+3]))
            labelled = bool(below or addressed or settlement or OWNER_LABEL.fullmatch(before)
                            or (not before and OWNER_LABEL.fullmatch(prefix)))
            if before and not labelled:
                continue
            field = line[marker.start():].split(',', 1)[0][:125]
            field = re.split(r'\b(?:адрес|наименование|категория|район|племрепродуктор|инн|кпп|по разведению|'
                             r'[а-я]+ск(?:ая|ой) (?:област[ьи]|обл)|[а-я]+ский край|[а-я]+ский район|[0-9]{6})\b', field)[0].strip()
            if labelled and index+1<len(lines) and lines[index+1].startswith('района '):
                field = re.sub(r'\s+[а-я]+ского$', '', field)
            if len(field) >= 6 and re.search('[а-я]{3,}', field[4:]):
                fields.append(field)
                if labelled:
                    info['labelled'] = True
                    info.setdefault('owners', []).append(field)
    # In a numbered livestock statement the final column is a code, not
    # part of the name. Require the column header and two other coded rows.
    info['coded'] = (report and 'шифр' in first[:120]
                     and bool(re.search(r'\bрайон [^\n]*\d+\s*\n', header))
                     and bool(re.search(r'\bкатегория [^\n]*\d+\s*\n', header)))
    info['fields'] = fields
    return info


def summarize(source):
    """Process each page once without accumulating page text or images."""
    info = dict(pages=0, scanned=[], readable=0, failed=[], fields=[], mixed=False)
    seen = set()
    codes = []
    ids = {}
    mentions = {}
    titles = []
    labelled = []
    count = 0
    for count, (total, scanned, text) in enumerate(source, 1):
        info['pages'] = total
        if scanned:
            info['scanned'].append(count)
        if text is None:
            info['failed'].append(count)
            continue
        if scanned and quality(text) >= 10:
            info['readable'] += 1
        page = page_header(text)
        for key, values in identifiers(text).items():
            if key == 'uncertain_id':
                info[key] = True
            else:
                ids.setdefault(key, set()).update(values)
        if not page['summary'] and not page.get('kind') and not re.search(
                r'\b(?:направляем|перечень приложений|сопроводительное письмо)\b', normalized(text[:600])):
            for code in sorted(pdf_signatures(text)):
                if len(codes) < 160:
                    codes.append([count, code])
                else:
                    info['mixed'] = True
        if page.get('owners'):
            explicit = info.setdefault('owners', [])
            for owner in page['owners']:
                if owner not in explicit:
                    if len(explicit) >= 32:
                        info['mixed'] = True
                        break
                    explicit.append(owner)
        if page.get('conflict'):
            info['mixed'] = True
        if page['summary'] and (count == 1 or page.get('kind')):
            info['summary'] = True
        if page.get('kind'):
            if len(titles) < 32:
                titles.append((count, page))
            else:
                info['mixed'] = True
        elif page['labelled'] and page['fields']:
            if len(labelled) < 32:
                labelled.append((count, page))
            else:
                info['mixed'] = True
        # Never silently truncate a list of possible owners and trust the first.
        for field in page['fields']:
            # Keep repeated page references without multiplying the evidence
            # used to establish a link. A mention alone never assigns a file.
            name = re.split(r'\bдата отчета\b', field, maxsplit=1)[0].strip()
            if name in mentions or len(mentions) < 96:
                numbers = mentions.setdefault(name, [])
                if not numbers or numbers[-1] != count:
                    numbers.append(count)
            if field in seen and not (page.get('kind') or page['labelled']):
                continue
            if len(info['fields']) >= 96:
                info['mixed'] = True
                break
            info['fields'].append([count, field])
            seen.add(field)
    if not count or count != info['pages']:
        return {'error': True}
    if codes:
        info['forms'] = codes
    for key, values in ids.items():
        info[key] = sorted(values)[:4]
    if mentions:
        info['mentions'] = mentions
    if not titles:
        info.pop('fields')
        info.pop('owners', None)
        return info
    info['title_page'], title = titles[0]
    info['kind'] = title['kind']
    info['sections'] = [[number, page['kind']] for number, page in titles]
    info['coded_pages'] = [number for number, page in titles if page['coded']]
    info['owner_pages'] = [number for number, page in titles + labelled]
    for key in ('activity', 'regions', 'breeds'):
        info[key] = sorted({value for _, page in titles + labelled for value in page[key]})
    # Combined reports must independently identify the same farm on every
    # title page. Missing or contradictory sections require manual review.
    if len(titles) > 1:
        common = set.intersection(*(set(page['fields']) for _, page in titles))
        if not common or any(len(page['activity']) != 1 for _, page in titles):
            info['mixed'] = True
    return info


def status(info):
    if info.get('error'):
        return 'Не удалось прочитать документ. Проверьте вручную'
    if not info.get('scanned') and not info.get('failed') and not info.get('kind'):
        return ''
    detail = [f"Страниц проверено {info['pages']}"]
    if info['scanned']:
        detail.append(f"OCR на {len(info['scanned'])} стр.")
    if info.get('failed'):
        numbers = ', '.join(map(str, info['failed'][:5]))
        detail.append('Ошибка на стр. ' + numbers + ('…' if len(info['failed']) > 5 else ''))
    elif info.get('mixed'):
        detail.append('Несколько документов или хозяйств')
    elif info.get('kind'):
        detail.extend(f'{kind}, стр. {number}' for number, kind in info['sections'][:4])
    elif not info.get('readable'):
        detail.append('Проверьте качество скана')
    return ' · '.join(detail)


def next_job(reg):
    row = reg.db.execute("""SELECT f.* FROM files f LEFT JOIN file_ocr o ON o.file_id=f.id
        LEFT JOIN ocr_retries r ON r.file_id=f.id
        WHERE f.state='stored' AND f.archive_state='' AND f.source<>'original'
          AND f.review IN ('pending','accepted') AND (f.file_format='.pdf' OR f.size<=?)
          AND f.file_format IN ('.jpg','.jpeg','.png','.bmp','.tif','.tiff','.pdf')
          AND (o.file_id IS NULL OR o.version<? OR o.sha256<>f.sha256 OR r.retry_at<=?)
        ORDER BY r.retry_at IS NULL, f.rowid DESC LIMIT 1""", (CAP, VERSION, int(time.time()))).fetchone()
    if not row:
        return None
    reg.verify_storage()
    try:
        path = reg.file_path(row)
    except ValueError:
        path = None
    return dict(row), path


RETRY_SECONDS = (60, 300, 1800)


def retry(reg, ident):
    row = reg.db.execute("""SELECT f.id FROM files f JOIN emails e ON e.id=f.email_id
        JOIN ocr_retries r ON r.file_id=f.id
        WHERE f.id=? AND f.state='stored' AND f.review IN ('pending','accepted')""", (ident,)).fetchone()
    if not row:
        raise ValueError('Документ уже обработан или недоступен')
    with reg.db:
        reg.db.execute('DELETE FROM file_ocr WHERE file_id=?', (ident,))
        reg.db.execute('DELETE FROM ocr_retries WHERE file_id=?', (ident,))
        reg.audit('Повторное распознавание', ident, {})
    return {'ok': True}


def save(reg, row, info, *, retryable=True, reason='Ошибка чтения страницы'):
    # The file or storage may have changed while the OCR process was running.
    with reg.db:
        previous = reg.db.execute("""SELECT r.attempts FROM ocr_retries r
            JOIN file_ocr o ON o.file_id=r.file_id WHERE r.file_id=? AND o.version=? AND o.sha256=?""",
            (row['id'],VERSION,row['sha256'])).fetchone()
        saved = reg.db.execute("""INSERT OR REPLACE INTO file_ocr(file_id,sha256,version,evidence)
            SELECT id,sha256,?,? FROM files WHERE id=? AND sha256=? AND state='stored'""",
            (VERSION, json.dumps(info, ensure_ascii=False), row['id'], row['sha256']))

        if not saved.rowcount:
            return
        if not info.get('error') and not info.get('failed'):
            reg.db.execute('DELETE FROM ocr_retries WHERE file_id=?', (row['id'],))
            return
        attempts = 1 + (previous[0] if previous else 0)
        delay = RETRY_SECONDS[attempts-1] if retryable and attempts <= len(RETRY_SECONDS) else None
        reg.db.execute('INSERT OR REPLACE INTO ocr_retries VALUES(?,?,?,?)',
                       (row['id'], attempts, int(time.time())+delay if delay else None, reason))


def process(server, binary):
    with server.lock:
        if server.updates.maintenance or server.stop.is_set():
            return False
        with server.register() as reg:
            job = next_job(reg)
            if not job:
                return False
            row, path = job
            identity = reg.identity
            # Repeated submissions share recognition only, never the region,
            # register entry, review state or manual choices of another letter.
            cached = reg.db.execute('''SELECT o.evidence FROM files f JOIN file_ocr o ON o.file_id=f.id
                WHERE f.sha256=? AND f.size=? AND f.file_format=? AND o.sha256=f.sha256 AND o.version=?
                AND json_extract(o.evidence,'$.error') IS NULL
                AND coalesce(json_array_length(o.evidence,'$.failed'),0)=0 LIMIT 1''',
                (row['sha256'],row['size'],row['file_format'],VERSION)).fetchone()
    reason, retryable = 'Не удалось прочитать все страницы', True
    # Keep rendering and recognition outside the mail and UI locks.
    try:
        if path is None or path.is_symlink() or not path.is_file():
            raise OSError('Недоступный файл')
        with path.open('rb') as handle:
            if (os.fstat(handle.fileno()).st_size != row['size']
                    or hashlib.file_digest(handle, 'sha256').hexdigest() != row['sha256']):
                raise ValueError('Файл изменился')
            if cached:
                info = json.loads(cached[0])
            else:
                handle.seek(0)
                data = handle if row['file_format'] == '.pdf' else handle.read(CAP + 1)
                info = scan(data, row['file_format'], binary, server.stop.is_set)
    except Exception as error:
        if server.stop.is_set():
            return False
        LOG.warning('OCR: %s', type(error).__name__)
        retryable = isinstance(error, (OSError, subprocess.SubprocessError))
        reason = ('Истекло время ожидания' if isinstance(error,(TimeoutError, subprocess.TimeoutExpired))
                  else 'Ошибка чтения или доступа к файлу' if retryable else 'Проверьте формат и целостность файла')
        info = {'error': True}
    with server.lock:
        if server.updates.maintenance or server.stop.is_set():
            return False
        with server.register() as reg:
            if reg.identity == identity:
                save(reg, row, info, retryable=retryable, reason=reason)
    return True


def loop(server, binary):
    while not server.stop.is_set():
        try:
            active = process(server, binary)
        except (OSError, ValueError, sqlite3.Error) as error:
            LOG.warning('OCR queue: %s', type(error).__name__)
            active = False
        server.stop.wait(0.1 if active else 10)
