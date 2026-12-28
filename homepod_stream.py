# /// script
# requires-python = ">=3.11,<3.14"
# dependencies = [
#     "pyatv==0.18.0",
#     "srptools<2",  # 2.0 changed SRPClientSession and breaks pyatv 0.18 pairing
#     "soundcard==0.4.6",
#     "pycaw==20260927",  # reads the Windows volume slider
#     "numpy>=2",
# ]
# ///
"""Stream this PC's sound to a HomePod (or any AirPlay speaker).

    uv run homepod_stream.py                 stream to the only speaker found
    uv run homepod_stream.py --name Kitchen  pick a speaker by name
    uv run homepod_stream.py --list          show speakers and PC outputs
    uv run homepod_stream.py --follow HomePod
        act like a sound device: stream only while that PC output is selected,
        and let its Windows volume slider set the HomePod's volume
    uv run homepod_stream.py --follow HomePod --panel 8765
        the same, with a tuning page at http://127.0.0.1:8765/ (this PC only) to
        change the delay and maximum volume while it plays

How it works
    WASAPI loopback (what the PC is playing)  ->  small jitter buffer
    ->  pyatv RAOP sender  ->  HomePod

Where the delay comes from
    --buffer (50 ms)  +  --latency (250 ms), which the HomePod applies about twice
    +  about 70 ms in the HomePod itself
    --latency is how far ahead of playback AirPlay sends the audio. The speaker
    needs that head start to ride out Wi-Fi hiccups; too little gives dropouts.
    Measured with a mic at a HomePod mini (measure_delay.py): about 0.59 s in total
    at 250 ms with no dropouts, 0.48 s at 200 ms with an occasional short one, and
    clear dropouts once the total falls under about 0.3 s. pyatv's own 1.5 s gave
    about 1.6 s.

pyatv only accepts files and encoded streams and fixes the latency at 1.5 s, so a
few of its internals are wrapped below. Hence the pinned version.
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import math
import sys
import threading
import time
import warnings
from pathlib import Path

# soundcard and comtypes (used by pycaw) must agree on the COM threading mode.
sys.coinit_flags = 0  # COINIT_MULTITHREADED

import numpy as np
import pyatv
import soundcard as sc
from pyatv.const import Protocol
from pyatv.interface import MediaMetadata
from pyatv.protocols import raop
from pyatv.protocols.raop import timing as raop_timing
from pyatv.protocols.raop.audio_source import AudioSource
from pyatv.protocols.raop.protocols import StreamContext
from pyatv.protocols.raop.stream_client import StreamClient
from pyatv.support.rtsp import RtspSession

warnings.filterwarnings("ignore", category=sc.SoundcardRuntimeWarning)

RETRY_SECONDS = 5


def note(message: str) -> None:
    """Print a message without colliding with the one-line status display."""
    print(("\n" if sys.stdout.isatty() else "") + message, flush=True)


class WindowsVolume:
    """The Windows volume slider and mute button of one PC output.

    Windows applies that slider to the sound before the capture sees it. To make
    the slider behave like a real device's volume, the streamer undoes that
    attenuation in the captured audio and sets the HomePod's own volume instead.
    """

    MAX_BOOST_DB = 40.0  # below roughly 6% on the slider the sound also gets quieter digitally

    def __init__(self, speaker):
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

        device = AudioUtilities.GetDeviceEnumerator().GetDevice(str(speaker.id))
        interface = device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        self._vol = interface.QueryInterface(IAudioEndpointVolume)

    def percent(self) -> float:
        """Slider position 0-100, or 0 while muted."""
        if self._vol.GetMute():
            return 0.0
        return self._vol.GetMasterVolumeLevelScalar() * 100.0

    def undo_gain(self) -> float:
        """Factor that cancels the attenuation Windows applied to the captured audio."""
        boost_db = min(-self._vol.GetMasterVolumeLevel(), self.MAX_BOOST_DB)
        return 10.0 ** (max(boost_db, 0.0) / 20.0)


class LiveSource(AudioSource):
    """Endless PCM source fed by a capture thread.

    readframes() never blocks and never returns "end of stream": when the
    buffer runs dry it hands back silence and waits for the buffer to refill,
    so the AirPlay session stays up through quiet spells.
    """

    def __init__(self, speaker, buffer_ms: int, tone_hz: float | None = None,
                 win_volume: WindowsVolume | None = None):
        self._speaker = speaker
        self._buffer_ms = buffer_ms
        self._tone_hz = tone_hz
        self._win_volume = win_volume
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._refilling = True
        self._reading = False
        self._slack_ms = 10.0
        self._rate = 44100
        self._channels = 2
        self._frame_bytes = 4
        self._prefill = 0
        self._limit = 0
        self._fill_low = 1 << 30  # lowest fill seen since the panel last asked, in bytes
        self.error: BaseException | None = None
        self.level = 0.0  # peak of the last captured chunk, 0..1
        self.underruns = 0
        self.overruns = 0

    def start(self, sample_rate: int, channels: int, sample_size: int) -> None:
        if sample_size != 2:
            raise RuntimeError(f"only 16-bit audio is supported, got {sample_size * 8}-bit")
        self._rate = sample_rate
        self._channels = channels
        self._frame_bytes = channels * sample_size
        self._prefill = self._ms_to_bytes(self._buffer_ms)
        self._slack_ms = max(4.0, self._buffer_ms / 4)  # how far off target before correcting
        # Room for late bursts from Windows on top of the target fill.
        self._limit = self._ms_to_bytes(self._buffer_ms + 100)
        target = self._make_tone if self._tone_hz else self._capture
        self._thread = threading.Thread(target=self._run, args=(target,), daemon=True)
        self._thread.start()

    def _ms_to_bytes(self, ms: int) -> int:
        return int(self._rate * ms / 1000) * self._frame_bytes

    @property
    def buffered_ms(self) -> int:
        return int(len(self._buf) / self._frame_bytes * 1000 / self._rate)

    def take_fill_low_ms(self) -> int:
        """Lowest fill since the last call: how close the buffer came to running dry."""
        with self._lock:
            low, self._fill_low = min(self._fill_low, len(self._buf)), 1 << 30
        return int(low / self._frame_bytes * 1000 / self._rate)

    def set_buffer(self, buffer_ms: int) -> None:
        """Change the target fill while streaming (from the tuning panel)."""
        with self._lock:
            if buffer_ms == self._buffer_ms:
                return
            self._buffer_ms = buffer_ms
            self._prefill = self._ms_to_bytes(buffer_ms)
            self._slack_ms = max(4.0, buffer_ms / 4)
            self._limit = self._ms_to_bytes(buffer_ms + 100)
            if len(self._buf) > self._prefill:
                del self._buf[: len(self._buf) - self._prefill]  # skip ahead to the shorter delay
            else:
                self._refilling = True  # a moment of silence while the larger buffer fills

    def _run(self, target) -> None:
        try:
            target()
        except BaseException as ex:  # surfaced by the status loop
            self.error = ex

    def _capture(self) -> None:
        failures = 0
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self._capture_until_stopped()
            except RuntimeError:
                # Windows can report a one-off error while outputs are being switched.
                # Reopen the capture a few times before giving up on the stream.
                failures = 1 if time.monotonic() - started > 10 else failures + 1
                if failures > 3:
                    raise
                time.sleep(0.5)

    def _capture_until_stopped(self) -> None:
        mic = sc.get_microphone(id=str(self._speaker.id), include_loopback=True)
        with mic.recorder(samplerate=self._rate, channels=self._channels) as rec:
            while not self._stop.is_set():
                data = rec.record(numframes=None)
                if self._win_volume:
                    data = data * self._win_volume.undo_gain()
                self._push(data)

    def _make_tone(self) -> None:
        """Soft test tone, generated at real-time pace (no PC speakers involved)."""
        chunk = self._rate // 100
        phase = 0
        started = time.perf_counter()
        sent = 0
        while not self._stop.is_set():
            t = (np.arange(chunk) + phase) / self._rate
            mono = 0.08 * np.sin(2 * math.pi * self._tone_hz * t)
            self._push(np.repeat(mono[:, None], self._channels, axis=1))
            phase += chunk
            sent += chunk
            time.sleep(max(0.0, started + sent / self._rate - time.perf_counter()))

    def _push(self, data: np.ndarray) -> None:
        if len(data) == 0:
            return
        self.level = min(1.0, float(np.max(np.abs(data))))
        # AirPlay wants big-endian signed 16-bit samples.
        pcm = (np.clip(data, -1.0, 1.0) * 32767.0).astype(">i2").tobytes()
        with self._lock:
            if self.level < 1e-4 and len(self._buf) > self._prefill:
                return  # surplus silence: skipping it shrinks the delay back, inaudibly
            self._buf += pcm
            if len(self._buf) > self._limit:
                # Reader fell behind: drop the oldest audio to keep the delay bounded.
                del self._buf[: len(self._buf) - self._prefill]
                self.overruns += 1

    async def readframes(self, nframes: int) -> bytes:
        need = nframes * self._frame_bytes
        with self._lock:
            if not self._reading:
                # First read: audio captured while AirPlay was still setting up is stale.
                self._reading = True
                del self._buf[: max(0, len(self._buf) - self._prefill)]
                self.overruns = 0
            if self._refilling and len(self._buf) >= self._prefill:
                self._refilling = False
            if not self._refilling:
                self._fill_low = min(self._fill_low, len(self._buf))
                # The sound card and the AirPlay sender run on different clocks, so the
                # fill slowly creeps. Read a frame or two more or fewer than needed and
                # stretch the result to fit (0.3-0.6% speed change, inaudible) to hold
                # the fill at its target instead of letting it run dry or overflow.
                off_ms = (len(self._buf) - self._prefill) / self._frame_bytes * 1000 / self._rate
                adjust = max(-2, min(2, int(off_ms / self._slack_ms)))
                take = (nframes + adjust) * self._frame_bytes
                if len(self._buf) >= take:
                    out = bytes(self._buf[:take])
                    del self._buf[:take]
                    return self._stretch(out, nframes) if adjust else out
                self._refilling = True
                if self.level >= 1e-4:  # running dry during silence is inaudible
                    self.underruns += 1
        return bytes(need)

    def _stretch(self, pcm: bytes, nframes: int) -> bytes:
        """Resample one packet to exactly `nframes` frames by linear interpolation."""
        x = np.frombuffer(pcm, dtype=">i2").reshape(-1, self._channels).astype(np.float32)
        at = np.linspace(0, len(x) - 1, nframes)
        grid = np.arange(len(x))
        out = np.stack([np.interp(at, grid, x[:, c]) for c in range(self._channels)], axis=1)
        return np.rint(out).astype(">i2").tobytes()

    async def close(self) -> None:
        self._stop.set()
        if self._thread:
            await asyncio.get_running_loop().run_in_executor(None, self._thread.join, 2.0)

    async def get_metadata(self) -> MediaMetadata:
        return MediaMetadata(title="PC audio")

    @property
    def sample_rate(self) -> int:
        return self._rate

    @property
    def channels(self) -> int:
        return self._channels

    @property
    def sample_size(self) -> int:
        return 2

    @property
    def duration(self) -> int:
        return 0


_pyatv_open_source = raop.open_source


async def _open_source(source, sample_rate, channels, sample_size):
    if isinstance(source, LiveSource):
        source.start(sample_rate, channels, sample_size)
        return source
    return await _pyatv_open_source(source, sample_rate, channels, sample_size)


raop.open_source = _open_source


_airplay = {"latency_ms": 250}  # read when a stream starts; stream_once sets it


def install_airplay_latency() -> None:
    """Replace pyatv's fixed 1.5 s head start with _airplay["latency_ms"] milliseconds.

    pyatv starts the stream's clock, then spends a varying 50-300 ms on setup
    exchanges before the first audio packet, which eats into the head start. That
    is invisible at 1.5 s but not at 200 ms, so the clock is restarted (and the
    speaker told, with a fresh sync packet) right before the first packet goes out.
    """
    pyatv_reset = StreamContext.reset
    pyatv_setup = RtspSession.setup
    pyatv_stream_data = StreamClient._stream_data

    async def stream_data(self, source, transport):
        now = raop_timing.ntp2ts(raop_timing.ntp_now(), self.context.sample_rate)
        setup_ms = (now - self.context.start_ts) * 1000 / self.context.sample_rate
        print(f"AirPlay setup took {setup_ms:.0f} ms")
        self.context.start_ts = self.context.head_ts = now  # nothing has been sent yet
        self.control_client.stop()
        self.control_client.start(self.rtsp.connection.remote_ip)
        return await pyatv_stream_data(self, source, transport)

    def reset(self):
        pyatv_reset(self)
        self.latency = int(self.sample_rate * _airplay["latency_ms"] / 1000)

    async def setup(self, headers=None, body=None):
        # Tell the speaker which latency to expect when the audio stream is set up.
        if isinstance(body, dict):
            for stream in body.get("streams", []):
                if "latencyMin" in stream:
                    frames = int(stream["sr"] * _airplay["latency_ms"] / 1000)
                    stream["latencyMin"] = stream["latencyMax"] = frames
        return await pyatv_setup(self, headers=headers, body=body)

    StreamContext.reset = reset
    RtspSession.setup = setup
    StreamClient._stream_data = stream_data


def use_fine_timers() -> None:
    """Windows timers tick every ~16 ms by default: too coarse to pace 8 ms audio packets."""
    ctypes.WinDLL("winmm").timeBeginPeriod(1)


def _is_match(speaker, wanted: str) -> bool:
    """True if `wanted` is part of the output's name, or is its exact id."""
    return wanted.lower() in speaker.name.lower() or wanted.lower() == str(speaker.id).lower()


