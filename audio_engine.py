"""Audio engine: phone microphone -> echo cancellation -> virtual cable.

    phone mic --(app or adb, raw PCM)--> [ aec.py processing ] --> CABLE Input
                                                ^
    PC speakers --(WASAPI loopback)-------------+   (reference: what the room hears)

The phone app (or, without it, the scrcpy server) streams raw 48 kHz PCM, so
nothing is ever played on the PC's own speakers or headphones. Whatever the
default playback device plays is captured as the echo reference, and the
echo canceller in aec.py removes it from the microphone signal. The result is
written to VB-CABLE's playback side and shows up in other programs as the
"CABLE Output" microphone.
"""
import collections
import ctypes
import hashlib
import hmac
import json
import logging
import math
import os
import re
import select
import queue
import random
import socket
import subprocess
import sys
import threading
import time
import traceback
from ctypes import wintypes

import numpy as np

from aec import AudioProcessor

log = logging.getLogger("phone-mic")

RATE = 48000
FRAME = RATE // 100            # 10 ms, the block size of all processing
PCM_PORT = 27183
NO_WINDOW = 0x08000000
CABLE_NAME = "cable input"     # playback side of VB-CABLE
REMOTE_JAR = "/data/local/tmp/phone-mic-server.jar"

# The Android app (see android/). It answers UDP probes on the local network
# and serves the microphone over TCP; through the USB cable the same TCP port
# is reached with "adb forward". Frames: type byte, 4-byte big-endian length,
# payload. 'H' hello, 'S' state, 'G' list of programs and 'P' playback (16-bit stereo PCM of the
# program chosen for the headphones, see app_audio.py) go to the phone; 'I'
# info, 'A' audio (16-bit mono PCM), 'C' command and 'O' outputs (are
# headphones connected) come back. See MicService.java.
APP_PACKAGE = "com.phonemic.app"
APP_UDP_PORT = 47800
APP_TCP_PORT = 47801
APP_FORWARD_PORT = 27185

# Pause mode: speaker peak (int16 scale, about 4% of full scale) that counts as
# "the speakers are playing", and how long the pause outlasts the sound.
GATE_LEVEL = 1300
GATE_HOLD = 0.6
# Sound sent to the phone's own speaker is heard there this much later
# (network, the phone's cushion and its audio buffer).
# A block sent to the phone leaves its speaker ~0.25 s later (140 ms cushion,
# 60 ms track, the output itself) and what the microphone hears then reaches
# our output ~0.2 s after that. 0.35 let go before the speaker had finished:
# the end of every phrase leaked, and a voice assistant interrupted itself.
PHONE_SPEAKER_DELAY = 0.6    # the round trip plus a short tail; no GATE_HOLD on top
PTT_TAIL = 0.25              # the mic stays open this long after the key is let go
THRESHOLD_HOLD = 0.4         # ...and this long after the voice falls under the threshold


def key_name(vk):
    """A readable name of a key or mouse button (Windows virtual-key code)."""
    mouse = {4: "Средняя кнопка мыши", 5: "Боковая кнопка мыши 1", 6: "Боковая кнопка мыши 2"}
    if vk in mouse:
        return mouse[vk]
    user32 = ctypes.windll.user32
    scan = user32.MapVirtualKeyW(vk, 0)
    extended = vk in (0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E,
                      0xA3, 0xA5, 0x6F, 0x90)
    text = ctypes.create_unicode_buffer(64)
    if scan and user32.GetKeyNameTextW((scan << 16) | (extended << 24), text, 64):
        return text.value
    return f"Клавиша {vk}"

# Timing. The echo canceller needs each speaker block *before* the microphone
# block that contains its echo, and the distance between the two must stay
# steady. Microphone audio arrives over USB in bursts, so the two streams are
# paired by sample count, never by arrival time: a block is processed only
# when both streams have it, and nothing is ever zero-filled or skipped to
# "catch up". Bursts then only add delay; they cannot shift the alignment.
#
# Measured on this setup the echo reaches the PC ~25 ms after the loopback
# copy. The microphone is held back MIC_DELAY and the reference is allowed to
# lead by LEAD_TARGET, so the canceller sees the echo about
#   25 ms + MIC_DELAY - LEAD_TARGET  =  45 ms  after its reference.
#
# The phone and the PC run on separate clocks. "Lead" is how much reference is
# left over once the microphone has caught up; its minimum over a window is
# immune to bursts. When it drifts, the reference is stretched or squeezed by
# one sample per block, which the canceller follows without losing its grip.
MIC_DELAY = 3                  # blocks (30 ms) the microphone is held back
LEAD_TARGET = 10.0             # ms of reference lead to hold
LEAD_BAND = 3.0                # ms of error tolerated before correcting
LEAD_RESYNC = 30.0             # ms of error corrected in one jump instead
LEAD_WINDOW = 2.0              # seconds over which the minimum lead is taken
LEAD_ACQUIRE = 0.4             # seconds per measurement while finding the pairing
SLEW_SLOW = 40                 # correct one sample every N blocks: ~50 ppm...
SLEW_FAST = 10                 # ...or ~200 ppm when the error exceeds 10 ms.
                               # Faster than that the canceller cannot follow.

# Output queue in the cable. Late microphone data arrives in a burst and piles
# up here; the pile is worked off by skipping quiet blocks, never speech.
# The cushion follows the link: it is sized to the longest recent gap between
# microphone packets, so a bursty link costs delay instead of holes in speech.
OUT_BUFFER_MS = 600
OUT_PREFILL_MIN = 5            # blocks of silence written after an underrun, at least...
OUT_PREFILL_MAX = 25           # ...and at most
OUT_SLACK = 3 * FRAME          # queue above cushion + this: quiet blocks are skipped
OUT_MAX = 45 * FRAME           # above this, any block is skipped
JITTER_DECAY = 0.9985          # per packet: the remembered gap halves in ~10 s
QUIET_POWER = 3000.0           # mean square of a block that counts as quiet (~-55 dBFS)

# Testing aid: adds random stalls of up to this many seconds to the microphone
# stream, to imitate a bursty USB link.
DEBUG_JITTER = 0.0


# ---------------------------------------------------------------- COM basics

class GUID(ctypes.Structure):
    _fields_ = [
        ("d1", ctypes.c_ulong),
        ("d2", ctypes.c_ushort),
        ("d3", ctypes.c_ushort),
        ("d4", ctypes.c_ubyte * 8),
    ]


class PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", GUID), ("pid", wintypes.DWORD)]


class PROPVARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", ctypes.c_ushort),
        ("r1", ctypes.c_ushort),
        ("r2", ctypes.c_ushort),
        ("r3", ctypes.c_ushort),
        ("ptr", ctypes.c_void_p),
        ("pad", ctypes.c_void_p),
    ]


class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", ctypes.c_ushort),
        ("nChannels", ctypes.c_ushort),
        ("nSamplesPerSec", ctypes.c_ulong),
        ("nAvgBytesPerSec", ctypes.c_ulong),
        ("nBlockAlign", ctypes.c_ushort),
        ("wBitsPerSample", ctypes.c_ushort),
        ("cbSize", ctypes.c_ushort),
    ]


PVOID = ctypes.POINTER(ctypes.c_void_p)

ole32 = ctypes.OleDLL("ole32")
ole32.CLSIDFromString.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(GUID)]
ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
ole32.CoCreateInstance.argtypes = [
    ctypes.POINTER(GUID), ctypes.c_void_p, ctypes.c_ulong,
    ctypes.POINTER(GUID), PVOID,
]
ole32.PropVariantClear.argtypes = [ctypes.POINTER(PROPVARIANT)]
_ole32_raw = ctypes.WinDLL("ole32")
_ole32_raw.CoTaskMemFree.argtypes = [ctypes.c_void_p]
_ole32_raw.CoTaskMemFree.restype = None


def _guid(text):
    g = GUID()
    ole32.CLSIDFromString(text, ctypes.byref(g))
    return g


