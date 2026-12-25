# VoiceBridge — Windows desktop app

VoiceBridge routes either a pre-recorded voice track or your live microphone to one virtual microphone device. During playback, the recording is sent to the virtual output. When you pause or stop, VoiceBridge automatically switches to live-microphone pass-through. Meet keeps using the same selected microphone throughout.

## What you need

- Windows 10 or 11 (64-bit)
- Python 3.11 (64-bit) to run from source, or build the executable with `build_windows.bat`
- VB-Audio **VB-CABLE** virtual audio driver

## 1. Install the virtual cable

1. Download VB-CABLE from the [official VB-Audio page](https://vb-audio.com/Cable/).
2. Extract the ZIP file.
3. Right-click the setup program and choose **Run as administrator**.
4. Restart Windows after installation.

VB-CABLE creates two endpoints:

- **CABLE Input** — a playback/output device. VoiceBridge sends audio here.
- **CABLE Output** — a recording/input device. Google Meet receives audio from here.

## 2. Run VoiceBridge

1. Install Python 3.11 (64-bit) from [python.org](https://www.python.org/downloads/windows/).
2. Extract this folder somewhere writable.
3. Double-click `run_windows.bat`. The first run creates a virtual environment and installs the required packages.
4. In VoiceBridge, choose your physical microphone as **Live microphone**.
5. Choose **CABLE Input (VB-Audio Virtual Cable)** as **Virtual output**.
6. Click **Connect audio devices**.
7. Choose your MP3/WAV/etc. and press **Play recording**.

## 3. Set Google Meet

In Google Meet, open **Settings → Audio → Microphone** and select:

**CABLE Output (VB-Audio Virtual Cable)**

Do not select your physical microphone in Meet while using VoiceBridge, or Meet will bypass the app. Keep your normal speakers/headphones as Meet's speaker output to avoid feedback.

## Presentation controls

- **Play** — sends the recording to Meet.
- **Pause** — immediately routes your live microphone to Meet; the recording position is retained.
- **Resume** — continues the recording from the paused position.
- **Stop** — returns to live microphone and resets the recording to the beginning.
- **Seek bar** — jump to a position in the recording.
- **Playback level** — adjust only the recording volume.
- **Mix live microphone** — optional; when enabled, the physical microphone is mixed in during playback too.

The app does not add EQ, compression, reverb, denoising, or voice effects. It decodes the selected audio to 48 kHz mono float PCM for consistent delivery to the virtual cable.

## Build a standalone Windows app

Double-click `build_windows.bat` on a Windows machine with Python 3.11 (64-bit). PyInstaller will create:

`dist\VoiceBridge\VoiceBridge.exe`

The build is a folder-based distribution so the included audio decoder and Qt runtime are bundled alongside the executable.

## Audio quality notes

VoiceBridge preserves the decoded recording signal as much as possible; it cannot make a recording literally identical to a live microphone. The result also depends on the original recording, the virtual driver, Windows audio settings, and Meet's own audio processing. For the cleanest result, use a well-recorded WAV or a high-bitrate MP3, avoid clipping, and keep Windows and Meet input levels sensible. If Meet's noise cancellation removes parts of the recording, test its audio processing settings before the presentation.

## Troubleshooting

- **CABLE Input/Output are missing:** reinstall VB-CABLE as administrator and restart Windows, then use Refresh in VoiceBridge.
- **No sound reaches Meet:** check that VoiceBridge's output is CABLE Input and Meet's microphone is CABLE Output.
- **Microphone does not pass through:** check the physical microphone selection and Windows microphone privacy permissions.
- **Device cannot open at 48 kHz:** close other apps using the microphone/cable, check Windows Sound device format settings, and reconnect.
- **Feedback/echo:** use headphones and keep Meet's speaker output on your normal headset/speakers, not on CABLE Input.

## Privacy

VoiceBridge processes the selected audio locally. It does not upload recordings or microphone audio, and it has no network features.
