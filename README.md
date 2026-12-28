# AirplaySpeaker

Stream a Windows PC's sound to a HomePod (or another AirPlay speaker), and make it
behave like a sound device: pick it in the Windows sound menu and the stream starts,
pick something else and it stops. The Windows volume slider controls the HomePod.

It is a set of small Python scripts run with [uv](https://docs.astral.sh/uv/), which
fetches the dependencies on first run. Nothing is installed system-wide.

## What you need

- Windows 10 or 11, and `uv` on the PATH.
- A HomePod or other AirPlay speaker on the same network.
- A spare sound output on the PC that has nothing plugged in, to act as the "HomePod"
  device. A digital (S/PDIF) output works well. You can rename it to "HomePod" in
  Windows Sound settings, and setting its format to 16 bit, 44100 Hz avoids resampling.
- A Windows Firewall rule that lets Python receive UDP from the local network. The
  speaker sends timing packets back to the PC, and without the rule the stream times
  out during setup. In an administrator PowerShell:

  ```powershell
  New-NetFirewallRule -DisplayName "HomePod stream (Python, LAN UDP)" -Direction Inbound -Action Allow -Protocol UDP -RemoteAddress LocalSubnet -Program (uv python find)
  ```

## Quick start

```powershell
uv run homepod_stream.py --list
```

lists the PC outputs (with their ids) and the AirPlay speakers found.

```powershell
uv run homepod_stream.py --follow HomePod --panel 8765
```

waits until the output named "HomePod" is the one selected in Windows, streams while
it is, and serves the tuning panel at <http://127.0.0.1:8765/>.

### Running it in the background

1. Put the id of your output (from `--list`) into `OUTPUT_ID` in
   `HomePod output - start in background.vbs`.
2. Double-click that file. It starts the streamer hidden, plus the tray icon.
3. `Login start - add.vbs` makes it start at every login; `Login start - remove.vbs`
   undoes that. `HomePod output - stop background.bat` stops both.

## Tuning the delay

AirPlay always plays late: the speaker needs a head start to ride out Wi-Fi hiccups.
Two settings trade delay against dropouts, and both can be changed while it plays.

| Setting | What it does |
| --- | --- |
| Head start (`--latency`) | How far ahead the audio is sent. The speaker applies it about twice, so it dominates the delay. Changing it reconnects (about 2 s of silence). |
| Buffer (`--buffer`) | Cushion on the PC side against late audio. Changes apply at once. |
| Maximum volume (`--max-volume`) | Speaker volume when the Windows slider is at 100. |

The total delay is roughly `2 x head start + buffer + 40 ms`.

- **Tuning panel** (`http://127.0.0.1:8765/`): sliders for the three settings, the
  estimated delay, a count of audible gaps, and a chart of how close the buffer came
  to running dry. Values are saved to `homepod_settings.json`.
- **Tray icon** (`homepod_tray.pyw`): a HomePod in the taskbar corner whose top is
  green while streaming, grey when idle and red when the streamer is not running.
  Right-click to switch presets ("YouTube / video" for a short delay, "Music" for
  safety), nudge the delay, or save the current settings into a preset. Presets live
  in `homepod_presets.json`.

Measured with a microphone at a HomePod mini:

| Head start | Buffer | Delay | Result |
| --- | --- | --- | --- |
| 250 ms | 50 ms | about 0.59 s | no dropouts |
| 200 ms | 40 ms | about 0.48 s | an occasional short dropout |
| under about 150 ms | | under about 0.35 s | dropouts become likely |

A delay of a few tens of milliseconds is not reachable over AirPlay. For web video the
browser extension below delays the picture to match; for local files an audio offset in
the player (VLC, mpv and similar) does the same; for games and calls nothing can.

## Keeping web video in sync

`chrome-extension/` holds "HomePod Video Sync", an extension for Chrome and Edge that
shows the picture of web video late, by the same amount the sound is late. The sound is
not touched.

- It asks the streamer for its current delay (`http://127.0.0.1:8765/sync`), so
  switching presets keeps the picture matched with nothing to type.
- It switches itself off when the streamer is idle or not running.
- Frames are kept on the graphics card and stored at the size shown on screen, so
  playback stays smooth.
- The popup has a fine-tune slider, a fixed-delay mode for use without the streamer,
  and an off switch. Changes apply without refreshing the page.

To load it:

1. Open `chrome://extensions` (or `edge://extensions`).
2. Turn on "Developer mode".
3. Choose "Load unpacked" and pick the `chrome-extension` folder.

Limits: copy-protected video (Netflix and similar) is left as it is, and so is video a
site does not allow to be copied. The extension talks to the streamer on port 8765; if
you run the panel on another port, change it in `manifest.json` and `background.js`.

## Measuring it yourself

`measure_delay.py` plays chirps and a hiss into the streamed output, listens on a
microphone placed near the speaker, and reports the delay and any dropouts:

```powershell
uv run measure_delay.py --output HomePod --mic "Your mic name" --check-seconds 20
```

Use `--mic-delay` to subtract the microphone's own delay if you know it.

## How it works

```
WASAPI loopback of the chosen output -> jitter buffer -> pyatv RAOP sender -> speaker
```

- Windows applies the output's volume slider before the loopback capture, so the
  streamer undoes that attenuation and sets the speaker's own volume instead.
- The sound card and the AirPlay sender run on separate clocks. The streamer stretches
  the audio by a fraction of a percent to keep the buffer at its target.
- pyatv only takes files and fixes the head start at 1.5 s, so a few of its internals
  are wrapped. That is why `pyatv` is pinned to 0.18.0; a newer version may need the
  wrappers adjusted.

## Files

| File | Purpose |
| --- | --- |
| `homepod_stream.py` | The streamer, with the tuning panel server |
| `panel.html` | The tuning panel page |
| `homepod_tray.pyw` | The tray icon |
| `chrome-extension/` | Browser extension that delays web video to match the sound |
| `measure_delay.py` | Microphone-based delay and dropout measurement |
| `HomePod output - start in background.vbs` | Starts the streamer and tray icon hidden |
| `HomePod output - stop background.bat` | Stops both |
| `HomePod output - tuning panel.url` | Opens the tuning panel |
| `Login start - add.vbs`, `Login start - remove.vbs` | Start at login, or not |
| `Stream to HomePod.bat` | Streams in a visible window, without follow mode |

## Licence

MIT. See [LICENSE](LICENSE).