CLSID_MMDeviceEnumerator = _guid("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
IID_IMMDeviceEnumerator = _guid("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
IID_IAudioClient = _guid("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
IID_IAudioRenderClient = _guid("{F294ACFC-3146-4483-A7BF-ADDCA7C260E2}")
IID_IAudioCaptureClient = _guid("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
PKEY_FriendlyName = PROPERTYKEY(_guid("{A45C254E-DF1C-4EFD-8020-67D146A850E0}"), 14)

STREAM_LOOPBACK = 0x00020000
# Let Windows convert between our fixed 48 kHz / 16 bit / stereo and the device.
STREAM_AUTOCONVERT = 0x80000000 | 0x08000000
BUFFER_SILENT = 0x2


def _call(ptr, index, argtypes, *args):
    """Call COM method number `index` of interface pointer `ptr`."""
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    proto = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *argtypes)
    return proto(vtbl[index])(ptr, *args)


def _release(ptr):
    if ptr:
        vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])(ptr)


def _com_init():
    try:
        ole32.CoInitializeEx(None, 0)
    except OSError:
        pass  # already initialised in another mode: still usable


def _enumerator():
    enumerator = ctypes.c_void_p()
    ole32.CoCreateInstance(
        ctypes.byref(CLSID_MMDeviceEnumerator), None, 23,
        ctypes.byref(IID_IMMDeviceEnumerator), ctypes.byref(enumerator),
    )
    return enumerator


def _device_info(device):
    """(id, friendly name) of an IMMDevice."""
    raw = ctypes.c_void_p()
    _call(device, 5, [PVOID], ctypes.byref(raw))
    dev_id = ctypes.wstring_at(raw.value)
    _ole32_raw.CoTaskMemFree(raw)

    name = ""
    store = ctypes.c_void_p()
    _call(device, 4, [ctypes.c_ulong, PVOID], 0, ctypes.byref(store))
    try:
        value = PROPVARIANT()
        _call(store, 5, [ctypes.POINTER(PROPERTYKEY), ctypes.POINTER(PROPVARIANT)],
              ctypes.byref(PKEY_FriendlyName), ctypes.byref(value))
        if value.vt == 31 and value.ptr:  # VT_LPWSTR
            name = ctypes.wstring_at(value.ptr)
        ole32.PropVariantClear(ctypes.byref(value))
    finally:
        _release(store)
    return dev_id, name


def find_devices():
    """Returns (cable, default): IMMDevice pointers the caller must release.

    cable   - the CABLE Input playback device, or None
    default - the default playback device, or None when it is the cable itself
              (then there is nothing to cancel) or there is no device
    Also returns the default device id so a change can be detected.
    """
    cable = default = None
    default_id = ""
    enumerator = _enumerator()
    devices = ctypes.c_void_p()
    try:
        _call(enumerator, 3, [ctypes.c_int, ctypes.c_ulong, PVOID], 0, 1, ctypes.byref(devices))
        count = ctypes.c_uint()
        _call(devices, 3, [ctypes.POINTER(ctypes.c_uint)], ctypes.byref(count))
        for i in range(count.value):
            device = ctypes.c_void_p()
            _call(devices, 4, [ctypes.c_uint, PVOID], i, ctypes.byref(device))
            if cable is None and CABLE_NAME in _device_info(device)[1].lower():
                cable = device
            else:
                _release(device)
        try:
            candidate = ctypes.c_void_p()
            _call(enumerator, 4, [ctypes.c_int, ctypes.c_int, PVOID], 0, 0, ctypes.byref(candidate))
            default_id, name = _device_info(candidate)
            if "vb-audio" in name.lower():
                _release(candidate)
            else:
                default = candidate
        except OSError:
            pass  # no playback device at all
    finally:
        _release(devices)
        _release(enumerator)
    return cable, default, default_id


# --------------------------------------------------------------------- WASAPI

class _Stream:
    """A shared-mode WASAPI stream in 48 kHz / 16 bit / stereo."""

    live = set()      # open streams, so a crashed audio loop can close them

    def __init__(self, device, flags, service_iid, buffer_ms=200):
        self.client = ctypes.c_void_p()
        self.service = ctypes.c_void_p()
        _Stream.live.add(self)
        try:
            _call(device, 3, [ctypes.POINTER(GUID), ctypes.c_ulong, ctypes.c_void_p, PVOID],
                  ctypes.byref(IID_IAudioClient), 23, None, ctypes.byref(self.client))
            fmt = WAVEFORMATEX(1, 2, RATE, RATE * 4, 4, 16, 0)
            _call(self.client, 3,
                  [ctypes.c_int, ctypes.c_ulong, ctypes.c_longlong, ctypes.c_longlong,
                   ctypes.POINTER(WAVEFORMATEX), ctypes.c_void_p],
                  0, flags | STREAM_AUTOCONVERT, buffer_ms * 10000, 0, ctypes.byref(fmt), None)
            size = ctypes.c_uint32()
            _call(self.client, 4, [ctypes.POINTER(ctypes.c_uint32)], ctypes.byref(size))
            self.size = size.value
            _call(self.client, 14, [ctypes.POINTER(GUID), PVOID],
                  ctypes.byref(service_iid), ctypes.byref(self.service))
            _call(self.client, 10, [])  # Start
        except OSError:
            self.close()
            raise

    def close(self):
        _Stream.live.discard(self)
        if self.client:
            try:
                _call(self.client, 11, [])  # Stop
            except OSError:
                pass
        _release(self.service)
        _release(self.client)
        self.service = self.client = None


class RenderStream(_Stream):
    def __init__(self, device, buffer_ms=200):
        super().__init__(device, 0, IID_IAudioRenderClient, buffer_ms)

    def padding(self):
        """Frames queued and not played yet."""
        value = ctypes.c_uint32()
        _call(self.client, 6, [ctypes.POINTER(ctypes.c_uint32)], ctypes.byref(value))
        return value.value

    def _put(self, frames, data):
        frames = min(frames, self.size - self.padding())
        if frames <= 0:
            return
        buf = ctypes.c_void_p()
        _call(self.service, 3, [ctypes.c_uint32, PVOID], frames, ctypes.byref(buf))
        if data is not None:
            ctypes.memmove(buf, data.ctypes.data, frames * 4)
        _call(self.service, 4, [ctypes.c_uint32, ctypes.c_ulong],
              frames, 0 if data is not None else BUFFER_SILENT)

    def write(self, stereo):
        """Queue an int16 array of shape (n, 2)."""
        self._put(len(stereo), stereo)

    def write_silence(self, frames=None):
        self._put(self.size if frames is None else frames, None)


class LoopbackStream(_Stream):
    """Captures what a playback device is playing, as mono int16."""

    def __init__(self, device):
        super().__init__(device, STREAM_LOOPBACK, IID_IAudioCaptureClient)

    def read(self):
        parts = []
        while True:
            pending = ctypes.c_uint32()
            _call(self.service, 5, [ctypes.POINTER(ctypes.c_uint32)], ctypes.byref(pending))
            if not pending.value:
                break
            buf = ctypes.c_void_p()
            frames = ctypes.c_uint32()
            flags = ctypes.c_ulong()
            _call(self.service, 3,
                  [PVOID, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_ulong),
                   ctypes.c_void_p, ctypes.c_void_p],
                  ctypes.byref(buf), ctypes.byref(frames), ctypes.byref(flags), None, None)
            if not frames.value:
                break
            if flags.value & BUFFER_SILENT:
                parts.append(np.zeros(frames.value, np.int16))
            else:
                raw = np.frombuffer(ctypes.string_at(buf, frames.value * 4), dtype=np.int16)
                parts.append(_mono(raw.reshape(-1, 2)))
            _call(self.service, 4, [ctypes.c_uint32], frames.value)
        return parts


def valid_app(exe):
    """A program file name as app_audio.list_apps() gives it, nothing else."""
    return isinstance(exe, str) and re.fullmatch(r"[\w .()+-]{1,100}\.exe", exe, re.I) is not None


