import re

from .regions import REGIONS, named_regions, normalized


KINDS = (
    'База Бонмилк', 'Региональный свод', 'Справка о БД', 'Коды районов',
    'Коды хозяйств', 'Коды районов и хозяйств', 'Селэкс — молочный скот',
    'Селэкс — мясной скот', 'КРС-8', 'КРС-9', 'Зоотехнический отчёт',
    'Карточка хозяйства', 'Сопроводительное письмо', 'Пояснение',
    'Приложение', 'Комплект приложений', 'Дополнительный материал',
)
REQUIRED = {
    'молочный': ('База Бонмилк', 'Региональный свод', 'Справка о БД'),
    'мясной': ('Региональный свод',),
}
CODE = re.compile(r'(?:^|[/\\])\s*(\d{2,3})[ _.-]*(?=(?:мол|мяс)[ _.-]+скот|приложения|коневодство|свиноводство|овцеводство)', re.I)
PERIOD = re.compile(r'(?i)\b(?:за|итогам)\s+(20\d\d)\b')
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
    codes.intersection_update(REGIONS)
    if not codes:
        # Signatures often carry the only region while replies quote other senders.
        current = re.split(r'(?im)^\s*(?:>|-{2,}.*(?:исходное|original)|.*написал[аи]?:)\s*',
                           body[:5000], maxsplit=1)[0]
        codes = named_regions(sender) | agency_regions(normalized(sender))
        for line in current.splitlines():
            if re.search(r'госплем|племенн\w*\s+служб|министерств|минсельхоз|отчет|направля', normalized(line)):
                codes.update(named_regions(line) | agency_regions(normalized(line)))
    codes.intersection_update(REGIONS)
    return (next(iter(codes)) if len(codes) == 1 else '', ', '.join(sorted(codes)))


def reporting_period(subject, body):
    years = set(PERIOD.findall(subject)) or set(PERIOD.findall(body))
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
DB_YEAR = r'(?:[ _-]+20[0-9]{2}(?:[-.][0-9]{2}[-.][0-9]{2})?)?'


def classify(name, path):
    kind, direction, farm, qualifier, evidence = classify_name(name, path)
    if evidence == 'Архивная или служебная копия':
        return kind, direction, farm, qualifier, evidence
    if not name.casefold().endswith(('.pdf', '.xls', '.xlsx', '.xlsm', '.csv')):
        return kind, direction, farm, qualifier, evidence
    folders = {' '.join(normalized(part).replace('_', ' ').split()) for part in path.split('/')[:-1]}
    suggestions = {FOLDER_TYPES[folder] for folder in folders if folder in FOLDER_TYPES}
    if len(suggestions | ({kind} if kind else set())) > 1:
        return '', direction, '', '', CONFLICTING_PATH
    if not kind and suggestions:
        return next(iter(suggestions)), direction, '', '', 'Однозначное название исходной папки'
    return kind, direction, farm, qualifier, evidence


def classify_name(name, path):
    key = normalized(name)
    context = normalized(path)
    direction = ''
    if re.search(r'мол(?:очный|очному|[ _.-]+скот)|bonmilk|бон[ _-]*мол', context + ' ' + key):
        direction = 'молочный'
    if re.search(r'мяс(?:ной|ному|[ _.-]+скот)|beef|мясплем', context + ' ' + key):
        direction = 'мясной'
    code = CODE.search(context)
    group = re.search(r'(?:мол|мяс)[ _.-]+скот[ _.-]+(\d+)', context)
    qualifier = ''
    farm = ''
    if re.search(r'(?:^|[/\\])arch(?:[/\\]|$)', context) or 'bonmilkblank' in key:
        return '', direction, '', '', 'Архивная или служебная копия'
    form = re.search(r'(?<![^\W_])крс[ _-]*([89])(?![^\W_])', key)
    if form:
        kind = 'КРС-' + form[1]
        direction = 'молочный' if form[1] == '8' else 'мясной'
        label = name[form.end():].rsplit('.', 1)[0].strip(' _-')
        label = re.sub(r'^\d{2,3}[ _-]+', '', label)
        qualifier = ' '.join(re.findall(r'\(([^()]*)\)', label))
        label = re.sub(r'\([^)]*\)', '', label)
        label = ' '.join(label.replace('_', ' ').split())
        farm = re.sub(r'\s+(?:ПР|ПЗ)$', '', label, flags=re.I).strip(' -')
    elif re.search(r'bonmilk(?:\d*|[ _-]+изм(?:енения)?[ _-]+от[ _-]+\d{2}\.\d{2}\.\d{4})\.mdb$', key):
        kind, direction = 'База Бонмилк', 'молочный'
    elif 'коды районов и хозяйств' in key or 'код районов и хозяйств' in key:
        kind = 'Коды районов и хозяйств'
    elif re.search(r'код[ы _]+район', key):
        kind = 'Коды районов'
    elif re.search(r'код[ы _]+хозяйств', key):
        kind = 'Коды хозяйств'
    elif ('bonmol_schet' in key or 'свод' in key and
          re.search(r'бон|мясплем|региональн|\bсвод[ _-]+регион\b', key)):
        kind = 'Региональный свод'
    elif 'spravka' in key or re.search(r'справка.*(?:баз|бд)', key):
        kind = 'Справка о БД'
    elif re.fullmatch(rf'(?:selex|селекс|сэлекс){DB_YEAR}\.fdb', key):
        kind, direction = 'Селэкс — молочный скот', 'молочный'
    elif re.fullmatch(rf'(?:beef|мясплем){DB_YEAR}\.fdb', key):
        kind, direction = 'Селэкс — мясной скот', 'мясной'
    elif 'зоотехнические отчеты' in context:
        kind = 'Зоотехнический отчёт'
    elif 'карточки хозяйств' in context or 'карточка' in key:
        kind = 'Карточка хозяйства'
    elif re.search(r'исх[. _]+письмо|сопроводительн', key):
        kind = 'Сопроводительное письмо'
    elif re.search(r'пояснительн|объяснительн', key):
        kind = 'Пояснение'
    elif re.search(r'^прил(?:ожение)?[. _]|^приложения\b', key):
        kind = 'Приложение'
        match = re.search(r'\b(\d+)[.,](\d+)\b', key)
        qualifier = '.'.join(match.groups()) if match else ''
    else:
        return '', direction, '', '', 'Нужна классификация оператором'
    if not farm and kind in {'Зоотехнический отчёт', 'Карточка хозяйства'}:
        farm = name.rsplit('.', 1)[0].replace('_', ' ')
    if not farm and kind.startswith('Селэкс') and '/' in path:
        parent = path.rsplit('/', 2)[-2]
        if not CODE.search(parent) and 'селэкс' not in normalized(parent):
            farm = parent
    detail = f'Имя и исходный путь, правила 1'
    if code and group:
        detail += f', регион {code[1]}, группа {group[1]}'
    return kind, direction, farm, qualifier, detail
