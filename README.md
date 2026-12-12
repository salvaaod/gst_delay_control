# Adaptive HTTP audio input for DAB

[The V5.5 Linux player](player_v5.5_linux.py) is a Python prototype for controlling the delay of an HTTP radio feed before DAB encoding. The goal is to keep the same programme aligned with an FM reference and across independent DAB multiplexes, even after weeks of clock drift or a stream restart.

The initial engineering target is **±100 ms relative to FM**. Keeping each independent path within ±50 ms of a common reference would also limit the difference between two paths to 100 ms. These are targets for measured audio timing. V5.5 controls the amount of decoded audio waiting for playback. It has no FM reference input and cannot measure that offset directly.

V5.5 expects an **ICY-interleaved MP3 stream** and plays through PulseAudio. It does not yet feed ODR-AudioEnc, generate DLS text, or control RF/SFN timing.

## Run on Linux

On Debian 13, install the system Python bindings, GStreamer plugins and sample-rate converter. The output requires a running PulseAudio server or a compatible service such as PipeWire with PulseAudio support.

```sh
sudo apt update
sudo apt install python3-gi python3-gst-1.0 gir1.2-gstreamer-1.0 \
  gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
  libsamplerate0 pulseaudio-utils
pactl list short sinks
```

From the repository root, replace the example URL with a direct ICY MP3 mount. Use a unique log path because each launch **overwrites** the selected CSV.

```sh
/usr/bin/python3 player_v5.5_linux.py \
  --url 'http://radio.example.org:8000/mount' \
  --buffer 5.7 --log "player-$(date +%Y%m%d-%H%M%S).csv"
```

Wait for `TARGET BUFFER ESTABLISHED`, then check for `PLAYING` and `TRACKING`. Press **Ctrl+C** for final statistics. If the player repeatedly reconnects, check the URL, ICY framing and MP3 format. A browser playback test alone cannot establish compatibility.

| Option | Default | Meaning |
| --- | --- | --- |
| `--url` | Required | Direct stream URL |
| `--buffer` | 6.8 s | Target decoded PCM duration. Nonnegative values below 0.25 s are raised to 0.25 s. |
| `--timeout` | Automatic | Idle limit after reception begins, in seconds. Defaults to the effective target minus 1 s, with a 0.5 s minimum. Before the first block of a connection the watchdog uses 5 s. |
| `--max-src` | 0.005 | Maximum fractional speed adjustment, ±0.5% by default. Must be positive and at most 0.02. |
| `--log` | `player_v5.5_linux.csv` | Output CSV path |

## How delay control works

1. **Receive independently of playback.** GStreamer reads HTTP via `souphttpsrc`, removes ICY framing, parses and decodes MP3, then converts to 48 kHz stereo interleaved S16LE PCM. An unsynchronized `appsink` delivers decoded blocks to the application buffer.
2. **Establish a repeatable starting point.** The player waits for the target amount of PCM and two seconds of stable reception. On initial startup it also waits for a new decoded block no more than 20 ms old. It trims excess PCM to the target and resets the converter. A server burst can fill the buffer faster than real time.
3. **Correct clock drift.** A proportional-integral controller compares a five-second low-pass estimate of buffer occupancy with the target. An overfull buffer speeds up consumption slightly. An underfull buffer slows it down. libsamplerate applies the correction while the output delivers 960-frame blocks (20 ms) through `appsrc` and `pulsesink`.
4. **Recover from interruptions.** The controller suspends normal correction during unstable reception and for five seconds after a gap. On reconnect the player can play preserved audio while a new buffer fills. It supplies silence if the old audio runs out. Once stable reception and the target are restored, it discards leftover old audio and switches to the new buffer. The initial 20 ms freshness gate does not apply to recovery.

This design prioritizes returning to the calibrated delay. A long outage can therefore produce silence or skipped programme material.

## Read the CSV

| Fields | Interpretation |
| --- | --- |
| `actual_buffer`, `filtered_buffer`, `target` | Instantaneous, smoothed and requested PCM duration in seconds |
| `delay_error_ms` | Filtered buffer duration minus target, in milliseconds. Positive means excess buffered audio. |
| `src_ratio`, `controller` | Consumption speed and control mode. A ratio above 1 consumes PCM faster. |
| `sync_number`, `sync_time_s`, `sync_rx_age_ms` | Acquisition snapshot repeated across rows. Count each distinct acquisition once. |
| `reconnects`, `gaps`, `buffer_switches` | Separate counters. A gap requires consecutive decoded blocks at least 250 ms apart within one connection. Multiple reconnects may precede one successful switch. |
| `output_state`, `old_played_seconds`, `recovery_silence_seconds` | Distinguish live playback, preserved audio and silence. Zero underruns alone does not mean uninterrupted audio. |

### Recorded V5.5 baseline

The 12 December 2026 Linux test used a **5.700 s** target. The supplied CSV covers 906.481 s and contains 1,795 rows. Across the 1,705 rows with `output_state=LIVE`, the sample standard deviation of `delay_error_ms` was **12.367 ms**. Final filtered occupancy was 5.702088 s.

The first acquisition occurred at 3.645 s with a decoded block age of 4.157 ms. The log shows 10 reconnects, five recovery switches, zero counted gaps and zero underruns. It records 4.940 s of preserved audio played and **36.920 s of recovery silence**.

Both PulseAudio latency and buffer readback columns were blank throughout. The log cannot establish speaker latency or alignment with FM. A separate local smoke test with generated ICY MP3 verified nonzero 48 kHz stereo output at a virtual sink with no reconnects or underruns.

## Validate synchronization

Record the same programme from FM and the decoded DAB receiver on a common timebase. Measure the offset of matching audio features, calibrate the buffer for that path, then repeat across cold starts, short stalls, long outages and extended runs. Compare independent DAB paths directly as well. Include encoder, multiplex, receiver and audio-device delays in the measurement. Check the CSV alongside the recordings to distinguish buffer drift from changes elsewhere in the chain.

## Planned development

1. **V5.6 — Automatic codec detection.** Handle plain HTTP audio and ICY streams while preserving the PCM contract, watchdogs and recovery logic. Regression-test MP3 with and without ICY, reconnects and unsupported inputs. Verify additional codecs individually.
2. **V5.7 — Metadata.** Extract ICY tags and generate DAB Dynamic Label Segment (DLS) text.
3. **V5.8 — Encoder testing.** Add selectable raw PCM output and test timing and continuity directly with ODR-AudioEnc.
4. **Native integration.** Implement an opt-in C++ input for ODR-AudioEnc while preserving the existing input mode.
