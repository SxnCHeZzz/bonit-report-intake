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
from .rules import (
    ARCHIVAL_COPY, CONFLICTING_DIRECTION, CONFLICTING_FORM, CONFLICTING_PATH, TABULAR,
    classify, form_direction, form_kind, named_forms, tokens,
)

EXTENSIONS = TABULAR
EXCEL = {'.xlsx', '.xlsm', '.xls'}
CAP = 24 * 1024**2
SCAN_BYTES = 96 * 1024**2
INTERNAL_NUMBER = re.compile(r'^приложение\s*№?\s*(\d{1,2}(?:[.,]\d)?)(?![\d.])(?:\s*\(|\s*$)')
SHEET_NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
LINK_NS = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'


def clean(value):
    return ' '.join(normalized(str(value)).split())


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


def document_types(rows):
    head = ' | '.join(value for row in rows[:8] for value in row)
    kinds = set()
    if 'список кодов районов и организаций' in head and 'код региона' in head:
        kinds.add('Коды районов и хозяйств')
    if 'список кодификаторов районов' in head and 'код региона' in head:
        kinds.add('Коды районов')
    if 'список кодификаторов организаций' in head and 'наименование района' in head:
        kinds.add('Коды хозяйств')
    if any(title in head for title in SUMMARY_TITLES) and all(
        word in head for word in ('племзаводы', 'племрепродукторы')
    ):
        kinds.add('Региональный свод')
    return kinds


@dataclass(frozen=True)
class FileType:
    kind: str = ''
    qualifier: str = ''
    direction: str = ''
    evidence: str = ''
    sheets: tuple[tuple[str, str], ...] = ()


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
    found = set()
    for row in rows[:8]:
        fields = ' | '.join(row)
        if not all(token in fields for token in ('порода', 'хозяйство', 'область', 'номер')):
            continue
        milk = 'удой' in fields and ('лактац' in fields or 'жир' in fields)
        meat = '205' in fields and 'отъема' in fields
        if milk:
            found.add('КРС-8')
        if meat:
            found.add('КРС-9')
    return found


def sheet_labels(title, rows, codes):
    labels = tokens(title)
    cattle = any(code.startswith('КРС-') for code in codes)
    for row in rows[:4]:
        for value in row:
            if value.startswith('приложение'):
                labels.update(tokens(value))
                if cattle and (match := INTERNAL_NUMBER.match(value)):
                    labels.add(f'КРС-{match[1].replace(",", ".")}')
    return labels


def xls_rows(path):
    if path.stat().st_size > CAP:
        raise ValueError('Превышен лимит анализа XLS')
    try:
        import xlrd
    except ImportError:
        return
    try:
        workbook = xlrd.open_workbook(str(path), on_demand=True)
        try:
            if workbook.nsheets > 160:
                raise ValueError('Неподдерживаемое количество листов Excel')
            for index in range(workbook.nsheets):
                sheet = workbook.sheet_by_index(index)
                if sheet.visibility == 0:
                    yield sheet.name, [[clean(value) for value in sheet.row_values(row, end_colx=64)]
                                       for row in range(min(24, sheet.nrows))]
                workbook.unload_sheet(index)
        finally:
            workbook.release_resources()
    except xlrd.biffh.XLRDError as error:
        raise ValueError('Не удалось прочитать заголовки XLS') from error


def workbook_types(path, extension, documents, labels):
    rows_by_sheet = (xls_rows(path) if extension == '.xls' else
                     ((title, [[clean(value) for value in row.values()] for row in grid[:24]])
                      for title, grid in Spreadsheet(path).sheets()))
    confirmed, disputed, sheets = set(), False, []
    for title, rows in rows_by_sheet:
        if any('опись приложений к бонитировке' in value for row in rows[:4] for value in row):
            continue
        documents.update(document_types(rows))
        found = sheet_type(rows)
        if not found:
            continue
        identifiers = sheet_labels(title, rows, found)
        labels.update(identifiers)
        conflict = len(found) > 1 or bool(identifiers - found)
        disputed |= conflict
        confirmed.update(found)
        if not conflict:
            sheets.append((next(iter(found)), title))
    return confirmed, disputed, tuple(sheets)


CONTENT_ERRORS = (OSError, ValueError, KeyError, IndexError, ET.ParseError, BadZipFile, RuntimeError)


def workbook_appendices(path, extension):
    try:
        return workbook_types(Path(path), extension, set(), set())[2]
    except CONTENT_ERRORS:
        return ()


