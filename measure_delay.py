# /// script
# requires-python = ">=3.11,<3.14"
# dependencies = ["soundcard==0.4.6", "pycaw==20260927", "numpy>=2"]
# ///
"""Measure the HomePod stream with a microphone placed near the speaker.

Run while homepod_stream.py is streaming the PC output given by --output.

    uv run measure_delay.py --output HomePod --mic "Wireless Mic"
        plays three chirps and 4 s of hiss into the PC output, listens on the mic and
        reports the delay from PC to speaker and any dropouts in the hiss

    uv run measure_delay.py --output HomePod --mic "Wireless Mic" --sliders 100,50,25
        sets the Windows volume slider to each value in turn (restored afterwards)
        and reports how loud a tone arrives at the mic

The delay includes the microphone's own delay unless --mic-delay gives it
(a DJI Mic adds about 30 ms).
"""

from __future__ import annotations

import argparse
import math
import sys
import threading
import time
import warnings

sys.coinit_flags = 0  # COINIT_MULTITHREADED, as soundcard uses

import numpy as np
import soundcard as sc

warnings.filterwarnings("ignore")
RATE = 48000
TONE_HZ = 1000.0


class Recorder(threading.Thread):
    """Records one input and remembers when each chunk arrived."""

    def __init__(self, mic, seconds: float):
        super().__init__(daemon=True)
        self.mic, self.seconds = mic, seconds
        self.ready = threading.Event()
        self.chunks: list[tuple[float, np.ndarray]] = []

    def run(self) -> None:
        with self.mic.recorder(samplerate=RATE, channels=1) as rec:
            self.ready.set()
            end = time.perf_counter() + self.seconds
            while time.perf_counter() < end:
                data = rec.record(numframes=None)
                self.chunks.append((time.perf_counter(), data[:, 0].copy()))

    def result(self) -> tuple[float, np.ndarray]:
        """(clock time of the first sample, samples)."""
        ends = np.cumsum([len(c) for _, c in self.chunks])
        starts = [t - n / RATE for (t, _), n in zip(self.chunks, ends)]
        return float(np.median(starts)), np.concatenate([c for _, c in self.chunks])


def chirp(seconds: float = 0.1) -> np.ndarray:
    t = np.arange(int(RATE * seconds)) / RATE
    sweep = np.sin(2 * math.pi * (1500 * t + (4500 - 1500) / (2 * seconds) * t * t))
    return 0.5 * sweep * np.hanning(len(t))


def find_chirps(x: np.ndarray, count: int) -> list[tuple[int, float]]:
    """Sample positions of the `count` strongest chirps, with a peak-to-noise score."""
    k = chirp()
    n = 1 << (len(x) + len(k)).bit_length()
    corr = np.abs(np.fft.irfft(np.fft.rfft(x, n) * np.conj(np.fft.rfft(k, n)), n)[: len(x)])
    noise = float(np.median(corr)) + 1e-12
    found = []
    for _ in range(count):
        i = int(np.argmax(corr))
        found.append((i, corr[i] / noise))
        corr[max(0, i - RATE) : i + RATE] = 0
    return sorted(found)


def tone_envelope(x: np.ndarray, window: int = 480) -> np.ndarray:
    """Level of the 1 kHz tone in 10 ms steps."""
    t = np.arange(len(x)) / RATE
    mixed = x * np.exp(-2j * math.pi * TONE_HZ * t)
    usable = len(mixed) // window * window
    return 2 * np.abs(mixed[:usable].reshape(-1, window).mean(axis=1))


def tone(seconds: float, amplitude: float = 0.3) -> np.ndarray:
    t = np.arange(int(RATE * seconds)) / RATE
    fade = np.minimum(1.0, np.minimum(t, seconds - t) / 0.02)
    return amplitude * np.sin(2 * math.pi * TONE_HZ * t) * fade


def pick(items, wanted: str, kind: str):
    matches = [i for i in items if wanted.lower() in i.name.lower() or wanted == str(i.id)]
    if len(matches) != 1:
        sys.exit(f'{kind} "{wanted}" matched {len(matches)}: {", ".join(i.name for i in items)}')
    return matches[0]


def band(x: np.ndarray) -> np.ndarray:
    """Keep only 300-3000 Hz."""
    spec = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / RATE)
    spec[(f < 300) | (f > 3000)] = 0
    return np.fft.irfft(spec, len(x))


def noise(seconds: float, rms: float = 0.1) -> np.ndarray:
    """Hiss between 300 and 3000 Hz. Unlike a pure tone, its level at the mic does not
    depend on exactly where the mic sits or on people moving about the room."""
    n = int(RATE * seconds)
    x = band(np.random.default_rng(1).standard_normal(n))
    t = np.arange(n) / RATE
    fade = np.minimum(1.0, np.minimum(t, seconds - t) / 0.02)
    return rms * x / np.sqrt(np.mean(x * x)) * fade


def level_envelope(x: np.ndarray, window: int = 480) -> np.ndarray:
    """Loudness in 10 ms steps."""
    usable = len(x) // window * window
    return np.sqrt((x[:usable].reshape(-1, window) ** 2).mean(axis=1))


