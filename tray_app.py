"""
Zoom & Teams Transcriber — System Tray Launcher
Runs the meeting watcher silently in the background with a tray icon.
Launch with:  pythonw.exe tray_app.py [--model large-v3-turbo]
"""

import os
import subprocess
import sys
import threading
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))

# ── Load config.env (optional; ANTHROPIC_API_KEY normally lives in the user env) ─
_cfg = APP_DIR / "config.env"
if _cfg.exists():
    for _line in _cfg.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            if _v.strip():
                os.environ.setdefault(_k.strip(), _v.strip())

from zoom_transcriber import DEFAULT_MODEL, DEFAULT_OUTPUT, watch

_status = "Starting..."
_running = True
_tray_icon = None


def get_icon_image():
    from PIL import Image, ImageDraw
    ico = APP_DIR / "zoom_transcriber.ico"
    if ico.exists():
        return Image.open(ico).convert("RGBA").resize((64, 64))
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    ImageDraw.Draw(img).ellipse([4, 4, 60, 60], fill=(30, 120, 200, 255))
    return img


def set_status(status: str):
    global _status
    if status == _status:
        return
    _status = status
    if _tray_icon:
        _tray_icon.title = f"Transcriber — {status}"
        _tray_icon.update_menu()


def open_transcripts(_icon, _item):
    DEFAULT_OUTPUT.mkdir(parents=True, exist_ok=True)
    subprocess.Popen(["explorer", str(DEFAULT_OUTPUT)])


def quit_app(icon, _item):
    global _running
    _running = False
    icon.stop()


def main():
    global _tray_icon
    import pystray

    model = DEFAULT_MODEL
    args = sys.argv[1:]
    if "--model" in args and args.index("--model") + 1 < len(args):
        model = args[args.index("--model") + 1]

    watcher = threading.Thread(
        target=watch, kwargs=dict(model_name=model, on_status=set_status,
                                  should_run=lambda: _running))
    watcher.start()

    _tray_icon = pystray.Icon(
        name="ZoomTranscriber",
        icon=get_icon_image(),
        title=f"Transcriber — {_status}",
        menu=pystray.Menu(
            pystray.MenuItem(lambda _item: _status, None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Open Transcripts Folder", open_transcripts),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", quit_app),
        ),
    )
    _tray_icon.run()
    watcher.join()   # lets an in-progress meeting finish saving before exit


if __name__ == "__main__":
    main()
