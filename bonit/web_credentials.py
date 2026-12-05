"""Store the mail account password in the server operator's OS vault."""

import ctypes as ct
import sys


UNAVAILABLE = 'Системное хранилище паролей недоступно'


def mail_password(identity, profile, *, value=None, remove=False):
    service = f"Bonit Web/{identity}/{profile['host']}:{profile['port']}"
    login = profile['login']
    if not login:
        return None
    if sys.platform == 'darwin':
        return mac_password(service, login, value, remove)
    if sys.platform == 'win32':
        return windows_password(service + '/' + login, value, remove)
    from .settings import system_keyring

    vault = system_keyring()
    try:
        if remove:
            if vault.get_password(service, login) is not None:
                vault.delete_password(service, login)
            return None
        if value is not None:
            vault.set_password(service, login, value)
            return value
        return vault.get_password(service, login)
    except Exception as error:
        raise RuntimeError(UNAVAILABLE) from error


def mac_password(service, login, value, remove):
    api = ct.CDLL('/System/Library/Frameworks/Security.framework/Security')
    foundation = ct.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
    pointer, length, string = ct.c_void_p, ct.c_uint32, ct.c_char_p
    find = api.SecKeychainFindGenericPassword
    find.argtypes = [pointer, length, string, length, string, ct.POINTER(length), ct.POINTER(pointer), ct.POINTER(pointer)]
    find.restype = ct.c_int32
    append = api.SecKeychainAddGenericPassword
    append.argtypes = [pointer, length, string, length, string, length, string, pointer]
    append.restype = ct.c_int32
    modify = api.SecKeychainItemModifyAttributesAndData
    modify.argtypes = [pointer, pointer, length, string]
    modify.restype = ct.c_int32
    delete = api.SecKeychainItemDelete
    delete.argtypes = [pointer]
    delete.restype = ct.c_int32
    api.SecKeychainItemFreeContent.argtypes = [pointer, pointer]
    foundation.CFRelease.argtypes = [pointer]
    foundation.CFRelease.restype = None
    service, login = service.encode(), login.encode()
    password, item, size = pointer(), pointer(), length()
    reading = value is None and not remove
    status = find(None, len(service), service, len(login), login, ct.byref(size) if reading else None,
                  ct.byref(password) if reading else None, ct.byref(item))
    try:
        if status == -25300:
            if value is None:
                return None
            encoded = value.encode()
            status = append(None, len(service), service, len(login), login, len(encoded), encoded, None)
        elif status == 0:
            if remove:
                status = delete(item)
            elif value is not None:
                encoded = value.encode()
                status = modify(item, None, len(encoded), encoded)
            else:
                return ct.string_at(password, size.value).decode()
        if status:
            raise RuntimeError(UNAVAILABLE)
        return value
    finally:
        if password:
            api.SecKeychainItemFreeContent(None, password)
        if item:
            foundation.CFRelease(item)


def windows_password(target, value, remove):
    from ctypes import wintypes as w

    class Credential(ct.Structure):
        _fields_ = [('flags', w.DWORD), ('kind', w.DWORD), ('target', w.LPWSTR), ('comment', w.LPWSTR),
                    ('written', w.FILETIME), ('size', w.DWORD), ('blob', ct.POINTER(ct.c_ubyte)),
                    ('persist', w.DWORD), ('attributes_count', w.DWORD), ('attributes', ct.c_void_p),
                    ('alias', w.LPWSTR), ('user', w.LPWSTR)]

    api = ct.WinDLL('Advapi32.dll', use_last_error=True)
    record = ct.POINTER(Credential)()
    api.CredReadW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ct.POINTER(ct.POINTER(Credential))]
    api.CredDeleteW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD]
    api.CredWriteW.argtypes = [ct.POINTER(Credential), w.DWORD]
    api.CredFree.argtypes = [ct.c_void_p]
    api.CredFree.restype = None
    if remove:
        if api.CredDeleteW(target, 1, 0) or ct.get_last_error() == 1168:
            return None
    elif value is not None:
        encoded = value.encode()
        buffer = (ct.c_ubyte * len(encoded)).from_buffer_copy(encoded)
        item = Credential(kind=1, target=target, size=len(encoded), blob=buffer, persist=2, user='Bonit Web')
        if api.CredWriteW(ct.byref(item), 0):
            return value
    elif api.CredReadW(target, 1, 0, ct.byref(record)):
        try:
            return ct.string_at(record.contents.blob, record.contents.size).decode()
        finally:
            api.CredFree(record)
    elif ct.get_last_error() == 1168:
        return None
    raise RuntimeError(UNAVAILABLE)
