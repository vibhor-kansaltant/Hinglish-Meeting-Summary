#!/usr/bin/env python3
"""
Zoom & Teams Meeting Transcriber
================================
Watches for a Zoom/Teams meeting. When one starts, a short-lived worker process
records your mic ("Me") and the speaker output ("Them", via WASAPI loopback),
transcribes both locally with faster-whisper (large-v3-turbo on the GPU), and
writes a speaker-labelled transcript plus a Claude summary to
~/Documents/ZoomTranscripts/. The worker exits when the meeting ends, so the
model is only in RAM/VRAM during meetings.

Usage:
    python zoom_transcriber.py [--model large-v3-turbo] [--output DIR]
    python zoom_transcriber.py --selftest
"""

import argparse
import difflib
import importlib.util
import logging
import logging.handlers
import multiprocessing as mp
import os
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import psutil

APP_DIR = Path(__file__).resolve().parent
DEFAULT_OUTPUT = Path.home() / "Documents" / "ZoomTranscripts"
DEFAULT_MODEL = "large-v3-turbo"   # GPU model (best accuracy / speed)
CPU_MODEL = "small"                # fallback when no usable GPU — keeps CPU load low
SAMPLE_RATE = 16_000               # Whisper expects 16 kHz mono
POLL_INTERVAL = 5                  # seconds between meeting checks

# Audio is cut at natural pauses: once a buffer holds MIN_CHUNK seconds and the
# last PAUSE seconds are quiet, it is transcribed. MAX_CHUNK forces a cut at the
# quietest point so long monologues still stream out.
MIN_CHUNK, MAX_CHUNK, PAUSE = 12.0, 40.0, 0.6
MIN_SPEECH_RMS = 0.002   # speaker echo on the laptop mic measures ~0.0005; real speech ~0.01+

# Minimal Hinglish prompt — nudges Whisper to Roman-script Hindi
HINGLISH_PROMPT = "Theek hai. Haan."
HALLUCINATIONS = re.compile(
    r"\s*\b(?:thanks|thank you) for watching\b[.!]*|\s*\b(?:please |like and )?subscribe\b[.!]*",
    re.IGNORECASE,
)

ZOOM_IN_MEETING_PROCESS = "CptHost.exe"   # Zoom spawns this only during a meeting
TEAMS_PROCESSES = {"Teams.exe", "ms-teams.exe"}

log = logging.getLogger("transcriber")


