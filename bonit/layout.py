"""Resolve a regional hierarchy without changing pre-existing directory names."""

import re
import unicodedata


DIRECTIONS = {'молочный': 'Молочное скотоводство', 'мясной': 'Мясное скотоводство',
              'прочее': 'Прочее', '': 'Общее'}
ALIASES = {'молочный': ('молочное скотоводство', 'молочный скот', 'молочный', 'мол скот', 'мол'),
           'мясной': ('мясное скотоводство', 'мясной скот', 'мясной', 'мяс скот', 'мяс'),
           'прочее': ('прочее', 'другое'), '': ('общее', 'общие материалы')}


class LayoutConflict(ValueError):
    pass


WINDOWS_RESERVED = re.compile(r'(?i)CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]')
WINDOWS_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def windows_units(value):
    return len(value.encode('utf-16-le')) // 2


def windows_reserved(value):
    return bool(WINDOWS_RESERVED.fullmatch(value.split('.', 1)[0].rstrip(' ')))


def valid_windows_component(value):
    return (bool(value) and windows_units(value) <= 255 and value == value.rstrip(' .')
            and not WINDOWS_FORBIDDEN.search(value) and not windows_reserved(value))


def path_key(value):
    value = '/'.join(part.rstrip(' .') for part in value.replace('\\', '/').split('/'))
    return unicodedata.normalize('NFC', value).casefold()


def extended_windows_path(value):
    if value.startswith('\\\\?\\'):
        return value
    if value.startswith('\\\\'):
        return '\\\\?\\UNC\\' + value[2:]
    return '\\\\?\\' + value



def normalized(value):
    return ' '.join(re.sub(r'[^\w]+|_', ' ', path_key(value).replace('ё', 'е')).split())


def folders(parent):
    if not parent.exists():
        return []
    return sorted((entry.name for entry in parent.iterdir() if entry.is_dir() and not entry.is_symlink()
                   and not getattr(entry, 'is_junction', lambda: False)()), key=path_key)


def regional_candidates(root, region):
    names = []
    for name in folders(root):
        match = re.match(r'^\s*([0-9]{1,3})(?=$|[\s\W_])', name)
        if match and int(match[1]) == int(region):
            names.append(name)
    return names


def unique_folder(parent, default, matches):
    candidates = [name for name in folders(parent) if matches(normalized(name))]
    if len(candidates) > 1:
        raise LayoutConflict(f'Несколько подходящих подпапок для «{default}»: {", ".join(candidates)}')
    return candidates[0] if candidates else default


def year_folder(parent, period):
    year = re.escape(period)
    pattern = rf'(?:(?:отчет(?:ность)? )?за )?{year}(?: ?г(?:од)?)?'
    return unique_folder(parent, period, lambda name: bool(re.fullmatch(pattern, name)))


def direction_folder(parent, direction):
    return unique_folder(parent, DIRECTIONS[direction], lambda name: name in ALIASES[direction])
