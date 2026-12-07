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


def path_key(value):
    return unicodedata.normalize('NFC', value).casefold()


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
