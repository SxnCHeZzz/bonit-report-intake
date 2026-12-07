"""Classify an attachment from its headers. Worksheets are only evidence."""

import csv
import io
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from .regions import normalized
from .rules import CONFLICTING_PATH, classify

EXTENSIONS = frozenset({'.xlsx', '.xlsm', '.xls', '.csv', '.pdf'})
CAP = 24 * 1024**2
SCAN_BYTES = 96 * 1024**2
MARKER = re.compile(r'(?<![а-яa-z0-9])(крс|лаб)[\s.№_—–-]*(\d{1,2})(?:[.,](\d))?(?!\d)', re.I)
RANGE_END = re.compile(r'\s*[-–—]\s*\d{1,2}(?:[.,]\d)?(?!\d)')
INTERNAL_NUMBER = re.compile(r'^приложение\s*№?\s*(\d{1,2}(?:[.,]\d)?)(?![\d.])(?:\s*\(|\s*$)')
SHEET_NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
LINK_NS = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'


def clean(value):
    return ' '.join(normalized(str(value)).split())


def tokens(value):
    codes = set()
    for marker in MARKER.finditer(value):
        if RANGE_END.match(value, marker.end()):
            continue
        group, number, sub = marker.groups()
        codes.add(f'{"КРС" if group.lower() == "крс" else "Лаб"}-{number}{"." + sub if sub else ""}')
    return codes


SIGNATURES = {
    f'КРС-{number}.{index}': (title, direction, header)
    for number, (title, header) in {
        1: ('технологический уровень менеджмента крупного рогатого скота',
            'во всех категориях сельскохозяйственных организаций'),
        2: ('о поголовье крупного рогатого скота', 'направления продуктивности'),
        3: ('отчет о постановке быков-производителей', 'дата завоза семени'),
        4: ('отчет по воспроизводству стада', 'направления продуктивности'),
        5: ('отчет о наличии племенных быков-производителей', 'наличие быков на'),
        6: ('отчет о наличии и движении спермопродукции', 'наличие спермопродукции на отчетную дату'),
    }.items()
    for index, direction in enumerate(('молочного направления', 'мясного направления'), 1)
}
SIGNATURES.update({
    'КРС-7': ('об организациях, предоставивших отчет по мясному скотоводству', 'вид организации', 'тип'),
    'КРС-8': ('опись пробонитированных племенных коров', 'молочная продуктивность за 305 дней', 'удой, кг'),
    'КРС-9': ('опись пробонитированного племенного мясного скота', 'возраст отъема', 'в 205 дней'),
    'КРС-10': ('отчет о работе лабораторий селекционного контроля качества молока',
               'исследовано проб молока', 'соматических клеток'),
    'Лаб-1': ('данные иммуногенетической экспертизы', 'генотип системы групп крови'),
    'Лаб-2': ('по микросателлитным локусам', 'bm1818', 'bm1824'),
    'Лаб-3': ('заболеваний и гаплотипов', 'номер теста и дата', '№ пробы'),
    'Лаб-4': ('иммуногенетическая экспертиза крс', 'достоверность происхождения', 'ремонтный молодняк'),
    'Лаб-5': ('сводные данные молекулярной генетической экспертизы', 'выявлено носителей аномалий',
              'проверено на генетические аномалии'),
    'Лаб-6': ('отчет о проведении генотипирования', 'наименование молекулярно-генетической лаборатории',
              'в отношении которого проведены исследования'),
})

SUMMARY_TITLES = (
    'породный и классный состав', 'характеристика молочности полновозрастных коров',
    'производственное использование коров', 'характеристика быков и коров по живой массе',
    'характеристика молодняка по живой массе', 'классность и живая масса реализован',
)


def document_header(rows):
    head = ' | '.join(value for row in rows[:8] for value in row)
    if 'список кодов районов и организаций' in head and 'код региона' in head:
        return 'Коды районов и хозяйств'
    if 'список кодификаторов районов' in head and 'код региона' in head:
        return 'Коды районов'
    if 'список кодификаторов организаций' in head and 'наименование района' in head:
        return 'Коды хозяйств'
    if any(title in head for title in SUMMARY_TITLES) and all(
        word in head for word in ('племзаводы', 'племрепродукторы')
    ):
        return 'Региональный свод'
    return ''


@dataclass(frozen=True)
class FileType:
    kind: str = ''
    qualifier: str = ''
    direction: str = ''
    evidence: str = ''


