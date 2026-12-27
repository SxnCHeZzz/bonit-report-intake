"""Classify headers and inspect inventory columns for farm ownership."""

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


class OwnerColumn:
    """Read the owner and region together, retaining no animal-level data."""

    names = {'хозяйство', 'название хозяйства', 'наименование хозяйства',
             'название организации', 'наименование организации'}
    regions = {'область', 'регион', 'субъект рф'}

    def __init__(self, hints, title):
        self.hints = hints
        self.title = title
        self.columns = None

    def observe(self, values):
        hints = self.hints
        if hints is None or hints.get('multiple'):
            return
        if self.columns is None:
            labels = {i: clean(v) for i, v in values.items()}
            owners = [i for i, name in labels.items() if name in self.names]
            regions = [i for i, name in labels.items() if name in self.regions]
            if owners and regions:
                if len(owners) != 1 or len(regions) != 1:
                    hints['multiple'] = True
                    return
                self.columns = (owners[0], regions[0])
            return
        name, region = (clean(values.get(i, '')) for i in self.columns)
        if name in self.names or name in ('итого', 'всего') or not re.search('[а-яa-z]', name):
            return
        if len(name) > 512 or len(region) > 128:
            hints['multiple'] = True
            return
        owner = hints.setdefault('table', dict(name=name, region=region, rows=0, sheets=[]))
        if owner['name'] != name or (region and owner['region'] and owner['region'] != region):
            hints['multiple'] = True
            return
        if region:
            owner['region'] = region
        if self.title not in owner['sheets']:
            owner['sheets'].append(self.title)
        owner['rows'] += 1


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

    def sheets(self, *, row_limit=40, numbered=False, owner=None):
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
                if sheet.get('state', 'visible') != 'visible':
                    continue
                title = sheet.get('name', str(part))
                observer = OwnerColumn(owner, title)
                rows = []
                for row in xml.findall(f'{tag("sheetData")}/{tag("row")}'):
                    header = int(row.get('r', '0')) <= row_limit and len(rows) < row_limit
                    if not header and (not observer.columns or observer.hints.get('multiple')):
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
                        if col > 256 or (not header and col - 1 not in observer.columns):
                            continue
                        kind = cell.get('t', '')
                        if cell.find(tag('f')) is not None or kind == 'e':
                            if observer.columns and col - 1 in observer.columns:
                                owner['incomplete'] = True
                            continue
                        if kind == 'inlineStr':
                            value = ''.join(el.text or '' for el in cell.iter(tag('t')))
                        else:
                            value = cell.findtext(tag('v'), '')
                            if kind == 's':
                                index = int(value)
                                if index < 0:
                                    raise ValueError('Некорректная ячейка Excel')
                                value = strings[index]
                        if value.strip():
                            values[col - 1] = value
                        if not header and len(values) == 2:
                            break
                    if owner is not None:
                        observer.observe(values)
                    if header and values:
                        rows.append((int(row.get('r', '0')), values) if numbered else values)
                yield title, rows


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


def xls_rows(path, hints=None):
    if path.stat().st_size > CAP:
        raise ValueError('Превышен лимит анализа XLS')
    try:
        import xlrd
    except ImportError:
        if hints is not None:
            hints['incomplete'] = True
        return
    try:
        workbook = xlrd.open_workbook(str(path), on_demand=True)
        try:
            if workbook.nsheets > 160:
                raise ValueError('Неподдерживаемое количество листов Excel')
            for index in range(workbook.nsheets):
                sheet = workbook.sheet_by_index(index)
                if sheet.visibility == 0:
                    rows = [[clean(value) for value in sheet.row_values(row, end_colx=64)]
                            for row in range(min(24, sheet.nrows))]
                    if hints is not None:
                        observer = OwnerColumn(hints, sheet.name)
                        for row in rows:
                            observer.observe(dict(enumerate(row)))
                        if observer.columns:
                            for i in range(len(rows), sheet.nrows):
                                if hints.get('multiple'):
                                    break
                                observer.observe({j: sheet.cell_value(i, j) for j in observer.columns})
                    yield sheet.name, rows
                workbook.unload_sheet(index)
        finally:
            workbook.release_resources()
    except (xlrd.biffh.XLRDError, AssertionError) as error:
        raise ValueError('Не удалось прочитать заголовки XLS') from error


