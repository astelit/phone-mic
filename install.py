"""Installs Phone Mic for the current user, like a regular program: the icon,
shortcuts on the desktop and in the Start menu, and an entry in "Installed
apps" (Settings > Apps) that removes them again. The shortcut is named in the
language of this Windows: English, Ukrainian or Russian.

Nothing new is executed: the shortcuts start the signed pythonw.exe of this
folder's .venv, so Windows Smart App Control lets the program run.

    python install.py            install or update
    python install.py --remove   remove the shortcuts and the entry
"""
import ctypes
import os
import subprocess
import sys
import winreg

from PIL import Image, ImageDraw

import taskbar

HERE = os.path.dirname(os.path.abspath(__file__))

# The program's name and this script's messages, by the language of Windows.
TEXTS = {
    "en": {"name": "Phone Mic", "desc": "A phone as a microphone for Windows",
           "missing": "Not found: {}", "shortcut": "shortcut:",
           "done": "done: the program is on the desktop, in the Start menu and in Windows' list of apps",
           "removed": "removed the shortcut:",
           "left": "The shortcuts and the entry are removed. The program itself is still in {}"},
    "uk": {"name": "Мікрофон телефона", "desc": "Телефон як мікрофон для Windows",
           "missing": "Не знайдено {}", "shortcut": "ярлик:",
           "done": "готово: програма є на робочому столі, у «Пуску» та у списку застосунків Windows",
           "removed": "видалено ярлик:",
           "left": "Ярлики й запис видалено. Сама програма залишилася в папці {}"},
    "ru": {"name": "Микрофон телефона", "desc": "Телефон как микрофон для Windows",
           "missing": "Не найден {}", "shortcut": "ярлык:",
           "done": "готово: программа есть на рабочем столе, в «Пуске» и в списке приложений Windows",
           "removed": "удалён ярлык:",
           "left": "Ярлыки и запись удалены. Сама программа осталась в папке {}"},
}


def language():
    """"uk", "ru" or "en" (everything else), from the language Windows is shown in."""
    try:
        primary = ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF
    except (AttributeError, OSError):
        return "en"
    return {0x22: "uk", 0x19: "ru"}.get(primary, "en")


T = TEXTS[language()]
NAME = T["name"]
ICON = os.path.join(HERE, "app.ico")
PNG = os.path.join(HERE, "icon.png")
PYTHONW = os.path.join(HERE, ".venv", "Scripts", "pythonw.exe")
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\PhoneMic"
NO_WINDOW = 0x08000000


def draw_icon(size=256):
    """Green rounded square with a white microphone, drawn 4x larger and
    scaled down for smooth edges."""
    s = size * 4
    image = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    # Vertical gradient, light green at the top to deep green at the bottom.
    top, bottom = (52, 211, 120), (21, 128, 61)
    gradient = Image.new("RGBA", (1, s))
    for y in range(s):
        t = y / (s - 1)
        gradient.putpixel((0, y), tuple(round(a + (b - a) * t) for a, b in zip(top, bottom)) + (255,))
    gradient = gradient.resize((s, s))
    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, s - 1, s - 1), radius=s * 0.22, fill=255)
    image.paste(gradient, (0, 0), mask)

    draw = ImageDraw.Draw(image)
    white = (255, 255, 255, 255)
    u = s / 24                                     # same geometry as the panel's icon
    draw.rounded_rectangle((9 * u, 3.5 * u, 15 * u, 14 * u), radius=3 * u, fill=white)
    width = round(1.9 * u)
    draw.arc((5.5 * u, 4.5 * u, 18.5 * u, 17.5 * u), start=0, end=180, fill=white, width=width)
    draw.line((12 * u, 17.5 * u, 12 * u, 20.5 * u), fill=white, width=width)
    draw.rounded_rectangle((8.3 * u, 19.6 * u, 15.7 * u, 21.5 * u), radius=width / 2, fill=white)
    return image.resize((size, size), Image.LANCZOS)


def make_icons():
    big = draw_icon(256)
    big.save(ICON, sizes=[(16, 16), (20, 20), (24, 24), (32, 32), (40, 40), (48, 48),
                          (64, 64), (128, 128), (256, 256)])
    draw_icon(192).save(PNG)


def folders():
    """Desktop and Start menu folders, as Windows reports them (they may be
    redirected, e.g. to OneDrive)."""
    script = ("[Environment]::GetFolderPath('Desktop'); "
              "[Environment]::GetFolderPath('Programs')")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True,
                         text=True, encoding="utf-8", creationflags=NO_WINDOW).stdout.split("\n")
    return [line.strip() for line in out if line.strip()]


def shortcut_paths(names=(NAME,)):
    return [os.path.join(folder, name + ".lnk") for folder in folders() for name in names]


def other_shortcuts():
    """Shortcuts under the name in another language: an earlier install, or
    Windows switched to another language since."""
    others = [texts["name"] for texts in TEXTS.values() if texts["name"] != NAME]
    return [path for path in shortcut_paths(others) if os.path.exists(path)]


def make_shortcut(path):
    # WScript.Shell through PowerShell; values go in as environment variables,
    # so no quoting of paths with spaces or Cyrillic is needed.
    env = dict(os.environ, LNK=path, TARGET=PYTHONW, ARGS=f'"{os.path.join(HERE, "mic_server.py")}"',
               WORKDIR=HERE, ICON=ICON + ",0", DESC=T["desc"])
    script = ("$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK); "
              "$s.TargetPath = $env:TARGET; $s.Arguments = $env:ARGS; "
              "$s.WorkingDirectory = $env:WORKDIR; $s.IconLocation = $env:ICON; "
              "$s.Description = $env:DESC; $s.Save()")
    subprocess.run(["powershell", "-NoProfile", "-Command", script], check=True, env=env,
                   creationflags=NO_WINDOW)
    taskbar.mark_shortcut(path)         # same taskbar button as the open panel


def register():
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as key:
        python = os.path.join(HERE, ".venv", "Scripts", "python.exe")
        values = {
            "DisplayName": NAME,
            "DisplayIcon": ICON,
            "Publisher": "Phone Mic",
            "DisplayVersion": "1.2.1",
            "InstallLocation": HERE,
            "UninstallString": f'"{python}" "{os.path.abspath(__file__)}" --remove',
        }
        for name, value in values.items():
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        for name in ("NoModify", "NoRepair"):
            winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, 1)


def install():
    if not os.path.exists(PYTHONW):
        sys.exit(T["missing"].format(PYTHONW))
    make_icons()
    for path in other_shortcuts():
        os.remove(path)                 # one shortcut, in the current language
    for path in shortcut_paths():
        make_shortcut(path)
        print(T["shortcut"], path)
    register()
    print(T["done"])


def remove():
    for path in shortcut_paths() + other_shortcuts():
        if os.path.exists(path):
            os.remove(path)
            print(T["removed"], path)
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY)
    except FileNotFoundError:
        pass
    print(T["left"].format(HERE))


if __name__ == "__main__":
    remove() if "--remove" in sys.argv else install()
