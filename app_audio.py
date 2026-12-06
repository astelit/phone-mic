"""The sound of one chosen program, sent to the phone's headphones.

Windows 10 2004+ can capture what a single program plays ("process
loopback"), without any extra driver. While the phone has headphones on, the
chosen program is captured and its volume on the PC speakers is turned down
to DUCK_VOLUME, so it is heard only in the headphones.

Turning a program down also turns down its capture: Windows applies the
program's volume before the capture point. The capture is in 32-bit float,
so the quiet signal keeps its full precision and DUCK_GAIN brings it back
to its original level. Windows' volume curve is fixed: measured with a
steady tone, volume 1 / 0.1 / 0.01 / 0.001 / 0.0001 gives -22.2 / -41.7 /
-57.2 / -76.8 / -96.8 dBFS, so 0.001 is exactly 54.6 dB down. (An automatic
gain control was tried and dropped: it pumped noise up in pauses.)
A program that plays mono into one channel only is mirrored to both ears.

Windows remembers a program's volume between runs. If this program is killed
while a program is turned down, restore_leftovers() fixes it at next start.
"""
import ctypes
import logging
import os
import threading
import time
from ctypes import wintypes

import numpy as np

from audio_engine import (GUID, PVOID, PROPVARIANT, WAVEFORMATEX, IID_IAudioCaptureClient,
                          IID_IAudioClient, _call, _com_init, _guid, _release, find_devices)

log = logging.getLogger("phone-mic")

RATE = 48000
CHUNK = RATE // 50                 # 20 ms per frame sent to the phone
DUCK_VOLUME = 0.001
DUCK_GAIN = 10.0 ** (54.6 / 20.0)


class Leveler:
    """Restores the turned-down capture with the fixed DUCK_GAIN. Only a
    block that would go past full scale (a session not turned down yet) is
    lowered, just enough; the gain then glides back."""

    SILENCE = 10.0 ** (-110 / 20.0)

    def __init__(self):
        self.gain = DUCK_GAIN
        self._loud = np.zeros(2)       # per-channel envelope, for the one-ear check

    def process(self, block):
        """block: float32 (n, 2) as captured. Returns int16 (n, 2)."""
        # A broken sample (inf) would drop the gain to 0 for good: silence.
        block = np.nan_to_num(block, nan=0.0, posinf=0.0, neginf=0.0)
        peak = float(np.abs(block).max())
        target = min(DUCK_GAIN, 0.97 / peak) if peak > 0 else DUCK_GAIN
        if target > self.gain:
            target = min(target, self.gain * 1.12)   # back up gently: ~1 dB per block
        # Glide from the last gain to the new one across the block: no clicks.
        ramp = np.linspace(self.gain, target, len(block), dtype=np.float32)[:, None]
        self.gain = target
        out = block * ramp

        # Mono in one channel only (a voice app): play it in both ears.
        power = np.mean(block.astype(np.float64) ** 2, axis=0)
        self._loud = np.maximum(power, self._loud * 0.9)
        if self._loud.max() > self.SILENCE ** 2:
            quiet = int(np.argmin(self._loud))
            if self._loud[quiet] < self._loud[1 - quiet] * 1e-4:
                out[:, quiet] = out[:, 1 - quiet]
        return np.clip(out * 32767.0, -32768, 32767).astype("<i2")

IID_IActivateHandler = _guid("{41D949AB-9862-444A-80F6-C261334DA5EB}")
IID_IAgileObject = _guid("{94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90}")
IID_IUnknown = _guid("{00000000-0000-0000-C000-000000000046}")
IID_IAudioSessionManager2 = _guid("{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}")
IID_IAudioSessionControl2 = _guid("{BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D}")
IID_ISimpleAudioVolume = _guid("{87CE5498-68D6-44E5-9215-6DA47EF883D8}")

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CreateEventW.restype = wintypes.HANDLE


# ------------------------------------------------------------------ processes

class _ProcessEntry(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                ("ppid", wintypes.DWORD), ("priority", ctypes.c_long), ("flags", wintypes.DWORD),
                ("exe", ctypes.c_wchar * 260)]


