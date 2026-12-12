import gi
import time
import threading
import argparse
import ctypes as C
import ctypes.util
import csv
import math

gi.require_version("Gst", "1.0")
from gi.repository import Gst

Gst.init(None)

# ==================================================
# CONFIGURATION
# ==================================================

parser = argparse.ArgumentParser()

parser.add_argument("--buffer", type=float, default=6.8)
parser.add_argument("--timeout", type=float, default=None,
                    help="Network watchdog override in seconds (default: buffer minus 1 s, minimum 0.5 s)")
parser.add_argument("--max-src", type=float, default=0.005)
parser.add_argument("--log", default="player_v5.5_linux.csv")
parser.add_argument(
    "--url",
    required=True
)

args = parser.parse_args()

# Automatic watchdog; retain optional manual override.
automatic_timeout = args.timeout is None
if automatic_timeout:
    args.timeout = max(0.5, max(0.25, args.buffer) - 1.0)

if (
    not all(math.isfinite(x) for x in
            (args.buffer, args.timeout, args.max_src))
    or args.buffer < 0
    or args.timeout <= 0
    or not 0 < args.max_src <= 0.02
):
    parser.error("Invalid configuration")

RATE = 48000
CHANNELS = 2
BPS = RATE * 4

FRAMES = 960
CHUNK = FRAMES * 4

# V5.4.4: limit SRC input batches to reduce variable internal read-ahead.
# Output block size, converter quality and PI feedback are unchanged.
SRC_INPUT_BATCH_FRAMES = 256

# V5.4.5: initial acquisition must follow a fresh decoded PCM block.
# Keep the existing acquisition path after the first successful startup.
STARTUP_RX_MAX_AGE = FRAMES / RATE  # 20 ms

TARGET_SEC = max(0.25, args.buffer)
TARGET = int(TARGET_SEC * RATE) * 4
MAX_BUFFER = TARGET + 30 * BPS

# PI controller parameters from V4.

KP = 0.015
KI = 0.00002

FILTER_TIME = 5.0
STABLE_TIME = 2.0
GAP_THRESHOLD = 0.25
RECOVERY_HOLD = 5.0

MIN_RATIO = 1.0 - args.max_src
MAX_RATIO = 1.0 + args.max_src


def clamp(value, minimum, maximum):
    return max(minimum, min(maximum, value))


# ==================================================
# LIBSAMPLERATE INITIALIZATION
# ==================================================

library = ctypes.util.find_library("samplerate")

if not library:
    raise SystemExit("libsamplerate not found")

src = C.CDLL(library)


class SRC_DATA(C.Structure):

    _fields_ = [
        ("data_in", C.POINTER(C.c_float)),
        ("data_out", C.POINTER(C.c_float)),
        ("input_frames", C.c_long),
        ("output_frames", C.c_long),
        ("input_frames_used", C.c_long),
        ("output_frames_gen", C.c_long),
        ("end_of_input", C.c_int),
        ("src_ratio", C.c_double)
    ]


src.src_new.argtypes = [
    C.c_int,
    C.c_int,
    C.POINTER(C.c_int)
]
src.src_new.restype = C.c_void_p

src.src_process.argtypes = [
    C.c_void_p,
    C.POINTER(SRC_DATA)
]
src.src_process.restype = C.c_int

src.src_reset.argtypes = [C.c_void_p]
src.src_reset.restype = C.c_int

src.src_delete.argtypes = [C.c_void_p]
src.src_delete.restype = C.c_void_p

src.src_short_to_float_array.argtypes = [
    C.POINTER(C.c_short),
    C.POINTER(C.c_float),
    C.c_int
]

src.src_float_to_short_array.argtypes = [
    C.POINTER(C.c_float),
    C.POINTER(C.c_short),
    C.c_int
]

src.src_short_to_float_array.restype = None
src.src_float_to_short_array.restype = None

error = C.c_int()

# SINC_MEDIUM_QUALITY = 1

converter = src.src_new(
    1,
    CHANNELS,
    C.byref(error)
)

if not converter:
    raise RuntimeError(f"SRC initialization error: {error.value}")


# ==================================================
# SHARED STATE
# ==================================================

lock = threading.Lock()

# Active HTTP connection buffer.

