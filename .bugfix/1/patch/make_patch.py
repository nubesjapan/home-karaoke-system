"""Generate .bugfix/1/1.patch: pre-fix -> post-fix diff of the two production files.

The phone-mic feature is uncommitted (untracked), so git diff has no baseline;
this script reconstructs the pre-fix content by inverting the fix edits (each
pair is asserted to occur exactly once), then emits a git-apply-compatible
unified diff with repo-relative a/ b/ paths, preserving each file's
line-ending style.
"""

import difflib
from pathlib import Path

ROOT = Path(r"D:\Projects\home-karaoke-system")
PATCH = ROOT / ".bugfix" / "1" / "1.patch"
PRE_DIR = ROOT / ".bugfix" / "1" / "patch" / "pre_fix"

MIXER_PAIRS = [
    (
'''import logging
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
from pikaraoke.lib.phone_mic_manager import MicStatus, PhoneMicStream, native_lock''',
'''import logging
import shutil
import struct
import subprocess
import threading
import time

from pikaraoke.lib.get_platform import is_linux
from pikaraoke.lib.phone_mic_manager import MicStatus, PhoneMicStream''',
    ),
    (
'''# How long to wait between reopen attempts for a lost output device.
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
    return time.sleep''',
'''# How long to wait between reopen attempts for a lost output device.
REOPEN_INTERVAL_S = 2.0


def _real_thread_class() -> type:
    """The unpatched Thread class, so the mixer is not a gevent greenlet.

    app.py monkey-patches threading, turning Thread into a cooperative greenlet.
    Blocking backend writes on a greenlet would freeze the whole event loop, so
    the original OS thread class is recovered when patching is in effect.
    """
    try:
        import gevent.monkey

        if gevent.monkey.is_module_patched("threading"):
            return gevent.monkey.get_original("threading", "Thread")
    except (ImportError, ValueError):
        pass
    return threading.Thread''',
    ),
    (
'''class PhoneMicMixer:
    """Mixes every attached phone mic into one shared output stream.

    A 20 ms tick pops one frame worth of samples from each stream's ring buffer
    (jitter- and drift-compensated), resamples 16 kHz to 48 kHz, applies the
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
        self._result = self._pool.spawn(self.run)''',
'''class PhoneMicMixer(_real_thread_class()):
    """Mixes every attached phone mic into one shared output stream.

    A 20 ms tick pops one frame worth of samples from each stream's ring buffer
    (jitter- and drift-compensated), resamples 16 kHz to 48 kHz, applies the
    stream's volume and host-mute gate, sums all streams and writes one int16
    stereo block to the backend.
    """

    def __init__(self, output: PhoneMicOutput | None = None) -> None:
        super().__init__(daemon=True, name="PhoneMicMixer")
        self._output = output
        self._attached: dict[str, PhoneMicStream] = {}
        self._primed: set[str] = set()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._write_failed = False
        self._output_healthy: bool = True
        self._next_reopen: float = 0.0''',
    ),
    ("        while not self._stop:", "        while not self._stop_event.is_set():"),
    ("                self._sleep(FRAME_MS / 1000)", "                self._stop_event.wait(FRAME_MS / 1000)"),
    (
'''    def stop(self) -> None:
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
            logging.warning("Phone mic mixer thread did not stop; abandoning it")''',
'''    def stop(self) -> None:
        """Signal the thread to finish and wait for it to exit."""
        self._stop_event.set()
        if self.is_alive():
            self.join(timeout=2)''',
    ),
]

MANAGER_PAIRS = [
    (
'''def native_lock():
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
    """A bounded, byte-capped deque of PCM chunks shared with the mixer thread.''',
'''class MicRingBuffer:
    """A bounded, byte-capped deque of PCM chunks shared with the mixer thread.''',
    ),
    ("        self._lock = native_lock()", "        self._lock = threading.Lock()"),
]

FILES = [
    ("pikaraoke/lib/phone_mic_mixer.py", MIXER_PAIRS),
    ("pikaraoke/lib/phone_mic_manager.py", MANAGER_PAIRS),
]


def to_pre_fix(text: str, pairs, name: str) -> str:
    for new, old in pairs:
        count = text.count(new)
        assert count == 1, f"{name}: expected 1 occurrence, found {count}"
        text = text.replace(new, old)
    return text


patch_parts = []
PRE_DIR.mkdir(parents=True, exist_ok=True)
for rel, pairs in FILES:
    raw = (ROOT / rel).read_bytes()
    crlf = b"\r\n" in raw
    text = raw.decode("utf-8").replace("\r\n", "\n")
    pre = to_pre_fix(text, pairs, rel)
    if crlf:
        text = text.replace("\n", "\r\n")
        pre = pre.replace("\n", "\r\n")
    (PRE_DIR / Path(rel).name).write_bytes(pre.encode("utf-8"))
    patch_parts.extend(
        difflib.unified_diff(
            pre.splitlines(keepends=True),
            text.splitlines(keepends=True),
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
        )
    )

PATCH.write_bytes("".join(patch_parts).encode("utf-8"))
print(f"wrote {PATCH} ({len(patch_parts)} diff lines)")