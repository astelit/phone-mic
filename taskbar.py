"""One taskbar button for the program.

The shortcut starts pythonw.exe, but the panel is a window of Edge. Windows
groups taskbar buttons by "application ID", and by default takes it from the
program a window belongs to: so a pinned shortcut and the open panel were two
buttons. Giving the shortcut and the window the same explicit ID makes them
one, and the relaunch values make "pin to taskbar" on the open window pin
this program, not Edge.
"""
import ctypes
import uuid

APP_ID = "PhoneMic.Panel"

_PVOID = ctypes.c_void_p
_FMTID = "{9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}"      # System.AppUserModel.*
_ID, _RELAUNCH_COMMAND, _RELAUNCH_ICON, _RELAUNCH_NAME = 5, 2, 3, 4
_VT_LPWSTR = 31


class _GUID(ctypes.Structure):
    _fields_ = [("data", ctypes.c_ubyte * 16)]


def _guid(text):
    return _GUID((ctypes.c_ubyte * 16)(*uuid.UUID(text).bytes_le))


class _KEY(ctypes.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", ctypes.c_ulong)]


class _VALUE(ctypes.Structure):             # PROPVARIANT holding a string
    _fields_ = [("vt", ctypes.c_ushort), ("reserved", ctypes.c_ushort * 3),
                ("text", ctypes.c_wchar_p), ("pad", _PVOID)]


_IID_IPropertyStore = _guid("{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}")
_IID_IPersistFile = _guid("{0000010B-0000-0000-C000-000000000046}")
_CLSID_ShellLink = _guid("{00021401-0000-0000-C000-000000000046}")


def _method(this, index, *types):
    table = ctypes.cast(this, ctypes.POINTER(ctypes.POINTER(_PVOID))).contents
    return ctypes.WINFUNCTYPE(ctypes.HRESULT, _PVOID, *types)(table[index])


def _release(this):
    table = ctypes.cast(this, ctypes.POINTER(ctypes.POINTER(_PVOID))).contents
    ctypes.WINFUNCTYPE(ctypes.c_ulong, _PVOID)(table[2])(this)


def _set(store, pid, text):
    key = _KEY(_guid(_FMTID), pid)
    value = _VALUE(_VT_LPWSTR, (ctypes.c_ushort * 3)(), text, None)
    # IPropertyStore::SetValue; the store copies the string
    _method(store, 6, ctypes.POINTER(_KEY), ctypes.POINTER(_VALUE))(
        store, ctypes.byref(key), ctypes.byref(value))


def _get(store, pid):
    key = _KEY(_guid(_FMTID), pid)
    value = _VALUE()
    # IPropertyStore::GetValue
    _method(store, 5, ctypes.POINTER(_KEY), ctypes.POINTER(_VALUE))(
        store, ctypes.byref(key), ctypes.byref(value))
    text = value.text if value.vt == _VT_LPWSTR else None
    ctypes.windll.ole32.PropVariantClear(ctypes.byref(value))
    return text


def _window_store(hwnd):
    shell32 = ctypes.windll.shell32
    ctypes.windll.ole32.CoInitialize(None)
    shell32.SHGetPropertyStoreForWindow.argtypes = [_PVOID, ctypes.POINTER(_GUID),
                                                    ctypes.POINTER(_PVOID)]
    shell32.SHGetPropertyStoreForWindow.restype = ctypes.HRESULT
    store = _PVOID()
    shell32.SHGetPropertyStoreForWindow(hwnd, ctypes.byref(_IID_IPropertyStore),
                                        ctypes.byref(store))
    return store


def window_values(hwnd):
    """What a window says about itself to the taskbar: ID, command, icon, name."""
    store = _window_store(hwnd)
    try:
        return [_get(store, pid) for pid in (_ID, _RELAUNCH_COMMAND, _RELAUNCH_ICON,
                                             _RELAUNCH_NAME)]
    finally:
        _release(store)


def mark_window(hwnd, command, icon, name):
    """Puts the program's ID on a window (it may belong to another program)
    and says what to start and show when that window is pinned."""
    shell32 = ctypes.windll.shell32
    ctypes.windll.ole32.CoInitialize(None)
    shell32.SHGetPropertyStoreForWindow.argtypes = [_PVOID, ctypes.POINTER(_GUID),
                                                    ctypes.POINTER(_PVOID)]
    shell32.SHGetPropertyStoreForWindow.restype = ctypes.HRESULT
    store = _PVOID()
    shell32.SHGetPropertyStoreForWindow(hwnd, ctypes.byref(_IID_IPropertyStore),
                                        ctypes.byref(store))
    try:
        _set(store, _ID, APP_ID)
        _set(store, _RELAUNCH_COMMAND, command)
        _set(store, _RELAUNCH_NAME, name)
        _set(store, _RELAUNCH_ICON, icon)
    finally:
        _release(store)


def mark_shortcut(path):
    """Writes the program's ID into an existing .lnk file."""
    ole32 = ctypes.windll.ole32
    ole32.CoInitialize(None)
    ole32.CoCreateInstance.argtypes = [ctypes.POINTER(_GUID), _PVOID, ctypes.c_ulong,
                                       ctypes.POINTER(_GUID), ctypes.POINTER(_PVOID)]
    ole32.CoCreateInstance.restype = ctypes.HRESULT
    file, store = _PVOID(), _PVOID()
    # CLSCTX_INPROC_SERVER
    ole32.CoCreateInstance(ctypes.byref(_CLSID_ShellLink), None, 1,
                           ctypes.byref(_IID_IPersistFile), ctypes.byref(file))
    try:
        # IPersistFile::Load, STGM_READWRITE
        _method(file, 5, ctypes.c_wchar_p, ctypes.c_ulong)(file, path, 2)
        _method(file, 0, ctypes.POINTER(_GUID), ctypes.POINTER(_PVOID))(
            file, ctypes.byref(_IID_IPropertyStore), ctypes.byref(store))
        try:
            _set(store, _ID, APP_ID)
            _method(store, 7)(store)                                    # Commit
        finally:
            _release(store)
        _method(file, 6, ctypes.c_wchar_p, ctypes.c_int)(file, path, True)   # Save
    finally:
        _release(file)
