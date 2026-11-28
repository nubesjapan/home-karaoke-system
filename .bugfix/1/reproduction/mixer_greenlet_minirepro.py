"""Mini-repro: PhoneMicMixer-style class under gevent patch_all.

The mixer extends get_original("threading", "Thread") and paces itself by
blocking sounddevice writes. If the class is effectively a greenlet, the
blocking write loop starves the hub and the main greenlet never wakes.
"""

import sys
import time

from gevent import monkey

monkey.patch_all()

import gevent

import sounddevice as sd

RealThread = monkey.get_original("threading", "Thread")


class Mixer(RealThread):
    def run(self):
        print("[BUGFIX_REPRO_TRACE] mixer run entered", flush=True)
        stream = sd.RawOutputStream(samplerate=48000, channels=2, dtype="int16")
        stream.start()
        print("[BUGFIX_REPRO_TRACE] output stream opened", flush=True)
        pcm = b"\x00\x00" * 960 * 2
        for _ in range(50):
            stream.write(pcm)
        print("[BUGFIX_REPRO_TRACE] mixer wrote 50 blocks (1s of audio)", flush=True)
        stream.stop()
        stream.close()


m = Mixer(daemon=True)
m.start()
print("[BUGFIX_REPRO_TRACE] main: mixer started, sleeping 0.3s", flush=True)
start = time.monotonic()
gevent.sleep(0.3)
elapsed = time.monotonic() - start
print(f"[BUGFIX_REPRO_TRACE] main woke after {elapsed:.2f}s", flush=True)
if elapsed > 0.8:
    print(
        "VERDICT: mixer greenlet starved the event loop for the whole "
        "blocking write sequence — startup would hang",
        flush=True,
    )
else:
    print("VERDICT: mixer ran concurrently; event loop stayed alive", flush=True)