def pick_speaker(wanted: str | None):
    if not wanted:
        return sc.default_speaker()
    matches = [s for s in sc.all_speakers() if _is_match(s, wanted)]
    if len(matches) != 1:
        names = ", ".join(s.name for s in sc.all_speakers())
        sys.exit(f'"{wanted}" matched {len(matches)} PC outputs. Available: {names}')
    return matches[0]


_instance_mutex = None


def _claim_single_instance() -> bool:
    """Two followers would fight over the HomePod, so allow one per login session."""
    global _instance_mutex
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _instance_mutex = kernel32.CreateMutexW(None, False, "Local\\HomePodStreamFollow")
    return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS


async def wait_for_default(wanted: str, selected: bool) -> None:
    """Return once the Windows default output is (selected) or is not (not selected) `wanted`."""
    loop = asyncio.get_running_loop()
    while True:
        default = await loop.run_in_executor(None, sc.default_speaker)
        if _is_match(default, wanted) == selected:
            return
        await asyncio.sleep(1)


async def sync_volume(atv, win_volume: WindowsVolume, args, current: float, panel=None) -> None:
    """Make the Windows volume slider (and mute) drive the HomePod's own volume."""
    report_at = None
    while True:
        await asyncio.sleep(0.1)
        slider = win_volume.percent()
        target = slider * args.max_volume / 100  # the panel can change max_volume at any time
        if panel:
            panel.slider, panel.homepod_volume = slider, current
        if abs(target - current) >= 0.5:
            try:
                await atv.audio.set_volume(target)
            except Exception as ex:
                note(f"Could not set the HomePod volume: {ex!r}")
                await asyncio.sleep(1)
                continue
            current = target
            report_at = time.monotonic() + 1  # log once the slider has come to rest
        elif report_at and time.monotonic() >= report_at:
            note(f"HomePod volume set to {current:.0f}%")
            report_at = None


