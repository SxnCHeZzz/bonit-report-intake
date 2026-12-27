"""Conservative attachment-level evidence. Never infer ownership from another attachment."""
from collections import defaultdict
from functools import lru_cache
import re

from . import breeding
from .filenames import display_name
from .regions import normalized
from .rules import ARCHIVAL_COPY, CONFLICTING_DIRECTION, CONFLICTING_FORM, FORM_MARKER, form_direction, suggested_region


REGIONAL = {'Региональный свод', 'Коды районов и хозяйств', 'Коды районов', 'Коды хозяйств'}
SKIP = {'Служебный файл', 'Сопроводительное письмо'}
SUMMARY = re.compile(r'\b(?:свод\w*|итого|все хозяйства|по региону|по области|по республике)\b')
COMPANY = re.compile(r'\b(?:ооо|ао|зао|оао|пао|спк|схпк|кфх|фгуп|гуп|пск|схп|ип)\b')
TAX = re.compile(r'(?<!\d)(\d{10}(?:\d{2})?)(?!\d)')
DECORATION = re.compile(r'\b(?:карточка(?: хозяйства)?|зоотехнический отчет|приложение(?: №?\s*\d+(?:[.,]\d)?)?|'
                        r'справка о бд|за 20\d\d год|20\d\d|пз|пр|инн|кпп)\b')


def words(text):
    return ' '.join(re.findall(r'[^\W_]+', normalized(text)))


def breed_name(value):
    name = words(value)
    name = re.sub(r'^(?:ч п|чп|к п|кп|к р с) ', '', name)
    name = name.removeprefix('карп ')
    if name.startswith('радужная форель порода '):
        name = name.removeprefix('радужная форель порода ')
    name = name.removesuffix(' свиньи')
    name = re.sub(r'^эйрширская\b', 'айрширская', name)
    name = re.split(r'\b(?:порода|молочная|мясная|молочное|мясное|молочной|мясной|тип)\b',
                    name, maxsplit=1)[0].strip()
    if breeding.breed(name) == 'голштинская':
        return 'голштинская'
    # Attested name variants and OCR mistakes seen in the report field.
    variants = {
        'ч т голштинская': 'голштинская',
        'голштинекая': 'голштинская',
        'калмьщкая': 'калмыцкая',
        'казахская белогдловая': 'казахская белоголовая',
        'советский тяжеловоз': 'советская тяжеловозная',
    }
    return variants.get(name, name)


def registry_breeds(value):
    return {name for item in re.split(r'[,;]|\s+и\s+', value.lower())
            if (name := breed_name(item))}


def name_key(text, region):
    text = normalized(text).replace('_', ' ')
    text = re.sub(r'^крс[ .-]*[89][ -]+' + re.escape(region) + r'\b', '', text)
    text = FORM_MARKER.sub(' ', text)
    text = re.sub(r'\bкпп\s*[:№-]?\s*\d{9}\b', ' ', text)
    return words(DECORATION.sub(' ', TAX.sub(' ', text)))


def activity_direction(activity):
    name = normalized(activity)
    return 'молочный' if 'молочн' in name else 'мясной' if 'мясн' in name else ''


# Preserve legal form. Different legal entities can trade under the same name.
ALIASES = {
    'общество с ограниченной ответственностью': 'ооо',
    'открытое акционерное общество': 'оао',
    'закрытое акционерное общество': 'зао',
    'публичное акционерное общество': 'пао',
    'акционерное общество': 'ао',
    'сельскохозяйственный производственный кооператив': 'спк',
    'сельскохозяйственная артель': 'сха',
    'общество с дополнительной ответственностью': 'одо',
    'сельскохозяйственное предприятие': 'схп',
    'племенной завод': 'племзавод',
    'племенной репродуктор': 'племрепродуктор',
    'имени': 'им',
}
ALIAS = re.compile(r'\b(?:' + '|'.join(ALIASES) + r')\b')
LEGAL = re.compile(r'\b(?:ооо|ао|зао|оао|пао|спк|схпк|кфх|фгуп|гуп|пск|сха|ип|колхоз)\b')
INVENTORY = {'КРС-8', 'КРС-9'}


@lru_cache(maxsize=8192)
def canonical(name):
    return ALIAS.sub(lambda m: ALIASES[m[0]], words(name))


def table_region(value):
    code = value.strip().zfill(2)
    return code if code.isdigit() else breeding.region_code(value)


