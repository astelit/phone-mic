"""Phone-as-microphone control panel.

Serves a small web page with a Mute button and a couple of switches, and
runs the audio engine (see audio_engine.py) that turns the phone into an
echo-cancelled microphone on the VB-CABLE virtual device.

The same page is opened on the phone through `adb reverse`, so it works over
the USB cable without Wi-Fi.
"""
import os

# Before numpy loads: one thread for its matrix maths. The echo-cancelling
# network multiplies small matrices 250 times a second; spreading each over
# all cores costs far more than the work itself (6x slower here).
for _name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_name, "1")

import ctypes  # noqa: E402
import glob  # noqa: E402
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PORT = 8765
URL = f"http://localhost:{PORT}"
ALLOWED_HOSTS = {f"localhost:{PORT}", f"127.0.0.1:{PORT}"}
HERE = os.path.dirname(os.path.abspath(__file__))
NO_WINDOW = 0x08000000
SETTINGS_FILE = os.path.join(HERE, "settings.json")

logging.basicConfig(
    filename=os.path.join(HERE, "phone-mic.log"),
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    encoding="utf-8",
)
log = logging.getLogger("phone-mic")


def _log_thread_crash(args):
    # pythonw has no console: without this a crashed worker thread dies
    # silently and the program just stops processing audio.
    log.critical("thread %s crashed", args.thread.name if args.thread else "?",
                 exc_info=(args.exc_type, args.exc_value, args.exc_traceback))


threading.excepthook = _log_thread_crash

import taskbar  # noqa: E402
from audio_engine import Engine, valid_app  # noqa: E402  (after logging is configured)


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def find_scrcpy():
    path = shutil.which("scrcpy")
    if path:
        return path
    pattern = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet",
                           "Packages", "Genymobile.scrcpy*", "*", "scrcpy.exe")
    found = sorted(glob.glob(pattern))
    return found[-1] if found else None


def scrcpy_version(scrcpy):
    """The phone-side server only accepts a client of exactly its own version."""
    out = subprocess.run([scrcpy, "--version"], capture_output=True, text=True,
                         timeout=15, creationflags=NO_WINDOW).stdout
    match = re.search(r"scrcpy\s+v?(\d+(?:\.\d+)+)", out)
    if not match:
        raise RuntimeError(f"cannot read scrcpy version from: {out[:80]!r}")
    return match.group(1)


class State:
    """Version counter for long polling; the data itself lives in the engine."""

    def __init__(self):
        self.cond = threading.Condition()
        self.version = 0
        self.running = True
        self.engine = None

    def bump(self):
        with self.cond:
            self.version += 1
            self.cond.notify_all()

    def snapshot(self):
        engine = self.engine
        return {
            "v": self.version,
            "streaming": engine.streaming,
            "muted": engine.muted,
            "phone": engine.phone,
            "cable": engine.cable,
            "aec": engine.aec,
            "ns": engine.ns,
            "gate": engine.gate,
            "gated": engine.gated,
            # Pause only while this program plays ("" = any sound of the speakers).
            "gateApp": engine.gate_app,
            "gateName": engine.gate_name,
            # Push to talk, and the loudness threshold.
            "ptt": engine.ptt,
            "pttKey": engine.ptt_key_name(),
            "pttDown": engine.ptt_down,
            "pttAssigning": engine.ptt_assigning,
            "soundMuted": engine.sound_muted,
            "threshold": engine.threshold,
            "thresholdDb": round(engine.threshold_db),
            "link": engine.link,
            "pairing": engine.pairing,
            "phoneName": engine.phone_name,
            "phoneStopped": engine.phone_stopped,
            "appOutdated": engine.app_outdated,
            # The chosen program's sound in the phone's headphones.
            "listen": engine.listen,
            "listenApp": engine.listen_app,
            "listenName": engine.listen_name,
            "listenWhy": engine.listen_wanted(),
            "listening": engine.listening,
            "headphones": engine.headphones,
            "phoneAec": engine.phone_aec,
            # Lets a page that stayed open notice a newer index.html and reload.
            "build": int(os.path.getmtime(os.path.join(HERE, "index.html"))),
        }

    def wait_snapshot(self, seen, timeout=25):
        with self.cond:
            self.cond.wait_for(lambda: self.version != seen or not self.running, timeout)
            return self.snapshot()

    def save(self):
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump({"aec": self.engine.aec, "ns": self.engine.ns, "gate": self.engine.gate,
                       "listen": self.engine.listen, "listen_app": self.engine.listen_app,
                       "listen_name": self.engine.listen_name,
                       "gate_app": self.engine.gate_app, "gate_name": self.engine.gate_name,
                       "ptt": self.engine.ptt, "ptt_key": self.engine.ptt_key,
                       "threshold": self.engine.threshold,
                       "threshold_db": self.engine.threshold_db,
                       # What "sound off" has muted: undone at the next start
                       # if this run does not get to undo it itself.
                       "sound_applied": self.engine.sound_applied,
                       "pc_id": self.engine.pc_id, "keys": self.engine.keys}, f)


