import ctypes as C
import ctypes.util
import os
import stat
import time
import unicodedata
import zipfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath


from .filenames import display_name, legacy_name, zip_name


ARCHIVES = {'.zip', '.rar', '.7z'}
MAX_DEPTH = 3
MAX_ENTRIES = 5000
MAX_EXPANDED = 8 * 1024**3
MAX_FILE = 3 * 1024**3
CHUNK = 1024 * 1024


class ArchiveError(ValueError):
    pass


class Budget:
    def __init__(self):
        self.remaining = MAX_EXPANDED
        self.entries = 0
        self.deadline = time.monotonic() + 900

    def entry(self):
        self.entries += 1
        if self.entries > MAX_ENTRIES:
            raise ArchiveError('Превышено число записей в архиве')
        self.consume(0)

    def consume(self, size):
        self.remaining -= size
        if self.remaining < 0:
            raise ArchiveError('Превышен допустимый объём распаковки')
        if time.monotonic() > self.deadline:
            raise ArchiveError('Превышено время распаковки')


def checked_path(value):
    name = value.replace('\\', '/')
    parts = PurePosixPath(name).parts
    if (not parts or name.startswith('/') or ':' in name or '..' in parts
            or any(unicodedata.category(char) in {'Cc', 'Cf'} for char in name)):
        raise ArchiveError('Недопустимый путь внутри архива')
    return '/'.join(parts)


def zip_entries(path, report):
    with zipfile.ZipFile(path) as archive:
        for index, info in enumerate(archive.infolist()):
            name = zip_name(info)
            if info.is_dir():
                yield index, name, None, info.file_size
                continue
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_IFMT(mode) not in {0, stat.S_IFREG}:
                report('Ссылка или специальный элемент архива пропущены')
                yield index, name, None, info.file_size
                continue
            if info.flag_bits & 1:
                report('Запись защищена паролем')
                yield index, name, None, info.file_size
                continue
            with archive.open(info) as reader:
                yield index, name, reader, info.file_size


def archive_library():
    if os.name == 'nt':
        name = os.environ.get('BONIT_LIBARCHIVE')
        if not name:
            native = Path(__file__).with_name('native')
            name = next((str(path) for path in (native / 'archive.dll', native / 'libarchive.dll')
                         if path.is_file()), None)
        if not name or not os.path.isabs(name):
            raise ArchiveError('Для RAR/7z на Windows нужен абсолютный путь к libarchive DLL в BONIT_LIBARCHIVE')
    else:
        name = ctypes.util.find_library('archive')
    if not name:
        raise ArchiveError('Для RAR/7z нужна системная libarchive')
    try:
        lib = C.CDLL(name)
    except OSError as exc:
        raise ArchiveError('Не удалось загрузить libarchive для RAR/7z') from exc
    p, i, s = C.c_void_p, C.c_int, C.c_char_p
    signatures = {
        'archive_read_new': (p,),
        'archive_error_string': (s, p),
        'archive_read_support_filter_none': (i, p),
        'archive_read_support_format_rar': (i, p),
        'archive_read_support_format_rar5': (i, p),
        'archive_read_support_format_7zip': (i, p),
        'archive_read_next_header': (i, p, C.POINTER(p)),
        'archive_read_data': (C.c_ssize_t, p, p, C.c_size_t),
        'archive_read_free': (i, p),
        'archive_entry_pathname_utf8': (s, p),
        'archive_entry_pathname': (s, p),
        'archive_entry_filetype': (C.c_uint, p),
        'archive_entry_hardlink': (s, p),
        'archive_entry_size': (C.c_int64, p),
    }
    signatures['archive_read_open_filename_w' if os.name == 'nt' else 'archive_read_open_filename'] = (
        i, p, C.c_wchar_p if os.name == 'nt' else s, C.c_size_t
    )
    for function, (result, *arguments) in signatures.items():
        method = getattr(lib, function)
        method.argtypes, method.restype = arguments, result
    return lib


def native_entries(path, report):
    lib = archive_library()
    handle = lib.archive_read_new()
    if not handle:
        raise ArchiveError('Не удалось открыть обработчик архива')

    def check(code):
        if code < 0:
            reason = lib.archive_error_string(handle)
            raise ArchiveError((reason or b'Archive read error').decode('utf-8', 'replace'))

    class Reader:
        def read(self, size):
            output = C.create_string_buffer(size)
            count = lib.archive_read_data(handle, output, size)
            check(count)
            return output.raw[:count]

    try:
        check(lib.archive_read_support_filter_none(handle))
        for format_name in ('rar', 'rar5') if path.suffix.casefold() == '.rar' else ('7zip',):
            check(getattr(lib, f'archive_read_support_format_{format_name}')(handle))
        if os.name == 'nt':
            check(lib.archive_read_open_filename_w(handle, str(path), 65536))
        else:
            check(lib.archive_read_open_filename(handle, os.fsencode(path), 65536))
        index = 0
        while True:
            entry = C.c_void_p()
            status = lib.archive_read_next_header(handle, C.byref(entry))
            if status == 1:
                break
            check(status)
            name = lib.archive_entry_pathname_utf8(entry) or lib.archive_entry_pathname(entry)
            if not name:
                raise ArchiveError('Не удалось декодировать имя записи архива')
            filename = display_name(legacy_name(name, windows_hint=True))
            mode = lib.archive_entry_filetype(entry)
            regular = mode == stat.S_IFREG and lib.archive_entry_hardlink(entry) is None
            if not regular and mode != stat.S_IFDIR:
                report('Ссылка или специальный элемент архива пропущены')
            yield index, filename, Reader() if regular else None, lib.archive_entry_size(entry)
            index += 1
    finally:
        lib.archive_read_free(handle)


@contextmanager
def archive_entries(path, report, *, file_format=None):
    extension = file_format or path.suffix.casefold()
    iterator = (zip_entries if extension == '.zip' else native_entries)(path, report)
    try:
        yield iterator
    finally:
        iterator.close()
