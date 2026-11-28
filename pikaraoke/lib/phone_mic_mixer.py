"""Host-side output engine for phone microphone streaming.

Network PCM frames arrive on the Socket.IO layer at 44.1 kHz mono s16le. This
module owns the single shared output stream that mixes every attached phone mic
into the host audio output (the display speakers) at 44.1 kHz stereo, alongside
the song playback produced by the splash browser.

The mixer runs on a real OS thread - never a gevent greenlet - because the
backend writes are blocking and must not stall the event loop.
"""

import logging
import math
import shutil
import struct
import subprocess
import time
from collections.abc import Callable

from gevent import monkey as gevent_monkey
from gevent.event import AsyncResult
from gevent.threadpool import ThreadPool
from gevent.timeout import Timeout

from pikaraoke.lib.get_platform import is_linux
from pikaraoke.lib.phone_mic_manager import MicStatus, PhoneMicStream, native_lock

# Wire format of an incoming frame: 20 ms of 44.1 kHz mono s16le audio.
SAMPLE_RATE_IN = 44100
SAMPLE_RATE_OUT = 44100
FRAME_MS = 20
SAMPLES_PER_FRAME_IN = SAMPLE_RATE_IN * FRAME_MS // 1000  # 882
SAMPLES_PER_TICK_OUT = SAMPLE_RATE_OUT * FRAME_MS // 1000  # 882
CHANNELS_OUT = 2

# Jitter and drift control: a stream prebuffers before it starts playing, then
# consumes at a rate nudged toward keeping TARGET_FILL_MS buffered, so the
# phone's capture clock and the host's output clock can drift without starving
# the output or piling up latency. Mic monitoring is delay-sensitive, so both
# stay small; an underrun costs one PREBUFFER_MS gap, not a growing offset.
PREBUFFER_MS = 40
TARGET_FILL_MS = 50
DRIFT_GAIN = 0.1
DRIFT_MAX = 0.03

# Backend availability, mirroring sound_manager's platform duality.
_HAS_PACAT = is_linux() and shutil.which("pacat") is not None

_SOUNDDEVICE_AVAILABLE = False
sd = None
if not _HAS_PACAT:
    try:
        import sounddevice as sd  # type: ignore[no-redef]

        _SOUNDDEVICE_AVAILABLE = True
    except (ImportError, OSError):
        pass

# sounddevice raises PortAudioError (an Exception, not an OSError) when the
# device vanishes mid-stream; without it in the tuple the mixer thread dies.
_WRITE_ERRORS: tuple[type[BaseException], ...] = (OSError, RuntimeError)
if sd is not None:
    _WRITE_ERRORS += (sd.PortAudioError,)

# How long to wait between reopen attempts for a lost output device.
REOPEN_INTERVAL_S = 2.0

# How long stop() waits for the mix loop to exit before abandoning the thread.
STOP_WAIT_S = 2.0


def _native_sleep() -> Callable[[float], None]:
    """The real blocking sleep, for pacing the loop on the mixer's native thread.

    app.py monkey-patches time, turning time.sleep into a cooperative gevent
    switch, which must not run on the mixer's native thread; the original
    blocking sleep is recovered when patching is in effect.
    """
    if gevent_monkey.is_module_patched("time"):
        return gevent_monkey.get_original("time", "sleep")
    return time.sleep


class PhoneMicOutput:
    """A writable 48 kHz stereo s16le sink.

    ``paced_by_write`` is True when write() blocks until the device has consumed
    the block, pacing the mixer loop by itself; timed sinks need the loop's
    frame sleep instead.
    """

    paced_by_write = False

    def open(self) -> None:
        raise NotImplementedError

    def write(self, pcm: bytes) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


class _StereoResampler:
    """Streaming linear resampler for int16 stereo PCM between two fixed rates.

    The mixer always produces 44.1 kHz, but rate-locked device drivers (e.g.
    virtual-surround headsets) accept only their own default rate, so the output
    adapter converts. Position carries across process() calls with a one-frame
    tail, keeping the output continuous.
    """

    def __init__(self, ratio: float) -> None:
        self._step = 1.0 / ratio
        self._pos = 0.0
        self._tail = (0, 0)

    def process(self, pcm: bytes) -> bytes:
        frame_count = len(pcm) // 4
        if frame_count == 0:
            return b""
        samples = struct.unpack(f"<{2 * frame_count}h", pcm[: frame_count * 4])
        out: list[int] = []
        pos = self._pos
        step = self._step
        tail = self._tail
        while pos < frame_count - 1:
            i0 = math.floor(pos)
            frac = pos - i0
            if i0 < 0:
                a, b = tail, samples[0:2]
            else:
                a = samples[2 * i0 : 2 * i0 + 2]
                b = samples[2 * i0 + 2 : 2 * i0 + 4]
            out.append(int(a[0] + (b[0] - a[0]) * frac))
            out.append(int(a[1] + (b[1] - a[1]) * frac))
            pos += step
        self._pos = pos - frame_count
        self._tail = (samples[-2], samples[-1])
        return struct.pack(f"<{len(out)}h", *out)


