import re

from .regions import REGIONS, named_regions, normalized


KINDS = (
    'База Бонмилк', 'Региональный свод', 'Справка о БД', 'Коды районов',
    'Коды хозяйств', 'Коды районов и хозяйств', 'Селэкс — молочный скот',
    'Селэкс — мясной скот', 'Картотека быков', 'КРС-8', 'КРС-9', 'Зоотехнический отчёт',
    'Карточка хозяйства', 'Сопроводительное письмо', 'Пояснение',
    'Приложение', 'Комплект приложений', 'Дополнительный материал', 'Информация',
)
REQUIRED = {
    'молочный': ('База Бонмилк', 'Региональный свод', 'Справка о БД'),
    'мясной': ('Региональный свод',),
}
CODE = re.compile(r'(?:^|[/\\])\s*(\d{2,3})[ _.-]*(?=(?:мол|мяс)[ _.-]+скот|приложения|коневодство|свиноводство|овцеводство)', re.I)
PERIOD = re.compile(r'\b(?:за|итогам)\s+(20\d\d\b(?:\s*(?:[,/–—-]|\bи\b)\s*20\d\d\b)*)', re.I)
REPLY_PREFIX = re.compile(r'^(?:(?:re|fw|fwd|ответ)(?:\[\d+\])?\s*:\s*)+', re.I)
REGIONAL_THREAD = re.compile(r'^(\d{2,3})(?:\s+регион\b|\.\s+не хватает отчетов\b)')
REGIONAL_AGENCIES = {
    '02': r'\bбашкирск(?:ое|ого)\s+по\s+племенной\s+работе\b',
    '04': r'\b(?:р\.\s*алтай\b|сиц\s+горно[- ]алтайск\w*)',
    '13': r'\bмордовия[ _-]*госплем\b',
    '18': r'\bминсельхоз\s+ур\b',
}


def agency_regions(value):
    return {code for code, pattern in REGIONAL_AGENCIES.items() if re.search(pattern, value)}


def current_body(body):
    return re.split(r'(?im)^\s*(?:>|-{2,}.*(?:исходное|original)|.*написал[аи]?:)\s*',
                    body, maxsplit=1)[0]


def suggested_region(value, filenames, sender='', body=''):
    subject = REPLY_PREFIX.sub('', normalized(value).strip())
    codes = named_regions(subject) | agency_regions(subject)
    codes.update(CODE.findall(subject))
    if match := REGIONAL_THREAD.match(subject):
        codes.add(match[1])
    for path in filenames:
        path = normalized(path)
        codes.update(CODE.findall(path))
        codes.update(agency_regions(path.replace('_', ' ')))
        codes.update(re.findall(r'(?:^|[/\\])\s*(\d{2,3})[ _.-]+(?=региональный свод|свод бон|bonmilk|справка о|код[ы _]+район)', path))
        codes.update(re.findall(r'(?:^|[/\\])\s*крс[ _-]*[89][ _-]+(\d{2,3})(?=[ _.-])', path))
    codes.update(named_regions(sender) | agency_regions(normalized(sender)))
    for line in current_body(body[:5000]).splitlines():
        if re.search(r'госплем|племенн\w*\s+служб|министерств|минсельхоз|отчет|направля', normalized(line)):
            codes.update(named_regions(line) | agency_regions(normalized(line)))
    codes.intersection_update(REGIONS)
    return (next(iter(codes)) if len(codes) == 1 else '', ', '.join(sorted(codes)))


def reporting_period(subject, body, default=''):
    years = {year for years in PERIOD.findall(subject) + PERIOD.findall(current_body(body))
             for year in re.findall(r'20\d\d', years)}
    if not years:
        return default
    return next(iter(years)) if len(years) == 1 else ''


