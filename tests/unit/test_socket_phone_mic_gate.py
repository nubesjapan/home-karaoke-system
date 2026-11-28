"""Socket-level gating for the phone mic surface.

The audience gate in test_socket_mic_gate.py proves each event names its
audience; this file proves the two stronger rules the manager owns: admin
events are refused for guests, and the self-service events are owner-gated by
request.sid, so one phone cannot touch another's mic.
"""

import struct
from unittest.mock import MagicMock

import pytest
from flask import Flask
from flask_socketio import SocketIO

from pikaraoke.lib.phone_mic_manager import (
    SAMPLES_PER_FRAME,
    MicStatus,
    PhoneMicManager,
)
from pikaraoke.routes.socket_events import setup_socket_events
from tests.conftest import StubAdminAuth


class FakeMixer:
    def __init__(self):
        self.attached = {}

    def attach(self, stream):
        self.attached[stream.mic_id] = stream

    def detach(self, mic_id):
        self.attached.pop(mic_id, None)

    def start(self):
        pass

    def stop(self):
        pass


def frame(value=1000):
    return struct.pack(f"<{SAMPLES_PER_FRAME}h", *([value] * SAMPLES_PER_FRAME))


def make_app(admin: bool):
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test"
    app.config["ADMIN_AUTH"] = StubAdminAuth(admin)

    socketio = SocketIO(app, async_mode="threading")
    manager = PhoneMicManager(socketio=socketio, mixer=FakeMixer(), enabled=True)
    # The reaper is a background loop; pin it off so tests stay deterministic.
    manager._reaper_started = True

    karaoke = MagicMock()
    karaoke.phone_mic_manager = manager
    app.config["KARAOKE_INSTANCE"] = karaoke

    setup_socket_events(socketio)
    return app, socketio, manager


ADMIN_EVENTS = [
    ("phone_mic_admin_mute", {"mic_id": None}),
    ("phone_mic_admin_unmute", {"mic_id": None}),
    ("phone_mic_admin_set_volume", {"mic_id": None, "volume": 50}),
    ("phone_mic_request_roster", None),
]


@pytest.mark.parametrize("event,payload", ADMIN_EVENTS)
def test_guest_admin_events_are_refused(event, payload):
    app, socketio, manager = make_app(admin=False)
    stream = manager.enable("owner-sid", "Alice")
    manager.ingest_audio("owner-sid", frame())

    client = socketio.test_client(app)
    client.get_received()
    if payload is None:
        client.emit(event)
    else:
        client.emit(event, dict(payload, mic_id=stream.mic_id))

    assert stream.status == MicStatus.LIVE
    assert stream.volume == 100
    assert client.get_received() == []


def test_admin_can_mute_a_phone():
    app, socketio, manager = make_app(admin=True)
    stream = manager.enable("owner-sid", "Alice")
    manager.ingest_audio("owner-sid", frame())

    client = socketio.test_client(app)
    client.emit("phone_mic_admin_mute", {"mic_id": stream.mic_id})

    assert stream.status == MicStatus.MUTED


def test_admin_can_unmute_a_phone():
    app, socketio, manager = make_app(admin=True)
    stream = manager.enable("owner-sid", "Alice")
    manager.ingest_audio("owner-sid", frame())
    manager.admin_set_muted(stream.mic_id, True)

    client = socketio.test_client(app)
    client.emit("phone_mic_admin_unmute", {"mic_id": stream.mic_id})

    assert stream.status == MicStatus.LIVE


def test_admin_can_set_volume():
    app, socketio, manager = make_app(admin=True)
    stream = manager.enable("owner-sid", "Alice")
    manager.ingest_audio("owner-sid", frame())

    client = socketio.test_client(app)
    client.emit("phone_mic_admin_set_volume", {"mic_id": stream.mic_id, "volume": 40})

    assert stream.volume == 40


def test_admin_can_request_the_roster():
    app, socketio, manager = make_app(admin=True)
    stream = manager.enable("owner-sid", "Alice")

    client = socketio.test_client(app)
    client.emit("phone_mic_request_roster")

    received = [item for item in client.get_received() if item["name"] == "phone_mic_roster"]
    assert received
    assert received[-1]["args"][0][0]["mic_id"] == stream.mic_id


def test_a_non_owner_cannot_touch_another_phone():
    app, socketio, manager = make_app(admin=True)
    owner = socketio.test_client(app)
    intruder = socketio.test_client(app)

    owner.emit("phone_mic_enable", {"display_name": "Alice"})
    roster = manager.roster()
    assert len(roster) == 1
    assert roster[0].display_name == "Alice"

    intruder.emit("phone_mic_disable")
    intruder.emit("phone_mic_set_display_name", {"name": "Hacked"})
    intruder.emit("phone_mic_set_noise_cancellation", {"enabled": False})
    intruder.emit("phone_mic_set_sensitivity", {"sensitivity": 10})

    roster = manager.roster()
    assert len(roster) == 1
    assert roster[0].display_name == "Alice"
    assert roster[0].noise_cancellation is True
    assert roster[0].sensitivity == 100


def test_owner_can_set_sensitivity():
    app, socketio, manager = make_app(admin=True)
    owner = socketio.test_client(app)

    owner.emit("phone_mic_enable", {"display_name": "Alice"})
    owner.emit("phone_mic_set_sensitivity", {"sensitivity": 150})

    assert manager.roster()[0].sensitivity == 150


def test_binary_hot_path_emits_nothing_back_in_steady_state():
    app, socketio, manager = make_app(admin=True)
    owner = socketio.test_client(app)

    owner.emit("phone_mic_enable", {"display_name": "Alice"})
    owner.emit("phone_mic_audio", frame())
    owner.get_received()

    owner.emit("phone_mic_audio", frame())

    assert owner.get_received() == []
