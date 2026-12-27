import sys

from bonit.launch import main


def write_runtime_report(destination):
    import ctypes
    import json
    import platform
    import sqlite3
    import ssl
    import struct
    from importlib.metadata import version
    from pathlib import Path
    from xml.parsers import expat
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from bonit import __version__, ocr
    from bonit.archives import archive_library

    archive = archive_library()
    def archive_version(symbol):
        lookup = getattr(archive, symbol)
        lookup.argtypes = []
        lookup.restype = ctypes.c_char_p
        value = lookup()
        return value.decode('ascii') if value else None

    with sqlite3.connect(':memory:') as db:
        sqlite_source_id = db.execute('SELECT sqlite_source_id()').fetchone()[0]
    tls = ssl.create_default_context()
    probe = b'Bonit runtime probe'
    signer = Ed25519PrivateKey.generate()
    signer.public_key().verify(signer.sign(probe), probe)

    # Exercise the installed renderer and Russian model with no tools on PATH.
    import io
    from PIL import Image, ImageDraw, ImageFont
    import os
    image = Image.new('RGB', (1100, 360), 'white')
    font = ImageFont.truetype(str(Path(os.environ['SystemRoot'])/'Fonts'/'arial.ttf'), 50)
    ImageDraw.Draw(image).multiline_text((40,60), 'Карточка племенного хозяйства\nВологодская область', font=font, fill='black')
    data = io.BytesIO()
    image.save(data, format='PDF', resolution=160)
    scan = ocr.scan(data.getvalue(), '.pdf', ocr.engine())
    report = {
        'russian_ocr': scan.get('kind') == 'Карточка хозяйства',
        'bonit': __version__,
        'python': platform.python_version(),
        'implementation': platform.python_implementation(),
        'architecture': platform.machine(),
        'pointer_bits': struct.calcsize('P') * 8,
        'sqlite': sqlite3.sqlite_version,
        'sqlite_source_id': sqlite_source_id,
        'expat': expat.EXPAT_VERSION,
        'openssl': ssl.OPENSSL_VERSION,
        'tls_checks_certificates': tls.verify_mode == ssl.CERT_REQUIRED and tls.check_hostname,
        'libarchive': archive_version('archive_version_string'),
        'libarchive_codecs': {
            'zlib': archive_version('archive_zlib_version'),
            'xz': archive_version('archive_liblzma_version'),
            'bzip2': archive_version('archive_bzlib_version'),
            'lz4': archive_version('archive_liblz4_version'),
            'zstd': archive_version('archive_libzstd_version'),
        },
        'pypdf': version('pypdf'),
        'xlrd': version('xlrd'),
        'cryptography': version('cryptography'),
        'ed25519': True,
        'packaging': version('packaging'),
    }
    Path(destination).write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--runtime-report':
        write_runtime_report(sys.argv[2])
    else:
        main()