FOLDER_TYPES = {
    'коды районов': 'Коды районов',
    'коды хозяйств': 'Коды хозяйств',
    'коды районов и хозяйств': 'Коды районов и хозяйств',
    'региональный свод': 'Региональный свод',
    'региональные своды': 'Региональный свод',
    'сопроводительные письма': 'Сопроводительное письмо',
    'справки о бд': 'Справка о БД',
}
CONFLICTING_PATH = 'Название файла и исходные папки указывают на разные типы'
CONFLICTING_DIRECTION = 'Признаки указывают на разные направления'
CONFLICTING_FORM = 'Обозначение формы противоречит другим признакам'
ARCHIVAL_COPY = 'Архивная или служебная копия'
DB_YEAR = r'(?:[ _-]+20[0-9]{2}(?:[-.][0-9]{2}[-.][0-9]{2})?)?'
FORM_MARKER = re.compile(r'(?<![а-яa-z0-9])(крс|лаб)[\s.№_—–-]*(\d{1,2})(?:[.,](\d))?(?!\d)', re.I)
RANGE_END = re.compile(r'\s*[-–—]\s*\d{1,2}(?:[.,]\d)?(?!\d)')
TABULAR = frozenset({'.pdf', '.xls', '.xlsx', '.xlsm', '.csv'})
INDEPENDENT_FORMS = {'КРС-8', 'КРС-9'}
KNOWN_FORMS = ({f'КРС-{number}.{index}' for number in range(1, 7) for index in (1, 2)}
               | {f'КРС-{number}' for number in range(7, 11)} | {f'Лаб-{number}' for number in range(1, 7)})


def tokens(value):
    codes = set()
    for marker in FORM_MARKER.finditer(value):
        if RANGE_END.match(value, marker.end()):
            continue
        group, number, sub = marker.groups()
        group = 'КРС' if group.lower() == 'крс' else 'Лаб'
        codes.add(f'{group}-{number}' + (f'.{sub}' if sub else ''))
    return codes


def named_forms(name, path):
    codes = tokens(name)
    if match := re.match(r'^прил(?:ожение)?[. _]+(?:№\s*)?([1-6])[.,]([12])(?=$|[ _.(])',
                         normalized(name).rsplit('.', 1)[0]):
        codes.add(f'КРС-{match[1]}.{match[2]}')
    for folder in re.split(r'[/\\]', path)[:-1]:
        if FORM_MARKER.fullmatch(folder.strip()):
            codes.update(tokens(folder))
    return codes


def form_kind(code):
    return code if code in INDEPENDENT_FORMS else 'Приложение'


def form_direction(code):
    if code == 'КРС-8' or re.fullmatch(r'КРС-[1-6]\.1', code):
        return 'молочный'
    if code == 'КРС-9' or re.fullmatch(r'КРС-[1-6]\.2', code):
        return 'мясной'
    return ''


def classify(name, path):
    key = normalized(name)
    context = normalized(path)
    text = context + ' ' + key
    directions = set()
    if re.search(r'мол(?:очн(?:ый|ому|ого|ое|ым|ом)|[ _.-]+скот)|bonmilk|бон[ _-]*мол', text):
        directions.add('молочный')
    if re.search(r'мяс(?:н(?:ой|ому|ого|ое|ым|ом)|[ _.-]+скот)|beef|мясплем', text):
        directions.add('мясной')
    if re.search(r'(?:^|[/\\])arch(?:[/\\]|$)', context) or 'bonmilkblank' in key:
        direction = next(iter(directions)) if len(directions) == 1 else ''
        return '', direction, '', '', ARCHIVAL_COPY

    extension = key.rpartition('.')[2]
    tabular = f'.{extension}' in TABULAR
    forms = named_forms(name, path) if tabular else tokens(name)
    kinds = {form_kind(form) for form in forms & (KNOWN_FORMS if tabular else INDEPENDENT_FORMS)}
    directions.update(filter(None, map(form_direction, forms)))
    named_kinds, named_direction, farm, qualifier = classify_name(name, key, context, forms)
    kinds.update(named_kinds)
    if named_direction:
        directions.add(named_direction)
    if tabular:
        folders = {' '.join(part.replace('_', ' ').split()) for part in re.split(r'[/\\]', context)[:-1]}
        kinds.update(FOLDER_TYPES[folder] for folder in folders if folder in FOLDER_TYPES)
    kind = next(iter(kinds)) if len(kinds) == 1 else ''
    direction = next(iter(directions)) if len(directions) == 1 else ''
    evidence = []
    if len(kinds) > 1:
        evidence.append(CONFLICTING_PATH)
        farm = qualifier = ''
    if len(forms) > 1:
        evidence.append(CONFLICTING_FORM)
        kind = farm = qualifier = ''
    elif tabular and forms & KNOWN_FORMS and kind == 'Приложение':
        qualifier = next(iter(forms))
    if len(directions) > 1:
        evidence.append(CONFLICTING_DIRECTION)
    if evidence:
        return kind, direction, farm, qualifier, '; '.join(evidence)
    if not kind:
        return '', direction, '', '', 'Нужна классификация оператором'
    if kind.startswith('Селэкс') and '/' in path:
        parent = path.rsplit('/', 2)[-2]
        if not CODE.search(parent) and 'селэкс' not in normalized(parent):
            farm = parent
    if not named_kinds:
        evidence = 'Однозначное название исходной папки'
        if forms:
            evidence = f'Однозначный код формы {next(iter(forms))} в имени или каталоге'
        return kind, direction, farm, qualifier, evidence
    code = CODE.search(context)
    group = re.search(r'(?:мол|мяс)[ _.-]+скот[ _.-]+(\d+)', context)
    detail = 'Имя и исходный путь, правила 1'
    if code and group:
        detail += f', регион {code[1]}, группа {group[1]}'
    return kind, direction, farm, qualifier, detail


