"""Unit tests for the host-side phone mic output engine.

The mixer is driven through a fake :class:`PhoneMicOutput` sink - never a real
audio device - so the mix math, resampling and clipping are exercised in pure
arithmetic.
"""

import logging
import struct
import threading
import time

import pytest

from pikaraoke.lib import phone_mic_mixer
from pikaraoke.lib.phone_mic_manager import MicStatus, PhoneMicStream
from pikaraoke.lib.phone_mic_mixer import (
    SAMPLES_PER_FRAME_IN,
    SAMPLES_PER_TICK_OUT,
    PhoneMicMixer,
    PhoneMicOutput,
    create_output,
    resample_linear,
    to_stereo_int16,
)


class FakeOutput(PhoneMicOutput):
    """Collects written PCM blocks instead of touching a device."""

    def __init__(self):
        self.writes = []
        self.opened = False
        self.closed = False

    def open(self):
        self.opened = True

    def write(self, pcm):
        self.writes.append(pcm)

    def close(self):
        self.closed = True


class BlockingOutput(PhoneMicOutput):
    """A paced sink whose writes block, like a real PortAudio stream."""

    paced_by_write = True

    def __init__(self, write_seconds=0.05):
        self.write_seconds = write_seconds
        self.writes = 0
        self.tids = set()
        self.opened = False
        self.closed = False

    def open(self):
        self.opened = True

    def write(self, pcm):
        self.writes += 1
        self.tids.add(threading.get_native_id())
        time.sleep(self.write_seconds)

    def close(self):
        self.closed = True


def make_stream(mic_id="mic", volume=100, sensitivity=100, status=MicStatus.LIVE, samples=None):
    stream = PhoneMicStream(
        mic_id=mic_id,
        sid=f"sid-{mic_id}",
        display_name=mic_id,
        status=status,
        volume=volume,
        sensitivity=sensitivity,
    )
    if samples is not None:
        # Four frames = 80 ms, past the 40 ms prebuffer, so one tick consumes.
        for _ in range(4):
            stream.buffer.push(struct.pack(f"<{len(samples)}h", *samples))
    return stream


def constant(value, count=SAMPLES_PER_FRAME_IN):
    return [value] * count


def frame(value=1000):
    return struct.pack(f"<{SAMPLES_PER_FRAME_IN}h", *([value] * SAMPLES_PER_FRAME_IN))


def unpack(pcm):
    return list(struct.unpack(f"<{len(pcm) // 2}h", pcm))


def test_two_streams_sum():
    mixer = PhoneMicMixer(output=FakeOutput())
    mixer.attach(make_stream("a", volume=100, samples=constant(1000)))
    mixer.attach(make_stream("b", volume=50, samples=constant(1000)))

    pcm = mixer.mix_once()

    assert len(pcm) == SAMPLES_PER_TICK_OUT * 2 * 2
    values = unpack(pcm)
    assert values[0] == 1500
    assert values[1] == 1500


def test_clips_at_positive_bound():
    mixer = PhoneMicMixer(output=FakeOutput())
    mixer.attach(make_stream("a", volume=100, samples=constant(30000)))
    mixer.attach(make_stream("b", volume=100, samples=constant(30000)))

    values = set(unpack(mixer.mix_once()))

    assert values == {32767}


def test_clips_at_negative_bound():
    mixer = PhoneMicMixer(output=FakeOutput())
    mixer.attach(make_stream("a", volume=100, samples=constant(-30000)))
    mixer.attach(make_stream("b", volume=100, samples=constant(-30000)))

    values = set(unpack(mixer.mix_once()))

    assert values == {-32768}


def test_underflow_produces_silence():
    mixer = PhoneMicMixer(output=FakeOutput())
    mixer.attach(make_stream("a", samples=[]))

    values = set(unpack(mixer.mix_once()))

    assert values == {0}