def _mono(stereo):
    return (stereo.astype(np.int32).sum(axis=1) // 2).astype(np.int16)


def _realtime_audio_thread():
    """Asks Windows to treat the calling thread like a pro audio program's.

    On CPUs with performance and efficiency cores (Intel 12th gen and later)
    Windows runs background programs on the slow cores and lowers their
    clock ("EcoQoS"). The echo-cancelling network then takes 12 ms per 10 ms
    of sound instead of 2 and the audio stutters, typically while a game is
    in the foreground. Opting the process out of power throttling and
    registering the thread with the multimedia scheduler ("Pro Audio") keeps
    it on fast cores at high priority."""
    kernel32 = ctypes.windll.kernel32

    class _Throttling(ctypes.Structure):
        _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG),
                    ("StateMask", wintypes.ULONG)]

    try:
        # PROCESS_POWER_THROTTLING_EXECUTION_SPEED controlled and turned off.
        state = _Throttling(1, 0x1, 0x0)
        kernel32.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                   ctypes.c_void_p, wintypes.DWORD]
        kernel32.SetProcessInformation(kernel32.GetCurrentProcess(), 4,   # ProcessPowerThrottling
                                       ctypes.byref(state), ctypes.sizeof(state))
        kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x8000)   # ABOVE_NORMAL
    except (AttributeError, OSError) as exc:
        log.warning("could not turn off power throttling: %s", exc)
    try:
        avrt = ctypes.WinDLL("avrt")
        avrt.AvSetMmThreadCharacteristicsW.restype = wintypes.HANDLE
        task = wintypes.DWORD(0)
        if not avrt.AvSetMmThreadCharacteristicsW("Pro Audio", ctypes.byref(task)):
            log.warning("multimedia scheduler refused the audio thread: %d",
                        ctypes.GetLastError())
    except OSError as exc:
        log.warning("multimedia scheduler unavailable: %s", exc)


def _local_addresses():
    """IPv4 addresses of this PC's network cards (one per network to search)."""
    try:
        return {info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
                if not info[4][0].startswith(("127.", "169.254."))}
    except OSError:
        return set()


_network_kinds = {}


def _network_kind(local_ip):
    """"usb" if this address belongs to the phone's USB tethering adapter
    (Remote NDIS), else "wifi". Asked once per address."""
    if local_ip not in _network_kinds:
        kind = "wifi"
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-NetIPAddress -IPAddress $env:PM_IP | Get-NetAdapter).InterfaceDescription"],
                capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW,
                env=dict(os.environ, PM_IP=local_ip)).stdout
            if re.search(r"NDIS|Android|USB.*(Tether|Modem)", out, re.I):
                kind = "usb"
            log.info("phone reached over %s (%s)", kind, out.strip() or "adapter unknown")
        except (OSError, subprocess.TimeoutExpired):
            pass
        _network_kinds[local_ip] = kind
    return _network_kinds[local_ip]


def _read_exact(sock, count):
    data = bytearray()
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise OSError("connection closed")
        data += chunk
    return bytes(data)


# ------------------------------------------------------------------ voice gate

def _power_db(db):
    """Mean square of an int16 block at the given level in dBFS."""
    return 32768.0 ** 2 * 10.0 ** (db / 10.0)


class VoiceGate:
    """Lets speech through and replaces everything else with digital silence.

    The echo canceller leaves a faint residue, and breathing, rustling and room
    noise are quiet too. A voice assistant amplifies whatever it is given, so
    "quiet" is not enough: it has to be nothing.

    A block opens the gate when it is
      * loud enough to matter,
      * voiced: its spectrum has the peaks of a human voice rather than the
        even hiss of breath or noise (low spectral flatness), and
      * not an echo: while the speakers play, a real voice makes the output
        nearly as strong as the raw microphone signal, whereas a residue is
        many times weaker than the echo it came from.
    Once open it stays open through the hold time, so consonants and short
    pauses inside a phrase pass. The output runs LOOKAHEAD blocks late, so the
    gate is already open when the start of a word arrives.
    """

    LOOKAHEAD = 8                      # blocks (80 ms) of delay before the decision applies
    HOLD = 35                          # blocks (350 ms) the gate stays open after speech
    OPEN_POWER = _power_db(-48)        # quieter blocks never open the gate
    FLATNESS_MAX = 0.22                # above this the block is noise-like, not a voice
    SPEAKERS_ACTIVE = _power_db(-50)   # speakers count as playing above this...
    SPEAKERS_TAIL = 30                 # ...and for this many blocks afterwards (room echo)
    ECHO_MARGIN = 10.0 ** (9 / 10.0)   # output must be within 9 dB of the raw microphone

    def __init__(self):
        self._window = np.hanning(2 * FRAME)
        self._previous = np.zeros(FRAME)
        self._pending = collections.deque()
        self._silence = np.zeros(FRAME, np.int16)
        self._block = 0
        self._open_until = -1
        self._speakers_until = -1
        self.is_open = False
        self.flatness = 1.0            # of the last analysed block (diagnostics)

    def process(self, raw, played, clean):
        """raw: microphone block, played: speaker block, clean: after the canceller."""
        self._block += 1
        samples = clean.astype(np.float64)
        power = float(np.mean(samples ** 2))
        if float(np.mean(played.astype(np.float64) ** 2)) > self.SPEAKERS_ACTIVE:
            self._speakers_until = self._block + self.SPEAKERS_TAIL

        if power > self.OPEN_POWER:
            # 20 ms window, 150 Hz .. 4 kHz (50 Hz per bin at 48 kHz)
            spectrum = np.abs(np.fft.rfft(np.concatenate([self._previous, samples]) * self._window)) ** 2
            band = spectrum[3:81] + 1e-9
            self.flatness = float(np.exp(np.mean(np.log(band))) / np.mean(band))
            voiced = self.flatness < self.FLATNESS_MAX
            echo_free = (self._block > self._speakers_until
                         or power * self.ECHO_MARGIN > float(np.mean(raw.astype(np.float64) ** 2)))
            if voiced and echo_free:
                self._open_until = self._block + self.HOLD
        self._previous = samples

        self._pending.append(clean)
        if len(self._pending) <= self.LOOKAHEAD:
            return self._silence
        delayed = self._pending.popleft()
        self.is_open = self._block <= self._open_until
        return delayed if self.is_open else self._silence


# --------------------------------------------------------------------- engine

