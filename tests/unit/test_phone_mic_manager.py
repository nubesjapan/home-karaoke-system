"""Unit tests for the phone mic lifecycle manager.

A fake socketio records pushes (never emits over a real transport) and a fake
mixer records attach/detach, so lifecycle, gating, the grace window and the
pushed payloads are asserted without any audio device or event loop.
"""

import struct

import pytest

from pikaraoke.lib.phone_mic_manager import (
    CONNECTING_TIMEOUT_S,
    INTERRUPTED_GRACE_S,
    MAX_FRAME_BYTES,
    MAX_NAME_LENGTH,
    MAX_STREAMS,
    SAMPLES_PER_FRAME,
    MicRingBuffer,
    MicStatus,
    PhoneMicManager,
)


class FakeMixer:
    def __init__(self):
        self.attached = {}
        self.started = False
        self.stopped = False

    def attach(self, stream):
        self.attached[stream.mic_id] = stream

    def detach(self, mic_id):
        self.attached.pop(mic_id, None)

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


class FakeSocketIO:
    def __init__(self):
        self.emitted = []
        self.background = []

    def emit(self, event, data, room=None):
        self.emitted.append((event, data, room))

    def sleep(self, seconds):
        pass

    def start_background_task(self, fn):
        self.background.append(fn)
        return None

    def events(self, name):
        return [data for (event, data, room) in self.emitted if event == name]


class Clock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def env():
    mixer = FakeMixer()
    io = FakeSocketIO()
    clock = Clock()
    manager = PhoneMicManager(socketio=io, mixer=mixer, enabled=True, clock=clock)
    return manager, mixer, io, clock


def frame(value=1000):
    return struct.pack(f"<{SAMPLES_PER_FRAME}h", *([value] * SAMPLES_PER_FRAME))


def test_enable_starts_mixer(env):
    manager, mixer, io, clock = env
    assert mixer.started is True


def test_enable_creates_connecting_stream(env):
    manager, mixer, io, clock = env

    stream = manager.enable("s1", "Alice")

    assert stream is not None
    assert stream.status == MicStatus.CONNECTING
    assert stream.mic_id in mixer.attached
    assert manager.roster()[0].display_name == "Alice"
    assert io.events("phone_mic_state")[-1]["status"] == "connecting"
    assert io.events("phone_mic_state")[-1]["sensitivity"] == 100
    assert io.events("phone_mic_roster")[-1][0]["mic_id"] == stream.mic_id


def test_feature_disabled_refuses():
    io = FakeSocketIO()
    mixer = FakeMixer()
    manager = PhoneMicManager(socketio=io, mixer=mixer, enabled=False, clock=Clock())

    assert manager.enable("s1", "Alice") is None
    assert io.events("phone_mic_state")[-1]["error"] == "feature_disabled"
    assert mixer.started is False
    assert manager.roster() == []


def test_re_enable_is_a_noop(env):
    manager, mixer, io, clock = env
    first = manager.enable("s1", "Alice")

    second = manager.enable("s1", "Bob")

    assert second.mic_id == first.mic_id
    assert second.display_name == "Alice"
    assert len(manager.roster()) == 1


def test_capacity_refusal(env):
    manager, mixer, io, clock = env
    for index in range(MAX_STREAMS):
        assert manager.enable(f"s{index}", f"P{index}") is not None

    assert manager.enable("overflow", "Nope") is None
    assert io.events("phone_mic_state")[-1]["error"] == "capacity"
    assert len(manager.roster()) == MAX_STREAMS


def test_name_is_truncated(env):
    manager, *_ = env
    stream = manager.enable("s1", "  " + "x" * (MAX_NAME_LENGTH + 10) + "  ")
    assert stream.display_name == "x" * MAX_NAME_LENGTH


def test_empty_name_falls_back(env):
    manager, *_ = env
    stream = manager.enable("s1", "   ")
    assert stream.display_name == "Phone"


def test_first_frame_transitions_to_live(env):
    manager, mixer, io, clock = env
    stream = manager.enable("s1", "Alice")

    manager.ingest_audio("s1", frame())

    assert stream.status == MicStatus.LIVE
    assert io.events("phone_mic_state")[-1]["status"] == "live"


def test_oversized_frame_is_dropped(env):
    manager, *_ = env
    stream = manager.enable("s1", "Alice")

    manager.ingest_audio("s1", b"\x00" * (MAX_FRAME_BYTES + 1))

    assert stream.status == MicStatus.CONNECTING


def test_non_owner_cannot_toggle_another_phone(env):
    manager, mixer, io, clock = env
    stream = manager.enable("s1", "Alice")

    manager.set_noise_cancellation("intruder", False)
    manager.set_display_name("intruder", "Hacked")

    assert stream.noise_cancellation is True
    assert stream.display_name == "Alice"