def test_stream_waits_for_the_prebuffer():
    mixer = PhoneMicMixer(output=FakeOutput())
    stream = make_stream("a")
    mixer.attach(stream)
    stream.buffer.push(frame(1000))

    # 20 ms buffered is under the 40 ms prebuffer: silence this tick.
    assert set(unpack(mixer.mix_once())) == {0}

    stream.buffer.push(frame(1000))
    stream.buffer.push(frame(1000))

    assert set(unpack(mixer.mix_once())) == {1000}


def test_overfull_buffer_is_drained_faster():
    mixer = PhoneMicMixer(output=FakeOutput())
    stream = make_stream("a")
    for index in range(30):
        stream.buffer.push(frame(index))
    mixer.attach(stream)

    mixer.mix_once()

    # 500 ms buffered vs a 50 ms target saturates the +3% drift clamp:
    # round(882 * 1.03) = 908 samples consumed of the 22050 buffered.
    assert stream.buffer.buffered_samples() == 22050 - 908


def test_underrun_re_arms_the_prebuffer():
    mixer = PhoneMicMixer(output=FakeOutput())
    stream = make_stream("a", samples=constant(1000))
    mixer.attach(stream)

    while stream.buffer.buffered_samples() > 0:
        mixer.mix_once()

    # A short Wi-Fi burst stays silent until the prebuffer refills.
    stream.buffer.push(frame(1000))

    assert set(unpack(mixer.mix_once())) == {0}

    stream.buffer.push(frame(1000))
    stream.buffer.push(frame(1000))
    assert set(unpack(mixer.mix_once())) == {1000}


def test_blocking_backend_paces_the_loop_by_itself():
    assert phone_mic_mixer.SoundDeviceOutput.paced_by_write is True
    assert phone_mic_mixer.PacatOutput.paced_by_write is False


def test_host_muted_stream_contributes_nothing():
    mixer = PhoneMicMixer(output=FakeOutput())
    mixer.attach(make_stream("a", volume=100, samples=constant(1000)))
    mixer.attach(make_stream("b", volume=100, status=MicStatus.MUTED, samples=constant(2000)))

    values = set(unpack(mixer.mix_once()))

    assert values == {1000}


def test_per_stream_volume_scales():
    mixer = PhoneMicMixer(output=FakeOutput())
    mixer.attach(make_stream("a", volume=25, samples=constant(4000)))

    values = set(unpack(mixer.mix_once()))

    assert values == {1000}


def test_sensitivity_scales():
    mixer = PhoneMicMixer(output=FakeOutput())
    mixer.attach(make_stream("a", sensitivity=50, samples=constant(2000)))

    values = set(unpack(mixer.mix_once()))

    assert values == {1000}


def test_volume_and_sensitivity_compose():
    mixer = PhoneMicMixer(output=FakeOutput())
    mixer.attach(make_stream("a", volume=50, sensitivity=50, samples=constant(4000)))

    values = set(unpack(mixer.mix_once()))

    assert values == {1000}


def test_mix_writes_once_to_output():
    out = FakeOutput()
    mixer = PhoneMicMixer(output=out)
    mixer.attach(make_stream("a", samples=constant(1000)))

    mixer.mix_once()

    assert len(out.writes) == 1


def test_mixer_without_output_still_produces_pcm():
    mixer = PhoneMicMixer(output=None)
    mixer.attach(make_stream("a", samples=constant(1000)))

    values = set(unpack(mixer.mix_once()))

    assert values == {1000}


def test_start_is_nonblocking_and_runs_on_a_native_thread():
    out = BlockingOutput()
    mixer = PhoneMicMixer(output=out)

    started = time.monotonic()
    mixer.start()

    assert time.monotonic() - started < 0.5

    deadline = time.monotonic() + 2
    while not out.writes and time.monotonic() < deadline:
        time.sleep(0.01)
    mixer.stop()

    assert out.writes > 0
    assert threading.get_native_id() not in out.tids
    assert out.closed