pcm = bytearray()

# V5: previous connection playback buffer.

old_pcm = bytearray()
old_ratio = 1.0

recovering_connection = False

preserved_frames = 0
old_played_frames = 0
recovery_silence_frames = 0
buffer_switches = 0

running = True
playing = False
restart_requested = False
fatal_error = None

receiver = None
generation = 0

last_rx = None
first_rx = None
connection_start = 0

received = 0
connection_received = 0
consumed = 0
output_frames = 0

reconnects = 0
underruns = 0
discarded = 0
gaps = 0

stable_since = None
last_gap = None
reception_stable = False
gap_active = False

ratio = 1.0
integral = 0.0
filtered = TARGET_SEC

state = "CONNECTING"
controller_state = "WAITING"

start = time.monotonic()

# Diagnostic state only; no values feed back into playback or PI control.
rx_block_frames = 0
rx_interval_ms = None
rx_pts_ns = None
src_balance_frames = 0.0
sync_count = 0
sync_snapshot = (None,) * 12
push_snapshot = (None,) * 5
accepted_frames = 0
downstream_snapshot = (None,) * 8



# ==================================================
# RECEIVE DECODED AUDIO
# ==================================================

def receive(sink, gen):

    global last_rx, first_rx, received
    global connection_received, discarded
    global stable_since, reception_stable
    global last_gap, gaps, gap_active
    global rx_block_frames, rx_interval_ms, rx_pts_ns

    sample = sink.emit("pull-sample")

    if sample is None:
        return Gst.FlowReturn.ERROR

    buffer = sample.get_buffer()
    data = buffer.extract_dup(0, buffer.get_size())

    now = time.monotonic()

    with lock:

        # Ignore callbacks from obsolete connections.

        if gen != generation:
            return Gst.FlowReturn.FLUSHING

        if first_rx is None:
            first_rx = now

        if last_rx is not None:

            gap = now - last_rx

            if gap >= GAP_THRESHOLD:

                last_gap = now
                stable_since = None
                reception_stable = False
                gaps += 1

                print(
                    f"\nRX GAP: {gap:.3f}s | "
                    f"Buffer: {len(pcm)/BPS:.3f}s",
                    flush=True
                )

        rx_block_frames = len(data) // 4
        rx_interval_ms = (now - last_rx) * 1000 if last_rx is not None else None
        rx_pts_ns = buffer.pts if buffer.pts != Gst.CLOCK_TIME_NONE else None
        gap_active = False
        last_rx = now

        pcm.extend(data)

        received += len(data)
        connection_received += len(data)

        # Emergency memory limit.

        if len(pcm) > MAX_BUFFER:

            excess = len(pcm) - MAX_BUFFER
            excess -= excess % 4

            del pcm[:excess]

            discarded += excess

    return Gst.FlowReturn.OK


# ==================================================
# CONNECT / RECONNECT HTTP RECEIVER
# ==================================================

def connect_receiver():

    global receiver, generation
    global playing, restart_requested
    global last_rx, first_rx, connection_start
    global connection_received, state
    global stable_since, reception_stable
    global last_gap, gap_active
    global ratio, integral, filtered
    global controller_state

    global old_pcm, old_ratio
    global preserved_frames
    global recovering_connection
    global rx_block_frames, rx_interval_ms, rx_pts_ns

    with lock:

        generation += 1
        gen = generation

        # V5:
        # Preserve remaining audio from the old
        # connection instead of discarding it.
        #
        # Failed reconnection attempts must not
        # overwrite the retained audio.

        if playing:

            old_pcm = bytearray(pcm)
            old_ratio = ratio

            preserved_frames += len(old_pcm) // 4
            recovering_connection = True

            print(
                f"\nOLD BUFFER PRESERVED: "
                f"{len(old_pcm)/BPS:.3f}s",
                flush=True
            )

        playing = False
        restart_requested = False

        # Clear only the new reception buffer.

        pcm.clear()

        first_rx = None
        last_rx = None
        rx_block_frames = 0
        rx_interval_ms = None
        rx_pts_ns = None

        connection_received = 0
        connection_start = time.monotonic()

        stable_since = None
        reception_stable = False
        last_gap = None
        gap_active = False

        ratio = 1.0
        integral = 0.0
        filtered = TARGET_SEC

        state = "CONNECTING"
        controller_state = "WAITING"

    # Stop previous HTTP connection.
    # Playback continues independently.

    if receiver:
        receiver.set_state(Gst.State.NULL)

    http_timeout = max(
        5,
        math.ceil(args.timeout + 1)
    )

    receiver = Gst.parse_launch(f'''
        souphttpsrc name=http
            iradio-mode=true
            timeout={http_timeout}
            retries=0
        ! icydemux
        ! mpegaudioparse
        ! mpg123audiodec
        ! audioconvert
        ! audioresample
        ! audio/x-raw,format=S16LE,rate=48000,channels=2
        ! appsink name=rx sync=false emit-signals=true
    ''')

    receiver.get_by_name("http").set_property(
        "location",
        args.url
    )

    rx = receiver.get_by_name("rx")
    rx.connect("new-sample", receive, gen)

    receiver.set_state(Gst.State.PLAYING)