def test_owner_updates_noise_cancellation_and_name(env):
    manager, mixer, io, clock = env
    stream = manager.enable("s1", "Alice")

    manager.set_noise_cancellation("s1", False)
    manager.set_display_name("s1", "  Kitchen  ")

    assert stream.noise_cancellation is False
    assert stream.display_name == "Kitchen"


def test_owner_sets_sensitivity(env):
    manager, *_ = env
    stream = manager.enable("s1", "Alice")

    manager.set_sensitivity("s1", 150)
    assert stream.sensitivity == 150
    assert manager.roster()[0].sensitivity == 150
    manager.set_sensitivity("s1", 999)
    assert stream.sensitivity == 200
    manager.set_sensitivity("s1", -10)
    assert stream.sensitivity == 0


def test_non_owner_cannot_set_sensitivity(env):
    manager, *_ = env
    stream = manager.enable("s1", "Alice")

    manager.set_sensitivity("intruder", 10)

    assert stream.sensitivity == 100


def test_admin_mute_and_unmute(env):
    manager, mixer, io, clock = env
    stream = manager.enable("s1", "Alice")

    manager.admin_set_muted(stream.mic_id, True)
    assert stream.status == MicStatus.MUTED
    manager.admin_set_muted(stream.mic_id, False)
    assert stream.status == MicStatus.LIVE


def test_admin_volume_is_clamped(env):
    manager, mixer, io, clock = env
    stream = manager.enable("s1", "Alice")

    manager.admin_set_volume(stream.mic_id, 250)
    assert stream.volume == 100
    manager.admin_set_volume(stream.mic_id, -30)
    assert stream.volume == 0


def test_admin_actions_on_unknown_mic_are_noops(env):
    manager, mixer, io, clock = env
    manager.enable("s1", "Alice")
    before = len(io.emitted)

    manager.admin_set_muted("nope", True)
    manager.admin_set_volume("nope", 50)

    assert len(io.emitted) == before


def test_disable_removes_stream(env):
    manager, mixer, io, clock = env
    stream = manager.enable("s1", "Alice")

    manager.disable("s1")

    assert manager.roster() == []
    assert stream.mic_id not in mixer.attached
    assert io.events("phone_mic_state")[-1]["status"] == "off"


def test_disconnect_interrupts_and_resume_restores(env):
    manager, mixer, io, clock = env
    stream = manager.enable("s1", "Alice")
    manager.ingest_audio("s1", frame())

    manager.handle_disconnect("s1")
    assert stream.status == MicStatus.INTERRUPTED
    assert stream.mic_id not in mixer.attached

    clock.now = 5.0
    resumed = manager.enable("s2", mic_id=stream.mic_id)

    assert resumed is stream
    assert stream.status == MicStatus.LIVE
    assert stream.sid == "s2"
    assert stream.mic_id in mixer.attached


def test_resume_of_a_live_stream_is_refused(env):
    manager, mixer, io, clock = env
    stream = manager.enable("s1", "Alice")
    manager.ingest_audio("s1", frame())

    refused = manager.enable("s2", mic_id=stream.mic_id)

    assert refused is None
    assert io.events("phone_mic_state")[-1]["error"] == "session_ended"


def test_resume_after_window_is_refused(env):
    manager, mixer, io, clock = env
    stream = manager.enable("s1", "Alice")
    manager.ingest_audio("s1", frame())
    manager.handle_disconnect("s1")

    clock.now = INTERRUPTED_GRACE_S + 1
    manager._reap_expired(clock.now)
    assert manager.roster() == []

    refused = manager.enable("s2", mic_id=stream.mic_id)

    assert refused is None
    assert io.events("phone_mic_state")[-1]["error"] == "session_ended"


def test_connecting_timeout_removes_entry(env):
    manager, mixer, io, clock = env
    stream = manager.enable("s1", "Alice")

    clock.now = CONNECTING_TIMEOUT_S + 0.1
    manager._reap_expired(clock.now)

    assert manager.roster() == []
    assert stream.mic_id not in mixer.attached


def test_roster_is_oldest_first(env):
    manager, mixer, io, clock = env
    manager.enable("s1", "A")
    clock.now = 1.0
    manager.enable("s2", "B")
    clock.now = 2.0
    manager.enable("s3", "C")

    assert [entry.display_name for entry in manager.roster()] == ["A", "B", "C"]


def test_stop_clears_roster_and_stops_mixer(env):
    manager, mixer, io, clock = env
    manager.enable("s1", "A")

    manager.stop()

    assert manager.roster() == []
    assert mixer.stopped is True
    assert mixer.attached == {}


def test_buffered_samples_counts_partial_frames():
    buffer = MicRingBuffer()
    buffer.push(frame(1))

    assert buffer.buffered_samples() == SAMPLES_PER_FRAME

    buffer.pop_samples(100)

    assert buffer.buffered_samples() == SAMPLES_PER_FRAME - 100