def test_stop_before_start_is_a_no_op():
    mixer = PhoneMicMixer(output=FakeOutput())

    mixer.stop()


def test_stop_abandons_a_wedged_loop(monkeypatch, caplog):
    monkeypatch.setattr(phone_mic_mixer, "STOP_WAIT_S", 0.2)

    class WedgedOutput(BlockingOutput):
        def write(self, pcm):
            time.sleep(5)

    mixer = PhoneMicMixer(output=WedgedOutput())
    mixer.start()
    time.sleep(0.1)

    with caplog.at_level(logging.WARNING):
        stopped = time.monotonic()
        mixer.stop()

    assert time.monotonic() - stopped < 2
    assert "abandoning" in caplog.text


def test_loop_mixes_frames_pushed_from_the_caller_thread():
    out = FakeOutput()
    mixer = PhoneMicMixer(output=out)
    mixer.attach(make_stream("a", samples=constant(1000)))
    mixer.start()

    deadline = time.monotonic() + 2
    while not out.writes and time.monotonic() < deadline:
        time.sleep(0.01)
    mixer.stop()

    assert any(set(unpack(pcm)) == {1000} for pcm in out.writes)


def test_ring_buffer_drops_oldest_at_capacity():
    mixer = PhoneMicMixer(output=FakeOutput())
    stream = make_stream("a")
    for index in range(30):
        stream.buffer.push(frame(index))
    mixer.attach(stream)

    values = set(unpack(mixer.mix_once()))

    # 500 ms capacity keeps the last 25 of 30 frames, so the oldest surviving
    # frame is frame 5. The drift-compensated tick consumes 908 samples
    # (500 ms buffered saturates the +3% clamp), which reaches 26 samples
    # into frame 6 as well.
    assert values == {5, 6}


def test_write_failure_logs_once_per_episode(caplog):
    class FailingOutput(FakeOutput):
        def write(self, pcm):
            raise OSError("device gone")

    mixer = PhoneMicMixer(output=FailingOutput())
    mixer.attach(make_stream("a", samples=constant(1000), volume=100))
    mixer._attached["a"].buffer.push(frame(1000))

    with caplog.at_level(logging.ERROR):
        mixer.mix_once()
        mixer.mix_once()

    assert caplog.text.count("Phone mic output write failed") == 1


def test_portaudio_error_is_contained(caplog):
    if phone_mic_mixer.sd is None:
        pytest.skip("sounddevice not installed")

    class PortAudioFailingOutput(FakeOutput):
        def write(self, pcm):
            raise phone_mic_mixer.sd.PortAudioError("device gone")

    mixer = PhoneMicMixer(output=PortAudioFailingOutput())
    mixer.attach(make_stream("a", samples=constant(1000)))

    with caplog.at_level(logging.ERROR):
        mixer.mix_once()
        mixer.mix_once()

    assert caplog.text.count("Phone mic output write failed") == 1
    assert mixer._output_healthy is False


def test_output_recovery_reopens_after_a_failure():
    class FlakyOutput(FakeOutput):
        def __init__(self):
            super().__init__()
            self.fail_next = True

        def write(self, pcm):
            if self.fail_next:
                self.fail_next = False
                raise OSError("device vanished")
            super().write(pcm)

    out = FlakyOutput()
    mixer = PhoneMicMixer(output=out)
    mixer.attach(make_stream("a", samples=constant(1000)))

    mixer.mix_once()
    assert mixer._output_healthy is False

    mixer._recover_output()

    assert mixer._output_healthy is True
    mixer.mix_once()
    assert len(out.writes) == 1


def test_recovery_attempts_are_rate_limited():
    class NeverOpens(FakeOutput):
        def __init__(self):
            super().__init__()
            self.open_attempts = 0

        def open(self):
            self.open_attempts += 1
            raise OSError("no device")

        def write(self, pcm):
            raise OSError("dead")

    out = NeverOpens()
    mixer = PhoneMicMixer(output=out)
    mixer.attach(make_stream("a", samples=constant(1000)))

    mixer.mix_once()
    mixer._recover_output()
    mixer._recover_output()

    assert out.open_attempts == 1


