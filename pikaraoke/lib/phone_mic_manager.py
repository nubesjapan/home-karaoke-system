"""Server-side phone microphone roster and lifecycle authority.

Owns every phone mic stream: who may enable one, the per-phone state machine
(connecting -> live -> muted / interrupted), the reconnect grace window, the
admin oversight actions, and the roster/owner pushes. This module must not
import the mixer module at load time - the mixer imports the domain objects
from here - so the mixer is held as a duck-typed collaborator instead.
"""

import enum
import logging
import struct
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field

# Wire format of an incoming frame: 20 ms of 44.1 kHz mono s16le audio (1764 B).
SAMPLES_PER_FRAME = 882
FRAME_BYTES = SAMPLES_PER_FRAME * 2
MIN_FRAME_BYTES = 2
MAX_FRAME_BYTES = 8820

# Ring buffer holds 500 ms of audio (25 x 20 ms chunks), bounding latency and
# memory under flood or Wi-Fi jitter. Filled past capacity, oldest audio drops.
RING_CAPACITY_BYTES = 25 * FRAME_BYTES

MAX_STREAMS = 8
INTERRUPTED_GRACE_S = 10.0
CONNECTING_TIMEOUT_S = 5.0
REAP_INTERVAL_S = 1.0
MAX_NAME_LENGTH = 30
DEFAULT_NAME = "Phone"
MAX_SENSITIVITY = 200


class MicStatus(enum.Enum):
    """Lifecycle state of one phone mic stream."""

    CONNECTING = "connecting"
    LIVE = "live"
    MUTED = "muted"
    INTERRUPTED = "interrupted"


def native_lock():
    """A real C lock, safe to share between the event loop and the mixer thread.

    gevent monkey-patching replaces threading.Lock with a cooperative lock the
    mixer's native thread must not touch, so the original is recovered when
    patching is in effect.
    """
    try:
        import gevent.monkey

        if gevent.monkey.is_module_patched("threading"):
            return gevent.monkey.get_original("threading", "Lock")()
    except (ImportError, ValueError):
        pass
    return threading.Lock()


class MicRingBuffer:
    """A bounded, byte-capped deque of PCM chunks shared with the mixer thread.

    The socket hot path pushes under the lock; the mixer thread pops fixed-size
    sample blocks under the same lock. Overflow drops the oldest audio so memory
    and latency stay bounded no matter how fast a phone sends.
    """

    def __init__(self, capacity_bytes: int = RING_CAPACITY_BYTES) -> None:
        self._chunks: deque[bytes] = deque()
        self._bytes = 0
        self._capacity_bytes = capacity_bytes
        self._lock = native_lock()
        self._partial = b""

    def push(self, pcm: bytes) -> None:
        """Append one PCM chunk, dropping the oldest chunks past capacity."""
        if not pcm:
            return
        with self._lock:
            self._chunks.append(pcm)
            self._bytes += len(pcm)
            while self._chunks and self._bytes > self._capacity_bytes:
                self._bytes -= len(self._chunks.popleft())

    def pop_samples(self, count: int) -> list[int]:
        """Pop exactly ``count`` int16 samples, padding with silence on underflow."""
        with self._lock:
            needed = count * 2
            data = self._partial
            self._partial = b""
            while len(data) < needed and self._chunks:
                chunk = self._chunks.popleft()
                self._bytes -= len(chunk)
                data += chunk
            if len(data) < needed:
                available = len(data) // 2
                samples = list(struct.unpack(f"<{available}h", data[: available * 2]))
                samples.extend([0] * (count - available))
                return samples
            samples = list(struct.unpack(f"<{count}h", data[:needed]))
            self._partial = data[needed:]
            return samples

    def buffered_samples(self) -> int:
        """Samples currently buffered, including a partially consumed frame."""
        with self._lock:
            return (self._bytes + len(self._partial)) // 2

    def clear(self) -> None:
        """Drop all buffered audio."""
        with self._lock:
            self._chunks.clear()
            self._partial = b""
            self._bytes = 0