PANEL_LIMITS = {"latency": (50, 1000), "buffer": (10, 300), "max_volume": (5, 100)}


class Panel:
    """A web page on this PC only (127.0.0.1) for tuning the delay while the stream plays.

    Its values are kept in homepod_settings.json next to this script and take the
    place of --latency, --buffer and --max-volume.
    """

    def __init__(self, args, port: int):
        folder = Path(__file__).resolve().parent
        self.args, self.port = args, port
        self.file = folder / "homepod_settings.json"
        self.page = folder / "panel.html"
        self.state = "starting"
        self.speaker = ""
        self.source: LiveSource | None = None
        self.started = 0.0
        self.slider: float | None = None
        self.homepod_volume: float | None = None
        self.reconnect = asyncio.Event()  # set when a change needs a new AirPlay session
        self.conf = None  # the speaker found last time, so reconnecting skips the search
        try:
            self._check(saved := json.loads(self.file.read_text(encoding="utf-8")))
            args.latency, args.buffer = int(saved["latency"]), int(saved["buffer"])
            args.max_volume = float(saved["max_volume"])
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError) as ex:
            note(f"Ignoring {self.file.name}: {ex!r}")

    @staticmethod
    def _check(values) -> None:
        if not isinstance(values, dict):
            raise ValueError("expected a JSON object")
        for key, value in values.items():
            if key not in PANEL_LIMITS or isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"unknown or non-numeric setting: {key}")
            low, high = PANEL_LIMITS[key]
            if not low <= value <= high:
                raise ValueError(f"{key} must be between {low} and {high}")

    def apply(self, changes) -> None:
        self._check(changes)
        if "max_volume" in changes:
            self.args.max_volume = float(changes["max_volume"])  # sync_volume picks it up
        if "buffer" in changes:
            self.args.buffer = int(changes["buffer"])
            if self.source:
                self.source.set_buffer(self.args.buffer)
        if "latency" in changes and int(changes["latency"]) != self.args.latency:
            self.args.latency = int(changes["latency"])
            if self.state in ("connecting", "streaming"):
                note(f"Head start changed to {self.args.latency} ms: reconnecting")
                self.reconnect.set()
        saved = {"latency": self.args.latency, "buffer": self.args.buffer, "max_volume": self.args.max_volume}
        self.file.write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8")

    def summary(self) -> dict:
        """The settings and state, for the tray icon and the browser extension. Unlike
        snapshot() it reads no meters, so asking often does not disturb the panel's chart."""
        return {
            "state": self.state, "speaker": self.speaker, "limits": PANEL_LIMITS,
            "latency": self.args.latency, "buffer": self.args.buffer, "max_volume": self.args.max_volume,
            # Fitted to mic measurements on a HomePod mini: the head start counts twice.
            "delay_ms": 2 * self.args.latency + self.args.buffer + 40,
        }

    def snapshot(self) -> dict:
        src = self.source if self.state == "streaming" else None
        return self.summary() | {
            "fill_low_ms": src.take_fill_low_ms() if src else None,
            "gaps": src.underruns if src else None,
            "drops": src.overruns if src else None,
            "level": src.level if src else None,
            "seconds": time.monotonic() - self.started if src else None,
            "slider": self.slider if src else None,
            "homepod_volume": self.homepod_volume if src else None,
        }

    async def serve(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)
        note(f"Tuning panel: http://127.0.0.1:{self.port}/")

    async def _handle(self, reader, writer) -> None:
        try:
            head = (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)).decode("latin-1")
            lines = head.split("\r\n")
            method, path, _ = lines[0].split(" ", 2)
            headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])}
            length = int(headers.get("content-length", 0))
            if not 0 <= length <= 4096:
                raise ValueError("body too large")
            body = await asyncio.wait_for(reader.readexactly(length), 5) if length else b""
            status, kind, payload = self._respond(method, path.partition("?")[0], headers, body)
        except Exception:
            status, kind, payload = "400 Bad Request", "text/plain", b"bad request"
        try:
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: {kind}\r\nContent-Length: {len(payload)}\r\n"
                "Cache-Control: no-store\r\nConnection: close\r\n\r\n".encode() + payload
            )
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()

    def _respond(self, method: str, path: str, headers: dict, body: bytes):
        as_json = lambda obj: json.dumps(obj).encode()
        # Only a page loaded from the panel's own address may talk to it: a web site open
        # in the browser must not be able to change the volume behind the user's back.
        if headers.get("host") not in (f"127.0.0.1:{self.port}", f"localhost:{self.port}"):
            return "403 Forbidden", "text/plain", b"forbidden"
        if method == "GET" and path == "/":
            return "200 OK", "text/html; charset=utf-8", self.page.read_bytes()
        if method == "GET" and path == "/state":
            return "200 OK", "application/json", as_json(self.snapshot())
        if method == "GET" and path == "/sync":
            return "200 OK", "application/json", as_json(self.summary())
        if method == "POST" and path == "/set":
            if headers.get("x-homepod-panel") != "1" or "application/json" not in headers.get("content-type", ""):
                return "403 Forbidden", "text/plain", b"forbidden"
            try:
                self.apply(json.loads(body))
            except ValueError as ex:
                return "400 Bad Request", "application/json", as_json({"error": str(ex)})
            return "200 OK", "application/json", as_json(self.snapshot())
        return "404 Not Found", "text/plain", b"not found"


