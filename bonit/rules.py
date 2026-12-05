import re

from .regions import named_regions, normalized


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


def suggested_region(value, filenames, sender='', body=''):
    codes = named_regions(value)
    for path in filenames:
        path = normalized(path)
        codes.update(CODE.findall(path))
        codes.update(re.findall(r'(?:^|[/\\])\s*(\d{2,3})[ _.-]+(?=региональный свод|свод бон|bonmilk|справка о|код[ы _]+район)', path))
        codes.update(re.findall(r'(?:^|[/\\])\s*крс[ _-]*[89][ _-]+(\d{2,3})(?=[ _.-])', path))
    if not codes:
        # Signatures often carry the only region while replies quote other senders.
        current = re.split(r'(?im)^\s*(?:>|-{2,}.*(?:исходное|original)|.*написал[аи]?:)\s*',
                           body[:5000], maxsplit=1)[0]
        codes = named_regions(sender)
        for line in current.splitlines():
            if re.search(r'госплем|племенн\w*\s+служб|министерств|минсельхоз|отчет|направля', normalized(line)):
                codes.update(named_regions(line))
    return (next(iter(codes)) if len(codes) == 1 else '', ', '.join(sorted(codes)))


def reporting_period(subject, body):
    years = set(PERIOD.findall(subject)) or set(PERIOD.findall(body))
    return next(iter(years)) if len(years) == 1 else ''


def classify(name, path):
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
    elif re.search(r'bonmilk\d*\.mdb$', key):
        kind, direction = 'База Бонмилк', 'молочный'
    elif 'коды районов и хозяйств' in key or 'код районов и хозяйств' in key:
        kind = 'Коды районов и хозяйств'
    elif re.search(r'код[ы _]+район', key):
        kind = 'Коды районов'
    elif re.search(r'код[ы _]+хозяйств', key):
        kind = 'Коды хозяйств'
    elif 'bonmol_schet' in key or 'свод' in key and re.search(r'бон|мясплем|региональн', key):
        kind = 'Региональный свод'
    elif 'spravka' in key or re.search(r'справка.*(?:баз|бд)', key):
        kind = 'Справка о БД'
    elif key == 'selex.fdb':
        kind, direction = 'Селэкс — молочный скот', 'молочный'
    elif key == 'beef.fdb':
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