def _processes():
    """pid -> (parent pid, exe file name in lower case)."""
    snap = kernel32.CreateToolhelp32Snapshot(2, 0)     # TH32CS_SNAPPROCESS
    found = {}
    try:
        entry = _ProcessEntry()
        entry.size = ctypes.sizeof(entry)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            found[entry.pid] = (entry.ppid, entry.exe.lower())
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)
    return found


def _root(pid, procs):
    """The topmost ancestor with the same exe: the browser's main process for
    the tab or audio-service process that actually plays."""
    exe = procs.get(pid, (0, ""))[1]
    seen = {pid}
    while True:
        parent = procs.get(pid, (0, ""))[0]
        if parent in seen or procs.get(parent, (0, ""))[1] != exe:
            return pid
        seen.add(parent)
        pid = parent


def _tree(root, procs):
    tree = {root}
    grew = True
    while grew:
        grew = False
        for pid, (parent, _) in procs.items():
            if parent in tree and pid not in tree:
                tree.add(pid)
                grew = True
    return tree


def _describe(pid):
    """The program's own name from its file ("Google Chrome"), if it has one."""
    handle = kernel32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        path = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(path))
        if not kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
            return ""
    finally:
        kernel32.CloseHandle(handle)
    try:
        version = ctypes.WinDLL("version")
        length = version.GetFileVersionInfoSizeW(path.value, None)
        if not length:
            return ""
        data = ctypes.create_string_buffer(length)
        if not version.GetFileVersionInfoW(path.value, 0, length, data):
            return ""
        pointer, count = ctypes.c_void_p(), wintypes.UINT()
        if not version.VerQueryValueW(data, "\\VarFileInfo\\Translation",
                                      ctypes.byref(pointer), ctypes.byref(count)) or count.value < 4:
            return ""
        lang = ctypes.cast(pointer, ctypes.POINTER(ctypes.c_ushort))
        key = "\\StringFileInfo\\%04x%04x\\FileDescription" % (lang[0], lang[1])
        if version.VerQueryValueW(data, key, ctypes.byref(pointer), ctypes.byref(count)) and count.value:
            return ctypes.wstring_at(pointer.value, count.value).rstrip("\0").strip()
    except OSError:
        pass
    return ""


# ------------------------------------------------------------------- sessions

def _sessions():
    """[(pid, state, ISimpleAudioVolume)] of the default playback device's
    sessions, system sounds left out. The caller releases the volumes."""
    cable, default, _ = find_devices()
    _release(cable)
    if not default:
        return []
    found = []
    manager = enumerator = ctypes.c_void_p()
    try:
        manager = ctypes.c_void_p()
        _call(default, 3, [ctypes.POINTER(GUID), ctypes.c_ulong, ctypes.c_void_p, PVOID],
              ctypes.byref(IID_IAudioSessionManager2), 23, None, ctypes.byref(manager))
        enumerator = ctypes.c_void_p()
        _call(manager, 5, [PVOID], ctypes.byref(enumerator))
        count = ctypes.c_int()
        _call(enumerator, 3, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(count))
        for i in range(count.value):
            control = ctypes.c_void_p()
            control2 = ctypes.c_void_p()
            try:
                _call(enumerator, 4, [ctypes.c_int, PVOID], i, ctypes.byref(control))
                _call(control, 0, [ctypes.POINTER(GUID), PVOID],
                      ctypes.byref(IID_IAudioSessionControl2), ctypes.byref(control2))
                if _call(control2, 15, []) == 0:            # IsSystemSoundsSession: S_OK
                    continue
                state, pid = ctypes.c_int(), wintypes.DWORD()
                _call(control, 3, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(state))
                _call(control2, 14, [ctypes.POINTER(wintypes.DWORD)], ctypes.byref(pid))
                if state.value == 2 or not pid.value:       # expired
                    continue
                volume = ctypes.c_void_p()
                _call(control, 0, [ctypes.POINTER(GUID), PVOID],
                      ctypes.byref(IID_ISimpleAudioVolume), ctypes.byref(volume))
                found.append((pid.value, state.value, volume))
            except OSError:
                pass
            finally:
                _release(control2)
                _release(control)
    except OSError as exc:
        log.warning("cannot list audio sessions: %s", exc)
    finally:
        _release(enumerator)
        _release(manager)
        _release(default)
    return found