async def find_airplay(name: str | None):
    # Audio streaming only needs RAOP, so skip the remote-control protocols.
    speakers = await pyatv.scan(asyncio.get_running_loop(), timeout=5, protocol=Protocol.RAOP)
    if name:
        return [c for c in speakers if name.lower() in c.name.lower()]
    # No name given: Macs and TVs also show up as AirPlay receivers, so prefer HomePods.
    homepods = [c for c in speakers if "homepod" in c.device_info.model_str.lower()]
    return homepods or speakers


async def list_everything() -> None:
    print("PC outputs (use with --device):")
    default = sc.default_speaker()
    for s in sc.all_speakers():
        print(f"  {s.name}{'   <- Windows default' if s.id == default.id else ''}")
        print(f"      id: {s.id}")
    print("\nAirPlay speakers (use with --name):")
    for c in await pyatv.scan(asyncio.get_running_loop(), timeout=5, protocol=Protocol.RAOP):
        print(f"  {c.name}  ({c.device_info.model_str}, {c.address})")


async def show_status(source: LiveSource, target: str, stats_every: float | None = None) -> None:
    started_mono, started_wall = time.monotonic(), time.time()
    next_stats = started_mono + (stats_every or 0)
    low, high, logged_gaps = 10**9, 0, 0
    while True:
        await asyncio.sleep(0.1 if stats_every else 0.5)
        if source.error:
            raise RuntimeError(f"audio capture failed: {source.error!r}")
        if stats_every:
            fill = source.buffered_ms
            low, high = min(low, fill), max(high, fill)
            now = time.monotonic()
            if now >= next_stats:
                # AirPlay timestamps follow the steady clock; the speaker syncs to the wall clock.
                clock_gap = ((time.time() - started_wall) - (now - started_mono)) * 1000
                print(f"[{now - started_mono:6.0f} s] buffer {low}-{high} ms  gaps {source.underruns}"
                      f"  drops {source.overruns}  wall clock vs steady clock {clock_gap:+.1f} ms")
                next_stats, low, high = now + stats_every, 10**9, 0
            continue
        if not sys.stdout.isatty():
            # Running hidden with output going to a log file: note audible gaps, at most once a minute.
            if source.underruns != logged_gaps and time.monotonic() >= next_stats:
                note(f"{source.underruns} gaps and {source.overruns} drops so far in this stream")
                logged_gaps, next_stats = source.underruns, time.monotonic() + 60
            continue
        bar = "#" * min(20, int(source.level * 20 + 0.5))
        print(
            f"\r  -> {target}  [{bar:<20}]  buffer {source.buffered_ms:>3} ms"
            f"  gaps {source.underruns}  drops {source.overruns}  ",
            end="",
            flush=True,
        )