# ==================================================
# INDEPENDENT AUDIO OUTPUT
# ==================================================

player = Gst.parse_launch('''
    appsrc name=tx is-live=true format=time
        block=true max-bytes=7680
        caps="audio/x-raw,format=S16LE,rate=48000,channels=2,layout=interleaved"
    ! pulsesink name=audioout sync=false
        buffer-time=50000 latency-time=10000
''')

tx = player.get_by_name("tx")
audioout = player.get_by_name("audioout")


def read_property(element, name):
    # Optional properties vary by plugin version. Missing values stay blank.
    try:
        return element.get_property(name)
    except Exception:
        return None


def output_diagnostics():
    # Run outside the PCM lock, never query latency in the audio thread.
    queue_bytes = read_property(tx, "current-level-bytes")
    queue_ms = queue_bytes / BPS * 1000 if queue_bytes is not None else None
    real_buffer = read_property(audioout, "actual-buffer-time")
    real_latency = read_property(audioout, "actual-latency-time")
    caps = audioout.get_static_pad("sink").get_current_caps()
    caps_text = caps.to_string() if caps else None
    reported_min = reported_max = live = None
    try:
        q = Gst.Query.new_latency()
        if player.query(q):
            live, minimum, maximum = q.parse_latency()
            reported_min = minimum / Gst.MSECOND if minimum != Gst.CLOCK_TIME_NONE else None
            reported_max = maximum / Gst.MSECOND if maximum != Gst.CLOCK_TIME_NONE else None
    except Exception:
        pass
    return (time.monotonic()-start, queue_ms,
            real_buffer / 1000 if real_buffer is not None and real_buffer >= 0 else None,
            real_latency / 1000 if real_latency is not None and real_latency >= 0 else None,
            caps_text, live, reported_min, reported_max)




def monitor_output():
    global downstream_snapshot
    while running:
        try:
            downstream_snapshot = output_diagnostics()
        except Exception:
            pass
        time.sleep(0.5)


# ==================================================
# VARIABLE-RATIO SAMPLE RATE CONVERSION
# ==================================================

def convert_audio(speed, audio_buffer=None):

    global consumed, src_balance_frames

    if audio_buffer is None:
        audio_buffer = pcm

    # libsamplerate uses output/input.
    # Our speed variable uses input/output.

    conversion_ratio = 1.0 / speed

    out_float = (
        C.c_float * (FRAMES * CHANNELS)
    )()

    produced = 0

    while produced < FRAMES:

        available = len(audio_buffer) // 4

        if available == 0:
            return None

        take = min(available, SRC_INPUT_BATCH_FRAMES)

        raw = bytes(audio_buffer[:take * 4])

        samples = take * CHANNELS

        in_short = (
            C.c_short * samples
        ).from_buffer_copy(raw)

        in_float = (C.c_float * samples)()

        src.src_short_to_float_array(
            in_short,
            in_float,
            samples
        )

        data = SRC_DATA()

        data.data_in = C.cast(
            in_float,
            C.POINTER(C.c_float)
        )

        data.data_out = C.cast(
            C.byref(out_float, produced * 8),
            C.POINTER(C.c_float)
        )

        data.input_frames = take
        data.output_frames = FRAMES - produced
        data.end_of_input = 0
        data.src_ratio = conversion_ratio

        result = src.src_process(
            converter,
            C.byref(data)
        )

        if result != 0:
            raise RuntimeError(f"SRC error: {result}")

        used = data.input_frames_used

        if used:

            del audio_buffer[:used * 4]
            consumed += used

        # Approximate input-equivalent SRC balance, not measured group delay.
        src_balance_frames += used - data.output_frames_gen * speed
        produced += data.output_frames_gen

        if used == 0 and data.output_frames_gen == 0:
            return None

    out_short = (
        C.c_short * (FRAMES * CHANNELS)
    )()

    src.src_float_to_short_array(
        out_float,
        out_short,
        FRAMES * CHANNELS
    )

    return bytes(out_short)