def setup_logging():
    """Log to transcriber.log (pythonw has no console) and to stdout when present."""
    if log.handlers:
        return
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(process)d] %(levelname)s %(message)s", "%H:%M:%S")
    fh = logging.handlers.RotatingFileHandler(
        APP_DIR / "transcriber.log", maxBytes=1_000_000, backupCount=1, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    if sys.stdout:
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        log.addHandler(sh)


# ── Audio capture ─────────────────────────────────────────────────────────────
class Source:
    """One audio stream (mic or loopback), buffered and cut at natural pauses."""

    def __init__(self, label: str, rate: int, channels: int):
        self.label, self.rate, self.channels = label, rate, channels
        self._blocks: list = []             # (arrival_time, raw bytes) from the audio thread
        self._lock = threading.Lock()
        self.buf = np.zeros(0, np.float32)  # pending mono audio at native rate
        self.t0 = 0.0                       # wall-clock time of buf[0]
        self.last_data = time.time()

    def callback(self, in_data, frame_count, time_info, status):
        with self._lock:
            self._blocks.append((time.time(), in_data))
        return (None, 0)  # paContinue

    def _pull(self):
        with self._lock:
            blocks, self._blocks = self._blocks, []
        if not blocks:
            return
        audio = np.frombuffer(b"".join(b for _, b in blocks), np.float32)
        audio = audio.reshape(-1, self.channels).mean(axis=1)
        if not len(self.buf):
            first_t, first_b = blocks[0]
            self.t0 = first_t - len(first_b) / (4 * self.channels * self.rate)
        self.buf = np.concatenate([self.buf, audio])
        self.last_data = blocks[-1][0]

    def take(self, final: bool = False):
        """Return (start_time, 16 kHz audio) when a chunk is ready, else None."""
        self._pull()
        n, r = len(self.buf), self.rate
        if n < r:  # under 1 s — keep buffering unless the meeting is over
            if final:
                self.buf = self.buf[:0]
            return None

        cut = None
        stalled = time.time() - self.last_data > 2.0   # loopback goes quiet when nothing plays
        if final or stalled:
            cut = n
        elif n >= MIN_CHUNK * r:
            tail = self.buf[-int(PAUSE * r):]
            if _rms(tail) < max(0.004, 0.15 * _rms(self.buf)):
                cut = n
            elif n >= MAX_CHUNK * r:
                cut = _quietest_point(self.buf, r, search_from=n - int(10 * r))
        if cut is None:
            return None

        chunk, t0 = self.buf[:cut], self.t0
        self.buf, self.t0 = self.buf[cut:], self.t0 + cut / r
        return t0, _resample(chunk, r)


def _rms(a: np.ndarray) -> float:
    return float(np.sqrt(np.mean(a * a))) if len(a) else 0.0


def _quietest_point(a: np.ndarray, rate: int, search_from: int) -> int:
    win = int(0.1 * rate)
    seg = a[search_from:]
    seg = seg[: len(seg) - len(seg) % win].reshape(-1, win)
    return search_from + int(np.argmin((seg * seg).mean(axis=1))) * win + win // 2


def _resample(a: np.ndarray, rate: int) -> np.ndarray:
    if rate == SAMPLE_RATE:
        return a.astype(np.float32)
    from math import gcd
    from scipy.signal import resample_poly
    g = gcd(SAMPLE_RATE, rate)
    return resample_poly(a, SAMPLE_RATE // g, rate // g).astype(np.float32)


class Recorder:
    """Default mic + true WASAPI loopback of the default speakers (no VB-Cable needed)."""

    def __init__(self):
        self._pa = None
        self._streams = []
        self.sources: list[Source] = []

    def start(self):
        import pyaudiowpatch as pyaudio
        self._pa = pa = pyaudio.PyAudio()
        wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        devices = [("Me", pa.get_device_info_by_index(wasapi["defaultInputDevice"]))]
        try:
            devices.append(("Them", pa.get_default_wasapi_loopback()))
        except Exception as exc:
            log.warning("No WASAPI loopback device — recording mic only: %s", exc)

        for label, dev in devices:
            rate, ch = int(dev["defaultSampleRate"]), dev["maxInputChannels"]
            src = Source(label, rate, ch)
            try:
                stream = pa.open(format=pyaudio.paFloat32, channels=ch, rate=rate, input=True,
                                 input_device_index=dev["index"], frames_per_buffer=rate // 10,
                                 stream_callback=src.callback)
                stream.start_stream()
            except Exception as exc:
                log.warning("Could not open %s (%s): %s", label, dev["name"], exc)
                continue
            self._streams.append(stream)
            self.sources.append(src)
            log.info("Capturing %s from %s @ %d Hz", label, dev["name"], rate)

    def stop(self):
        for s in self._streams:
            try:
                s.stop_stream()
                s.close()
            except Exception:
                pass
        self._streams.clear()
        if self._pa:
            self._pa.terminate()
            self._pa = None


# ── Speech-to-text ────────────────────────────────────────────────────────────
def _add_cuda_dlls():
    """Let CTranslate2 find cuBLAS/cuDNN from an installed torch or nvidia-* wheel, without importing torch."""
    for pkg, sub in (("torch", "lib"), ("nvidia.cublas", "bin"), ("nvidia.cudnn", "bin")):
        try:
            spec = importlib.util.find_spec(pkg)
        except (ImportError, ValueError):
            continue
        if spec and spec.submodule_search_locations:
            d = Path(list(spec.submodule_search_locations)[0]) / sub
            if d.is_dir():
                os.add_dll_directory(str(d))


def load_model(name: str):
    from faster_whisper import WhisperModel
    try:
        _add_cuda_dlls()
        model = WhisperModel(name, device="cuda", compute_type="int8_float16")
        list(model.transcribe(np.zeros(SAMPLE_RATE, np.float32))[0])  # warm-up: fails fast if cuDNN is missing
        log.info("Whisper %s on GPU", name)
        return model
    except Exception as exc:
        log.warning("GPU unavailable (%s) — using %s on CPU", exc, CPU_MODEL)
        return WhisperModel(CPU_MODEL, device="cpu", compute_type="int8", cpu_threads=4)


def clean(text: str) -> str:
    """Strip Whisper hallucinations; drop lines that are only the prompt echoed back."""
    text = HALLUCINATIONS.sub("", text).strip()
    if set(re.findall(r"[a-z]+", text.lower())) <= {"theek", "hai", "haan", "you"}:
        return ""
    return text


def transcribe(model, audio: np.ndarray, t0: float, speaker: str) -> list[tuple[float, str, str]]:
    """Return [(wall_time, speaker, text)], one entry per run of speech without long gaps."""
    # Pick English or Hindi only — free auto-detect turns faint audio into
    # Vietnamese/Japanese hallucinations
    _, _, probs = model.detect_language(audio, vad_filter=True)
    probs = dict(probs)
    language = "hi" if probs.get("hi", 0) > probs.get("en", 0) else "en"
    segments, _ = model.transcribe(
        audio,
        language=language,
        initial_prompt=HINGLISH_PROMPT,
        vad_filter=True,                  # Silero VAD skips silence → no hallucinated filler
        vad_parameters={"min_silence_duration_ms": 500},
        condition_on_previous_text=False,
        beam_size=5,
    )
    lines: list[list] = []
    last_end = -1e9
    for seg in segments:
        # Drop low-confidence guesses and near-silent audio (e.g. speaker echo on the mic)
        level = _rms(audio[int(seg.start * SAMPLE_RATE):int(seg.end * SAMPLE_RATE)])
        text = clean(seg.text) if seg.avg_logprob > -1.0 and level > MIN_SPEECH_RMS else ""
        if not text:
            continue
        if lines and seg.start - last_end < 2.0:
            lines[-1][2] += " " + text
        else:
            lines.append([t0 + seg.start, speaker, text])
        last_end = seg.end
    return [tuple(l) for l in lines]


# ── Transcript file ───────────────────────────────────────────────────────────
class Transcript:
    def __init__(self, out_dir: Path, app: str, model_name: str):
        out_dir.mkdir(parents=True, exist_ok=True)
        self.started = datetime.now()
        self.path = out_dir / f"{app.lower()}_transcript_{self.started:%Y%m%d_%H%M%S}.txt"
        self.header = (f"{app} Meeting Transcript\n"
                       f"Started : {self.started:%Y-%m-%d %H:%M:%S}\n"
                       f"Model   : faster-whisper/{model_name}\n"
                       f"Speakers: Me = microphone, Them = meeting audio\n"
                       + "=" * 64 + "\n\n")
        self.lines: list[tuple[float, str, str]] = []
        self.path.write_text(self.header, encoding="utf-8")
        log.info("Transcript → %s", self.path)

    @staticmethod
    def fmt(line) -> str:
        t, speaker, text = line
        return f"[{datetime.fromtimestamp(t):%H:%M:%S}] {speaker}: {text}"

    def add(self, lines):
        if not lines:
            return
        self.lines.extend(lines)
        with open(self.path, "a", encoding="utf-8") as f:   # live append — survives a crash
            f.writelines(self.fmt(l) + "\n" for l in lines)

    def finalize(self, summarize: bool = True):
        """Rewrite in time order, drop mic echoes of the speakers, append summary."""
        them = [l for l in self.lines if l[1] == "Them"]

        def is_echo(line):
            t, _, text = line
            return any(abs(t - u) < 10 and difflib.SequenceMatcher(
                None, text.lower(), v.lower()).ratio() > 0.6 for u, _, v in them)

        lines = sorted((l for l in self.lines if l[1] == "Them" or not is_echo(l)), key=lambda l: l[0])
        body = "\n".join(self.fmt(l) for l in lines)
        text = (self.header + body + f"\n\n{'=' * 64}\n"
                f"Ended   : {datetime.now():%Y-%m-%d %H:%M:%S}\n")
        summary = summarize_meeting(body) if summarize and lines else ""
        if summary:
            text += f"\n\n{'=' * 64}\nAI MEETING SUMMARY\n{'=' * 64}\n\n{summary}\n"
        self.path.write_text(text, encoding="utf-8")
        log.info("Transcript saved: %s (%d lines)", self.path, len(lines))


SUMMARY_PROMPT = """You are an expert meeting assistant. Analyze the meeting transcript below and produce a structured summary in the style of Fireflies.ai / Otter.ai.

Each line is labelled with the speaker: "Me" is the person who recorded the meeting{me}, "Them" is everyone else on the call.

TRANSCRIPT:
{transcript}

Produce the summary in exactly this format (use the exact section headers):

## Meeting Summary
[3-5 sentence overview of what the meeting was about and the main outcomes]

## Key Topics Discussed
- [topic]
(list all main topics covered)

## Action Items
- [action item] — Owner: [person if mentioned, else "TBD"] | Due: [deadline if mentioned, else "TBD"]
(list every concrete task or follow-up mentioned; write "None identified" if there are none)

## Decisions Made
- [decision]
(write "None identified" if there are none)

## Questions Raised
- [question]
(unresolved questions or topics that need follow-up; write "None identified" if there are none)

## Key Takeaways
- [takeaway]
(3-5 most important points anyone who missed the meeting should know)

Keep the language clear and professional. If the transcript is in Hinglish, write the summary in English."""


def summarize_meeting(transcript: str) -> str:
    if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        log.info("No ANTHROPIC_API_KEY set — skipping summary.")
        return ""
    import anthropic
    name = os.environ.get("MY_NAME", "").strip()   # set in config.env
    prompt = SUMMARY_PROMPT.format(transcript=transcript, me=f" ({name})" if name else "")
    try:
        message = anthropic.Anthropic().messages.create(
            model="claude-haiku-4-5",
            max_tokens=4000,
            messages=[{"role": "user", "content": prompt}],
        )
        return next((b.text for b in message.content if b.type == "text"), "").strip()
    except anthropic.APIError as exc:
        log.warning("Summary generation failed: %s", exc)
        return ""


# ── Meeting worker (separate process — all its RAM/VRAM is freed on exit) ─────
def record_meeting(app: str, stop, model_name: str, out_dir: str):
    setup_logging()
    try:
        import truststore   # BCG ZScaler proxy: trust the Windows cert store
        truststore.inject_into_ssl()
    except ImportError:
        pass
    psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)   # never starve the call itself

    recorder = Recorder()
    recorder.start()                       # capture before the model loads — no audio lost
    transcript = Transcript(Path(out_dir), app, model_name)
    try:
        model = load_model(model_name)

        def drain(final=False):
            for src in recorder.sources:
                while (chunk := src.take(final)) is not None:
                    t0, audio = chunk
                    transcript.add(transcribe(model, audio, t0, src.label))
                    if not final:
                        break

        while not stop.wait(1.0):
            drain()
        recorder.stop()
        drain(final=True)
    except Exception:
        log.exception("Meeting worker failed")
    finally:
        recorder.stop()
        transcript.finalize()


# ── Meeting detection ─────────────────────────────────────────────────────────
def _running(names: set[str]) -> set[int]:
    pids = set()
    for proc in psutil.process_iter(["name", "pid"]):
        if proc.info["name"] in names:
            pids.add(proc.info["pid"])
    return pids


def _teams_in_meeting() -> bool:
    """
    Teams has no dedicated meeting process, so check window titles: an active
    meeting produces '<Topic> | Microsoft Teams' (not a nav page like 'Chat').
    Falls back to whether Teams has an active audio session.
    """
    teams_pids = _running(TEAMS_PROCESSES)
    if not teams_pids:
        return False

    import ctypes
    import ctypes.wintypes
    user32 = ctypes.windll.user32
    titles: list[str] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)
    def _enum_cb(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                titles.append(buf.value.lower())
        return True

    user32.EnumWindows(_enum_cb, 0)

    NON_MEETING_PAGES = {
        "activity", "chat", "teams", "calendar", "files", "apps", "calls", "help",
        "settings", "notifications", "dashboard", "new chat", "microsoft teams",
        "meet app", "new meeting", "people", "assignments",
    }
    for tl in titles:
        if "call with" in tl or "meeting now" in tl:
            return True
        if "| microsoft teams" in tl:
            page = tl.split("| microsoft teams")[0].strip().rstrip("|").strip()
            is_nav = any(page == nav or page.startswith(nav + " |") or page.startswith(nav + ",")
                         for nav in NON_MEETING_PAGES)
            if page and not is_nav:
                return True

    # "Meet App | ..." appears both when scheduling and in calls — an active
    # Teams audio session only exists during a real call.
    try:
        from pycaw.pycaw import AudioUtilities
        return any(s.Process and s.Process.pid in teams_pids and s.State == 1
                   for s in AudioUtilities.GetAllSessions())
    except Exception:
        return False


def detect_meeting() -> str | None:
    """Return 'Zoom', 'Teams', or None."""
    if _running({ZOOM_IN_MEETING_PROCESS}):
        return "Zoom"
    if _teams_in_meeting():
        return "Teams"
    return None


# ── Watcher (lightweight — no audio or ML libraries loaded here) ──────────────
def watch(model_name=DEFAULT_MODEL, out_dir=DEFAULT_OUTPUT, on_status=lambda s: None,
          should_run=lambda: True):
    setup_logging()
    log.info("Watching for Zoom/Teams meetings (every %ds)…", POLL_INTERVAL)
    on_status("Waiting for meeting...")
    worker, stop = None, None
    finishing: list[mp.Process] = []   # workers still writing transcript/summary

    def end_meeting():
        nonlocal worker
        stop.set()
        finishing.append(worker)
        worker = None
        on_status("Saving transcript...")

    try:
        while should_run():
            app = detect_meeting()
            if app and worker is None:
                log.info("%s meeting detected — recording.", app)
                stop = mp.Event()
                worker = mp.Process(target=record_meeting, args=(app, stop, model_name, str(out_dir)))
                worker.start()
                on_status(f"Recording: {app}")
            elif not app and worker is not None:
                log.info("Meeting ended — finishing transcript.")
                end_meeting()

            finishing[:] = [p for p in finishing if p.is_alive()]
            if worker is None and not finishing:
                on_status("Waiting for meeting...")
            time.sleep(POLL_INTERVAL)
    except KeyboardInterrupt:
        log.info("Interrupted by user.")
    finally:
        if worker is not None:
            end_meeting()
        for p in finishing:
            p.join()


# ── Self-test ─────────────────────────────────────────────────────────────────
def selftest(model_name: str):
    """Play a tone, confirm mic + loopback capture, then time the model."""
    setup_logging()
    import pyaudiowpatch as pyaudio
    rec = Recorder()
    rec.start()
    t = np.linspace(0, 2, 2 * 48000, endpoint=False)
    out = rec._pa.open(format=pyaudio.paFloat32, channels=1, rate=48000, output=True)
    out.write((0.2 * np.sin(2 * np.pi * 440 * t)).astype(np.float32).tobytes())
    out.close()
    time.sleep(0.5)
    for src in rec.sources:
        src._pull()
        print(f"{src.label:5s} {len(src.buf) / src.rate:4.1f}s captured, rms {_rms(src.buf):.4f}")
    rec.stop()

    t = time.time()
    model = load_model(model_name)
    print(f"model load {time.time() - t:.1f}s")
    t = time.time()
    transcribe(model, np.zeros(10 * SAMPLE_RATE, np.float32), time.time(), "Me")
    print(f"10s silence transcribed in {time.time() - t:.2f}s")
    print(f"peak RAM {psutil.Process().memory_info().peak_wset / 1e6:.0f} MB")


def main():
    parser = argparse.ArgumentParser(description="Auto-transcribe Zoom and Teams meetings.")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help=f"faster-whisper model for the GPU (default: {DEFAULT_MODEL})")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT), metavar="DIR",
                        help="Directory to save transcripts")
    parser.add_argument("--selftest", action="store_true", help="Check audio capture and the model")
    args = parser.parse_args()
    if args.selftest:
        selftest(args.model)
    else:
        watch(args.model, Path(args.output))


if __name__ == "__main__":
    main()