class Engine:
    """Runs the phone link and the audio processing. Settings are plain
    attributes that may be changed from any thread at any time."""

    def __init__(self, adb, server_jar, version, panel_url=None, panel_port=None,
                 on_change=lambda: None):
        self.adb = adb
        self.server_jar = server_jar
        self.version = version
        self.panel_url = panel_url
        self.panel_port = panel_port
        self.on_change = on_change

        # settings
        self.muted = False
        self.aec = True
        self.ns = True           # noise suppression plus the speech-only filter (VoiceGate)
        self.source = "mic"
        self.agc = False         # automatic gain: off, it lifts residual echo and noise
        self.gate = False        # optional: silence the mic while the speakers play
        self.gate_app = ""       # ...only this program's sound ("" = any sound)
        self.gate_name = ""
        self.ptt = False         # push to talk: the mic is heard only while a key is held
        self.ptt_key = 0         # ...this key or mouse button (Windows virtual-key code)
        self.threshold = False   # quieter than threshold_db never goes out
        self.threshold_db = -40.0
        self.listen = False      # send a program's sound to the phone's headphones
        self.listen_app = ""     # ...this program (exe name, lower case)
        self.listen_name = ""    # ...shown as this

        self.pc_id = ""          # identifies this PC to the phone app (not secret)
        self.keys = {}           # phone id -> pairing key the phone gave us (secret)
        self.app_outdated = False   # the phone runs an app from before secure pairing
        self.pc_name = socket.gethostname()

        # status
        self.gated = False       # the pause above is active right now
        self.phone = False       # a phone is reachable (app or USB debugging)
        self.link = ""           # how audio arrives: "wifi", "usb", "legacy" or ""
        self.pairing = False     # the app is waiting for the user to allow this PC
        self.phone_name = ""
        self.phone_stopped = False   # the user stopped the app on the phone: do not reopen it
        self.streaming = False   # microphone audio is flowing
        self.cable = True        # VB-CABLE found
        self.phone_can_listen = False   # the phone app can play sound sent to it
        self.headphones = None   # headphones on the phone: name, "" for none, None unknown
        self.listening = False   # the chosen program is being sent to the phone now
        self.phone_can_speak = False    # ...and can play it on its own speaker
        self.phone_aec = True    # the phone has a built-in echo canceller for that
        self._phone_loud_until = 0.0    # the phone's speaker is (about to be) loud until then
        self._gate_app_loud_until = 0.0  # the pause program is playing until then
        self.ptt_down = False    # the push-to-talk key is held right now
        self.ptt_assigning = False   # waiting for the key to use
        self._ptt_until = 0.0    # the mic stays open until then (key held, plus a tail)
        # "Sound off": the chosen program (or, with none chosen, the whole PC)
        # is muted, and the microphone with it. Turning the microphone back
        # on brings the sound back. _listen_loop applies it; sound_applied is
        # saved, so a crash cannot leave the PC muted (see sound_leftover).
        self.sound_muted = False
        self.sound_applied = None    # what is muted right now: None, "" = everything, or an exe
        self.sound_leftover = None   # ...as saved by a run that did not end cleanly
        self._mic_was_on = False     # the microphone was on when the sound went off
        self.phone_talk = False  # the mic button in the phone app is held: talk over the pause
        self._talk_until = 0.0   # ...and its tail
        self.input_db = -120.0   # loudness after echo cancellation, for the threshold slider
        self._app_sock = None
        self._app_lock = threading.Lock()
        self._state_dirty = threading.Event()
        self.on_settings = lambda: None   # called when the app changes a switch

        self.running = False
        self._pcm = queue.Queue(maxsize=400)
        self._threads = []
        self._stats = self._new_stats()
        self._stats_lock = threading.Lock()
        self._proc = None
        self.tap = None          # testing aid: called with (mic, speakers, out) per block
        self._lead = 0.0         # last measured reference lead, ms
        self._slew = 0           # current clock correction: -1, 0 or +1 sample per block
        self._jitter = 0.0       # longest recent gap between microphone packets, s
        self.level = 0.0         # loudness of the audio being sent, 0..1 (for animations)
        self.heartbeat = time.monotonic()   # last turn of the audio loop
        self.on_stuck = lambda: None        # called once if the audio loop hangs
        self._diag = collections.deque(maxlen=1000)   # recent (mic, speakers, out) blocks
        self._recent = collections.deque(maxlen=6000)  # the last minute, for save_recent()

    def save_recent(self, path):
        """Writes the last minute of microphone, speakers and output to an
        .npz file: a recording of a problem, for tuning the processing."""
        taken = list(self._recent)
        if not taken:
            return 0
        np.savez(path, mic=np.concatenate([t[0] for t in taken]),
                 far=np.concatenate([t[1] for t in taken]),
                 out=np.concatenate([t[2] for t in taken]))
        return len(taken) / 100.0

    @staticmethod
    def _new_stats():
        return {"in": 0.0, "out": 0.0, "ref": 0.0, "n": 0, "peak": 0.0,
                "resync": 0, "dropped": 0, "skipped": 0, "underrun": 0}

    # ---- lifecycle

    def start(self):
        self.running = True
        self.heartbeat = time.monotonic()
        for target in (self._phone_loop, self._dsp_loop, self._state_loop, self._diag_loop,
                       self._watchdog_loop, self._listen_loop, self._ptt_loop):
            thread = threading.Thread(target=target, daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self):
        self.running = False
        proc = self._proc
        if proc and proc.poll() is None:
            proc.terminate()
        for thread in self._threads:
            thread.join(3)

    def _set(self, **status):
        changed = False
        for key, value in status.items():
            if getattr(self, key) != value:
                setattr(self, key, value)
                changed = True
        if changed:
            if {"gated", "listening", "ptt_down", "ptt_assigning", "ptt_key"} & status.keys():
                self.send_state()      # the app shows these too
            self.on_change()

    def pop_stats(self):
        """Mean signal power since the last call: microphone in, reference, out."""
        with self._stats_lock:
            stats, self._stats = self._stats, self._new_stats()
        n = max(stats["n"], 1)
        return {
            "in": stats["in"] / n, "out": stats["out"] / n, "ref": stats["ref"] / n,
            "peak": stats["peak"],          # loudest single output block
            "frames": stats["n"],
            "resync": stats["resync"],      # alignment restarted or jumped
            "dropped": stats["dropped"],    # speech blocks lost (cable queue overflow)
            "skipped": stats["skipped"],    # quiet blocks skipped to catch up
            "underrun": stats["underrun"],  # cable ran empty (microphone data was late)
            "lead": round(self._lead, 1), "slew": self._slew,
            "jitter": round(self._jitter * 1000),   # longest recent packet gap, ms
        }

    # ---- phone side

    def _adb(self, *args, timeout=15):
        if not self.adb:
            return None   # no scrcpy/adb installed: Wi-Fi only
        try:
            return subprocess.run([self.adb, *args], capture_output=True, text=True,
                                  timeout=timeout, creationflags=NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.warning("adb %s failed: %s", args[0], exc)
            return None

    def _phone_loop(self):
        """Finds the phone and pumps its audio. In order of preference:
        the app through the USB cable, the app over the network, and, when the
        app is not installed but USB debugging is on, the scrcpy server."""
        had_legacy = False
        had_usb = False
        launched = 0.0
        missing_logged = 0.0
        while self.running:
            usb = False
            try:
                res = self._adb("get-state")
                usb = bool(res and res.returncode == 0 and res.stdout.strip() == "device")
                if had_usb and not usb:
                    # Unplugging the cable ends "stopped on the phone": plugging
                    # it in again means the user wants the microphone back.
                    self._set(phone_stopped=False)
                had_usb = usb
                if usb and self._app_installed():
                    self._adb("forward", f"tcp:{APP_FORWARD_PORT}", f"tcp:{APP_TCP_PORT}")
                    if not self._app_session("127.0.0.1", APP_FORWARD_PORT, "usb"):
                        # The app is not running: open it (at most every 20 s),
                        # unless the user stopped it there on purpose.
                        if not self.phone_stopped and time.monotonic() - launched > 20:
                            launched = time.monotonic()
                            self._adb("shell", "am", "start", "-n",
                                      f"{APP_PACKAGE}/.MainActivity")
                elif (found := self._discover()):
                    self._app_session(found[0], found[1], "network")
                elif usb:
                    if self.panel_port:
                        self._adb("reverse", f"tcp:{self.panel_port}", f"tcp:{self.panel_port}")
                    if not had_legacy and self.panel_url:
                        self._adb("shell", "am", "start", "-a", "android.intent.action.VIEW",
                                  "-d", self.panel_url)
                    had_legacy = True
                    self._set(phone=True, link="legacy", phone_name="")
                    self._stream_once()
                else:
                    had_legacy = False
                    if time.monotonic() - missing_logged > 30:
                        # Explains a slow start in the log: what was looked at.
                        missing_logged = time.monotonic()
                        state = res.stdout.strip() or res.stderr.strip() if res else ("adb failed" if self.adb else "no adb, Wi-Fi only")
                        log.info("phone not found yet: adb says %r; networks searched: %s",
                                 state, ", ".join(sorted(_local_addresses())) or "none")
            except OSError as exc:
                log.warning("phone link failed: %s", exc)
            self._set(phone=usb, link="", pairing=False)
            self._sleep(2)

    def start_phone_app(self):
        """The panel's "turn it on again": opens the app over the cable."""
        self._set(phone_stopped=False)
        threading.Thread(target=self._adb, args=("shell", "am", "start", "-n",
                                                 f"{APP_PACKAGE}/.MainActivity"),
                         daemon=True).start()

    def _app_installed(self):
        res = self._adb("shell", "pm", "path", APP_PACKAGE)
        return bool(res and "package:" in res.stdout)

    def _discover(self):
        """Broadcasts a probe on every network; returns (ip, port) of a phone."""
        probes = []
        for address in _local_addresses():
            if address.startswith("127."):
                continue
            try:
                probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                probe.bind((address, 0))    # one socket per network card
                probe.setblocking(False)
                directed = address.rsplit(".", 1)[0] + ".255"
                for target in ("255.255.255.255", directed):
                    probe.sendto(b"PHONEMIC?", (target, APP_UDP_PORT))
                probes.append(probe)
            except OSError:
                pass
        try:
            deadline = time.monotonic() + 1.0
            while probes and time.monotonic() < deadline:
                ready, _, _ = select.select(probes, [], [], 0.2)
                for probe in ready:
                    try:
                        data, sender = probe.recvfrom(256)
                    except OSError:
                        continue
                    parts = data.decode("utf-8", "replace").split(" ", 2)
                    if len(parts) >= 2 and parts[0] == "PHONEMIC!" and parts[1].isdigit():
                        return sender[0], int(parts[1])
        finally:
            for probe in probes:
                probe.close()
        return None

    def _app_session(self, host, port, kind):
        """One connection to the app. Returns True if the app answered."""
        try:
            sock = socket.create_connection((host, port), timeout=3)
        except OSError:
            return False
        answered = False
        phone_id = None
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if kind == "network":
                # Found on a network: Wi-Fi, or the phone's "USB tethering",
                # which is a network over the cable.
                kind = _network_kind(sock.getsockname()[0])
            sock.settimeout(4)
            self._app_sock = sock
            last_audio = 0.0
            while self.running:
                header = _read_exact(sock, 5)
                kind_byte, length = chr(header[0]), int.from_bytes(header[1:], "big")
                if length > 1 << 20:
                    raise OSError(f"bad frame length {length}")
                payload = _read_exact(sock, length)
                if kind_byte == "N" and phone_id is None:
                    # The phone's challenge: prove we hold the key it gave us
                    # (see "Pairing" in MicService.java). The key itself never
                    # goes over the network.
                    challenge = json.loads(payload)
                    phone_id = str(challenge.get("id", ""))
                    if not re.fullmatch(r"[0-9a-f]{16,64}", phone_id):
                        raise OSError("bad phone id")
                    key = self.keys.get(phone_id)
                    mac = ""
                    if key:
                        message = f"{challenge.get('nonce', '')}|{sock.getsockname()[0]}"
                        mac = hmac.new(key.encode("ascii"), message.encode("utf-8"),
                                       hashlib.sha256).hexdigest()
                    self._set(app_outdated=False)
                    self._send_app("H", {"name": self.pc_name, "pc": self.pc_id, "mac": mac})
                elif kind_byte == "K" and phone_id:
                    key = str(json.loads(payload).get("key", ""))
                    if re.fullmatch(r"[0-9a-f]{32,128}", key):
                        self.keys[phone_id] = key
                        log.info("paired with the phone")
                        self.on_settings()
                elif kind_byte == "A":
                    # Where a stall comes from: a gap here means the phone or
                    # the link held the sound back, not this PC's processing.
                    arrived = time.monotonic()
                    if last_audio and arrived - last_audio > 0.3:
                        log.info("link stall: no audio from the phone for %.2f s (%s)",
                                 arrived - last_audio, kind)
                    last_audio = arrived
                    self._push(payload)
                    if DEBUG_JITTER and random.random() < 0.15:
                        time.sleep(random.uniform(0, DEBUG_JITTER))
                elif kind_byte == "I":
                    info = json.loads(payload)
                    if not answered:
                        log.info("phone app found over %s: %s", kind, info.get("model"))
                    answered = True
                    paired = bool(info.get("paired"))
                    # Waiting for a tap on the phone can take a while.
                    sock.settimeout(4 if paired else 120)
                    self._set(phone=True, phone_name=str(info.get("model", "")),
                              pairing=not paired, link=kind if paired else "",
                              phone_stopped=False,
                              phone_can_listen=paired and info.get("listen") is True,
                              phone_can_speak=paired and info.get("speaker") is True)
                    if paired:
                        self.send_state()
                elif kind_byte == "B":
                    log.info("phone app stopped by the user")
                    self._set(phone_stopped=True)
                elif kind_byte == "O":
                    # Headphones plugged into or taken off the phone.
                    outputs = json.loads(payload)
                    name = str(outputs.get("name", ""))[:64] or "наушники"
                    self._set(headphones=name if outputs.get("headphones") else "",
                              phone_aec=outputs.get("aec") is not False)
                elif kind_byte == "C":
                    # A button or switch in the app: {"mute"|"aec"|"ns"|"gate": bool}
                    command = json.loads(payload)
                    if command.get("list"):
                        # The app's "choose a program": send the list ('G').
                        threading.Thread(target=self._send_app_list, daemon=True).start()
                    if "app" in command and (not command["app"] or valid_app(command["app"])):
                        self.listen_app = str(command["app"]).lower()
                        self.listen_name = str(command.get("name") or "")[:80]
                        self.on_settings()
                    if "gateApp" in command and (not command["gateApp"]
                                                 or valid_app(command["gateApp"])):
                        self.gate_app = str(command["gateApp"]).lower()
                        self.gate_name = str(command.get("gateName") or "")[:80] \
                            if self.gate_app else ""
                        self.on_settings()
                    if command.get("pttAssign"):
                        self.assign_ptt_key()
                    if "sound" in command:    # the app's "sound off" button
                        self.set_sound_muted(not command["sound"])
                    if "talk" in command:     # the app's mic button held during a pause
                        self.phone_talk = bool(command["talk"])
                    if "note" in command:     # the phone's own audio trouble, for the log
                        log.info("phone: %s", str(command["note"])[:200])
                    if "thresholdDb" in command:
                        try:
                            self.threshold_db = min(max(float(command["thresholdDb"]), -80.0), -5.0)
                            self.on_settings()
                        except (TypeError, ValueError):
                            pass
                    if "mute" in command:
                        self.muted = bool(command["mute"])
                    options = [key for key in ("aec", "ns", "gate", "listen", "ptt", "threshold")
                               if key in command]
                    for key in options:
                        setattr(self, key, bool(command[key]))
                    if command.get("ptt") and not self.ptt_key:
                        self.assign_ptt_key()     # no key yet: the next one pressed
                    if options:
                        self.on_settings()
                    self.send_state()
                    self.on_change()
        except (OSError, ValueError) as exc:
            if answered:
                log.info("phone app disconnected: %s", exc)
            elif phone_id is None and isinstance(exc, (socket.timeout, TimeoutError)):
                # An app from before secure pairing waits for our hello forever.
                log.warning("the phone app is outdated: install the new version")
                self._set(app_outdated=True)
        finally:
            self.phone_talk = False       # a finger cannot stay down on a lost phone
            self._app_sock = None
            sock.close()
            self._set(phone_can_listen=False, phone_can_speak=False, headphones=None)
        return answered

    def _send_app(self, kind, data):
        sock = self._app_sock
        if not sock:
            return
        self._send_raw(kind, json.dumps(data).encode(), sock)

    def _send_raw(self, kind, payload, sock=None):
        sock = sock or self._app_sock
        if not sock:
            return
        try:
            with self._app_lock:
                sock.sendall(kind.encode() + len(payload).to_bytes(4, "big") + payload)
        except OSError:
            pass  # the read loop notices the broken connection

    def _send_app_list(self):
        import app_audio
        try:
            apps = app_audio.list_apps()
        except OSError as exc:
            log.warning("cannot list programs: %s", exc)
            apps = []
        self._send_app("G", {"apps": apps[:40]})

    def listen_wanted(self):
        """Why the chosen program is not in the headphones, or "" if it should be."""
        if not self.listen:
            return "off"
        if not self.listen_app:
            return "no-app"
        if not (self._app_sock and self.link in ("usb", "wifi")):
            return "no-phone"
        if not self.phone_can_listen:
            return "old-app"
        if not self.headphones and not self.phone_can_speak:
            return "no-headphones"     # an app that plays to headphones only
        return ""

    def _send_playback(self, pcm):
        """A block of the chosen program for the phone. When it goes to the
        phone's own speaker, pause mode treats it like the PC speakers: the
        microphone stays silent while it plays (plus the trip to the phone)."""
        if not self.headphones:
            peak = int(np.abs(np.frombuffer(pcm, "<i2")).max()) if pcm else 0
            if peak > GATE_LEVEL:
                self._phone_loud_until = time.monotonic() + PHONE_SPEAKER_DELAY
        self._send_raw("P", pcm)

    def _listen_loop(self):
        """Starts and stops sending the chosen program to the phone. The
        program is turned down on the speakers only while it really goes to
        headphones: unplug them, and it plays on the speakers again."""
        import app_audio      # here: it builds on this module's COM helpers
        try:
            app_audio.restore_leftovers()
        except OSError as exc:
            log.warning("could not check program volumes: %s", exc)
        capture = None
        gate_capture = None
        applied = None        # what "sound off" has muted: None, "" = everything, or an exe
        if self.sound_leftover is not None:
            self._mute_sound(app_audio, self.sound_leftover, False)
            log.info("restored the sound left off by the last run")
            self.sound_leftover = None
            self.on_settings()
        tick = 0
        try:
            while self.running:
                # "Sound off". The microphone turned back on, here or on the
                # phone, brings the sound back with it.
                if self.sound_muted and not self.muted:
                    self.sound_muted = False
                    self.send_state()
                    self.on_change()
                target = self.listen_app if self.sound_muted else None
                if target != applied:
                    if applied is not None:
                        self._mute_sound(app_audio, applied, False)
                    if target is not None:
                        self._mute_sound(app_audio, target, True)
                    log.info("sound %s", "back on" if target is None
                             else "off: " + (target or "the whole PC"))
                    applied = self.sound_applied = target
                    self.on_settings()
                elif applied and tick % 4 == 0:
                    self._mute_sound(app_audio, applied, True)   # windows it opened since
                tick += 1
                want = "" if self.listen_wanted() else self.listen_app
                if capture and capture.exe != want:
                    capture.stop()
                    capture = None
                    log.info("headphones: stopped")
                if want and not capture:
                    capture = app_audio.AppCapture(
                        want, self._send_playback,
                        lambda active: self._set(listening=active))
                # Pause for one program: listen to it without turning it down.
                # When it already goes to the phone it is not on the speakers.
                gate_want = self.gate_app if self.gate and self.gate_app != want else ""
                if gate_capture and gate_capture.exe != gate_want:
                    gate_capture.stop()
                    gate_capture = None
                if gate_want and not gate_capture:
                    gate_capture = app_audio.AppCapture(gate_want, self._gate_app_sound, duck=False)
                time.sleep(0.25)
        finally:
            # First of all, before anything slow: never leave the PC muted.
            if applied is not None:
                self._mute_sound(app_audio, applied, False)
                self.sound_applied = None
                self.sound_muted = False
                try:
                    self.on_settings()
                except OSError:
                    pass
            for running in (capture, gate_capture):
                if running:
                    running.stop()

    def set_sound_muted(self, on):
        """The "sound off" button. Off: the sound and the microphone go
        silent together. On again: the sound returns, and the microphone too
        if it was on before."""
        on = bool(on)
        if on == self.sound_muted:
            return
        if on:
            self._mic_was_on = not self.muted
            self.muted = True
        elif self._mic_was_on:
            self.muted = False
        self.sound_muted = on
        self.send_state()
        self.on_change()

    def _mute_sound(self, app_audio, target, mute):
        try:
            if target:
                app_audio.mute_app(target, mute)
            else:
                app_audio.mute_speakers(mute)
        except OSError as exc:
            log.warning("cannot change the sound of %s: %s", target or "the PC", exc)

    def assign_ptt_key(self):
        """The next key or mouse button pressed on this PC becomes the
        push-to-talk key (Esc cancels; left and right click are ignored, they
        press the button that started this)."""
        self._set(ptt_assigning=True)

    def ptt_key_name(self):
        return key_name(self.ptt_key) if self.ptt_key else ""

    def _ptt_loop(self):
        """Watches the push-to-talk key. GetAsyncKeyState reads the key
        wherever the focus is, a game included, and needs no hook."""
        user32 = ctypes.windll.user32
        user32.GetAsyncKeyState.restype = ctypes.c_short

        def pressed(vk):
            return user32.GetAsyncKeyState(vk) & 0x8000 != 0

        candidates = [vk for vk in range(3, 255) if vk not in (0x1B,)]
        assign_started = None
        held_before = set()
        while self.running:
            now = time.monotonic()
            if self.ptt_assigning:
                if assign_started is None:
                    assign_started = now
                    held_before = {vk for vk in candidates if pressed(vk)}
                if pressed(0x1B) or now - assign_started > 15:
                    assign_started = None
                    self._set(ptt_assigning=False)       # Esc or no key: keep the old one
                    continue
                held_before &= {vk for vk in candidates if pressed(vk)}
                new = [vk for vk in candidates if vk not in held_before and pressed(vk)
                       # generic Shift/Ctrl/Alt also light up with the left/right ones
                       and vk not in (0x10, 0x11, 0x12)]
                if new:
                    assign_started = None
                    log.info("push-to-talk key: %s", key_name(new[0]))
                    self._set(ptt_key=new[0], ptt_assigning=False, ptt=True)
                    self.on_settings()
                time.sleep(0.01)
                continue
            down = bool(self.ptt and self.ptt_key and pressed(self.ptt_key))
            if down:
                self._ptt_until = now + PTT_TAIL
            if down != self.ptt_down:
                self._set(ptt_down=down)
            time.sleep(0.01)

    def _paused(self, now, last_loud):
        """Pause mode is holding the microphone right now. The PC speakers
        get GATE_HOLD for the room's echo; the phone's speaker ends sooner,
        its own echo canceller takes the rest, so the first words after the
        program stops are not lost."""
        if not self.gate:
            return False
        if self.phone_talk:
            self._talk_until = now + PTT_TAIL
        if (self.ptt and now < self._ptt_until) or now < self._talk_until:
            return False        # the key or the app's button is held: the user interrupts
        phone = now < self._phone_loud_until and self.gate_app in ("", self.listen_app)
        return phone or now - last_loud < GATE_HOLD

    def _gate_app_sound(self, block):
        """A block of the pause program (float, as played): loud enough
        keeps the microphone paused. Captured before the speakers' own delay,
        which GATE_HOLD covers at the end."""
        if np.abs(block).max() > GATE_LEVEL / 32768.0:
            self._gate_app_loud_until = time.monotonic() + 0.1

    def send_state(self):
        """Have the phone app shown the current buttons and switches. Only
        raises a flag, so it is safe to call from the audio thread."""
        self._state_dirty.set()

    def _state_loop(self):
        """Sends the app its state when it changes, and the output loudness
        (frame 'L') about 16 times a second while it is moving."""
        sent_level = None
        while self.running:
            if self._state_dirty.wait(0.06):
                self._state_dirty.clear()
                self._send_app("S", {"muted": self.muted, "aec": self.aec, "ns": self.ns,
                                     "gate": self.gate, "gated": self.gated,
                                     "listen": self.listen, "app": self.listen_name,
                                     "listening": self.listening,
                                     "gateApp": self.gate_name or self.gate_app,
                                     "ptt": self.ptt, "pttKey": self.ptt_key_name(),
                                     "pttDown": self.ptt_down,
                                     "pttAssigning": self.ptt_assigning,
                                     "soundMuted": self.sound_muted,
                                     "threshold": self.threshold,
                                     "thresholdDb": round(self.threshold_db)})
            level = round(self.level, 2)
            # The voice's loudness too while the threshold is on: the slider
            # shows it, so the threshold can be set by ear and eye.
            heard = round(max(self.input_db, -90.0)) if self.threshold else None
            if (level, heard) != sent_level and self._app_sock:
                sent_level = (level, heard)
                frame = {"l": level}
                if heard is not None:
                    frame["in"] = heard
                self._send_app("L", frame)

    def _sleep(self, seconds):
        end = time.monotonic() + seconds
        while self.running and time.monotonic() < end:
            time.sleep(0.1)

    def _stream_once(self):
        """Start the server on the phone and pump its PCM until it stops."""
        source = self.source
        scid = "%08x" % random.randrange(1, 0x7FFFFFFF)
        self._adb("push", self.server_jar, REMOTE_JAR)
        self._adb("forward", f"tcp:{PCM_PORT}", f"localabstract:scrcpy_{scid}")
        log.info("starting phone microphone, source=%s", source)
        self._proc = subprocess.Popen(
            [self.adb, "shell", f"CLASSPATH={REMOTE_JAR}", "app_process", "/",
             "com.genymobile.scrcpy.Server", self.version, f"scid={scid}",
             "tunnel_forward=true", "video=false", "audio=true", "control=false",
             "audio_codec=raw", f"audio_source={source}", "raw_stream=true",
             "cleanup=false", "log_level=warn"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            text=True, creationflags=NO_WINDOW)
        sock = None
        try:
            # adb accepts the connection before the server listens: retry until data flows.
            deadline = time.monotonic() + 15
            first = b""
            while self.running and time.monotonic() < deadline and self._proc.poll() is None:
                try:
                    candidate = socket.create_connection(("127.0.0.1", PCM_PORT), timeout=2)
                    candidate.settimeout(10)
                    first = candidate.recv(65536)
                    if first:
                        sock = candidate
                        break
                    candidate.close()
                except OSError:
                    pass
                time.sleep(0.2)
            if not sock:
                out = ""
                if self._proc.poll() is not None:
                    out = (self._proc.stdout.read() or "").strip()[-400:]
                log.warning("phone microphone did not start. %s", out)
                return
            sock.settimeout(3)
            pending = first
            while self.running and self.source == source:
                # scrcpy sends stereo; everything downstream is mono.
                whole = len(pending) // 4 * 4
                if whole:
                    stereo = np.frombuffer(pending[:whole], dtype="<i2").reshape(-1, 2)
                    self._push(_mono(stereo).tobytes())
                pending = pending[whole:]
                chunk = sock.recv(65536)
                if not chunk:
                    break
                pending += chunk
                if DEBUG_JITTER and random.random() < 0.15:
                    time.sleep(random.uniform(0, DEBUG_JITTER))
            log.info("phone microphone stopped")
        finally:
            if sock:
                sock.close()
            if self._proc.poll() is None:
                self._proc.terminate()
            self._adb("forward", "--remove", f"tcp:{PCM_PORT}")

    def _push(self, chunk):
        try:
            self._pcm.put_nowait(chunk)
        except queue.Full:
            pass  # the audio thread is stalled; drop rather than lag

    # ---- audio side

    def _dsp_loop(self):
        """Runs the audio processing; if it fails, logs why and starts it again
        with fresh streams instead of silently going quiet."""
        while self.running:
            try:
                self._dsp_run()
            except Exception:
                log.exception("audio processing failed; restarting it")
                self._set(streaming=False)
                for stream in list(_Stream.live):
                    try:
                        stream.close()
                    except OSError:
                        pass
                self._sleep(1)

    def _dsp_run(self):
        _com_init()
        _realtime_audio_thread()
        cable = loopback = keepalive = None
        default_id = None
        apm = None                       # echo and noise processing (aec.py)
        tail = b""                       # bytes of an incomplete sample
        mic = np.zeros(0, np.int16)      # microphone samples waiting to be processed
        ref = np.zeros(0, np.int16)      # speaker samples waiting to be processed
        silence = np.zeros(FRAME, np.int16)
        held = collections.deque([silence] * MIC_DELAY)   # microphone delay line
        vox = VoiceGate()
        synced = False                   # the two streams are paired up
        lead_min = None
        window_end = 0.0
        acquiring = True                 # first measurement after a (re)start
        slew = 0                         # -1 stretch / +1 squeeze the reference...
        slew_every = SLEW_SLOW           # ...by one sample every this many blocks
        block = 0
        jitter = 0.0                     # longest recent gap between microphone packets, s
        last_check = last_mic = last_loud = float("-inf")
        gate_cause, pause_started, voice_held = "", None, 0   # pause-mode log
        thr_until = 0.0                                       # threshold gate open until

        def close(*streams):
            for stream in streams:
                if stream:
                    stream.close()

        while self.running:
            try:
                chunk = self._pcm.get(timeout=0.05)
            except queue.Empty:
                chunk = None
            now = time.monotonic()
            self.heartbeat = now             # the watchdog checks this

            # Devices: open the cable, follow the default playback device.
            if now - last_check > 2:
                last_check = now
                try:
                    cable_dev, default_dev, new_default = find_devices()
                    try:
                        if cable is None and cable_dev:
                            cable = RenderStream(cable_dev, OUT_BUFFER_MS)
                            log.info("cable output opened")
                        if new_default != default_id or (default_dev and loopback is None):
                            close(loopback, keepalive)
                            loopback = keepalive = None
                            default_id = new_default
                            if default_dev:
                                # A silent stream keeps the loopback capture
                                # delivering data when nothing else is playing.
                                keepalive = RenderStream(default_dev)
                                loopback = LoopbackStream(default_dev)
                                log.info("echo reference: %s", _device_info(default_dev)[1])
                            synced = False
                    finally:
                        _release(cable_dev)
                        _release(default_dev)
                    self._set(cable=cable is not None)
                except OSError as exc:
                    log.warning("audio device setup failed: %s", exc)

            # Reference: whatever the speakers are playing right now.
            if loopback:
                try:
                    keepalive.write_silence()
                    parts = loopback.read()
                    if parts:
                        ref = np.concatenate([ref, *parts])
                except OSError as exc:
                    log.warning("echo reference lost: %s", exc)
                    close(loopback, keepalive)
                    loopback = keepalive = None
                    default_id = None

            if chunk:
                gap = now - last_mic
                if gap > 0.5:
                    if synced:
                        log.info("resync: no microphone data for %.1f s", gap)
                    synced = False                     # the stream (re)started
                    gap = 0.0
                jitter = max(gap, jitter * JITTER_DECAY)
                self._jitter = jitter
                last_mic = now
                data = tail + chunk
                whole = len(data) // 2 * 2
                tail = data[whole:]
                mic = np.concatenate([mic, np.frombuffer(data[:whole], dtype="<i2")])
            self._set(streaming=now - last_mic < 1.0)
            if not self.streaming:
                self.level = 0.0

            # (Re)start the pairing from "now": drop whatever queued up on
            # either side, so both streams begin with live audio.
            if (chunk and not synced) or len(ref) > 2 * RATE or len(mic) > 2 * RATE:
                if synced:
                    log.info("resync: backlog (speakers %d ms, microphone %d ms waiting)",
                             len(ref) * 1000 // RATE, len(mic) * 1000 // RATE)
                # After a stall the link delivers everything it held back in
                # one burst. That audio is old: throw it away, here and below.
                while True:
                    try:
                        self._pcm.get_nowait()
                    except queue.Empty:
                        break
                mic = np.zeros(0, np.int16)
                ref = np.zeros(0, np.int16)
                held = collections.deque([silence] * MIC_DELAY)
                synced = bool(chunk)
                lead_min = None
                window_end = now + LEAD_ACQUIRE
                acquiring = True
                slew = 0
                # The canceller keeps what it has learned about the room; it
                # finds the new delay by itself much faster than it relearns.
                if chunk:
                    self._count(resync=1)

            # The switches only change what the processor does; what it has
            # learned about the room is kept.
            if apm is None:
                apm = AudioProcessor()
            apm.aec, apm.ns = self.aec, self.ns

            # While the pairing is being found, the rest of a burst may still be
            # arriving: keep only its newest end instead of starting over.
            if acquiring and len(mic) > RATE // 4:
                mic = mic[-2 * FRAME:]
                ref = ref[-FRAME:]

            # Process a block only when both streams have it (see "Timing").
            while len(mic) >= FRAME and (not loopback or len(ref) > FRAME):
                held.append(mic[:FRAME])
                mic = mic[FRAME:]
                voice = held.popleft()

                block += 1
                if loopback:
                    step = slew if block % slew_every == 0 else 0
                    take = FRAME + step
                    played, ref = ref[:take], ref[take:]
                    if step > 0:
                        played = played[:FRAME]                    # squeeze: drop a sample
                    elif step < 0:
                        played = np.append(played, played[-1])     # stretch: repeat one
                else:
                    played = silence

                clean = apm.process(voice, played)
                self._count(voice, played, clean)

                # Optional pause mode. It only decides whether the finished
                # block is sent, so it cannot disturb the processing above.
                # With a program chosen, only its sound counts: a game's music
                # playing all the time would otherwise keep the mic paused.
                gate_app = self.gate_app
                if self.gate and not gate_app \
                        and int(np.abs(played.astype(np.int32)).max()) > GATE_LEVEL:
                    last_loud, gate_cause = now, "speakers"
                if self.gate and gate_app and now < self._gate_app_loud_until:
                    last_loud, gate_cause = now, gate_app
                if self.gate and now < self._phone_loud_until \
                        and gate_app in ("", self.listen_app):
                    gate_cause = "phone speaker"   # walkie-talkie; its own end, see below

                # Speech-only filter: everything that is not a voice becomes
                # silence. It is the second half of "noise suppression" and
                # shares its switch.
                passed = vox.process(voice, played, clean)
                if not self.ns:
                    passed = clean

                paused = self._paused(now, last_loud)
                # Log each pause: how long, what caused it, and whether a voice
                # was held back meanwhile (the user tried to speak).
                if paused and pause_started is None:
                    pause_started, voice_held = now, 0
                if paused and vox.is_open:
                    voice_held += 1
                if not paused and pause_started is not None:
                    log.info("pause %.1f s by %s; voice held back %.1f s",
                             now - pause_started, gate_cause, voice_held * FRAME / RATE)
                    pause_started = None
                # Push to talk: open while the key is held. The output runs
                # ~0.1 s behind the microphone, so the first word is in, and a
                # short tail keeps the last one. Together with pause mode the
                # key only interrupts: the pause already decides whose turn it
                # is, so between the program's phrases the mic is simply open.
                held_back = self.ptt and not self.gate and now >= self._ptt_until
                # Threshold: measured before the speech filter's delay, so it
                # opens just in time; it holds through the gaps between words.
                block_db = 10.0 * math.log10(float(np.mean(clean.astype(np.float64) ** 2))
                                             / 32768.0 ** 2 + 1e-12)
                self.input_db = block_db if block_db > self.input_db \
                    else max(block_db, self.input_db - 1.5)
                if block_db > self.threshold_db:
                    thr_until = now + THRESHOLD_HOLD
                if self.threshold and now >= thr_until:
                    held_back = True
                out = silence if self.muted or paused or held_back else passed
                self._diag.append((voice, played, out))
                self._recent.append((voice, played, out))

                # Loudness of what is actually sent, for the animations: after
                # echo cancellation, so the speakers do not move it. -50..-15
                # dBFS maps onto 0..1 (what is left of an echo sits near -55 and
                # stays invisible); it rises at once and falls back in ~0.2 s.
                power = float(np.mean(out.astype(np.float64) ** 2))
                loud = (10.0 * math.log10(power / 32768.0 ** 2 + 1e-12) + 50.0) / 35.0
                self.level = max(min(max(loud, 0.0), 1.0), self.level * 0.85)

                if cable:
                    try:
                        cushion = FRAME * min(max(int(jitter * 100) + 2, OUT_PREFILL_MIN),
                                              OUT_PREFILL_MAX)
                        queued = cable.padding()
                        if queued == 0:
                            cable.write_silence(cushion)
                            queued = cushion
                            self._count(underrun=1)
                        quiet = float(np.mean(out.astype(np.float64) ** 2)) < QUIET_POWER
                        if queued < cushion + OUT_SLACK or (queued < OUT_MAX and not quiet):
                            cable.write(np.ascontiguousarray(np.repeat(out, 2).reshape(-1, 2)))
                        elif quiet:
                            self._count(skipped=1)     # catching up through a pause
                        else:
                            self._count(dropped=1)     # speech lost: queue overflow
                    except OSError as exc:
                        log.warning("cable output lost: %s", exc)
                        cable.close()
                        cable = None

            self._set(gated=self._paused(now, last_loud))

            # Clock drift control (see "Timing").
            if loopback and synced:
                lead = (len(ref) - len(mic)) * 1000.0 / RATE
                lead_min = lead if lead_min is None else min(lead_min, lead)
                if now >= window_end:
                    error = lead_min - LEAD_TARGET
                    jump = int(abs(error) * RATE / 1000)
                    limit = LEAD_BAND if acquiring else LEAD_RESYNC
                    if error > limit:
                        ref = ref[min(jump, len(ref)):]      # reference too far ahead: skip it
                        slew = 0
                        self._count(resync=1)
                        if not acquiring:
                            log.info("resync: speakers ahead by %.0f ms, skipped", error)
                    elif error < -limit:
                        mic = mic[min(jump, len(mic)):]      # microphone backed up: skip it
                        slew = 0
                        self._count(resync=1)
                        if not acquiring:
                            log.info("resync: microphone ahead by %.0f ms, skipped", -error)
                    elif abs(error) > LEAD_BAND:
                        slew = 1 if error > 0 else -1
                        slew_every = SLEW_FAST if abs(error) > 10 else SLEW_SLOW
                    else:
                        slew = 0
                    # Stay in the quick "finding" mode until one short window
                    # passes without a large correction.
                    acquiring = acquiring and abs(error) > LEAD_RESYNC
                    self._lead, self._slew = lead_min, slew
                    lead_min = None
                    window_end = now + (LEAD_ACQUIRE if acquiring else LEAD_WINDOW)

        close(cable, loopback, keepalive)

    STUCK_AFTER = 8.0    # seconds without a turn of the audio loop

    def _watchdog_loop(self):
        """The audio loop turns every 50 ms. If it stops, record where it is
        stuck and ask the program to restart itself."""
        while self.running:
            self._sleep(2)
            idle = time.monotonic() - self.heartbeat
            if self.running and idle > self.STUCK_AFTER:
                stacks = []
                for thread in threading.enumerate():
                    frame = sys._current_frames().get(thread.ident)
                    if frame is not None:
                        stacks.append(f"--- {thread.name}\n" + "".join(traceback.format_stack(frame)))
                log.error("audio loop stuck for %.0f s; restarting the program\n%s",
                          idle, "\n".join(stacks))
                self.on_stuck()
                return

    def _diag_loop(self):
        """Every 5 s writes one line about the last 5 s to the log: levels in
        dBFS, and for each second whether the output still resembles what the
        speakers played (a leaked echo) or not (someone talking in the room)."""
        def db(power):
            return 10.0 * math.log10(power / 32768.0 ** 2 + 1e-12)

        while self.running:
            self._sleep(5)
            taken = [self._diag.popleft() for _ in range(len(self._diag))]
            if len(taken) < 200:
                continue
            leaks, scores, worst = 0, [], -120.0
            for start in range(0, len(taken) - 99, 100):
                second = taken[start:start + 100]
                played = np.concatenate([b[1] for b in second]).astype(np.float64)[::6]
                out = np.concatenate([b[2] for b in second]).astype(np.float64)
                peak = max(db(float(np.mean(b[2].astype(np.float64) ** 2))) for b in second)
                worst = max(worst, peak)
                out = out[::6] - out[::6].mean()
                played = played - played.mean()
                norm = np.linalg.norm(played) * np.linalg.norm(out)
                score = 0.0
                if norm > 1e-6:
                    size = 1 << int(np.ceil(np.log2(2 * len(played))))
                    corr = np.fft.irfft(np.fft.rfft(out, size) * np.conj(np.fft.rfft(played, size)), size)
                    score = float(np.abs(corr[:1200]).max() / norm)     # lags 0..150 ms
                scores.append(score)
                if peak > -45.0 and score > 0.25:
                    leaks += 1
            mean = lambda index: db(float(np.mean(
                [np.mean(b[index].astype(np.float64) ** 2) for b in taken])))
            stats = self._stats
            # One line a minute is enough unless something went wrong.
            trouble = (stats["resync"], stats["dropped"])
            quiet_rounds = getattr(self, "_diag_quiet", 0) + 1
            if not leaks and trouble == getattr(self, "_diag_trouble", None) and quiet_rounds < 12:
                self._diag_quiet = quiet_rounds
                continue
            self._diag_quiet, self._diag_trouble = 0, trouble
            log.info("diag mic %.0f  speakers %.0f  out %.0f  loudest %.0f dBFS | echo seconds %d/%d "
                     "(max score %.2f) | lead %.1f ms slew %+d jitter %.0f ms | totals: resync %d "
                     "underrun %d skipped %d lost %d",
                     mean(0), mean(1), mean(2), worst, leaks, len(scores), max(scores),
                     self._lead, self._slew, self._jitter * 1000, stats["resync"],
                     stats["underrun"], stats["skipped"], stats["dropped"])

    def _count(self, voice=None, played=None, clean=None, **events):
        with self._stats_lock:
            stats = self._stats
            for name, count in events.items():
                stats[name] += count
            if voice is not None:
                power = float(np.mean(clean.astype(np.float64) ** 2))
                stats["in"] += float(np.mean(voice.astype(np.float64) ** 2))
                stats["ref"] += float(np.mean(played.astype(np.float64) ** 2))
                stats["out"] += power
                stats["peak"] = max(stats["peak"], power)
                stats["n"] += 1
        if voice is not None and self.tap:
            self.tap(voice, played, clean)