# ==================================================
# PLAYBACK THREAD
# ==================================================

def playback():

    global playing, underruns, discarded
    global restart_requested, state
    global filtered, ratio, output_frames
    global fatal_error

    global old_pcm, old_played_frames
    global recovery_silence_frames
    global buffer_switches
    global recovering_connection

    global src_balance_frames, sync_count, sync_snapshot
    global push_snapshot, accepted_frames

    position = 0
    local_generation = -1
    previous_loop = None
    startup_armed_rx = None

    try:

        while running:

            loop_time = time.monotonic()
            loop_interval = (loop_time - previous_loop) * 1000 if previous_loop is not None else None
            previous_loop = loop_time
            with lock:

                if local_generation != generation:

                    # Preserve SRC history while
                    # playing the previous buffer.

                    if not old_pcm:
                        src.src_reset(converter)
                        src_balance_frames = 0.0

                    local_generation = generation
                    startup_armed_rx = None

                # ----------------------------------
                # Start or switch to new connection
                # ----------------------------------

                acquisition_ready = (
                    not playing
                    and not restart_requested
                    and reception_stable
                    and len(pcm) >= TARGET
                )

                sync_now = time.monotonic()
                if sync_count == 0:
                    # Wait for a new decoded block after the normal startup
                    # conditions are met. Trim on the next playback cycle
                    # only if that block is still fresh. No blocking wait
                    # or change to audio output pacing.
                    if not acquisition_ready or last_rx is None:
                        startup_armed_rx = None
                        acquisition_ready = False
                    elif startup_armed_rx is None:
                        startup_armed_rx = last_rx
                        acquisition_ready = False
                    else:
                        acquisition_ready = (
                            last_rx > startup_armed_rx
                            and 0 <= sync_now - last_rx <= STARTUP_RX_MAX_AGE
                        )

                if acquisition_ready:
                    sync_count += 1
                    # Exact acquisition snapshot before trimming and SRC reset.
                    sync_snapshot = (
                        sync_count, sync_now-start, generation,
                        (sync_now-last_rx)*1000 if last_rx is not None else None,
                        rx_block_frames, rx_interval_ms, rx_pts_ns,
                        len(pcm)/BPS, len(old_pcm)/BPS,
                        (len(pcm)-TARGET)/BPS,
                        (sync_now-first_rx) if first_rx is not None else None,
                        src_balance_frames/RATE*1000
                    )
                    excess = len(pcm) - TARGET
                    excess -= excess % 4

                    if excess > 0:

                        del pcm[:excess]
                        discarded += excess

                    # V5:
                    # Switch only once the new
                    # target delay is established.

                    if recovering_connection:

                        print(
                            "\nSWITCH TO NEW BUFFER | "
                            f"Old remaining: "
                            f"{len(old_pcm)/BPS:.3f}s",
                            flush=True
                        )

                        buffer_switches += 1

                        old_pcm.clear()
                        recovering_connection = False

                    src.src_reset(converter)
                    src_balance_frames = 0.0

                    playing = True
                    filtered = TARGET_SEC
                    state = "PLAYING"

                    print(
                        "\nTARGET BUFFER ESTABLISHED",
                        flush=True
                    )

                data = None

                # ----------------------------------
                # Normal playback
                # ----------------------------------

                if playing:

                    data = convert_audio(ratio)

                    if data is None:

                        playing = False
                        restart_requested = True

                        underruns += 1
                        state = "UNDERRUN"

                        recovering_connection = True

                        print(
                            "\nBUFFER EXHAUSTED",
                            flush=True
                        )

                # ----------------------------------
                # V5: previous connection playback
                # ----------------------------------

                if not playing and old_pcm:

                    data = convert_audio(
                        old_ratio,
                        old_pcm
                    )

                    if data is not None:

                        old_played_frames += FRAMES

                    if data is None or not old_pcm:

                        old_pcm.clear()

                        print(
                            "\nOLD BUFFER EXHAUSTED",
                            flush=True
                        )

                # ----------------------------------
                # Silence only if no audio available
                # ----------------------------------

                if data is None:

                    data = bytes(CHUNK)

                    if recovering_connection:
                        recovery_silence_frames += FRAMES

                output_frames += FRAMES

            buffer = Gst.Buffer.new_allocate(
                None,
                CHUNK,
                None
            )

            buffer.fill(0, data)

            buffer.pts = position
            buffer.duration = 20 * Gst.MSECOND

            position += buffer.duration

            push_start = time.monotonic()
            result = tx.emit("push-buffer", buffer)
            push_end = time.monotonic()
            if result == Gst.FlowReturn.OK:
                accepted_frames += FRAMES
            # Atomic tuple assignment; main thread reads latest completed block.
            push_snapshot = (push_end-start, (push_start-loop_time)*1000,
                             (push_end-push_start)*1000, loop_interval,
                             accepted_frames)

            if result != Gst.FlowReturn.OK:

                if running:
                    raise RuntimeError(
                        f"Output error: {result}"
                    )

                break

    except Exception as exc:

        with lock:
            fatal_error = str(exc)