async def stream_once(args, speaker, panel: Panel | None = None) -> None:
    conf = panel.conf if panel else None
    if panel:
        panel.state, panel.conf = "connecting", None  # forget the speaker if this attempt fails
        panel.reconnect.clear()
    if conf is None:
        speakers = await find_airplay(args.name)
        if len(speakers) != 1:
            names = ", ".join(c.name for c in speakers) or "none"
            raise RuntimeError(f"expected one AirPlay speaker, found: {names} (use --name)")
        conf = speakers[0]
    _airplay["latency_ms"] = args.latency

    # In follow mode the followed output is silent on the PC, so its Windows volume
    # slider is free to act as the HomePod's volume control.
    follow_volume = bool(args.follow) and args.volume is None and not args.tone
    win_volume = WindowsVolume(speaker) if follow_volume else None

    atv = await pyatv.connect(conf, asyncio.get_running_loop())
    source = LiveSource(speaker, args.buffer, args.tone, win_volume)
    tasks = {asyncio.create_task(show_status(source, conf.name, args.stats))}
    try:
        what = f"{args.tone:g} Hz test tone" if args.tone else f'"{speaker.name}"'
        print(f"Streaming {what} to {conf.name}. Ctrl+C to stop.")
        if args.volume is not None:
            await atv.audio.set_volume(float(args.volume))
        elif win_volume:
            level = win_volume.percent() * args.max_volume / 100
            await atv.audio.set_volume(level)
            print(f"HomePod volume {level:.0f}% (Windows slider {win_volume.percent():.0f}%)")
            tasks.add(asyncio.create_task(sync_volume(atv, win_volume, args, level, panel)))
        tasks.add(asyncio.create_task(
            atv.stream.stream_file(source, metadata=MediaMetadata(title="PC audio"))
        ))
        if panel:
            panel.conf, panel.speaker, panel.source = conf, conf.name, source
            panel.started, panel.state = time.monotonic(), "streaming"
            tasks.add(asyncio.create_task(panel.reconnect.wait()))
        if args.follow:
            tasks.add(asyncio.create_task(wait_for_default(args.follow, False)))
        done, _ = await asyncio.wait(
            tasks, timeout=args.seconds, return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:  # an empty set means --seconds elapsed
            task.result()
    finally:
        # Cancelling the stream task makes pyatv tear the AirPlay session down cleanly.
        if panel:
            panel.source, panel.state = None, "reconnecting" if panel.reconnect.is_set() else "idle"
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*atv.close(), return_exceptions=True)
        if source.underruns or source.overruns:
            note(f"Stream ended with {source.underruns} gaps and {source.overruns} drops.")
        elif sys.stdout.isatty():
            print()