class Spreadsheet:
    def __init__(self, path):
        self.path = path
        self.remaining = SCAN_BYTES

    def xml(self, package, name):
        info = package.getinfo(name)
        size = min(CAP, self.remaining)
        if info.file_size > size:
            raise ValueError('Превышен лимит анализа Excel')
        with package.open(info) as handle:
            content = handle.read(size + 1)
        if len(content) > size or b'\x00' in content or b'<!DOCTYPE' in content.upper() or b'<!ENTITY' in content.upper():
            raise ValueError('Лист невозможно безопасно проанализировать')
        self.remaining -= len(content)
        return ET.fromstring(content)

    def sheets(self):
        tag = lambda name: f'{{{SHEET_NS}}}{name}'
        with ZipFile(self.path) as package:
            if len(package.namelist()) > 8192:
                raise ValueError('Слишком много частей Excel')
            book = self.xml(package, 'xl/workbook.xml')
            relations = self.xml(package, 'xl/_rels/workbook.xml.rels')
            targets = {item.attrib['Id']: item.attrib['Target'] for item in relations
                       if item.get('Type', '').endswith('/worksheet') and item.get('TargetMode') != 'External'}
            strings = []
            if 'xl/sharedStrings.xml' in package.namelist():
                strings = [''.join(t.text or '' for t in entry.iter(tag('t')))
                           for entry in self.xml(package, 'xl/sharedStrings.xml')]
            sheets = book.findall(f'{tag("sheets")}/{tag("sheet")}')
            if not sheets or len(sheets) > 160:
                raise ValueError('Неподдерживаемое количество листов Excel')
            for part, sheet in enumerate(sheets, 1):
                relation = sheet.get(f'{{{LINK_NS}}}id')
                if relation not in targets:
                    continue
                target = targets[relation]
                member = posixpath.normpath(target[1:] if target.startswith('/') else posixpath.join('xl', target))
                if not member.startswith('xl/') or not member.endswith('.xml'):
                    raise ValueError('Некорректный путь к листу Excel')
                xml = self.xml(package, member)
                rows = []
                for row in xml.findall(f'{tag("sheetData")}/{tag("row")}'):
                    if int(row.get('r', '0')) > 40 or len(rows) >= 40:
                        break
                    values = {}
                    for cell in row:
                        if cell.tag != tag('c'):
                            continue
                        match = re.fullmatch(r'([A-Z]{1,3})[0-9]+', cell.get('r', ''))
                        if not match:
                            continue
                        col = 0
                        for letter in match[1]:
                            col = col * 26 + ord(letter) - 64
                        if col > 256:
                            continue
                        kind = cell.get('t', '')
                        if cell.find(tag('f')) is not None:
                            continue
                        if kind == 'inlineStr':
                            value = ''.join(el.text or '' for el in cell.iter(tag('t')))
                        elif kind == 'e':
                            continue
                        else:
                            value = cell.findtext(tag('v'), '')
                            if kind == 's':
                                index = int(value)
                                if index < 0:
                                    raise ValueError('Некорректная ячейка Excel')
                                value = strings[index]
                        if value.strip():
                            values[col - 1] = value
                    if values:
                        rows.append(values)
                if sheet.get('state', 'visible') == 'visible':
                    yield sheet.get('name', str(part)), rows


def type_signatures(text):
    return {code for code, phrases in SIGNATURES.items() if all(phrase in text for phrase in phrases)}


def sheet_type(rows):
    text = ' | '.join(value for row in rows for value in row)
    matching = type_signatures(text)
    if matching:
        return matching
    header_numbers = {match[1].replace(',', '.') for row in rows[:4] for value in row
                      if (match := INTERNAL_NUMBER.match(value))}
    if len(header_numbers) == 1 and (number := next(iter(header_numbers))) in {'1.1', '1.2'}:
        opposite = 'мясного направления' if number.endswith('.1') else 'молочного направления'
        if opposite not in text and all(phrase in text for phrase in (SIGNATURES[f'КРС-{number}'][0],
                                                                     SIGNATURES[f'КРС-{number}'][2])):
            return {f'КРС-{number}'}
    for row in rows[:8]:
        fields = ' | '.join(row)
        if not all(token in fields for token in ('порода', 'хозяйство', 'область', 'номер')):
            continue
        milk = 'удой' in fields and ('лактац' in fields or 'жир' in fields)
        meat = '205' in fields and 'отъема' in fields
        return ({'КРС-8'} if milk else set()) | ({'КРС-9'} if meat else set())
    return set()


def workbook_types(path, documents=None):
    confirmed, disputed = set(), False
    for title, grid in Spreadsheet(path).sheets():
        rows = [[clean(value) for value in row.values()] for row in grid[:24]]
        found = sheet_type(rows)
        if not found:
            if documents is not None and (kind := document_header(rows)):
                documents.add(kind)
            continue
        identifiers = tokens(title)
        if len(found) == 1:
            code = next(iter(found))
            for row in rows[:4]:
                for value in row:
                    if value.startswith('приложение'):
                        identifiers.update(tokens(value))
                        if code.startswith('КРС-') and (match := INTERNAL_NUMBER.match(value)):
                            identifiers.add(f'КРС-{match[1].replace(",", ".")}')
        disputed |= bool(identifiers - found)
        confirmed.update(found)
    return confirmed, disputed