def _get_volume(volume):
    value = ctypes.c_float()
    _call(volume, 4, [ctypes.POINTER(ctypes.c_float)], ctypes.byref(value))
    return value.value


def _set_volume(volume, value):
    _call(volume, 3, [ctypes.c_float, ctypes.c_void_p], value, None)


IID_IAudioEndpointVolume = _guid("{5CDF2C82-841E-4546-9722-0CF74078229A}")


def mute_app(exe, mute):
    """Mutes or unmutes every sound session of a program. Windows applies it
    before the capture point, so the phone goes silent with the speakers.
    Returns how many sessions were set."""
    _com_init()
    procs = _processes()
    count = 0
    for pid, _, volume in _sessions():
        try:
            if pid in procs and procs[_root(pid, procs)][1] == exe:
                _call(volume, 5, [ctypes.c_int, ctypes.c_void_p], int(mute), None)   # SetMute
                count += 1
        except OSError:
            pass
        finally:
            _release(volume)
    return count


def mute_speakers(mute):
    """Mutes or unmutes the default playback device: all of the PC's sound."""
    _com_init()
    cable, default, _ = find_devices()
    _release(cable)
    if not default:
        return False
    endpoint = ctypes.c_void_p()
    try:
        _call(default, 3, [ctypes.POINTER(GUID), ctypes.c_ulong, ctypes.c_void_p, PVOID],
              ctypes.byref(IID_IAudioEndpointVolume), 23, None, ctypes.byref(endpoint))
        _call(endpoint, 14, [ctypes.c_int, ctypes.c_void_p], int(mute), None)        # SetMute
        return True
    except OSError as exc:
        log.warning("cannot %s the speakers: %s", "mute" if mute else "unmute", exc)
        return False
    finally:
        _release(endpoint)
        _release(default)


def list_apps():
    """Programs that have a sound session on the speakers, playing first:
    [{"exe": "chrome.exe", "name": "Google Chrome", "playing": True}]."""
    _com_init()
    procs = _processes()
    own = _root(os.getpid(), procs)
    apps = {}
    for pid, state, volume in _sessions():
        _release(volume)
        if pid not in procs:
            continue
        root = _root(pid, procs)
        exe = procs[root][1]
        if root == own or not exe:
            continue
        app = apps.setdefault(exe, {"exe": exe, "name": "", "playing": False, "pid": root})
        app["playing"] = app["playing"] or state == 1
    for app in apps.values():
        app["name"] = _describe(app.pop("pid")) or app["exe"].removesuffix(".exe")
    return sorted(apps.values(), key=lambda a: (not a["playing"], a["name"].lower()))


def restore_leftovers():
    """Turns back up any program this one left turned down (after a crash)."""
    _com_init()
    for _, _, volume in _sessions():
        try:
            if abs(_get_volume(volume) - DUCK_VOLUME) < DUCK_VOLUME * 0.2:
                _set_volume(volume, 1.0)
                log.info("restored the volume of a program left turned down")
        except OSError:
            pass
        finally:
            _release(volume)


# -------------------------------------------------------------------- capture

class _ActivationParams(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("pid", wintypes.DWORD), ("mode", ctypes.c_int)]


class _CompletionHandler:
    """The COM callback ActivateAudioInterfaceAsync needs: a static object
    implementing IActivateAudioInterfaceCompletionHandler and IAgileObject."""

    _QI = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, ctypes.POINTER(GUID), PVOID)
    _REF = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
    _DONE = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, ctypes.c_void_p)

    def __init__(self):
        self.done = threading.Event()
        known = [bytes(i) for i in (IID_IUnknown, IID_IActivateHandler, IID_IAgileObject)]

        def query(this, iid, out):
            if bytes(iid.contents) in known:
                out[0] = this
                return 0
            out[0] = None
            return -2147467262                  # E_NOINTERFACE

        def completed(this, operation):
            self.done.set()
            return 0

        self._functions = [self._QI(query), self._REF(lambda this: 1),
                           self._REF(lambda this: 1), self._DONE(completed)]
        self._vtable = (ctypes.c_void_p * 4)(*[ctypes.cast(f, ctypes.c_void_p)
                                               for f in self._functions])
        self._object = ctypes.pointer(ctypes.pointer(self._vtable))
        self.pointer = ctypes.cast(self._object, ctypes.c_void_p)