async def main_async(args) -> None:
    if args.list:
        await list_everything()
        return
    speaker = pick_speaker(args.follow or args.device)
    if args.follow and not _claim_single_instance():
        print("Another background streamer is already running; exiting.")
        return
    panel = None
    if args.panel:
        panel = Panel(args, args.panel)
        await panel.serve()
    while True:
        failed = False
        reconnecting = bool(panel and panel.reconnect.is_set())
        if args.follow and not reconnecting:
            # Idle until this output is the one selected in Windows, like a real device.
            print(f'Waiting for Windows output to be "{speaker.name}"...', flush=True)
            if panel:
                panel.state = "idle"
            try:
                await asyncio.wait_for(wait_for_default(args.follow, True), args.seconds)
            except (TimeoutError, asyncio.TimeoutError):
                return
        try:
            await stream_once(args, speaker, panel)
        except Exception as ex:
            failed = True
            if panel:
                panel.source, panel.state = None, "retrying"
            cause = f" ({ex.__cause__!r})" if ex.__cause__ else ""
            print(f"Stream stopped: {ex!r}{cause}")
            if isinstance(ex, (TimeoutError, asyncio.TimeoutError)):
                # The HomePod syncs its clock by sending UDP packets back to this PC
                # before it accepts the stream; a firewall block shows up as a timeout.
                print("  No reply from the speaker. Check that Windows Firewall lets "
                      "python.exe receive UDP from the local network.")
            if args.seconds:
                raise SystemExit(1)
        if args.seconds:
            return
        if panel and panel.reconnect.is_set() and not failed:
            continue  # a panel change asked for a new session: no need to wait
        if failed or not args.follow:
            print(f"Retrying in {RETRY_SECONDS} s...")
            await asyncio.sleep(RETRY_SECONDS)