# ==================================================
# INITIALIZATION
# ==================================================

print("\nAdaptive PCM Buffer Player V5.5 Linux (V5.4.5 core; fresh-RX startup)")
print("--------------------------------")
print("URL:", args.url)
print(f"Target buffer: {TARGET_SEC:.3f}s")
print(f"SRC input batch limit: {SRC_INPUT_BATCH_FRAMES} frames")
print(f"Network watchdog: {args.timeout:.3f}s "
      f"({'AUTO' if automatic_timeout else 'MANUAL'})")
print("Connection watchdog: 5.000s")
print(f"SRC minimum: {MIN_RATIO:.6f}")
print(f"SRC maximum: {MAX_RATIO:.6f}")
print("Old buffer preservation: ENABLED")
print("CSV log:", args.log)
print("Press Ctrl+C to stop\n")

logfile = open(args.log, "w", newline="")
writer = csv.writer(logfile)

writer.writerow([
    "time",
    "target",
    "actual_buffer",
    "filtered_buffer",
    "delay_error_ms",
    "src_ratio",
    "rx_speed",
    "network_idle",
    "reconnects",
    "underruns",
    "gaps",
    "trimmed_seconds",
    "received_frames",
    "consumed_frames",
    "output_frames",
    "state",
    "controller",
    "old_buffer",
    "preserved_seconds",
    "old_played_seconds",
    "recovery_silence_seconds",
    "buffer_switches",
    "output_state",
    "generation", "rx_last_block_frames", "rx_last_interval_ms", "rx_last_pts_ns",
    "src_balance_estimate_ms",
    "sync_number", "sync_time_s", "sync_generation", "sync_rx_age_ms",
    "sync_rx_block_frames", "sync_rx_interval_ms", "sync_rx_pts_ns",
    "sync_pcm_before_s", "sync_old_before_s", "sync_trim_s",
    "sync_since_first_rx_s", "sync_src_balance_before_ms",
    "output_diag_time_s", "appsrc_queue_ms", "pulse_actual_buffer_ms",
    "pulse_actual_latency_ms", "pulse_negotiated_caps", "pipeline_latency_live",
    "pipeline_reported_min_ms", "pipeline_reported_max_ms",
    "last_push_time_s", "last_processing_ms", "last_push_ms",
    "last_loop_interval_ms", "accepted_output_frames"
])

player.set_state(Gst.State.PLAYING)

worker = threading.Thread(
    target=playback,
    daemon=True
)

worker.start()

monitor = threading.Thread(target=monitor_output, daemon=True)
monitor.start()

connect_receiver()

rate_time = time.monotonic()
rate_bytes = 0
rate_generation = -1

