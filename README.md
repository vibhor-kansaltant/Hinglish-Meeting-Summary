# Zoom & Teams Meeting Transcriber

Automatically detects when you join a Zoom or Microsoft Teams meeting, records **both sides** of the conversation, transcribes them locally with Whisper, labels who spoke (`Me` / `Them`), and adds an AI summary — all silently from the system tray.

---

## Versions

Download either from the [Releases page](https://github.com/vibhor-kansaltant/Hinglish-Meeting-Summary/releases):

| Version | Best for | Notes |
|---|---|---|
| **v2.1** (this) | PCs with an NVIDIA GPU (works on CPU too) | faster-whisper `large-v3-turbo`, both sides captured with no extra setup, Me/Them labels, light on RAM |
| **v1.0** | Original setup | OpenAI Whisper `medium` on CPU; needs VB-Cable to capture the other side |

---

## Features

- **Auto-detection** — recording starts when you join a call and stops when you leave.
- **Both sides of the call, no setup** — your mic plus whatever your speakers/headphones play (Windows WASAPI loopback). No VB-Cable, no Stereo Mix, no Zoom/Teams audio settings to change.
- **Speaker labels** — `Me:` (your mic) and `Them:` (everyone else), merged in time order. Lines where your mic only picked up the speakers are removed.
- **faster-whisper `large-v3-turbo`** — near large-v3 accuracy, runs on the NVIDIA GPU (~25× real time). Falls back to `small` on CPU if no GPU is available.
- **Clean output** — Silero VAD skips silence, language is restricted to English/Hindi, and low-confidence guesses are dropped, so no "Thanks for watching!" or random-language hallucinations.
- **Natural cuts** — audio is split at pauses (12–40 s), not mid-sentence.
- **AI summary** — Claude Haiku 4.5 writes a Fireflies-style summary at the end (needs `ANTHROPIC_API_KEY`).
- **Light on your PC** — the tray app only watches for meetings (no ML loaded). A separate worker process loads the model when a meeting starts, runs at below-normal priority, and exits afterwards so all RAM/VRAM is freed.

---

## Install

1. Python 3.10+ ([python.org](https://python.org), tick **Add Python to PATH**)
2. Double-click **`INSTALL.bat`** — installs packages and creates the Desktop shortcut
3. Optional: copy `config.env.example` to `config.env` and fill in:
   - `ANTHROPIC_API_KEY` to get AI summaries (or set it as a Windows user environment variable)
   - `MY_NAME` so the summary refers to you by name instead of "Me"

First meeting downloads the `large-v3-turbo` model (~1.6 GB, one time).

Check everything works:
```
python zoom_transcriber.py --selftest
```
It plays a short tone and reports how much audio the mic and the loopback captured, then times the model.

---

## Usage

Launch **Zoom Transcriber** from the Desktop/taskbar — it runs in the system tray. Right-click the tray icon:

| Menu item | Meaning |
|---|---|
| `Waiting for meeting...` | Idle, watching for a meeting |
| `Recording: Zoom` / `Recording: Teams` | Recording and transcribing |
| `Saving transcript...` | Meeting ended, finishing transcript + summary |
| **Open Transcripts Folder** | Opens `Documents\ZoomTranscripts` |
| **Quit** | Stops the app (finishes any in-progress transcript first) |

Transcripts are saved as `zoom_transcript_YYYYMMDD_HHMMSS.txt` / `teams_transcript_...txt`:
```
Teams Meeting Transcript
Started : 2026-12-22 14:30:00
Model   : faster-whisper/large-v3-turbo
Speakers: Me = microphone, Them = meeting audio
================================================================

[14:30:35] Them: Good morning, let's get started.
[14:30:41] Me: Haan, maine proposal dekha tha, looks good to me.
...
```

Lines are appended live during the meeting; when it ends, the file is rewritten in time order with the summary added.

---

## Troubleshooting

- **"Them" lines missing** — the app records your *default* playback device. If you switch speakers/headphones mid-meeting, the new device is picked up from the next meeting. Run `--selftest` to check.
- **Meeting not detected** — Zoom: detected via `CptHost.exe` (only exists during a call). Teams: detected via window titles / an active Teams audio session.
- **Something went wrong** — see `transcriber.log` in the app folder.
- **Different model** — `pythonw tray_app.py --model large-v3` (slightly more accurate, heavier) or `--model medium`.

---

## Privacy

Audio is transcribed **locally**. Only the finished text transcript is sent to the Anthropic API for the summary, and only if `ANTHROPIC_API_KEY` is set.

---

## Files

| File | Description |
|---|---|
| `INSTALL.bat` | One-click installer |
| `tray_app.py` | System tray launcher (what the shortcut runs) |
| `zoom_transcriber.py` | Meeting detection, audio capture, transcription, summary |
| `create_icon.py` / `update_shortcuts.py` | Create / refresh the shortcuts |
| `run.bat` | Terminal launcher (for debugging) |