def csv_types(path, documents, labels):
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
        documents.update(document_types(rows))
        if codes := sheet_type(rows):
            labels.update(sheet_labels('', rows, codes))
            return codes
    return set()


def pdf_types(path, documents, labels):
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
        pages = [reader.pages[i].extract_text() or '' for i in range(min(3, len(reader.pages)))]
        text = clean(' '.join(pages))
        codes = type_signatures(text)
        documents.update(document_types([[text]]))
        if codes:
            lines = [[clean(line)] for line in pages[0].splitlines() if line.strip()]
            labels.update(sheet_labels('', lines, codes))
        return codes
    except PyPdfError:
        return set()


def classify_content(path, name, relative_name, extension):
    if extension not in EXTENSIONS:
        return None
    current, direction, _, qualifier, evidence = classify(name, relative_name)
    if evidence == ARCHIVAL_COPY:
        return None
    if extension == '.pdf' and current in {'Сопроводительное письмо', 'Пояснение'}:
        return None
    path = Path(path)
    named = named_forms(name, relative_name)
    hints = named.intersection(SIGNATURES)
    package_hint = 'приложени' in clean(name)
    conflict_form = CONFLICTING_FORM in evidence
    conflict_kind = CONFLICTING_PATH in evidence
    conflict_direction = CONFLICTING_DIRECTION in evidence
    named_result = FileType(current, qualifier, direction, evidence)
    documents, labels = set(), set()
    local_conflict = False
    sheets = ()
    try:
        if extension in EXCEL:
            codes, local_conflict, sheets = workbook_types(path, extension, documents, labels)
        elif extension == '.csv':
            codes = csv_types(path, documents, labels)
            local_conflict = len(codes) > 1
        else:
            codes = pdf_types(path, documents, labels)
    except CONTENT_ERRORS:
        if hints or package_hint:
            return FileType(direction=direction, evidence=f'{evidence}; Не удалось завершить анализ содержимого файла')
        return named_result if conflict_form or conflict_kind or conflict_direction else None
    if not codes and not documents:
        return named_result if hints or conflict_form or conflict_kind or conflict_direction else None

    verified_codes = {code for code, _ in sheets}
    partial_workbook = local_conflict and len(verified_codes) > 1
    if partial_workbook:
        # A conflicting sheet cannot invalidate other, independently identified sheets.
        codes = verified_codes
        labels.intersection_update(codes)
    conflict_form |= (local_conflict and not partial_workbook) or bool(codes and (named | labels) - codes)
    package = len(codes) > 1
    directions = set(filter(None, map(form_direction, codes | labels)))
    if package and sheets and not conflict_form and not conflict_direction and len(directions) > 1:
        # A workbook may legitimately contain separate sheets for both directions.
        direction = ''
    else:
        if direction:
            directions.add(direction)
        conflict_direction |= len(directions) > 1
        direction = next(iter(directions)) if len(directions) == 1 and not conflict_direction else ''
    if conflict_form:
        evidence = f'{CONFLICTING_FORM}; {CONFLICTING_DIRECTION}' if conflict_direction else CONFLICTING_FORM
        return FileType(direction=direction, evidence=evidence, sheets=sheets)

    form_kinds = {form_kind(code) for code in codes}
    kinds = documents | ({current} if current else set())
    if codes and current == 'Приложение' and not named and not qualifier:
        # A bare generic name doesn't distinguish an inventory from other appendices.
        kinds.discard(current)
    if package:
        # Multiple recognized forms constitute a package, including files named after one of its forms.
        kinds = (kinds - form_kinds) | {'Комплект приложений'}
    elif codes:
        kinds.update(form_kinds)
    conflict_kind |= len(kinds) > 1
    kind = next(iter(kinds)) if len(kinds) == 1 and not conflict_kind else ''

    details = []
    if conflict_kind:
        details.append('Заголовки, имя или исходная папка указывают на разные типы')
    if conflict_direction:
        details.append(CONFLICTING_DIRECTION)
    if partial_workbook:
        details.append('Есть листы с неподтверждённым номером формы')
    if conflict_kind or package:
        qualifier = ''
    elif codes and kind == 'Приложение':
        qualifier = next(iter(codes))
    if not details:
        if package:
            details.append('В файле разные типы приложений')
        elif codes:
            details.append(f'Заголовки и колонки соответствуют типу {next(iter(codes))}')
        else:
            details.append('Заголовок и колонки подтверждают тип документа')
    return FileType(kind, qualifier, direction, '; '.join(details), sheets)