def test_resample_linear_endpoints():
    assert resample_linear([0, 100, 200], 6) == [0, 50, 100, 150, 200, 200]


def test_resample_upsamples_to_output_rate():
    samples = [1000 if index % 2 else -1000 for index in range(SAMPLES_PER_FRAME_IN)]

    out = resample_linear(samples, SAMPLES_PER_TICK_OUT)

    assert len(out) == SAMPLES_PER_TICK_OUT
    assert out[0] == samples[0]
    assert out[-1] == samples[-1]


def test_to_stereo_duplicates_and_clips():
    pcm = to_stereo_int16([40000, -40000])

    assert struct.unpack("<4h", pcm) == (32767, 32767, -32768, -32768)


def test_create_output_prefers_sounddevice(monkeypatch):
    monkeypatch.setattr(phone_mic_mixer, "_SOUNDDEVICE_AVAILABLE", True)
    monkeypatch.setattr(phone_mic_mixer, "_HAS_PACAT", False)

    assert isinstance(create_output(), phone_mic_mixer.SoundDeviceOutput)


def test_create_output_falls_back_to_pacat(monkeypatch):
    monkeypatch.setattr(phone_mic_mixer, "_SOUNDDEVICE_AVAILABLE", False)
    monkeypatch.setattr(phone_mic_mixer, "_HAS_PACAT", True)

    assert isinstance(create_output(), phone_mic_mixer.PacatOutput)


def test_create_output_none_when_unavailable(monkeypatch):
    monkeypatch.setattr(phone_mic_mixer, "_SOUNDDEVICE_AVAILABLE", False)
    monkeypatch.setattr(phone_mic_mixer, "_HAS_PACAT", False)

    assert create_output() is None


def test_sound_device_output_prefers_wasapi(monkeypatch):
    if phone_mic_mixer.sd is None:
        pytest.skip("sounddevice not installed")

    monkeypatch.setattr(
        phone_mic_mixer.sd,
        "query_hostapis",
        lambda: [
            {"name": "MME", "default_output_device": 0},
            {"name": "Windows WASAPI", "default_output_device": 5},
        ],
    )

    assert phone_mic_mixer.SoundDeviceOutput._preferred_device() == 5


def test_sound_device_output_defaults_without_wasapi(monkeypatch):
    if phone_mic_mixer.sd is None:
        pytest.skip("sounddevice not installed")

    monkeypatch.setattr(
        phone_mic_mixer.sd,
        "query_hostapis",
        lambda: [{"name": "MME", "default_output_device": 0}],
    )

    assert phone_mic_mixer.SoundDeviceOutput._preferred_device() is None


def test_preferred_device_survives_a_query_error(monkeypatch):
    if phone_mic_mixer.sd is None:
        pytest.skip("sounddevice not installed")

    def raise_portaudio_error():
        raise phone_mic_mixer.sd.PortAudioError("no devices")

    monkeypatch.setattr(phone_mic_mixer.sd, "query_hostapis", raise_portaudio_error)

    assert phone_mic_mixer.SoundDeviceOutput._preferred_device() is None