@dataclass
class PhoneMicStream:
    """One phone's mic: its identity, state and ring buffer."""

    mic_id: str
    sid: str
    display_name: str
    status: MicStatus = MicStatus.CONNECTING
    noise_cancellation: bool = True
    volume: int = 100
    sensitivity: int = 100
    enabled_at: float = 0.0
    interrupted_at: float | None = None
    ever_live: bool = False
    buffer: MicRingBuffer = field(default_factory=MicRingBuffer)


@dataclass
class RosterEntry:
    """Projection of a stream for the admin roster push."""

    mic_id: str
    display_name: str
    status: str
    noise_cancellation: bool
    volume: int
    sensitivity: int

    def to_dict(self) -> dict:
        return {
            "mic_id": self.mic_id,
            "display_name": self.display_name,
            "status": self.status,
            "noise_cancellation": self.noise_cancellation,
            "volume": self.volume,
            "sensitivity": self.sensitivity,
        }


class PhoneMicManager:
    """Roster owner and lifecycle authority for phone microphone streaming.

    All roster mutations run on the gevent event loop (socket handlers and the
    reaper); the mixer thread only reads scalar flags and ring buffers under
    their locks. Pushes are emitted inline with each mutation so both UIs update
    within one second.
    """

    def __init__(self, socketio=None, mixer=None, enabled: bool = True, clock=None) -> None:
        self._socketio = socketio
        self._mixer = mixer
        self._enabled = bool(enabled)
        self._clock = clock or time.monotonic
        self._streams: dict[str, PhoneMicStream] = {}
        self._sid_to_mic: dict[str, str] = {}
        self._stopping = False
        self._reaper_started = False
        if self._enabled and self._mixer is not None:
            self._mixer.start()

    @property
    def enabled(self) -> bool:
        return self._enabled

    def _emit(self, event: str, data, room: str | None = None) -> None:
        if self._socketio is None:
            return
        try:
            if room is not None:
                self._socketio.emit(event, data, room=room)
            else:
                self._socketio.emit(event, data)
        except Exception as error:
            logging.warning("Phone mic emit %s failed: %s", event, error)

    def _state_payload(self, stream: PhoneMicStream | None) -> dict:
        if stream is None:
            return {
                "mic_id": None,
                "status": "off",
                "display_name": "",
                "noise_cancellation": True,
                "volume": 100,
                "sensitivity": 100,
                "error": None,
            }
        return {
            "mic_id": stream.mic_id,
            "status": stream.status.value,
            "display_name": stream.display_name,
            "noise_cancellation": stream.noise_cancellation,
            "volume": stream.volume,
            "sensitivity": stream.sensitivity,
            "error": None,
        }

    def _emit_state(
        self, sid: str, stream: PhoneMicStream | None, error: str | None = None
    ) -> None:
        payload = self._state_payload(stream)
        payload["error"] = error
        self._emit("phone_mic_state", payload, room=sid)

    def _push_roster(self) -> None:
        self._emit("phone_mic_roster", [entry.to_dict() for entry in self.roster()])

    def _normalize_name(self, name: str | None) -> str:
        if not isinstance(name, str):
            return DEFAULT_NAME
        trimmed = name.strip()
        if not trimmed:
            return DEFAULT_NAME
        return trimmed[:MAX_NAME_LENGTH]

    def _stream_for_sid(self, sid: str) -> PhoneMicStream | None:
        mic_id = self._sid_to_mic.get(sid)
        if mic_id is None:
            return None
        return self._streams.get(mic_id)

    def _ensure_reaper(self) -> None:
        if self._reaper_started:
            return
        self._reaper_started = True
        if self._socketio is None or not hasattr(self._socketio, "start_background_task"):
            return
        try:
            self._socketio.start_background_task(self._reaper_loop)
        except Exception as error:
            logging.warning("Could not start phone mic reaper: %s", error)

    def _reaper_loop(self) -> None:
        while not self._stopping:
            try:
                self._socketio.sleep(REAP_INTERVAL_S)
            except Exception:
                time.sleep(REAP_INTERVAL_S)
            if self._stopping:
                break
            try:
                self._reap_expired(self._clock())
            except Exception as error:
                logging.warning("Phone mic reaper error: %s", error)

    def _reap_expired(self, now: float) -> None:
        changed = False
        for mic_id, stream in list(self._streams.items()):
            if stream.status == MicStatus.INTERRUPTED:
                if stream.interrupted_at is not None and (
                    now - stream.interrupted_at >= INTERRUPTED_GRACE_S
                ):
                    self._remove_stream(mic_id)
                    changed = True
            elif not stream.ever_live and (now - stream.enabled_at >= CONNECTING_TIMEOUT_S):
                self._remove_stream(mic_id)
                changed = True
        if changed:
            self._push_roster()

    def _remove_stream(self, mic_id: str) -> None:
        stream = self._streams.pop(mic_id, None)
        if stream is None:
            return
        self._sid_to_mic.pop(stream.sid, None)
        if self._mixer is not None:
            self._mixer.detach(mic_id)
        stream.buffer.clear()
        logging.info("Phone mic %s removed (%s)", mic_id, stream.display_name)

    def enable(self, sid: str, display_name: str | None = None, mic_id: str | None = None):
        """Enable or resume this phone's mic; pushes state and roster inline."""
        if not self._enabled:
            self._emit_state(sid, None, error="feature_disabled")
            logging.warning("Phone mic enable refused: feature disabled")
            return None

        owned = self._stream_for_sid(sid)
        if owned is not None:
            self._emit_state(sid, owned)
            return owned

        if mic_id is not None:
            return self._resume(sid, mic_id)

        if len(self._streams) >= MAX_STREAMS:
            self._emit_state(sid, None, error="capacity")
            logging.warning("Phone mic enable refused: capacity reached (%d)", len(self._streams))
            return None

        new_id = uuid.uuid4().hex
        stream = PhoneMicStream(
            mic_id=new_id,
            sid=sid,
            display_name=self._normalize_name(display_name),
            status=MicStatus.CONNECTING,
            enabled_at=self._clock(),
        )
        self._streams[new_id] = stream
        self._sid_to_mic[sid] = new_id
        if self._mixer is not None:
            self._mixer.attach(stream)
        self._ensure_reaper()
        self._emit_state(sid, stream)
        self._push_roster()
        logging.info("Phone mic %s enabled for %s (%s)", new_id, sid, stream.display_name)
        return stream

    def _resume(self, sid: str, mic_id: str) -> PhoneMicStream | None:
        stream = self._streams.get(mic_id)
        if stream is None or stream.status != MicStatus.INTERRUPTED:
            self._emit_state(sid, None, error="session_ended")
            logging.warning("Phone mic resume refused for stale mic_id %s", mic_id)
            return None
        self._sid_to_mic.pop(stream.sid, None)
        stream.sid = sid
        stream.interrupted_at = None
        stream.status = MicStatus.LIVE
        self._sid_to_mic[sid] = mic_id
        if self._mixer is not None:
            self._mixer.attach(stream)
        self._emit_state(sid, stream)
        self._push_roster()
        logging.info("Phone mic %s resumed for %s", mic_id, sid)
        return stream

    def disable(self, sid: str) -> None:
        """End this phone's own stream; audio stops within one mixer tick."""
        mic_id = self._sid_to_mic.get(sid)
        if mic_id is None:
            logging.debug("Phone mic disable from sid without a stream: %s", sid)
            return
        self._remove_stream(mic_id)
        self._emit_state(sid, None)
        self._push_roster()

    def ingest_audio(self, sid: str, pcm: bytes) -> None:
        """Hot path: queue one PCM frame for this sid's stream; never replies."""
        if not self._enabled:
            return
        mic_id = self._sid_to_mic.get(sid)
        if mic_id is None:
            logging.debug("Phone mic audio from unknown sid %s", sid)
            return
        stream = self._streams.get(mic_id)
        if stream is None:
            return
        if not isinstance(pcm, (bytes, bytearray)) or not (
            MIN_FRAME_BYTES <= len(pcm) <= MAX_FRAME_BYTES
        ):
            logging.debug("Phone mic dropped malformed frame from sid %s", sid)
            return
        stream.buffer.push(bytes(pcm))
        if not stream.ever_live:
            stream.ever_live = True
            if stream.status == MicStatus.CONNECTING:
                stream.status = MicStatus.LIVE
                self._emit_state(stream.sid, stream)
                self._push_roster()

    def set_noise_cancellation(self, sid: str, enabled: bool) -> None:
        """Owner-gated: record this phone's noise-cancellation preference."""
        stream = self._stream_for_sid(sid)
        if stream is None:
            logging.warning("Phone mic NC toggle from non-owner sid %s", sid)
            return
        stream.noise_cancellation = bool(enabled)
        self._emit_state(stream.sid, stream)
        self._push_roster()

    def set_display_name(self, sid: str, name: str) -> None:
        """Owner-gated: set this phone's roster label (empty input is a no-op)."""
        stream = self._stream_for_sid(sid)
        if stream is None:
            logging.warning("Phone mic rename from non-owner sid %s", sid)
            return
        if not isinstance(name, str) or not name.strip():
            return
        stream.display_name = name.strip()[:MAX_NAME_LENGTH]
        self._emit_state(stream.sid, stream)
        self._push_roster()

    def set_sensitivity(self, sid: str, sensitivity: int) -> None:
        """Owner-gated: set this phone's input gain (clamped 0-200 %)."""
        stream = self._stream_for_sid(sid)
        if stream is None:
            logging.warning("Phone mic sensitivity from non-owner sid %s", sid)
            return
        try:
            clamped = max(0, min(MAX_SENSITIVITY, int(sensitivity)))
        except (TypeError, ValueError):
            return
        stream.sensitivity = clamped
        self._emit_state(stream.sid, stream)

    def admin_set_muted(self, mic_id: str, muted: bool) -> None:
        """Host mute/unmute by mic_id; unknown mic_id is a no-op."""
        stream = self._streams.get(mic_id)
        if stream is None:
            logging.debug("Phone mic mute for unknown mic_id %s", mic_id)
            return
        if muted and stream.status in (MicStatus.LIVE, MicStatus.CONNECTING):
            stream.status = MicStatus.MUTED
        elif not muted and stream.status == MicStatus.MUTED:
            stream.status = MicStatus.LIVE
        self._emit_state(stream.sid, stream)
        self._push_roster()
        logging.info("Phone mic %s %s", mic_id, "muted" if muted else "unmuted")

    def admin_set_volume(self, mic_id: str, volume: int) -> None:
        """Host volume by mic_id (clamped 0-100); unknown mic_id is a no-op."""
        stream = self._streams.get(mic_id)
        if stream is None:
            logging.debug("Phone mic volume for unknown mic_id %s", mic_id)
            return
        try:
            clamped = max(0, min(100, int(volume)))
        except (TypeError, ValueError):
            return
        stream.volume = clamped
        self._emit_state(stream.sid, stream)
        self._push_roster()

    def handle_disconnect(self, sid: str) -> None:
        """Mark the sid's stream interrupted, detach audio, start the grace clock."""
        mic_id = self._sid_to_mic.get(sid)
        if mic_id is None:
            return
        stream = self._streams.get(mic_id)
        self._sid_to_mic.pop(sid, None)
        if stream is None or stream.status == MicStatus.INTERRUPTED:
            return
        stream.status = MicStatus.INTERRUPTED
        stream.interrupted_at = self._clock()
        if self._mixer is not None:
            self._mixer.detach(mic_id)
        stream.buffer.clear()
        self._ensure_reaper()
        self._push_roster()
        logging.info("Phone mic %s interrupted (disconnect of %s)", mic_id, sid)

    def roster(self) -> list[RosterEntry]:
        """Current roster, oldest-enabled first."""
        ordered = sorted(self._streams.values(), key=lambda stream: stream.enabled_at)
        return [
            RosterEntry(
                mic_id=stream.mic_id,
                display_name=stream.display_name,
                status=stream.status.value,
                noise_cancellation=stream.noise_cancellation,
                volume=stream.volume,
                sensitivity=stream.sensitivity,
            )
            for stream in ordered
        ]

    def stop(self) -> None:
        """Clear the roster, stop the reaper and join the mixer thread."""
        self._stopping = True
        for mic_id in list(self._streams):
            self._remove_stream(mic_id)
        self._streams.clear()
        self._sid_to_mic.clear()
        if self._mixer is not None:
            self._mixer.stop()
