# /// script
# requires-python = ">=3.11,<3.14"
# dependencies = ["pystray==0.19.5", "pillow>=10"]
# ///
"""Tray icon for the HomePod streamer: switch delay presets from the taskbar corner.

    uv run homepod_tray.pyw [PORT]        (PORT is the streamer's --panel port, default 8765)

Right-click the icon to pick a preset (YouTube / video = short delay, Music = safest),
nudge the delay, or save the current settings into a preset. Double-click opens the
tuning panel. It only talks to the streamer's panel on this PC (127.0.0.1); the
streamer itself keeps running when the icon is closed.

Presets live in homepod_presets.json next to this file. Edit it to rename or add some:
    {"YouTube / video": {"latency": 150, "buffer": 30}, "Music": {"latency": 250, "buffer": 50}}
"""

from __future__ import annotations

import ctypes
import json
import logging
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

import pystray
from PIL import Image, ImageDraw, ImageFont

FOLDER = Path(__file__).resolve().parent
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
URL = f"http://127.0.0.1:{PORT}"
PRESET_FILE = FOLDER / "homepod_presets.json"
# Music is the setting measured clean with a mic. YouTube trades safety for a shorter
# delay; below a head start of about 150 ms this HomePod mini started dropping out.
DEFAULT_PRESETS = {
    "YouTube / video": {"latency": 150, "buffer": 30},
    "Music": {"latency": 250, "buffer": 50},
}
NUDGE_MS = 20  # head start step for "less / more delay"; it counts twice in the delay
COLOURS = {"streaming": "#2fa35a", "idle": "#8a8a90", "offline": "#b5483d", "busy": "#c98a1b"}

logging.basicConfig(filename=FOLDER / "homepod_tray.log", level=logging.INFO,
                    format="%(asctime)s %(message)s")


def delay_ms(latency: float, buffer: float) -> int:
    """Rough PC-to-speaker delay, fitted to mic measurements (same formula as the panel)."""
    return int(2 * latency + buffer + 40)


def call(path: str, changes: dict | None = None) -> dict | None:
    """GET the streamer's state, or POST changes to it. None if it is not running."""
    data = json.dumps(changes).encode() if changes is not None else None
    headers = {"Content-Type": "application/json", "X-HomePod-Panel": "1"} if data else {}
    try:
        with urllib.request.urlopen(urllib.request.Request(URL + path, data, headers), timeout=3) as reply:
            return json.load(reply)
    except Exception:
        return None


def load_presets() -> dict:
    try:
        presets = json.loads(PRESET_FILE.read_text(encoding="utf-8"))
        if presets and all(
            isinstance(p, dict) and isinstance(p.get("latency"), (int, float))
            and isinstance(p.get("buffer"), (int, float)) for p in presets.values()
        ):
            return presets
        logging.warning("homepod_presets.json has an unexpected shape; using the defaults")
    except FileNotFoundError:
        pass
    except ValueError as ex:
        logging.warning("could not read homepod_presets.json: %r", ex)
    return {name: dict(values) for name, values in DEFAULT_PRESETS.items()}


