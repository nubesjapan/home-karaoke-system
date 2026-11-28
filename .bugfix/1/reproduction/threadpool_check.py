"""Verify the fix mechanism: gevent ThreadPool gives a REAL native thread,
spawn returns immediately, AsyncResult.wait(timeout) works from a greenlet,
and get_original gives a real C lock.
"""

import sys
import threading
import time

from gevent import monkey

monkey.patch_all()

import gevent
import gevent.threadpool
from gevent import monkey as gmonkey
from gevent.timeout import Timeout

print("gevent version:", gevent.__version__)

real_sleep = gmonkey.get_original("time", "sleep")
orig_get_native_id = gmonkey.get_original("threading", "get_native_id")

lock_factory = gmonkey.get_original("threading", "Lock")
lock = lock_factory()
print("original Lock:", lock, type(lock))
lock.acquire()
lock.release()
print("lock acquire/release OK")

main_tid = orig_get_native_id()
info = {}
done_looping = threading.Event() if not monkey.is_module_patched("threading") else None


def blocking_loop():
    info["worker_tid"] = orig_get_native_id()
    # Simulate the mixer: infinite blocking writes, never yields.
    for _ in range(100):
        real_sleep(0.02)  # 20ms blocking "write"
    info["hundred_ticks_done"] = True
    while not info.get("stop"):
        real_sleep(0.02)


pool = gevent.threadpool.ThreadPool(1)
t0 = time.monotonic()
result = pool.spawn(blocking_loop)
spawn_elapsed = time.monotonic() - t0
print(f"spawn returned in {spawn_elapsed:.4f}s; result type: {type(result).__name__}")
print("has wait:", hasattr(result, "wait"))

gevent.sleep(0.5)
print("worker tid:", info.get("worker_tid"), "| main tid:", main_tid)
print("worker is a REAL native thread:", info.get("worker_tid") != main_tid)
print("event loop alive during blocking loop: True (reached here)")

info["stop"] = True
try:
    result.wait(timeout=2)
    print("result.wait(2) returned: loop finished")
except Timeout:
    print("result.wait(2) TIMED OUT")

print("pool has kill:", hasattr(pool, "kill"))
pool.kill()
print("pool.kill() OK")
sys.stdout.flush()