def _process_client(pid):
    """An IAudioClient that captures process `pid` and its children."""
    params = _ActivationParams(1, pid, 0)    # PROCESS_LOOPBACK, include the process tree
    blob = PROPVARIANT()
    blob.vt = 65                             # VT_BLOB: size, then pointer
    blob.ptr = ctypes.sizeof(params)
    blob.pad = ctypes.cast(ctypes.pointer(params), ctypes.c_void_p)
    handler = _CompletionHandler()
    operation = ctypes.c_void_p()
    ctypes.OleDLL("mmdevapi").ActivateAudioInterfaceAsync(
        ctypes.c_wchar_p("VAD\\Process_Loopback"), ctypes.byref(IID_IAudioClient),
        ctypes.byref(blob), handler.pointer, ctypes.byref(operation))
    try:
        if not handler.done.wait(5):
            raise OSError("process capture did not start")
        result, client = ctypes.c_long(), ctypes.c_void_p()
        _call(operation, 3, [ctypes.POINTER(ctypes.c_long), PVOID],
              ctypes.byref(result), ctypes.byref(client))
        if result.value:
            raise OSError(f"process capture refused: {result.value & 0xFFFFFFFF:#x}")
        return client
    finally:
        _release(operation)


class AppCapture:
    """Captures program `exe`, turns it down on the speakers and hands
    20 ms blocks of 16-bit stereo PCM to on_audio(bytes)."""

    def __init__(self, exe, on_audio, on_active=lambda active: None, duck=True):
        """duck=False: only listen to the program (it stays on the speakers);
        on_audio then gets the raw float32 (n, 2) blocks."""
        self.exe = exe.lower()
        self.duck = duck
        self.on_audio = on_audio
        self.on_active = on_active    # True while the program is found and captured
        self._running = True
        self._ducked = {}             # pid -> [(ISimpleAudioVolume, original volume)]
        self._thread = threading.Thread(target=self._run, name="app-capture", daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False
        self._thread.join(5)

    def _run(self):
        _com_init()
        try:
            while self._running:
                procs = _processes()
                # A program that is playing right now first; a session can
                # also belong to a window that only played earlier.
                roots = [_root(pid, procs) for pid, _ in
                         sorted(self._scan(procs), key=lambda found: found[1] != 1)]
                if not roots:
                    self._sleep(1.0)
                    continue
                try:
                    self._capture(roots[0])
                except OSError as exc:
                    log.warning("capturing %s failed: %s", self.exe, exc)
                    self._sleep(2.0)
                self.on_active(False)
        finally:
            self._restore()
            self.on_active(False)

    def _scan(self, procs):
        """(pid, state) of the chosen program's sound sessions; state 1 = playing."""
        found = []
        for pid, state, volume in _sessions():
            _release(volume)
            if pid in procs and procs[_root(pid, procs)][1] == self.exe:
                found.append((pid, state))
        return found

    def _duck(self, root):
        """Turns down every session of the program's process tree, including
        sessions that appear later (a new tab, a new call).
        Returns (program still running, a session was turned down just now)."""
        procs = _processes()
        tree = _tree(root, procs)
        turned = False
        for pid, _, volume in _sessions():
            if pid in tree:
                try:
                    current = _get_volume(volume)
                    if abs(current - DUCK_VOLUME) > DUCK_VOLUME * 0.2:
                        self._ducked.setdefault(pid, []).append((volume, current))
                        _set_volume(volume, DUCK_VOLUME)
                        volume = None        # kept for restoring
                        turned = True
                except OSError:
                    pass
            _release(volume)
        return root in procs, turned

    def _restore(self):
        for entries in self._ducked.values():
            for volume, original in entries:
                try:
                    _set_volume(volume, original)
                except OSError:
                    pass
                _release(volume)
        self._ducked.clear()

    def _capture(self, root):
        client = _process_client(root)
        service = ctypes.c_void_p()
        event = kernel32.CreateEventW(None, False, False, None)
        try:
            fmt = WAVEFORMATEX(3, 2, RATE, RATE * 8, 8, 32, 0)    # float32 stereo
            # LOOPBACK | EVENTCALLBACK | AUTOCONVERTPCM | SRC_DEFAULT_QUALITY
            _call(client, 3, [ctypes.c_int, ctypes.c_ulong, ctypes.c_longlong, ctypes.c_longlong,
                              ctypes.POINTER(WAVEFORMATEX), ctypes.c_void_p],
                  0, 0x00020000 | 0x00040000 | 0x80000000 | 0x08000000,
                  200 * 10000, 0, ctypes.byref(fmt), None)
            _call(client, 13, [wintypes.HANDLE], event)
            _call(client, 14, [ctypes.POINTER(GUID), PVOID],
                  ctypes.byref(IID_IAudioCaptureClient), ctypes.byref(service))
            _call(client, 10, [])
            log.info("%s %s (pid %d)", "sending to the phone:" if self.duck
                     else "pause follows:", self.exe, root)
            self.on_active(True)
            pending = np.zeros((0, 2), np.float32)
            leveler = Leveler()
            next_check = 0.0
            next_root_check = time.monotonic() + 1.0
            last_sound = time.monotonic()
            hold_until = 0.0
            while self._running:
                now = time.monotonic()
                if now >= next_root_check:
                    # A program with many processes (a browser, Electron) can
                    # play from another top process than the one picked: then
                    # ours stays silent while the sound goes elsewhere.
                    next_root_check = now + 1.0
                    if now - last_sound > 1.0:
                        procs = _processes()
                        playing = {_root(pid, procs) for pid, state in self._scan(procs)
                                   if state == 1}
                        if playing and root not in playing:
                            log.info("%s plays from another process: following it", self.exe)
                            return
                if now >= next_check:
                    next_check = now + (0.2 if self.duck else 1.0)
                    alive, turned = self._duck(root) if self.duck else (root in _processes(), False)
                    if not alive:
                        log.info("%s closed", self.exe)
                        return
                    if turned:
                        # Windows fades the volume down over a moment; what is
                        # captured meanwhile would be far too loud after DUCK_GAIN.
                        hold_until = now + 0.4
                kernel32.WaitForSingleObject(event, 100)
                parts = [pending]
                while True:
                    count = ctypes.c_uint32()
                    _call(service, 5, [ctypes.POINTER(ctypes.c_uint32)], ctypes.byref(count))
                    if not count.value:
                        break
                    buf, frames, flags = ctypes.c_void_p(), ctypes.c_uint32(), ctypes.c_ulong()
                    _call(service, 3, [PVOID, ctypes.POINTER(ctypes.c_uint32),
                                       ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
                                       ctypes.c_void_p],
                          ctypes.byref(buf), ctypes.byref(frames), ctypes.byref(flags), None, None)
                    n = frames.value
                    if flags.value & 0x2 or not buf.value:        # AUDCLNT_BUFFERFLAGS_SILENT
                        parts.append(np.zeros((n, 2), np.float32))
                    else:
                        parts.append(np.frombuffer(ctypes.string_at(buf, n * 8),
                                                   np.float32).reshape(n, 2).copy())
                    _call(service, 4, [ctypes.c_uint32], n)
                pending = np.concatenate(parts)
                while len(pending) >= CHUNK:
                    block, pending = pending[:CHUNK], pending[CHUNK:]
                    if np.abs(block).max() > 1e-7:
                        last_sound = time.monotonic()
                    if not self.duck:
                        self.on_audio(block)
                        continue
                    if time.monotonic() < hold_until:
                        continue
                    self.on_audio(leveler.process(block).tobytes())
        finally:
            try:
                _call(client, 11, [])
            except OSError:
                pass
            _release(service)
            _release(client)
            kernel32.CloseHandle(event)

    def _sleep(self, seconds):
        end = time.monotonic() + seconds
        while self._running and time.monotonic() < end:
            time.sleep(0.1)