class Tray:
    def __init__(self) -> None:
        self.presets = load_presets()
        self.state: dict | None = None
        self.shown = None  # what the icon currently shows, to avoid redrawing every poll
        self.icon = pystray.Icon("homepod-stream", self.draw("offline", "?"), "HomePod stream", self.menu())

    # ---- what is going on -------------------------------------------------
    def active(self) -> str | None:
        """Name of the preset that matches the streamer's current settings."""
        s = self.state
        if not s:
            return None
        for name, p in self.presets.items():
            if p["latency"] == s["latency"] and p["buffer"] == s["buffer"]:
                return name
        return None

    def kind(self) -> str:
        if not self.state:
            return "offline"
        return self.state["state"] if self.state["state"] in ("streaming", "idle") else "busy"

    def status_text(self) -> str:
        s = self.state
        if not s:
            return "Streamer is not running"
        where = {"streaming": f"Streaming to {s['speaker']}", "idle": "Idle (HomePod not selected)"}
        return f"{where.get(s['state'], s['state'].capitalize() + '...')}  -  about {s['delay_ms']} ms delay"

    # ---- drawing ------------------------------------------------------------
    @staticmethod
    def draw(kind: str, letter: str) -> Image.Image:
        """A HomePod mini: a pale rounded body whose glowing top shows the state
        (green streaming, grey idle, amber busy, red not running), with the preset's
        first letter on the body. Drawn large and scaled down for smooth edges."""
        size = 256
        image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        pen = ImageDraw.Draw(image)
        # Body: a ball flattened at top and bottom, with a darker rim so it shows on any taskbar.
        pen.rounded_rectangle((14, 34, 242, 246), radius=96, fill="#3a3a40")
        pen.rounded_rectangle((24, 44, 232, 236), radius=88, fill="#ececf0")
        # Shading towards the bottom, to read as round.
        pen.chord((24, 120, 232, 236), 20, 160, fill="#d2d2d9")
        # The touch surface on top, lit in the state colour.
        pen.ellipse((48, 18, 208, 98), fill="#3a3a40")
        pen.ellipse((58, 26, 198, 90), fill=COLOURS[kind])
        pen.ellipse((92, 36, 164, 62), fill=(255, 255, 255, 90))
        try:
            font = ImageFont.truetype("segoeuib.ttf", 132)
        except OSError:
            font = ImageFont.load_default()
        pen.text((128, 162), letter, font=font, fill="#2a2a30", anchor="mm")
        return image.resize((64, 64), Image.LANCZOS)

    def refresh(self) -> None:
        name = self.active()
        letter = name[0].upper() if name else ("?" if not self.state else "~")
        showing = (self.kind(), letter, self.status_text())
        if showing != self.shown:
            self.shown = showing
            self.icon.icon = self.draw(self.kind(), letter)
            self.icon.title = f"HomePod: {name or 'custom'} - {self.status_text()}"[:120]
            self.icon.update_menu()

    def poll(self) -> None:
        seen = PRESET_FILE.stat().st_mtime if PRESET_FILE.exists() else None
        while True:
            self.state = call("/state")
            try:
                # Pick up presets edited by hand while the icon is running.
                stamp = PRESET_FILE.stat().st_mtime if PRESET_FILE.exists() else None
                if stamp != seen:
                    seen, self.presets, self.shown = stamp, load_presets(), None
                    self.icon.menu = self.menu()
                self.refresh()
            except Exception:
                logging.exception("could not refresh the icon")
            time.sleep(1.5)

    # ---- actions ------------------------------------------------------------
    def send(self, changes: dict) -> None:
        reply = call("/set", changes)
        if reply is None:
            self.icon.notify("The HomePod streamer is not running, so nothing was changed.", "HomePod stream")
            return
        if "error" in reply:
            self.icon.notify(reply["error"], "HomePod stream")
            return
        self.state = reply
        self.refresh()

    def use_preset(self, name: str):
        def action(icon, item):
            self.send(dict(self.presets[name]))
        return action

    def save_preset(self, name: str):
        def action(icon, item):
            if not self.state:
                return
            self.presets[name] = {"latency": self.state["latency"], "buffer": self.state["buffer"]}
            PRESET_FILE.write_text(json.dumps(self.presets, indent=2) + "\n", encoding="utf-8")
            self.shown = None
            self.refresh()
        return action

    def nudge(self, step: int):
        def action(icon, item):
            if self.state:
                low, high = self.state["limits"]["latency"]
                self.send({"latency": max(low, min(high, self.state["latency"] + step))})
        return action

    def menu(self) -> pystray.Menu:
        Item = pystray.MenuItem
        running = lambda item: self.state is not None
        preset_items = [
            Item(lambda item, n=name: f"{n}   (about {delay_ms(**self.presets[n])} ms)",
                 self.use_preset(name), checked=lambda item, n=name: self.active() == n,
                 radio=True, enabled=running)
            for name in self.presets
        ]
        save_items = [Item(name, self.save_preset(name)) for name in self.presets]
        return pystray.Menu(
            Item(lambda item: self.status_text(), None, enabled=False),
            pystray.Menu.SEPARATOR,
            *preset_items,
            pystray.Menu.SEPARATOR,
            Item(f"Less delay  (-{2 * NUDGE_MS} ms)", self.nudge(-NUDGE_MS), enabled=running),
            Item(f"More delay  (+{2 * NUDGE_MS} ms)", self.nudge(NUDGE_MS), enabled=running),
            Item("Save current settings as", pystray.Menu(*save_items), enabled=running),
            pystray.Menu.SEPARATOR,
            Item("Open tuning panel", lambda icon, item: webbrowser.open(URL + "/"), default=True),
            Item("Close this icon", lambda icon, item: icon.stop()),
        )

    def run(self) -> None:
        def setup(icon):
            icon.visible = True
            threading.Thread(target=self.poll, daemon=True).start()
        self.icon.run(setup)


def main() -> None:
    # One icon per login session.
    mutex = ctypes.WinDLL("kernel32", use_last_error=True).CreateMutexW(None, False, "Local\\HomePodStreamTray")
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        return
    try:
        Tray().run()
    except Exception:
        logging.exception("tray icon stopped")
        raise
    finally:
        del mutex


if __name__ == "__main__":
    main()