state = State()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def send_body(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, data, code=200):
        self.send_body(code, json.dumps(data).encode(), "application/json")

    def host_ok(self):
        """Only pages served from this program may talk to it. A web site
        could otherwise point its own name at 127.0.0.1 ("DNS rebinding")
        and drive the panel from the browser."""
        if self.headers.get("Host", "") in ALLOWED_HOSTS:
            return True
        self.send_json({"error": "forbidden"}, 403)
        return False

    def do_GET(self):
        if not self.host_ok():
            return
        url = urlparse(self.path)
        if url.path == "/":
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                self.send_body(200, f.read(), "text/html; charset=utf-8")
        elif url.path in ("/icon.png", "/favicon.ico", "/qr-apk.svg"):
            # The program's icon (title bar, taskbar) and the QR code that
            # leads the phone's camera to the latest PhoneMic.apk.
            name, kind = {"/icon.png": ("icon.png", "image/png"),
                          "/favicon.ico": ("app.ico", "image/x-icon"),
                          "/qr-apk.svg": ("qr-apk.svg", "image/svg+xml")}[url.path]
            try:
                with open(os.path.join(HERE, name), "rb") as f:
                    self.send_body(200, f.read(), kind)
            except OSError:
                self.send_body(404, b"not found", "text/plain")
        elif url.path == "/api/state":
            seen = parse_qs(url.query).get("v", [None])[0]
            if seen is not None and seen.lstrip("-").isdigit():
                self.send_json(state.wait_snapshot(int(seen)))
            else:
                self.send_json(state.snapshot())
        elif url.path == "/api/meter":
            self.send_meter()
        elif url.path == "/api/apps":
            # Programs with sound, for "play this one in the phone's headphones".
            from app_audio import list_apps
            try:
                self.send_json(list_apps())
            except OSError as exc:
                log.warning("cannot list programs: %s", exc)
                self.send_json([])
        elif url.path == "/api/levels":
            # Mean signal power since the previous call; used for diagnostics.
            self.send_json(state.engine.pop_stats())
        else:
            self.send_body(404, b"not found", "text/plain")

    def send_meter(self):
        """Server-sent events with the loudness of the outgoing audio (0..1),
        for the animation of the button."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        last = None
        quiet_since = time.monotonic()
        try:
            while state.running and not _stop.is_set():
                level = round(state.engine.level, 2)
                # With the threshold on, also the voice's loudness in dBFS:
                # the slider shows it.
                if state.engine.threshold:
                    level = f"{level} {round(max(state.engine.input_db, -90.0))}"
                now = time.monotonic()
                if level != last:
                    self.wfile.write(f"data: {level}\n\n".encode())
                    last, quiet_since = level, now
                elif now - quiet_since > 5:
                    self.wfile.write(b": keep-alive\n\n")   # also notices a closed page
                    quiet_since = now
                time.sleep(0.05)
        except OSError:
            pass  # the page was closed

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self.send_json({"error": "bad request"}, 400)
        if not 0 <= length <= 4096:
            return self.send_json({"error": "too large"}, 413)
        body = self.rfile.read(length) if length else b""
        if not self.host_ok():
            return
        # Custom header: a foreign web page cannot send it without a CORS preflight.
        if self.headers.get("X-Phone-Mic") != "1":
            return self.send_json({"error": "forbidden"}, 403)
        engine = state.engine

        def flag(key):
            try:
                return bool(json.loads(body)[key])
            except (ValueError, KeyError, TypeError):
                return None

        if self.path == "/api/toggle":
            engine.muted = not engine.muted
        elif self.path == "/api/mute":
            value = flag("muted")
            if value is None:
                return self.send_json({"error": "bad request"}, 400)
            engine.muted = value
        elif self.path in ("/api/aec", "/api/ns", "/api/gate"):
            value = flag("on")
            if value is None:
                return self.send_json({"error": "bad request"}, 400)
            setattr(engine, self.path.rsplit("/", 1)[1], value)
            state.save()
        elif self.path == "/api/listen":
            # {"on": bool} and/or {"app": "chrome.exe", "name": "Google Chrome"}
            try:
                request = json.loads(body)
            except ValueError:
                request = None
            if not isinstance(request, dict):
                return self.send_json({"error": "bad request"}, 400)
            if "app" in request:
                if request["app"] and not valid_app(request["app"]):
                    return self.send_json({"error": "bad request"}, 400)
                engine.listen_app = (request["app"] or "").lower()
                engine.listen_name = str(request.get("name") or "")[:80]
            if "on" in request:
                engine.listen = bool(request["on"])
            state.save()
        elif self.path == "/api/sound":
            # {"on": bool}: false mutes the chosen program (or the whole PC) and the mic
            value = flag("on")
            if value is None:
                return self.send_json({"error": "bad request"}, 400)
            engine.set_sound_muted(not value)
        elif self.path == "/api/ptt":
            # {"on": bool} and/or {"assign": true}: the next key pressed
            try:
                request = json.loads(body)
            except ValueError:
                request = None
            if not isinstance(request, dict):
                return self.send_json({"error": "bad request"}, 400)
            if "on" in request:
                engine.ptt = bool(request["on"])
            if request.get("assign") or (engine.ptt and not engine.ptt_key):
                engine.assign_ptt_key()
            engine.send_state()
            state.save()
        elif self.path == "/api/threshold":
            # {"on": bool} and/or {"db": -40}
            try:
                request = json.loads(body)
            except ValueError:
                request = None
            if not isinstance(request, dict):
                return self.send_json({"error": "bad request"}, 400)
            if "on" in request:
                engine.threshold = bool(request["on"])
            if "db" in request:
                try:
                    engine.threshold_db = min(max(float(request["db"]), -80.0), -5.0)
                except (TypeError, ValueError):
                    return self.send_json({"error": "bad request"}, 400)
            engine.send_state()
            state.save()
        elif self.path == "/api/gate-app":
            # {"app": "claude.exe", "name": "Claude"}; "" = any sound of the speakers
            try:
                request = json.loads(body)
            except ValueError:
                request = None
            if not isinstance(request, dict) or (request.get("app") and not valid_app(request["app"])):
                return self.send_json({"error": "bad request"}, 400)
            engine.gate_app = (request.get("app") or "").lower()
            engine.gate_name = str(request.get("name") or "")[:80] if engine.gate_app else ""
            engine.send_state()
            state.save()
        elif self.path == "/api/record":
            # Saves the last minute of audio, for investigating a problem.
            folder = os.path.join(HERE, "recordings")
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, time.strftime("%Y%m%d-%H%M%S") + ".npz")
            return self.send_json({"path": path, "seconds": engine.save_recent(path)})
        elif self.path == "/api/phone-start":
            engine.start_phone_app()
        elif self.path == "/api/quit":
            self.send_json({"ok": True})
            threading.Thread(target=quit_app, daemon=True).start()
            return
        else:
            return self.send_json({"error": "not found"}, 404)

        log.info("%s -> muted=%s aec=%s ns=%s", self.path, engine.muted, engine.aec, engine.ns)
        engine.send_state()
        state.bump()
        self.send_json(state.snapshot())


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    request_queue_size = 32

    def handle_error(self, request, client_address):
        # No console under pythonw: without this, handler errors vanish.
        if isinstance(sys.exc_info()[1], (ConnectionResetError, ConnectionAbortedError)):
            return   # the panel window was closed or reloaded: normal
        log.exception("request from %s failed", client_address)


PANEL_TITLE = "Микрофон телефона"     # the <title> of index.html


def find_panel_windows():
    """Handles of the open panel windows (normally one, or none)."""
    user32 = ctypes.windll.user32
    found = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def visit(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            title = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, title, 256)
            if title.value == PANEL_TITLE:
                kind = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(hwnd, kind, 64)
                if kind.value.startswith("Chrome_WidgetWin"):   # an Edge/Chrome app window
                    found.append(hwnd)
        return True

    user32.EnumWindows.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user32.EnumWindows(visit, None)
    return found


def find_panel_window():
    """Handle of the panel window if it is already open, else None."""
    found = find_panel_windows()
    return found[0] if found else None


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("screen", wintypes.RECT), ("work", wintypes.RECT),
                ("flags", wintypes.DWORD)]


def fit_on_screen(hwnd):
    """Brings a panel window that sticks out of its screen back inside, and
    makes one larger than the screen fit. Edge reopens the panel where it was
    closed; a few pixels past the edge of the screen cut it off on that side,
    and the panel looks off-centre. The caller's thread must be DPI-aware:
    every number here is in real pixels."""
    user32, dwm = ctypes.windll.user32, ctypes.windll.dwmapi
    user32.IsZoomed.argtypes = user32.IsIconic.argtypes = [ctypes.c_void_p]
    user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)]
    user32.MonitorFromWindow.restype = ctypes.c_void_p
    user32.MonitorFromWindow.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MONITORINFO)]
    user32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p] + [ctypes.c_int] * 4 + [ctypes.c_uint]
    dwm.DwmGetWindowAttribute.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                                          wintypes.DWORD]
    if user32.IsZoomed(hwnd) or user32.IsIconic(hwnd):
        return False                    # maximized or minimized: Windows places it
    window, seen, info = wintypes.RECT(), wintypes.RECT(), _MONITORINFO()
    info.size = ctypes.sizeof(info)
    # What is seen is smaller than the window: its resize borders are invisible.
    if (not user32.GetWindowRect(hwnd, ctypes.byref(window))
            or dwm.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(seen), ctypes.sizeof(seen))
            or not user32.GetMonitorInfoW(user32.MonitorFromWindow(hwnd, 2), ctypes.byref(info))):
        return False
    work = info.work                    # the screen without the taskbar
    width = min(seen.right - seen.left, work.right - work.left)
    height = min(seen.bottom - seen.top, work.bottom - work.top)
    left = min(max(seen.left, work.left), work.right - width)
    top = min(max(seen.top, work.top), work.bottom - height)
    if max(abs(left - seen.left), abs(top - seen.top), seen.right - seen.left - width,
           seen.bottom - seen.top - height) <= 1:
        return False                    # it is inside already (a snapped window may be 1 px off)
    user32.SetWindowPos(hwnd, None, left - (seen.left - window.left), top - (seen.top - window.top),
                        width + (seen.left - window.left) + (window.right - seen.right),
                        height + (seen.top - window.top) + (window.bottom - seen.bottom),
                        0x0014)         # SWP_NOZORDER | SWP_NOACTIVATE
    return True


def keep_panel_ours():
    """Makes the panel window, which Edge owns, this program's in the taskbar.

    Its identity: Edge gives the window its own application ID, so Windows
    shows it as a second button next to the pinned shortcut, calls it
    "Microsoft Edge" and pins Edge when asked to pin it. The window gets this
    program's ID instead (see taskbar.py), and again if Edge puts its own back.

    Its icon: Edge makes it from the page's favicon and scales it badly:
    ragged in the taskbar. The .ico has every size drawn properly, so it is
    set on the window itself, and again after Edge replaces it (a reload)."""
    user32 = ctypes.windll.user32
    user32.LoadImageW.restype = ctypes.c_void_p
    user32.LoadImageW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint,
                                  ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    user32.SendMessageTimeoutW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p,
                                           ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
                                           ctypes.c_void_p]
    path = os.path.join(HERE, "app.ico")
    # IMAGE_ICON, LR_LOADFROMFILE; kept for the life of the program
    icons = [(kind, user32.LoadImageW(None, path, 1, size, size, 0x10))
             for kind, size in ((1, 64), (0, 32))]          # ICON_BIG, ICON_SMALL
    if not all(icon for _, icon in icons):
        log.warning("cannot load %s for the panel window", path)
        icons = []
    command = '"{}" "{}"'.format(os.path.join(HERE, ".venv", "Scripts", "pythonw.exe"),
                                 os.path.join(HERE, "mic_server.py"))
    try:        # real pixels in this thread, for fit_on_screen
        user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))    # per-monitor, v2
    except AttributeError:
        pass                            # before Windows 10 1607: no such call
    failed, placed = set(), set()
    while not _stop.is_set():
        windows = find_panel_windows()
        placed &= set(windows)          # a closed window's handle may be used again
        for hwnd in windows:
            if hwnd not in placed:      # once: later the user may put it anywhere
                placed.add(hwnd)
                if fit_on_screen(hwnd):
                    log.info("panel window was partly off the screen: moved back")
            try:
                if taskbar.window_values(hwnd)[0] != taskbar.APP_ID:
                    taskbar.mark_window(hwnd, command, path + ",0", PANEL_TITLE)
            except OSError as error:        # e.g. the window closed meanwhile
                if hwnd not in failed:
                    failed.add(hwnd)
                    log.warning("cannot mark the panel window for the taskbar: %s", error)
            for kind, icon in icons:
                # WM_SETICON; a timeout, so a busy window cannot hold us up
                user32.SendMessageTimeoutW(hwnd, 0x0080, kind, icon, 0x0002, 500, None)
        # A new window is Edge's until it is marked, so look often while there
        # is none (it can also be opened by a second start of the program).
        _stop.wait(2.0 if windows else 0.2)


def focus_window(hwnd):
    user32 = ctypes.windll.user32
    for name in ("IsIconic", "ShowWindow", "SetForegroundWindow", "BringWindowToTop"):
        getattr(user32, name).argtypes = [ctypes.c_void_p] + ([ctypes.c_int] if name == "ShowWindow" else [])
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)          # SW_RESTORE
    # Windows only lets a program take the foreground right after user input;
    # a synthetic Alt tap counts as such and makes this reliable.
    user32.keybd_event(0x12, 0, 0, 0)
    user32.keybd_event(0x12, 0, 2, 0)
    user32.SetForegroundWindow(hwnd)
    user32.BringWindowToTop(hwnd)


def open_pc_window():
    """Shows the panel: brings the open window forward, or opens one."""
    existing = find_panel_window()
    if existing:
        focus_window(existing)
        return
    for exe in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Google\Chrome\Application\chrome.exe"):
        if os.path.exists(exe):
            subprocess.Popen([exe, f"--app={URL}", "--window-size=380,800"])
            return
    os.startfile(URL)


def close_pc_windows():
    """Closes the panel when the program ends: left open, it would only say
    that there is no connection, and look as if the program still ran."""
    user32 = ctypes.windll.user32
    user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p,
                                    ctypes.c_void_p]
    for hwnd in find_panel_windows():
        user32.PostMessageW(hwnd, 0x0010, None, None)       # WM_CLOSE


def fail(message):
    log.error(message)
    ctypes.windll.user32.MessageBoxW(None, message, "Микрофон телефона", 0x10)


# ----------------------------------------------------------------- tray icon

_stop = threading.Event()
_relaunch = threading.Event()   # set when the program should start itself again
_tray = None


def quit_app():
    """Ends the program from any thread (tray menu, panel button)."""
    _stop.set()
    if _tray:
        _tray.stop()


def tray_image(color):
    from PIL import Image, ImageDraw
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((2, 2, 62, 62), fill=color)
    white = (255, 255, 255, 255)
    draw.rounded_rectangle((25, 12, 39, 38), radius=7, fill=white)      # capsule
    draw.arc((18, 20, 46, 46), start=0, end=180, fill=white, width=4)   # cradle
    draw.line((32, 46, 32, 53), fill=white, width=4)                    # stand
    draw.line((24, 53, 40, 53), fill=white, width=4)
    return image


def tray_status():
    engine = state.engine
    if not engine.streaming:
        if engine.pairing:
            return (245, 158, 11, 255), "подтвердите доступ на телефоне"
        if engine.phone_stopped:
            return (91, 100, 114, 255), "остановлен на телефоне"
        return (91, 100, 114, 255), "телефон не найден"
    if engine.muted:
        return (239, 68, 68, 255), "микрофон выключен"
    return (34, 197, 94, 255), "вас слышно"


def run_tray():
    """Shows the tray icon and blocks until the program is asked to quit."""
    global _tray
    import pystray

    def toggle(icon, item):
        engine = state.engine
        engine.muted = not engine.muted
        engine.send_state()
        state.bump()

    color, text = tray_status()
    _tray = pystray.Icon("phone-mic", tray_image(color), "Микрофон телефона: " + text, menu=pystray.Menu(
        pystray.MenuItem("Открыть пульт", lambda icon, item: open_pc_window(), default=True),
        pystray.MenuItem(lambda item: "Включить микрофон" if state.engine.muted else "Выключить микрофон",
                         toggle),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Выход", lambda icon, item: quit_app()),
    ))

    def follow():
        seen = None
        while not _stop.is_set():
            status = tray_status()
            if status != seen:
                seen = status
                _tray.icon = tray_image(status[0])
                _tray.title = "Микрофон телефона: " + status[1]
                _tray.update_menu()
            with state.cond:
                state.cond.wait(1.0)

    threading.Thread(target=follow, daemon=True).start()
    _tray.run()


def main():
    try:
        server = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        open_pc_window()  # already running: just show the panel again
        return

    # scrcpy (and its adb) is needed only for the cable; Wi-Fi works without it.
    adb = jar = version = folder = None
    scrcpy = find_scrcpy()
    if scrcpy:
        folder = os.path.dirname(scrcpy)
        adb = os.path.join(folder, "adb.exe")
        jar = os.path.join(folder, "scrcpy-server")
        if os.path.exists(adb) and os.path.exists(jar):
            version = scrcpy_version(scrcpy)
        else:
            log.warning("no adb.exe or scrcpy-server in %s: cable disabled", folder)
            adb = jar = None

    saved = load_settings()
    engine = Engine(adb, jar, version, panel_url=URL, panel_port=PORT, on_change=state.bump)
    engine.aec = bool(saved.get("aec", True))
    engine.ns = bool(saved.get("ns", True))
    engine.gate = bool(saved.get("gate", False))   # pause mode is opt-in
    engine.listen = bool(saved.get("listen", False))
    if valid_app(saved.get("listen_app")):
        engine.listen_app = saved["listen_app"]
        engine.listen_name = str(saved.get("listen_name", ""))[:80]
    left = saved.get("sound_applied")
    if left == "" or valid_app(left):
        engine.sound_leftover = left
    key = saved.get("ptt_key")
    if isinstance(key, int) and 3 <= key <= 254:
        engine.ptt_key = key
        engine.ptt = bool(saved.get("ptt", False))
    engine.threshold = bool(saved.get("threshold", False))
    try:
        engine.threshold_db = min(max(float(saved.get("threshold_db", -40.0)), -80.0), -5.0)
    except (TypeError, ValueError):
        pass
    if valid_app(saved.get("gate_app")):
        engine.gate_app = saved["gate_app"]
        engine.gate_name = str(saved.get("gate_name", ""))[:80]
    engine.pc_id = saved.get("pc_id") or secrets.token_hex(16)
    keys = saved.get("keys")
    engine.keys = dict(keys) if isinstance(keys, dict) else {}
    state.engine = engine
    engine.on_settings = state.save
    engine.on_stuck = lambda: (_relaunch.set(), quit_app())
    state.save()
    if adb:
        log.info("started, scrcpy %s in %s", version, folder)
    else:
        log.info("started without scrcpy: Wi-Fi only")
    engine.start()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=keep_panel_ours, daemon=True).start()
    if "--no-window" not in sys.argv:
        open_pc_window()
    try:
        try:
            run_tray()
        except Exception:
            log.exception("tray icon unavailable; quit from the panel instead")
            _stop.wait()
    finally:
        if not _relaunch.is_set():      # a restart keeps the panel: it reconnects
            close_pc_windows()
        server.shutdown()
        with state.cond:
            state.running = False
            state.cond.notify_all()
        engine.stop()
        # Otherwise the page left open on the phone keeps knocking on a closed
        # port, and every attempt stalls the USB link for a couple of seconds.
        if adb:
            try:
                subprocess.run([adb, "reverse", "--remove", f"tcp:{PORT}"], capture_output=True,
                               timeout=15, creationflags=NO_WINDOW)
            except (OSError, subprocess.TimeoutExpired):
                pass
        server.server_close()
        log.info("stopped")
        if _relaunch.is_set():
            relaunch()


def relaunch():
    """Starts a fresh copy of the program after the audio loop hung. Gives up
    after a few tries in a row, so a lasting fault does not loop forever."""
    tries = 0
    for arg in sys.argv:
        if arg.startswith("--restarts="):
            tries = int(arg.split("=", 1)[1])
    if tries >= 3:
        fail("Обработка звука зависает снова и снова. Перезапустите программу; "
             "подробности в phone-mic.log")
        return
    log.info("starting the program again (restart %d)", tries + 1)
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "--no-window",
                      f"--restarts={tries + 1}"], cwd=HERE)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception("fatal")
        raise
