"""Decode archive and mail names while retaining the original storage references."""

import re
import struct
import unicodedata
import zlib
from email.header import decode_header


CYRILLIC = re.compile(r'[а-яё]{2,}', re.I)
COMMON = ('ст', 'но', 'ен', 'ов', 'от', 'ко', 'ро', 'ра', 'ск', 'ий', 'ая',
          'че', 'ет', 'пр', 'по', 'ви', 'бо', 'до', 'ле', 'ре', 'не', 'хо')


def russian_score(name):
    words = CYRILLIC.findall(name)
    return sum(len(word) + sum(word.lower().count(pair) * 2 for pair in COMMON)
               - 4 * sum(ch in 'ъЪыЫьЬ' for ch in word[:1])
               - 3 * bool(re.search(r'[а-яё][А-ЯЁ]', word))
               for word in words) - 6 * sum('─' <= ch <= '╿' for ch in name)


def legacy_name(raw, windows_hint=False):
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        pass
    original = raw.decode('cp437')
    choices = []
    for encoding in ('cp866', 'cp1251'):
        try:
            candidate = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        score = russian_score(candidate)
        if score >= 4 and (windows_hint or any('─' <= ch <= '╿' for ch in original)):
            choices.append((score, candidate))
    return max(choices)[1] if choices else original


def display_name(name):
    unusual = any('─' <= ch <= '╿' for ch in name) or (
        len(re.findall(r'[Α-ω]', name)) >= 2 and bool(re.search(r'[À-ÿ¬«∩⌐±]', name)))
    if unusual:
        try:
            name = legacy_name(name.encode('cp437'), windows_hint=True)
        except UnicodeEncodeError:
            pass
    if re.search(r'(?:[РС][^\x00-\x7f]){3,}|[ÃÐÑ][^\x00-\x7f]', name):
        for codec in ('cp1251', 'latin1', 'cp1252'):
            try:
                candidate = name.encode(codec).decode('utf-8')
            except UnicodeError:
                continue
            if candidate != name and (CYRILLIC.search(candidate) or russian_score(candidate) > 0):
                name = candidate
                break
    return unicodedata.normalize('NFC', name)


def mime_name(name):
    if '=?' in name:
        try:
            name = ''.join(part if isinstance(part, str) else
                           part.decode(codec) if codec else legacy_name(part, True)
                           for part, codec in decode_header(name))
        except (UnicodeError, LookupError, ValueError):
            pass
    return display_name(name)


def zip_name(info):
    if info.flag_bits & 0x800:
        return display_name(info.orig_filename)
    raw = info.orig_filename.encode('cp437')
    extra = info.extra
    while len(extra) >= 4:
        field, length = struct.unpack_from('<HH', extra)
        data, extra = extra[4:4 + length], extra[4 + length:]
        if field == 0x7075 and len(data) >= 5 and data[0] == 1:
            if struct.unpack_from('<I', data, 1)[0] == zlib.crc32(raw):
                try:
                    return display_name(data[5:].decode('utf-8'))
                except UnicodeDecodeError:
                    pass
    return display_name(legacy_name(raw, info.create_system == 0))