def gaps(env: np.ndarray, below: float) -> str:
    """Count the 10 ms windows quieter than `below` x typical, and how they group."""
    low = env < below * float(np.median(env))
    edges = np.flatnonzero(np.diff(np.concatenate([[0], low.astype(int), [0]])))
    runs = edges[1::2] - edges[::2]
    if not len(runs):
        return f"0 of {len(env)} windows"
    return f"{int(low.sum())} of {len(env)} windows, in {len(runs)} gaps (longest {int(runs.max()) * 10} ms)"


def measure_delay(spk, mic, check_seconds: float, mic_delay_ms: float) -> None:
    silence = lambda s: np.zeros(int(RATE * s))
    signal = np.concatenate(
        [silence(1.0)] + [np.concatenate([chirp(), silence(1.9)]) for _ in range(3)]
        + [noise(check_seconds), silence(0.5)]
    )
    seconds = len(signal) / RATE + 3.5
    loop = Recorder(sc.get_microphone(id=str(spk.id), include_loopback=True), seconds)
    room = Recorder(mic, seconds)
    loop.start(); room.start(); loop.ready.wait(); room.ready.wait()
    time.sleep(0.3)
    spk.play(signal, samplerate=RATE)
    loop.join(); room.join()

    loop_t0, loop_x = loop.result()
    room_t0, room_x = room.result()
    sent = find_chirps(loop_x, 3)
    heard = find_chirps(room_x, 3)
    delays = [(room_t0 + h / RATE) - (loop_t0 + s / RATE) - mic_delay_ms / 1000
              for (s, _), (h, _) in zip(sent, heard)]
    print("chirp delays (ms): " + ", ".join(f"{d * 1000:.0f}" for d in delays)
          + "   detection scores at mic: " + ", ".join(f"{q:.0f}" for _, q in heard))
    delay = float(np.median(delays))
    print(f"delay PC -> speaker: {delay * 1000:.0f} ms (mic's own {mic_delay_ms:.0f} ms subtracted)")

    # The hiss starts 2.0 s after the last chirp; skip its edges.
    span = int(RATE * (check_seconds - 0.6))
    start = heard[-1][0] + int(RATE * 2.3)
    sent_start = sent[-1][0] + int(RATE * 2.3)
    if len(room_x) < start + span or len(loop_x) < sent_start + span:
        print("hiss: not enough recorded to analyse")
        return
    db = lambda v: 20 * math.log10(float(v) + 1e-12)
    quiet = level_envelope(band(room_x[: int(RATE * 0.8)]))  # the room before anything plays
    env = level_envelope(band(room_x[start : start + span]))
    # The same check on what the PC itself played, to tell stream dropouts from source glitches.
    sent_env = level_envelope(band(loop_x[sent_start : sent_start + span]))
    print(f"hiss as played by the PC: dropouts {gaps(sent_env, 0.25)}; dips {gaps(sent_env, 0.5)}")
    mid = float(np.median(env))
    print(f"hiss over {len(env) / 100:.1f} s at the mic: level {db(mid):.1f} dBFS "
          f"(room alone {db(np.median(quiet)):.1f}), "
          f"lowest 10 ms window {env.min() / (mid + 1e-12) * 100:.0f}% of typical")
    print(f"dropouts (below 25% of typical): {gaps(env, 0.25)}")
    print(f"dips (below 50% of typical): {gaps(env, 0.5)}")


def measure_levels(spk, mic, sliders: list[float]) -> None:
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

    device = AudioUtilities.GetDeviceEnumerator().GetDevice(str(spk.id))
    vol = device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None).QueryInterface(IAudioEndpointVolume)
    original = vol.GetMasterVolumeLevelScalar()
    try:
        for slider in sliders:
            vol.SetMasterVolumeLevelScalar(slider / 100, None)
            time.sleep(2.0)  # let the HomePod volume change and the old audio play out
            room = Recorder(mic, 3.5)
            room.start(); room.ready.wait()
            spk.play(tone(2.0), samplerate=RATE)
            room.join()
            env = np.sort(tone_envelope(room.result()[1]))
            loud = float(np.median(env[-100:]))  # the loudest second
            print(f"Windows slider {slider:>3.0f}%  ->  tone at mic {20 * math.log10(loud + 1e-12):6.1f} dBFS")
    finally:
        vol.SetMasterVolumeLevelScalar(original, None)
        print(f"Windows slider restored to {vol.GetMasterVolumeLevelScalar() * 100:.0f}%")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--output", required=True, help="PC output being streamed (name or id)")
    p.add_argument("--mic", required=True, help="microphone near the speaker (part of its name)")
    p.add_argument("--sliders", help="comma-separated Windows volume settings to test, e.g. 100,50,25")
    p.add_argument("--check-seconds", "--tone-seconds", dest="check_seconds", type=float, default=4.0,
                   help="length of the dropout-check hiss")
    p.add_argument("--mic-delay", type=float, default=0.0, metavar="MS",
                   help="the microphone's own delay, subtracted from the result (a DJI Mic adds about 30)")
    args = p.parse_args()
    spk = pick(sc.all_speakers(), args.output, "output")
    mic = pick(sc.all_microphones(), args.mic, "microphone")
    if args.sliders:
        measure_levels(spk, mic, [float(s) for s in args.sliders.split(",")])
    else:
        measure_delay(spk, mic, args.check_seconds, args.mic_delay)


if __name__ == "__main__":
    main()