rx_speed = 0.0
last_print = 0
last_control = time.monotonic()


# ==================================================
# MAIN CONTROL LOOP
# ==================================================

try:

    while True:

        now = time.monotonic()

        with lock:

            current_gen = generation

            level = len(pcm) / BPS

            idle = now - (
                last_rx or connection_start
            )

            has_rx = last_rx is not None
            conn_bytes = connection_received
            restart = restart_requested

            # Invalidate reception stability
            # immediately after a network gap.

            if has_rx and idle >= GAP_THRESHOLD:

                reception_stable = False
                stable_since = None

                if not gap_active:

                    gap_active = True
                    last_gap = now

                    print(
                        "\nNETWORK GAP DETECTED",
                        flush=True
                    )

                if not playing:
                    state = "WAITING FOR RX"

            # Reset reception measurements
            # after changing connection.

            if rate_generation != current_gen:

                rate_generation = current_gen

                rate_time = now
                rate_bytes = conn_bytes

                rx_speed = 0.0
                stable_since = None

            # ======================================
            # RECEPTION SPEED MEASUREMENT
            # ======================================

            if now - rate_time >= 0.5:

                interval = now - rate_time

                rx_speed = (
                    (conn_bytes - rate_bytes)
                    / BPS / interval
                )

                rate_time = now
                rate_bytes = conn_bytes

                normal_rx = (
                    0.7 <= rx_speed <= 1.3
                    and idle < GAP_THRESHOLD
                )

                if has_rx and normal_rx:

                    if stable_since is None:
                        stable_since = now

                    reception_stable = (
                        now - stable_since >= STABLE_TIME
                    )

                else:

                    stable_since = None
                    reception_stable = False

                    if has_rx and rx_speed > 1.3:
                        last_gap = now

                if not playing and has_rx:

                    if reception_stable:
                        state = "BUFFERING"
                    else:
                        state = "STABILIZING RX"

            # ======================================
            # ADAPTIVE SRC PI CONTROLLER
            # ======================================

            dt = now - last_control

            if dt >= 0.25:

                last_control = now

                recovering = (
                    not reception_stable
                    or gap_active
                    or (
                        last_gap is not None
                        and now - last_gap < RECOVERY_HOLD
                    )
                )

                if playing and not recovering:

                    # Low-pass buffer measurement.

                    alpha = 1.0 - math.exp(
                        -dt / FILTER_TIME
                    )

                    filtered += alpha * (
                        level - filtered
                    )

                    error_sec = filtered - TARGET_SEC

                    # PI feedback with anti-windup.

                    candidate = clamp(
                        integral + KI * error_sec * dt,
                        -args.max_src,
                        args.max_src
                    )

                    proposed = (
                        1.0
                        + KP * error_sec
                        + candidate
                    )

                    if (
                        MIN_RATIO <= proposed <= MAX_RATIO
                        or (
                            proposed > MAX_RATIO
                            and error_sec < 0
                        )
                        or (
                            proposed < MIN_RATIO
                            and error_sec > 0
                        )
                    ):

                        integral = candidate

                    desired = clamp(
                        1.0 + KP * error_sec + integral,
                        MIN_RATIO,
                        MAX_RATIO
                    )

                    # Smooth SRC ratio changes.

                    ratio += min(1.0, dt) * (
                        desired - ratio
                    )

                    if abs(error_sec) > 0.05:
                        controller_state = "CORRECTING"
                    else:
                        controller_state = "TRACKING"

                elif playing:

                    # Freeze PI delay correction
                    # during temporary network gaps.

                    ratio = clamp(
                        1.0 + integral,
                        MIN_RATIO,
                        MAX_RATIO
                    )

                    controller_state = "RECOVERY HOLD"

                else:

                    ratio = 1.0
                    filtered = TARGET_SEC

                    controller_state = "WAITING"

            failed = fatal_error

        if failed:
            raise RuntimeError(failed)

        # ==========================================
        # NETWORK WATCHDOG
        # ==========================================

        message = receiver.get_bus().pop_filtered(
            Gst.MessageType.ERROR |
            Gst.MessageType.EOS
        )

        timeout = args.timeout if has_rx else 5.0

        if message or idle >= timeout or restart:

            reconnects += 1

            if restart:

                reason = "Buffer exhausted"

            elif idle >= timeout:

                reason = "Network inactivity"

            else:

                reason = "HTTP error / EOS"

                if message.type == Gst.MessageType.ERROR:

                    err, debug = message.parse_error()

                    print(
                        "HTTP ERROR:",
                        err,
                        flush=True
                    )

            print(
                f"\nRECONNECT #{reconnects}: {reason}",
                flush=True
            )

            connect_receiver()

            time.sleep(0.2)

            continue

        # ==========================================
        # CHECK AUDIO OUTPUT ERRORS
        # ==========================================

        message = player.get_bus().pop_filtered(
            Gst.MessageType.ERROR |
            Gst.MessageType.EOS
        )

        if message:

            if message.type == Gst.MessageType.ERROR:

                err, debug = message.parse_error()
                print("OUTPUT ERROR:", err)
                print("OUTPUT DEBUG:", debug)

            break

        # ==========================================
        # DIAGNOSTICS AND CSV LOG
        # ==========================================

        if now - last_print >= 0.5:

            downstream = downstream_snapshot
            with lock:

                level = len(pcm) / BPS
                old_level = len(old_pcm) / BPS

                delay_error = (
                    filtered - TARGET_SEC
                ) * 1000

                elapsed = now - start

                if playing:
                    output_state = "LIVE"
                elif old_pcm:
                    output_state = "OLD BUFFER"
                else:
                    output_state = "SILENCE"

                print(
                    f"{elapsed:7.1f}s | "
                    f"Buffer: {level:6.3f}s | "
                    f"Old: {old_level:5.3f}s | "
                    f"Avg: {filtered:6.3f}s | "
                    f"Error: {delay_error:+7.1f}ms | "
                    f"SRC: {ratio:.6f} | "
                    f"RX: {rx_speed:5.2f}x | "
                    f"Idle: {idle:5.2f}s | "
                    f"REC: {reconnects} | "
                    f"UND: {underruns} | "
                    f"SW: {buffer_switches} | "
                    f"Silence: "
                    f"{recovery_silence_frames/RATE:.3f}s | "
                    f"{state} | "
                    f"{controller_state} | "
                    f"OUT: {output_state}",
                    flush=True
                )

                writer.writerow([
                    round(elapsed, 3),
                    TARGET_SEC,
                    round(level, 6),
                    round(filtered, 6),
                    round(delay_error, 3),
                    round(ratio, 8),
                    round(rx_speed, 4),
                    round(idle, 4),
                    reconnects,
                    underruns,
                    gaps,
                    round(discarded / BPS, 6),
                    received // 4,
                    consumed,
                    output_frames,
                    state,
                    controller_state,
                    round(old_level, 6),
                    round(preserved_frames / RATE, 6),
                    round(old_played_frames / RATE, 6),
                    round(recovery_silence_frames / RATE, 6),
                    buffer_switches,
                    output_state,
                    generation, rx_block_frames, rx_interval_ms, rx_pts_ns,
                    src_balance_frames/RATE*1000,
                    *sync_snapshot,
                    *downstream,
                    *push_snapshot
                ])

                logfile.flush()

            last_print = now

        time.sleep(0.05)

except KeyboardInterrupt:

    print("\nStopping player...")

finally:

    running = False

    # Stop audio output to unblock playback thread.

    player.set_state(Gst.State.NULL)

    if receiver:
        receiver.set_state(Gst.State.NULL)

    worker.join(timeout=3)
    monitor.join(timeout=1)

    if not worker.is_alive():
        src.src_delete(converter)

    logfile.close()

    print("\nFINAL STATISTICS")
    print("-----------------------------")
    print("Reconnects:", reconnects)
    print("Underruns:", underruns)
    print("Network gaps:", gaps)
    print("Buffer switches:", buffer_switches)

    print(
        f"Preserved audio: "
        f"{preserved_frames/RATE:.3f}s"
    )

    print(
        f"Old audio played: "
        f"{old_played_frames/RATE:.3f}s"
    )

    print(
        f"Recovery silence: "
        f"{recovery_silence_frames/RATE:.3f}s"
    )

    print("CSV log:", args.log)
    print("Player stopped.")