def test_sound_device_output_requests_low_latency(monkeypatch):
    if phone_mic_mixer.sd is None:
        pytest.skip("sounddevice not installed")

    captured = {}

    class FakeRawOutputStream:
        latency = 0.03

        def __init__(self, **kwargs):
            captured.update(kwargs)

        def start(self):
            pass

        def stop(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(phone_mic_mixer.sd, "RawOutputStream", FakeRawOutputStream)
    monkeypatch.setattr(
        phone_mic_mixer.SoundDeviceOutput, "_preferred_device", staticmethod(lambda: None)
    )

    output = phone_mic_mixer.SoundDeviceOutput()
    output.open()
    output.close()

    assert captured["latency"] == "low"
    assert captured["device"] is None
    assert captured["samplerate"] == phone_mic_mixer.SAMPLE_RATE_OUT
    assert output._resampler is None


def test_sound_device_output_opens_at_the_device_rate(monkeypatch):
    if phone_mic_mixer.sd is None:
        pytest.skip("sounddevice not installed")

    captured = {}

    class FakeRawOutputStream:
        latency = 0.003

        def __init__(self, **kwargs):
            captured.update(kwargs)

        def start(self):
            pass

        def stop(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(phone_mic_mixer.sd, "RawOutputStream", FakeRawOutputStream)
    monkeypatch.setattr(
        phone_mic_mixer.sd, "query_devices", lambda device: {"default_samplerate": 48000.0}
    )
    monkeypatch.setattr(
        phone_mic_mixer.SoundDeviceOutput, "_preferred_device", staticmethod(lambda: 7)
    )

    output = phone_mic_mixer.SoundDeviceOutput()
    output.open()
    output.close()

    assert captured["samplerate"] == 48000
    assert captured["device"] == 7
    assert output._resampler is not None


def test_sound_device_output_resamples_on_write(monkeypatch):
    if phone_mic_mixer.sd is None:
        pytest.skip("sounddevice not installed")

    written = []

    class FakeRawOutputStream:
        latency = 0.003

        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

        def write(self, pcm):
            written.append(pcm)

        def stop(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(phone_mic_mixer.sd, "RawOutputStream", FakeRawOutputStream)
    monkeypatch.setattr(
        phone_mic_mixer.sd, "query_devices", lambda device: {"default_samplerate": 48000.0}
    )
    monkeypatch.setattr(
        phone_mic_mixer.SoundDeviceOutput, "_preferred_device", staticmethod(lambda: 7)
    )

    output = phone_mic_mixer.SoundDeviceOutput()
    output.open()
    output.write(struct.pack("<8h", 0, 0, 1000, 1000, 2000, 2000, 3000, 3000))
    output.close()

    values = list(struct.unpack(f"<{len(written[0]) // 2}h", written[0]))
    assert values == [0, 0, 918, 918, 1837, 1837, 2756, 2756]


def test_device_rate_uses_the_devices_default(monkeypatch):
    if phone_mic_mixer.sd is None:
        pytest.skip("sounddevice not installed")

    monkeypatch.setattr(
        phone_mic_mixer.sd, "query_devices", lambda device: {"default_samplerate": 48000.0}
    )

    assert phone_mic_mixer.SoundDeviceOutput._device_rate(7) == 48000


def test_device_rate_falls_back_without_a_device():
    assert phone_mic_mixer.SoundDeviceOutput._device_rate(None) == phone_mic_mixer.SAMPLE_RATE_OUT


def test_resampler_interpolates_between_frames():
    resampler = phone_mic_mixer._StereoResampler(2.0)
    pcm = struct.pack("<8h", 0, 0, 1000, 1000, 2000, 2000, 3000, 3000)

    out = resampler.process(pcm)

    values = list(struct.unpack(f"<{len(out) // 2}h", out))
    assert values == [0, 0, 500, 500, 1000, 1000, 1500, 1500, 2000, 2000, 2500, 2500]


def test_resampler_preserves_constants_and_the_output_rate():
    resampler = phone_mic_mixer._StereoResampler(48000 / 44100)
    frames_in = 0
    frames_out = 0

    for _ in range(100):
        out = resampler.process(struct.pack("<4h", 1000, -1000, 1000, -1000))
        frames_in += 2
        frames_out += len(out) // 4
        if out:
            assert set(struct.unpack(f"<{len(out) // 2}h", out)) == {1000, -1000}

    assert abs(frames_out - frames_in * 48000 / 44100) <= 1