def classify_name(name, key, context, forms):
    qualifier = ''
    farm = ''
    direction = ''
    kinds = set()
    form = re.search(r'(?<![^\W_])крс[ _-]*([89])(?![^\W_])', key)
    if form and f'КРС-{form[1]}' in forms:
        kinds.add(f'КРС-{form[1]}')
        label = name[form.end():].rsplit('.', 1)[0].strip(' _-')
        label = re.sub(r'^\d{2,3}[ _-]+', '', label)
        qualifier = ' '.join(re.findall(r'\(([^()]*)\)', label))
        label = re.sub(r'\([^)]*\)', '', label)
        label = ' '.join(label.replace('_', ' ').split())
        farm = re.sub(r'\s+(?:ПР|ПЗ)$', '', label, flags=re.I).strip(' -')
    if re.search(r'bonmilk(?:\d*|[ _-]+изм(?:енения)?[ _-]+от[ _-]+\d{2}\.\d{2}\.\d{4})\.mdb$', key):
        kinds.add('База Бонмилк')
    if 'коды районов и хозяйств' in key or 'код районов и хозяйств' in key:
        kinds.add('Коды районов и хозяйств')
    elif re.search(r'код[ы _]+район', key):
        kinds.add('Коды районов')
    if re.search(r'код[ы _]+хозяйств', key):
        kinds.add('Коды хозяйств')
    if ('bonmol_schet' in key or 'свод' in key and
          re.search(r'бон|мясплем|региональн|\bсвод[ _-]+регион\b', key)):
        kinds.add('Региональный свод')
    if 'spravka' in key or re.search(r'справка.*(?:баз|бд)', key):
        kinds.add('Справка о БД')
    if re.fullmatch(rf'(?:selex|селекс|сэлекс){DB_YEAR}\.fdb', key):
        kinds.add('Селэкс — молочный скот')
        direction = 'молочный'
    elif re.fullmatch(rf'(?:beef|мясплем){DB_YEAR}\.fdb', key):
        kinds.add('Селэкс — мясной скот')
    elif re.fullmatch(rf'(?:bulls|картотека[ _-]+быков){DB_YEAR}\.fdb', key):
        kinds.add('Картотека быков')
    if 'зоотехнические отчеты' in context:
        kinds.add('Зоотехнический отчёт')
    if 'карточки хозяйств' in context or 'карточка' in key:
        kinds.add('Карточка хозяйства')
    if re.search(r'исх[. _]+письмо|сопроводительн', key):
        kinds.add('Сопроводительное письмо')
    if re.search(r'пояснительн|объяснительн', key):
        kinds.add('Пояснение')
    if re.search(r'^прил(?:ожение)?[. _]|^приложения\b', key) and not forms.intersection(INDEPENDENT_FORMS):
        kinds.add('Приложение')
        match = re.search(r'\b(\d+)[.,](\d+)\b', key)
        qualifier = '.'.join(match.groups()) if match else ''
    if not farm and kinds.intersection({'Зоотехнический отчёт', 'Карточка хозяйства'}):
        farm = name.rsplit('.', 1)[0].replace('_', ' ')
    return kinds, direction, farm, qualifier