def owner_fields(rows, hints):
    """Keep only labelled owner identifiers, never the whole header."""
    if hints is None or hints.get('multiple'):
        return
    for row in rows[:24]:
        values = [v for v in row if v]
        if not values:
            continue
        text = ' '.join(values)[:512]
        match = re.fullmatch(r'(?:наименование )?хозяйств[ао](?:\s*[:–—-]\s*|\s+)(.+)', text)
        pairs = []
        labelled_pair = len(values) == 2 and values[1] not in OwnerColumn.regions
        if match and (':' in values[0] or labelled_pair):
            name = re.split(r'\s+(?:инн|кпп)\b', match[1], maxsplit=1)[0].strip(' ,')
            if name:
                pairs.append(('name', name))
        if not (match or re.match(r'^(?:инн|кпп)\b', text)):
            continue
        for field, value in re.findall(r'\b(инн|кпп)\s*[:№-]?\s*(\d{9,12})\b', text):
            pairs.append(('inn' if field == 'инн' else 'kpp', value))
        for key, value in pairs:
            if key in hints and hints[key] != [value]:
                hints.clear()
                hints['multiple'] = True
                return
            hints[key] = [value]


def workbook_types(path, extension, documents, labels, hints=None):
    rows_by_sheet = (xls_rows(path, hints) if extension == '.xls' else
                     ((title, [[clean(value) for value in row.values()] for row in grid[:24]])
                      for title, grid in Spreadsheet(path).sheets(owner=hints)))
    confirmed, disputed, sheets = set(), False, []
    for title, rows in rows_by_sheet:
        if hints is not None and title and len(title)<=128:
            hints.setdefault('worksheets', []).append(title)
        if any('опись приложений к бонитировке' in value for row in rows[:4] for value in row):
            continue
        documents.update(document_types(rows))
        owner_fields(rows, hints)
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


def csv_types(path, documents, labels, hints=None):
    if path.stat().st_size > CAP:
        raise ValueError('Превышен лимит анализа CSV')
    with path.open('rb') as source:
        raw = source.read(CAP + 1)
    if len(raw) > CAP:
        raise ValueError('Превышен лимит анализа CSV')
    try:
        text = raw.decode('utf-8-sig', errors='strict')
    except UnicodeError:
        text = raw.decode('cp1251', errors='replace')
    for separator in (';', '\t', ','):
        try:
            reader = csv.reader(io.StringIO(text), delimiter=separator, strict=True)
            rows = [[clean(value) for value in row] for _, row in zip(range(24), reader)]
        except csv.Error:
            if hints is not None and separator in text.partition('\n')[0]:
                hints['incomplete'] = True
            continue
        if any(len(row) > 1 for row in rows):
            owner_fields(rows, hints)
            if hints is not None:
                observer = OwnerColumn(hints, '')
                for row in rows:
                    observer.observe(dict(enumerate(row)))
                if observer.columns:
                    try:
                        for row in reader:
                            if hints.get('multiple'):
                                break
                            observer.observe({i: row[i] for i in observer.columns if i < len(row)})
                    except csv.Error:
                        hints['incomplete'] = True
        if not any(len(row) >= 4 for row in rows):
            continue
        documents.update(document_types(rows))
        if codes := sheet_type(rows):
            labels.update(sheet_labels('', rows, codes))
            return codes
    return set()


def pdf_signatures(text):
    text = clean(text)
    found = type_signatures(text)
    # OCR may split «П рилож ение» into several words. Require an explicit
    # form number, the direction and the matching title on that page.
    compact = re.sub(r'\s+', '', text[:500])
    for number, direction in re.findall(r'приложение№?([1-6][.,][12])\((мол|мяс)', compact):
        code = 'КРС-' + number.replace(',', '.')
        if (direction == 'мол') == code.endswith('.1') and SIGNATURES[code][0] in text:
            found.add(code)
    return found


def pdf_types(path, documents, labels, hints=None):
    try:
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
    except ImportError:
        return set()
    codes = set()
    try:
        with path.open('rb') as stream:
            reader = PdfReader(stream)
            if reader.is_encrypted:
                return set()
            for page in reader.pages:
                value = page.extract_text() or ''
                if not value.strip():
                    continue
                lines = [[clean(line)] for line in value.splitlines() if line.strip()]
                owner_fields(lines[:24], hints)
                text = clean(value)
                if hints is not None and 'информационное письмо' in text:
                    hints['letter'] = True
                # A signature must belong to one page, not unrelated parts
                # of a combined PDF. Check its number on that same page.
                found = pdf_signatures(value)
                documents.update(document_types([[text]]))
                if found:
                    codes.update(found)
                    labels.update(sheet_labels('', lines, found))
    except PyPdfError:
        if hints is not None:
            hints.clear()
            hints['incomplete'] = True
        return set()
    if hints is not None and (not hints.get('name') or hints.get('letter')):
        # Letterheads often identify the sender, not the reporting farm.
        hints.pop('inn', None)
        hints.pop('kpp', None)
    return codes


def classify_content(path, name, relative_name, extension, *, owner=None):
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
            codes, local_conflict, sheets = workbook_types(path, extension, documents, labels, owner)
        elif extension == '.csv':
            codes = csv_types(path, documents, labels, owner)
            local_conflict = len(codes) > 1
        else:
            codes = pdf_types(path, documents, labels, owner)
    except CONTENT_ERRORS:
        if owner is not None:
            owner.clear()
            owner['incomplete'] = True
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