def main() -> None:
    p = argparse.ArgumentParser(description="Stream this PC's sound to a HomePod over AirPlay.")
    p.add_argument("--name", help="AirPlay speaker name (part of it is enough)")
    p.add_argument("--device", help="PC output to capture (default: the Windows default output)")
    p.add_argument("--follow", metavar="OUTPUT", help="stay in the background and stream only while "
                   "this PC output (name or id) is the one selected in Windows; its Windows "
                   "volume slider then controls the HomePod's volume")
    p.add_argument("--max-volume", type=float, default=50, metavar="PCT", help="with --follow: "
                   "HomePod volume when the Windows slider is at 100 (default 50)")
    p.add_argument("--volume", type=float, help="set a fixed HomePod volume 0-100 instead "
                   "(default without --follow: leave it as is)")
    p.add_argument("--latency", type=int, default=250, metavar="MS", help="AirPlay head start in ms "
                   "(default 250; lower = less delay, but more risk of short dropouts)")
    p.add_argument("--buffer", type=int, default=50, help="jitter buffer in ms (default 50)")
    p.add_argument("--panel", type=int, metavar="PORT", help="serve a tuning page at "
                   "http://127.0.0.1:PORT/ (this PC only) with live sliders; its saved values in "
                   "homepod_settings.json replace --latency, --buffer and --max-volume")
    p.add_argument("--list", action="store_true", help="list PC outputs and AirPlay speakers")
    p.add_argument("--tone", type=float, help="send a soft test tone of this frequency instead of PC audio")
    p.add_argument("--seconds", type=float, help="stop after this many seconds (for testing)")
    p.add_argument("--stats", type=float, metavar="SECONDS", help="print buffer and clock figures "
                   "this often instead of the status line (for diagnosing dropouts)")
    p.add_argument("--debug", action="store_true", help="print the AirPlay protocol log")
    args = p.parse_args()
    if not 0 <= args.max_volume <= 100 or (args.volume is not None and not 0 <= args.volume <= 100):
        p.error("volumes must be between 0 and 100")
    if args.latency < 0 or args.buffer < 0:
        p.error("--latency and --buffer cannot be negative")
    sys.stdout.reconfigure(line_buffering=True)  # keep the log current when run hidden
    if args.debug:
        import logging

        logging.basicConfig(level=logging.DEBUG, format="%(asctime)s %(name)s: %(message)s")
    install_airplay_latency()
    use_fine_timers()
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
