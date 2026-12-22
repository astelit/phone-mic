# Phone Mic

**English** | [Українська](README.uk.md) | [Русский](README.ru.md)

Turns an Android phone into a microphone for a Windows computer. It works over
Wi-Fi, and over a cable when Wi-Fi does not suit.

The main feature: the sound of the computer's speakers does not get into the
microphone. Music is playing, a video is running, a voice assistant is talking -
you are heard and the speakers are not, even when you talk right over them. A
small neural network does this. It runs on the computer itself, with no
internet.

What it does:

- a microphone called **CABLE Output** appears in the system; you can choose it
  in Discord, games, OBS, voice assistants and anywhere else;
- there is a control panel on the computer and a button on the phone: turn the
  microphone on and off, echo cancellation, noise suppression (lets only a voice
  through) and "pause while a program plays";
- the sound of one program on the computer can play in the phone's headphones
  or on the phone's speaker;
- push to talk and a loudness threshold for the microphone;
- no clouds and no accounts, everything stays at home.

The panel and the phone app are in Russian for now. This page gives the Russian
names of the switches next to their English meaning.

## Install the app on the phone

Point the phone's camera at the code and download the app:

<img src="qr-apk.svg" width="200" alt="QR code: download PhoneMic.apk">

Or download **PhoneMic.apk** from the
[Releases](https://github.com/astelit/phone-mic/releases/latest) page. On the
first install the phone asks for permission to install apps from the browser -
allow it.

The same QR code is shown in the program on the computer until the phone is
found.

Android 8 or newer is needed.

## Install the program on the computer

You need Windows 10/11 and Python 3.11 or newer (https://www.python.org).

1. Install **VB-CABLE** (a free virtual cable): https://vb-audio.com/Cable/
   Restart the computer after installing it.
2. Download this repository: the green Code button, then Download ZIP. Unpack
   it, for example, to `C:\PhoneMic`.
3. Open PowerShell in that folder and run these one after another:

   ```powershell
   py -m venv .venv
   ```

   ```powershell
   .venv\Scripts\pip install -r requirements.txt
   ```

   ```powershell
   .venv\Scripts\python install.py
   ```

   "Phone Mic" appears on the desktop and in the Start menu, named in the
   language of your Windows. You can pin it to the taskbar like any program.

## Connecting

### Over Wi-Fi (the main way)

The phone and the computer must be in the same home network. The computer may
be wired to the router and the phone on Wi-Fi, as long as it is one router.

1. Start "Phone Mic" on the computer.
2. Open the app on the phone.
3. The first time, the phone asks whether this computer may connect. Tap
   "Разрешить" (Allow). After that everything connects by itself.

The sound is not compressed, so the quality over Wi-Fi is the same as over the
cable.

### Over a cable (when Wi-Fi does not suit)

For example, the phone and the computer are in different networks, or the Wi-Fi
is weak.

1. Turn on developer mode and **USB debugging** on the phone. Usually:
   Settings -> About phone -> tap "Build number" seven times, then
   Settings -> Developer options -> USB debugging.
2. Install **scrcpy**; the program takes `adb` from it:

   ```powershell
   winget install Genymobile.scrcpy
   ```

3. Plug in the cable and allow debugging for this computer on the phone.

The program then opens the app on the phone and connects it by itself.

## A program's sound on the phone

You can send the sound of one program on the computer (a voice assistant,
Discord, a browser) to headphones connected to the phone. The microphone is
still the phone's, and the game and music keep playing on the speakers.

1. Connect headphones to the phone (Bluetooth or wired).
2. In the panel on the computer or in the phone app turn on "Звук компьютера в
   наушники" (computer sound to headphones) and choose the program.

While the sound goes to the headphones, that program is almost silent on the
speakers. Take the headphones off and it returns to the speakers by itself. The
headphones stay in their good mode (stereo, like music); the delay is about
0.2-0.3 seconds. Windows 10 version 2004 or newer is needed.

Without headphones the same program plays on the phone's speaker, like a
speakerphone call: the phone takes its own speaker out of the microphone. This
way you can talk to a voice assistant with the phone in front of you.

## Pause, push to talk and threshold

- **Пауза, пока звучит программа** (pause while a program plays). The microphone
  is silent while the speakers play. You can choose one program: then game music
  does not pause the microphone, and the assistant's voice does.
- **Говорить по клавише** (push to talk). The microphone is heard only while a
  chosen key or mouse button is held on the computer. It works in games too.
  The key overrides the pause.
- **Порог микрофона** (microphone threshold). Anything quieter than the chosen
  level is not sent.

- **Sound off** (the speaker icon next to the microphone in the phone app). One
  tap silences the chosen program on the computer, or the whole computer if no
  program is chosen, together with the microphone. Turning the microphone back
  on brings the sound back.

Every switch is both in the panel on the computer and in the phone app. Make the
panel's window narrow and it turns into a strip of icons: the big button and a
tile for each switch, lit while it is on.

## Security

- The panel opens only on this computer; other devices in the network and
  websites in the browser have no access to it.
- Pairing works like Bluetooth headphones: the phone gives a key once to the
  computer you allowed. Later the computer proves it knows the key, and the key
  itself no longer travels over the network. Someone else's computer cannot
  connect to your phone.
- **Sound over Wi-Fi is not encrypted.** At home this is fine; in someone
  else's network (a cafe, a dormitory, an office) connect with the cable.
- Nothing is sent to the internet. Test recordings are made only if you turn
  them on yourself, and they stay in the `recordings` folder.

## How it works

The phone sends the microphone's sound to the computer (48 kHz, uncompressed).
The program on the computer listens to what the speakers play at the same time
and subtracts it from the microphone:

1. **DTLN-aec** - a small neural network for echo cancellation (MIT, University
   of Oldenburg). It runs on plain numpy (`tflite_numpy.py`), without TensorFlow
   and without third-party .dll files, so Windows does not block it;
2. a spectral filter (`aec.py`) removes what is left of the echo and the noise;
3. the "voice only" mode silences everything that does not sound like speech.

The finished sound goes to VB-CABLE, and from there to any program as an
ordinary microphone.

## Build the phone app yourself

`android\build.ps1` builds the APK without Gradle. It needs JDK 17 and the
Android SDK (platform 34, build-tools 34) in the `android\.toolchain` folder.

## License

Copyright (c) 2026 astelit.

Phone Mic is free software under the GNU General Public License, version 3
(GPL-3.0), see [LICENSE](LICENSE). You may use it, study it, change it and
share it; if you distribute a changed version, it must stay open under the
same license. It comes with no warranty.

The DTLN-aec models are under the MIT license, see [models/dtln_aec/LICENSE](models/dtln_aec/LICENSE).