def xls_types(path, documents):
    if path.stat().st_size > CAP:
        raise ValueError('Превышен лимит анализа XLS')
    try:
        import xlrd
    except ImportError:
        return set(), False
    try:
        workbook = xlrd.open_workbook(str(path), on_demand=True)
        try:
            confirmed, disputed = set(), False
            for index in range(min(16, workbook.nsheets)):
                sheet = workbook.sheet_by_index(index)
                rows = [[clean(value) for value in sheet.row_values(row, end_colx=64)]
                        for row in range(min(24, sheet.nrows))]
                codes = sheet_type(rows)
                if codes:
                    disputed |= bool(tokens(sheet.name) - codes)
                    confirmed.update(codes)
                elif kind := document_header(rows):
                    documents.add(kind)
                workbook.unload_sheet(index)
            return confirmed, disputed
        finally:
            workbook.release_resources()
    except xlrd.biffh.XLRDError as error:
        raise ValueError('Не удалось прочитать заголовки XLS') from error


def csv_types(path, documents=None):
    if path.stat().st_size > CAP:
        raise ValueError('Превышен лимит анализа CSV')
    with path.open('rb') as source:
        raw = source.read(64 * 1024)
    try:
        text = raw.decode('utf-8-sig', errors='strict')
    except UnicodeError:
        text = raw.decode('cp1251', errors='replace')
    for separator in (';', '\t', ','):
        try:
            reader = csv.reader(io.StringIO(text), delimiter=separator)
            rows = [[clean(value) for value in row] for _, row in zip(range(24), reader)]
        except csv.Error:
            continue
        if not any(len(row) >= 4 for row in rows):
            continue
        if codes := sheet_type(rows):
            return codes
        if documents is not None and (kind := document_header(rows)):
            documents.add(kind)
    return set()


def pdf_types(path, documents=None):
    if path.stat().st_size > CAP:
        return set()
    try:
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
    except ImportError:
        return set()
    try:
        reader = PdfReader(path)
        if reader.is_encrypted:
            return set()
        text = clean(' '.join(reader.pages[i].extract_text() or '' for i in range(min(3, len(reader.pages)))))
        codes = type_signatures(text)
        if not codes and documents is not None and (kind := document_header([[text]])):
            documents.add(kind)
        return codes
    except PyPdfError:
        return set()


def classify_content(path, name, relative_name, extension):
    if extension not in EXTENSIONS:
        return None
    current, _, _, _, evidence = classify(name, relative_name)
    if evidence == CONFLICTING_PATH:
        return FileType(evidence=evidence)
    if extension == '.pdf' and current in {'Сопроводительное письмо', 'Пояснение'}:
        return None
    path = Path(path)
    named = tokens(name)
    for folder in relative_name.split('/')[:-1]:
        if MARKER.fullmatch(folder.strip()):
            named.update(tokens(folder))
    hints = named.intersection(SIGNATURES)
    package_hint = 'приложени' in clean(name)
    disputed = False
    documents = set()
    try:
        if extension in {'.xlsx', '.xlsm'}:
            codes, disputed = workbook_types(path, documents)
        elif extension == '.xls':
            codes, disputed = xls_types(path, documents)
        elif extension == '.csv':
            codes = csv_types(path, documents)
        else:
            codes = pdf_types(path, documents)
    except (OSError, ValueError, KeyError, IndexError, ET.ParseError, BadZipFile, RuntimeError):
        return FileType(evidence='Не удалось завершить анализ содержимого файла') if hints or package_hint else None
    if not codes:
        if len(documents) > 1 or (documents and current and current not in documents) or (documents and hints):
            return FileType(evidence='Заголовки, имя или исходная папка указывают на разные типы')
        if len(documents) == 1 and not hints and not package_hint:
            return FileType(next(iter(documents)), evidence='Заголовок и колонки подтверждают тип документа')
        if not current and len(hints) == 1 and not package_hint:
            code = next(iter(hints))
            if code not in {'КРС-8', 'КРС-9'}:
                return FileType('Приложение', code, evidence=f'Однозначный код формы {code} в имени или каталоге')
        return None
    if disputed or named - codes:
        labels = ', '.join(sorted(codes))
        return FileType(evidence=f'Наименование противоречит содержимому. По содержимому определяется: {labels}')
    if len(codes) > 1:
        return FileType('Комплект приложений', evidence='В файле разные типы приложений')
    code = next(iter(codes))
    direction = {'КРС-8': 'молочный', 'КРС-9': 'мясной'}.get(code, '')
    if direction:
        return FileType(code, direction=direction, evidence=f'Заголовки и колонки соответствуют типу {code}')
    direction = {'1': 'молочный', '2': 'мясной'}.get(code[-1], '') if code.startswith('КРС-') and '.' in code else ''
    return FileType('Приложение', code, direction, f'Заголовки и колонки соответствуют типу {code}')
