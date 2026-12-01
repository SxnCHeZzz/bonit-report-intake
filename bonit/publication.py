import ctypes
import errno
import os
import sys


def publish_exclusive(temporary, final):
    """Publishes in the same directory without replacing an existing entry."""
    if os.name == 'nt':
        os.rename(temporary, final)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    arg = ctypes.c_char_p
    if sys.platform == 'darwin' and hasattr(libc, 'renamex_np'):
        rename = libc.renamex_np
        rename.argtypes = [arg, arg, ctypes.c_uint]
        rename.restype = ctypes.c_int
        result = rename(os.fsencode(temporary), os.fsencode(final), 0x00000004)  # RENAME_EXCL
    elif sys.platform.startswith('linux') and hasattr(libc, 'renameat2'):
        rename = libc.renameat2
        rename.argtypes = [ctypes.c_int, arg, ctypes.c_int, arg, ctypes.c_uint]
        rename.restype = ctypes.c_int
        result = rename(-100, os.fsencode(temporary), -100, os.fsencode(final), 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        os.link(temporary, final)
        return
    if result == 0:
        return
    code = ctypes.get_errno()
    if code in {errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}:
        os.link(temporary, final)
        return
    raise OSError(code, os.strerror(code), str(final))