class SoundDeviceOutput(PhoneMicOutput):
    """Blocking PortAudio output stream (Windows/macOS, and Linux when present).

    Opens at the chosen device's default rate when that differs from the mixer's
    44.1 kHz - the one rate rate-locked drivers always accept - and resamples
    on write.
    """

    paced_by_write = True

    def __init__(self) -> None:
        self._stream = None
        self._resampler: _StereoResampler | None = None

    def open(self) -> None:
        device = self._preferred_device()
        rate = self._device_rate(device)
        self._stream = sd.RawOutputStream(
            samplerate=rate,
            channels=CHANNELS_OUT,
            dtype="int16",
            device=device,
            latency="low",
        )
        if rate == SAMPLE_RATE_OUT:
            self._resampler = None
        else:
            self._resampler = _StereoResampler(rate / SAMPLE_RATE_OUT)
        self._stream.start()
        latency_s = getattr(self._stream, "latency", 0) or 0
        logging.info("Phone mic output latency: %.0f ms (%d Hz)", latency_s * 1000, rate)

    @staticmethod
    def _preferred_device() -> int | None:
        """The default output device of the WASAPI host API, if one exists.

        PortAudio's default output device on Windows is usually an MME device
        whose suggested latency runs to hundreds of milliseconds; the same
        physical default device on WASAPI buffers far less.
        """
        if sd is None:
            return None
        try:
            for api in sd.query_hostapis():
                if "wasapi" in str(api.get("name", "")).lower():
                    device = api.get("default_output_device", -1)
                    if isinstance(device, int) and device >= 0:
                        return device
        except (OSError, RuntimeError, sd.PortAudioError):
            pass
        return None

    @staticmethod
    def _device_rate(device: int | None) -> int:
        """The device's default rate, or the mixer's when it cannot be queried."""
        if device is None or sd is None:
            return SAMPLE_RATE_OUT
        try:
            rate = float(sd.query_devices(device)["default_samplerate"])
            if rate > 0:
                return int(rate)
        except (OSError, RuntimeError, sd.PortAudioError, KeyError, TypeError, ValueError):
            pass
        return SAMPLE_RATE_OUT

    def write(self, pcm: bytes) -> None:
        if self._stream is not None:
            if self._resampler is not None:
                pcm = self._resampler.process(pcm)
            self._stream.write(pcm)

    def close(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            finally:
                self._stream = None


class PacatOutput(PhoneMicOutput):
    """Raw PCM pipe into PulseAudio/PipeWire via pacat (Linux)."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None

    def open(self) -> None:
        self._proc = subprocess.Popen(
            [
                "pacat",
                "--raw",
                "--format=s16le",
                f"--rate={SAMPLE_RATE_OUT}",
                f"--channels={CHANNELS_OUT}",
            ],
            stdin=subprocess.PIPE,
        )

    def write(self, pcm: bytes) -> None:
        if self._proc is not None and self._proc.stdin is not None:
            self._proc.stdin.write(pcm)
            self._proc.stdin.flush()

    def close(self) -> None:
        if self._proc is not None:
            try:
                if self._proc.stdin is not None:
                    self._proc.stdin.close()
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
            finally:
                self._proc = None


def create_output() -> PhoneMicOutput | None:
    """Pick the best available backend: sounddevice, then pacat, else none."""
    if _SOUNDDEVICE_AVAILABLE:
        return SoundDeviceOutput()
    if _HAS_PACAT:
        return PacatOutput()
    return None


def resample_linear(samples_in: list[int], out_count: int) -> list[int]:
    """Linearly resample a mono int16 sample list to ``out_count`` samples."""
    in_count = len(samples_in)
    if in_count == 0:
        return [0] * out_count
    if in_count == out_count:
        return list(samples_in)
    step = in_count / out_count
    out: list[int] = []
    for j in range(out_count):
        src = j * step
        i0 = int(src)
        if i0 >= in_count - 1:
            out.append(samples_in[-1])
        else:
            frac = src - i0
            out.append(int(samples_in[i0] * (1 - frac) + samples_in[i0 + 1] * frac))
    return out


def to_stereo_int16(samples: list[int]) -> bytes:
    """Clip a mono int32 accumulator to int16 and duplicate it into stereo."""
    n = len(samples)
    out: list[int] = []
    for s in samples:
        value = -32768 if s < -32768 else 32767 if s > 32767 else s
        out.append(value)
        out.append(value)
    return struct.pack(f"<{2 * n}h", *out)


class PhoneMicMixer:
    """Mixes every attached phone mic into one shared output stream.

    A 20 ms tick pops one frame worth of samples from each stream's ring buffer
    (jitter- and drift-compensated), resamples to the output tick, applies the
    stream's volume and host-mute gate, sums all streams and writes one int16
    stereo block to the backend.
    """

    def __init__(self, output: PhoneMicOutput | None = None) -> None:
        self._output = output
        self._attached: dict[str, PhoneMicStream] = {}
        self._primed: set[str] = set()
        self._lock = native_lock()
        self._stop: bool = False
        self._sleep: Callable[[float], None] = _native_sleep()
        self._pool: ThreadPool | None = None
        self._result: AsyncResult | None = None
        self._write_failed = False
        self._output_healthy: bool = True
        self._next_reopen: float = 0.0

    def start(self) -> None:
        """Start the mix loop on a real OS thread; returns immediately."""
        if self._pool is not None:
            return
        self._pool = ThreadPool(1)
        self._result = self._pool.spawn(self.run)

    def attach(self, stream: PhoneMicStream) -> None:
        with self._lock:
            self._attached[stream.mic_id] = stream

    def detach(self, mic_id: str) -> None:
        with self._lock:
            self._attached.pop(mic_id, None)
        self._primed.discard(mic_id)

    def _snapshot(self) -> list[PhoneMicStream]:
        with self._lock:
            return list(self._attached.values())

    def mix_once(self) -> bytes:
        """Run a single mix tick and write the result; return the produced PCM."""
        accumulator = [0] * SAMPLES_PER_TICK_OUT
        for stream in self._snapshot():
            status = stream.status
            status_value = status.value if isinstance(status, MicStatus) else status
            if status_value == MicStatus.MUTED.value:
                continue
            samples_in = self._consume_samples(stream)
            if not samples_in:
                continue
            resampled = resample_linear(samples_in, SAMPLES_PER_TICK_OUT)
            gain = stream.volume * stream.sensitivity / 10000.0
            for i, sample in enumerate(resampled):
                accumulator[i] += int(sample * gain)

        pcm = to_stereo_int16(accumulator)
        self._write_output(pcm)
        return pcm

    def _consume_samples(self, stream: PhoneMicStream) -> list[int]:
        """Pop this tick's input samples, compensating jitter and clock drift.

        A stream stays silent until PREBUFFER_MS is buffered so Wi-Fi bursts
        play back contiguously. The per-tick count is then nudged toward
        keeping TARGET_FILL_MS buffered, absorbing capture/output clock drift.
        An underrun re-arms the prebuffer instead of grinding a dry buffer.
        """
        buffered = stream.buffer.buffered_samples()
        if stream.mic_id not in self._primed:
            if buffered * 1000 < PREBUFFER_MS * SAMPLE_RATE_IN:
                return []
            self._primed.add(stream.mic_id)
        fill_ms = buffered * 1000 / SAMPLE_RATE_IN
        drift = DRIFT_GAIN * (fill_ms - TARGET_FILL_MS) / TARGET_FILL_MS
        drift = max(-DRIFT_MAX, min(DRIFT_MAX, drift))
        count = max(1, round(SAMPLES_PER_FRAME_IN * (1.0 + drift)))
        if buffered < count:
            self._primed.discard(stream.mic_id)
        return stream.buffer.pop_samples(count)

    def _write_output(self, pcm: bytes) -> None:
        if self._output is None:
            return
        try:
            self._output.write(pcm)
            self._write_failed = False
            self._output_healthy = True
        except _WRITE_ERRORS as error:
            if not self._write_failed:
                logging.error("Phone mic output write failed: %s", error)
                self._write_failed = True
            self._output_healthy = False

    def _recover_output(self) -> None:
        """Close the dead sink and reopen it, at most once per interval.

        A write failure usually means the output device vanished or changed
        (display turned off, default device switched). Reopening lets audio
        resume when the device returns instead of dying with the thread; the
        interval avoids hammering a device that is still missing.
        """
        output = self._output
        if output is None:
            return
        now = time.monotonic()
        if now < self._next_reopen:
            return
        self._next_reopen = now + REOPEN_INTERVAL_S
        try:
            output.close()
        except _WRITE_ERRORS as error:
            logging.debug("Phone mic output close during recovery failed: %s", error)
        try:
            output.open()
        except _WRITE_ERRORS as error:
            logging.warning("Phone mic output unavailable, retrying: %s", error)
            return
        self._output_healthy = True
        self._write_failed = False
        logging.info("Phone mic output recovered")

    def run(self) -> None:

        if self._output is not None:
            try:
                self._output.open()
            except _WRITE_ERRORS as error:
                logging.error("Phone mic output could not open: %s", error)
                self._output_healthy = False

        while not self._stop:
            if not self._output_healthy:
                self._recover_output()
            self.mix_once()

            # A blocking backend already paces the loop to the device clock; an
            # extra sleep here would starve it and glitch the output. A failed
            # output returns instantly, so it needs the sleep instead.
            if self._output is None or not self._output.paced_by_write or not self._output_healthy:
                self._sleep(FRAME_MS / 1000)
        if self._output is not None:
            try:
                self._output.close()
            except _WRITE_ERRORS as error:
                logging.warning("Phone mic output close failed: %s", error)

    def stop(self) -> None:
        """Signal the loop to finish and wait briefly for the thread to exit."""
        self._stop = True
        pool, result = self._pool, self._result
        self._pool = None
        self._result = None
        if pool is None or result is None:
            return
        try:
            result.wait(timeout=STOP_WAIT_S)
        except Timeout:
            pass
        if result.ready():
            pool.kill()
        else:
            logging.warning("Phone mic mixer thread did not stop; abandoning it")