def conflicts_with_name(key, owner):
    # Abbreviations are allowed in filenames. A different legal form or a
    # completely different company name is never sufficient for auto-linking.
    forms = set(LEGAL.findall(key))
    if not forms:
        return False
    if forms - set(LEGAL.findall(owner)):
        return True
    generic = {'им', 'племзавод', 'агрофирма', 'племрепродуктор', 'схп', 'аф', 'апк'}

    def distinctive(text):
        return {v for v in text.split() if len(v) > 1 and not v.isdigit()} - forms - generic
    return bool(distinctive(key) and distinctive(owner) and not distinctive(key) & distinctive(owner))


class Directory:
    def __init__(self, rows):
        self.by_name = defaultdict(set)
        self.by_table = defaultdict(set)
        self.by_tax = defaultdict(set)
        self.rows = {}
        for r in rows:
            self.rows[r['id']] = r
            for name in {r['name'], r.get('original_name', '')}:
                key = words(name)
                if len(key) >= 4 and not key.isdigit() and key not in {'хозяйство', 'карточка', 'приложение'}:
                    self.by_name[r['region'], key].add(r['id'])
                    self.by_table[r['region'], canonical(name)].add(r['id'])
            if tax := breeding.inn(r['inn']):
                self.by_tax[r['region'], tax].add(r['id'])

    def manual_pages(self, region, entries, scan):
        """Show only names unique to the selected site, even for shared PDFs."""
        pages = set()
        for key, numbers in scan.get('mentions', {}).items():
            matches = self.by_table.get((region, key))
            if matches and matches.issubset(entries):
                pages.update(numbers)
        return sorted(pages)

    def table_match(self, f, region, evidence, forms, parts):
        table = evidence['table']
        owner = canonical(table['name'])
        code = table_region(table['region'])
        if not code or code != region:
            return {'label': 'Проверьте регион в таблице'}
        titles = set(table['sheets'])
        verified = [(form, title) for form, title in forms if title in titles and form in INVENTORY]
        codes = {form for form, _ in verified}
        if not forms and f['form_code'] in INVENTORY:
            codes.add(f['form_code'])
        if len(codes) != 1 or (forms and titles != {title for _, title in verified}):
            return {'label': 'Проверьте листы с данными хозяйства'}
        form = next(iter(codes))
        direction = form_direction(form)
        if f['direction'] and f['direction'] != direction:
            return {'label': 'Проверьте направление документа'}
        if f['form_code'] and f['form_code'] != form:
            return {'label': 'Проверьте номер формы'}
        if any(canonical(label) != owner for label in evidence.get('name', [])):
            return {'label': 'Заголовок и строки содержат разные хозяйства'}
        ids = {i for i in self.by_table.get((region, owner), ())
               if activity_direction(self.rows[i]['activity']) == direction
               and 'скотоводство' in normalized(self.rows[i]['activity'])}
        if not ids:
            return {'label': 'Хозяйство из таблицы не найдено по региону и направлению'}
        filename = canonical(name_key(parts[-1], region))
        for part in [*parts, *titles]:
            if re.search(r'\.(?:zip|7z|rar)$', part, re.I):
                part = part.rsplit('.', 1)[0]
            key = canonical(name_key(part, region))
            other = self.by_table.get((region, key))
            # Excel sheet names are limited to 31 characters. Only tolerate
            # truncation when the full filename agrees with the row data.
            truncated = (part in titles and len(part) == 31 and filename.startswith(key)
                         and not conflicts_with_name(filename, owner))
            if (other and not ids.intersection(other)) or (not truncated and conflicts_with_name(key, owner)):
                return {'label': 'Название в файле или папке расходится с таблицей'}
        tax = set(evidence.get('inn', [])) | set(TAX.findall(parts[-1]))
        branch = set(evidence.get('kpp', [])) | set(re.findall(r'\bкпп\s*[:№-]?\s*(\d{9})\b', words(parts[-1])))
        if tax:
            ids = {i for i in ids if {breeding.inn(self.rows[i]['inn'])} == tax}
        if branch:
            ids = {i for i in ids if {breeding.kpp(self.rows[i]['kpp'])} == branch}
        if len(ids) != 1:
            return {'label': 'Несколько записей хозяйства' if ids else 'Проверьте реквизиты хозяйства'}
        record = self.rows[next(iter(ids))]
        return dict(confirmed=record['id'], name=record['name'], verified_forms=[form],
                    verified_sheets=sorted(titles), automatic='По хозяйству и региону в строках ' + form)

    def scan_match(self, f, region, evidence, parts):
        scan = evidence['ocr']
        check = {'label': 'Проверьте хозяйство на скане'}
        if scan.get('error') or scan.get('failed'):
            return {'label': 'Не все страницы удалось проверить'}
        if scan.get('mixed') or scan.get('summary'):
            return {'label': 'Сводный документ или несколько отчётов'}
        if not scan.get('kind'):
            return check
        kinds = {kind for _, kind in scan['sections']}
        if f['kind'] and f['kind'] not in kinds:
            return {'label': 'Вид документа и заголовок скана расходятся'}
        if set(scan['regions']) - {region}:
            return {'label': 'Проверьте регион на скане'}
        # A report may follow a cover. Names in unrelated lists or footers
        # can veto a match but cannot establish it.
        names, head = set(), {}
        for page, field in scan['fields']:
            tokens = field.split()
            for length in range(2, len(tokens)+1):
                key = ' '.join(tokens[:length])
                if (region, key) in self.by_table and len(key) >= 7:
                    names.add(key)
                    coded = (page in scan.get('coded_pages', ()) and length == len(tokens)-1
                             and re.fullmatch(r'[0-9]{1,3}', tokens[-1]) and region in scan['regions']
                             and ' '+key+' ' in ' '+canonical(parts[-1])+' ')
                    if page in scan['owner_pages'] and (length == len(tokens) or coded):
                        head.setdefault(key, set()).add(page)
        if len(names) != 1 or len(head) != 1:
            return check
        key, confirmed_pages = next(iter(head.items()))
        owner_page = min(confirmed_pages)
        if any(page not in confirmed_pages for page, _ in scan.get('forms', ())):
            return check
        if len(scan['sections']) > 1 and any(page not in confirmed_pages for page, _ in scan['sections']):
            return check
        if any(not (' '+owner+' ').startswith(' '+key+' ') for owner in scan.get('owners', ())):
            return {'label': 'В полях хозяйства указаны разные названия'}
        if any(canonical(label) != key for label in evidence.get('name', [])):
            return check

        def scan_key(part):
            label = canonical(part)
            label = re.sub(r'\bаф\b', 'агрофирма', label)
            return re.sub(r'\bпз\b', 'племзавод', label)

        filename = scan_key(parts[-1])
        corroborated = ' '+key+' ' in ' '+filename+' '
        if not corroborated and not scan['regions']:
            return check
        for part in parts:
            label = scan_key(part)
            if LEGAL.search(label) and (' '+key+' ' not in ' '+label+' ' or LEGAL.search(label.replace(key, '', 1))):
                return {'label': 'Имя файла или папки расходится со сканом'}
        ids = self.by_table[region, key]
        if len(scan['activity']) != 1:
            return check
        ids = {i for i in ids if self.rows[i]['activity'] in scan['activity']}
        stated = set(scan.get('breeds', ()))
        if len(ids) > 1 and stated:
            ids = {i for i in ids if stated <= registry_breeds(self.rows[i]['breed'])}
        if len(ids) != 1:
            return check
        record = self.rows[next(iter(ids))]
        direction = activity_direction(record['activity'])
        if f['direction'] in ('мясной','молочный') and f['direction'] != direction:
            return check
        if scan.get('uncertain_id'):
            return {'label': 'Проверьте распознанные реквизиты'}
        for key_name, label, normalize in [('inn','ИНН',breeding.inn), ('kpp','КПП',breeding.kpp),
                                           ('ogrn','ОГРН',breeding.clean)]:
            found = set(evidence.get(key_name, ())) | set(scan.get(key_name, ()))
            if key_name == 'inn':
                found.update(TAX.findall(parts[-1]))
            if found and found != {normalize(record.get(key_name, ''))}:
                return {'label': label + ' в документе расходится с племрегистром'}
        expected = registry_breeds(record.get('breed', ''))
        if expected and stated and not stated <= expected:
            return {'label': 'Проверьте породу в документе'}
        source = 'OCR' if owner_page in scan['scanned'] else 'Текст PDF'
        reason = f"{source} · {scan['kind']} · хозяйство на стр. {owner_page}"
        if owner_page != scan['title_page']:
            reason += f", заголовок на стр. {scan['title_page']}"
        if len(scan['sections']) > 1:
            reason = source + ' · ' + ', '.join(f'{kind} на стр. {page}' for page, kind in scan['sections'])
        return dict(confirmed=record['id'], name=record['name'], scan_kind=scan['kind'],
                    sections=scan['sections'], owner_page=owner_page, automatic=reason,
                    owner_pages=sorted(confirmed_pages.union(scan.get('mentions', {}).get(key, ()))))

    def resolve(self, f, region, evidence, forms):
        if (not region or f['state'] != 'stored' or f['source'] == 'original' or f['archive_state']
                or f['file_format'] in {'.fdb', '.eml'} or f['kind'] in SKIP | REGIONAL
                or f['review'] not in {'accepted', 'pending'} or f['kind'].startswith('Селэкс')
                or any(tag in f['evidence'] for tag in (ARCHIVAL_COPY, CONFLICTING_DIRECTION, CONFLICTING_FORM))):
            return {}
        path = display_name(f['relative_name']).replace('\\', '/')
        parts = path.split('/')
        parts[-1] = display_name(f['name']).rsplit('.', 1)[0]
        if evidence.get('incomplete'):
            return {'label': 'Не удалось полностью проверить содержимое'}
        if evidence.get('letter') or 'информационное письмо' in words(f['name']):
            return {'label': 'Информационное письмо'}
        if f['file_format'] == '.pdf' and evidence.get('inn') and not evidence.get('name'):
            return {'label': 'ИНН в PDF может принадлежать отправителю'}
        if SUMMARY.search(words(path)) or evidence.get('multiple') or any(SUMMARY.search(words(t)) for _, t in forms):
            return {'label': 'Сводный документ или несколько хозяйств'}
        if set(filter(None, suggested_region('', [path])[1].split(', '))) - {region}:
            return {'label': 'Регион файла расходится с письмом'}
        from .ocr import FORMATS
        scan = evidence.get('ocr', {})
        if f['file_format'] in FORMATS and not scan:
            return {'label': 'Ожидает распознавания'}
        if scan.get('uncertain_id'):
            return {'label': 'Проверьте распознанные реквизиты'}
        if scan and not scan.get('kind') and any(scan.get(k) for k in ('inn','kpp','ogrn','summary','mixed')):
            return {'label': 'Проверьте реквизиты и владельца документа'}
        if scan.get('error') or scan.get('failed') or scan.get('scanned') or scan.get('kind') or scan.get('forms'):
            return self.scan_match(f, region, evidence, parts)
        if evidence.get('table'):
            return self.table_match(f, region, evidence, forms, parts)
        matches = []
        # An archive name or sheet name alone is not proof of ownership.
        containers = []
        for part in parts:
            if re.search(r'\.(?:zip|7z|rar)$', part, re.I):
                containers.append(part.rsplit('.',1)[0])
                continue
            key = name_key(part, region)
            ids = self.by_name.get((region, words(part))) or self.by_name.get((region, key))
            if ids:
                matches.append(ids)
            elif COMPANY.search(key):
                return {'label': 'Проверьте название хозяйства'}
        for name in evidence.get('name', []):
            matches.append(self.by_name.get((region, words(name)), set()))
        if not matches and not evidence.get('inn') and not TAX.search(parts[-1]):
            return {}
        for title in [*containers, *(t for _, t in forms)]:
            key = name_key(title, region)
            ids = self.by_name.get((region, key))
            if ids or COMPANY.search(key):
                matches.append(ids or set())
        taxes = set(evidence.get('inn', [])) | set(TAX.findall(parts[-1]))
        branches = set(evidence.get('kpp', [])) | set(re.findall(r'\bкпп\s*[:№-]?\s*(\d{9})\b', normalized(path).replace('_',' ')))
        if len(taxes) > 1 or len(branches) > 1:
            return {'label': 'Разные реквизиты в документе'}
        if taxes:
            matches.append(self.by_tax.get((region, next(iter(taxes))), set()))
        ids = set.intersection(*matches)
        if branches:
            ids = {i for i in ids if breeding.kpp(self.rows[i]['kpp']) in branches}
        if len(ids) != 1:
            return {'label': 'Несколько записей хозяйства' if ids else 'Проверьте реквизиты хозяйства'}
        record = self.rows[next(iter(ids))]
        direction = activity_direction(record['activity'])
        directions = {f['direction'], form_direction(f['form_code'])}
        directions.update(form_direction(code) for code, _ in forms)
        if direction and directions - {'', direction, 'прочее'}:
            return {'label': 'Направление не совпадает с племрегистром'}
        return {'confirmed': record['id'], 'name': record['name'],
                'automatic': 'По ИНН' if taxes else 'По названию в документе' if evidence.get('name')
                else 'По имени файла или папке'}
