"""Second mechanism check: does ThreadPool.kill() hang on a stuck worker?
And are threading.Lock / threading.Event patched by gevent?
"""

import os
import threading
import time

from gevent import monkey

monkey.patch_all()

import gevent
import gevent.threadpool
from gevent import monkey as gmonkey
from gevent.timeout import Timeout

print("gevent version:", gevent.__version__)
print("threading.Lock patched:", monkey.is_object_patched("threading", "Lock"))
print("threading.Lock() type:", type(threading.Lock()))
print("threading.Event patched:", monkey.is_object_patched("threading", "Event"))
print("threading.Thread patched:", monkey.is_object_patched("threading", "Thread"))

real_sleep = gmonkey.get_original("time", "sleep")
orig_get_native_id = gmonkey.get_original("threading", "get_native_id")
main_tid = orig_get_native_id()


def stuck_forever():
    # Simulates a mixer wedged in a blocking write that never returns.
    while True:
        real_sleep(0.05)


pool = gevent.threadpool.ThreadPool(1)
result = pool.spawn(stuck_forever)
gevent.sleep(0.2)
print("worker running on native thread:", orig_get_native_id() != main_tid)

try:
    result.wait(timeout=0.5)
    print("UNEXPECTED: wait returned")
except Timeout:
    print("wait(0.5) raised Timeout as expected")

t0 = time.monotonic()
try:
    with gevent.timeout.Timeout(3):
        pool.kill()
    elapsed = time.monotonic() - t0
    print(f"pool.kill() on stuck worker RETURNED after {elapsed:.2f}s")
except gevent.timeout.Timeout:
    print("pool.kill() on stuck worker HANGS (>3s) - must not call kill() on timeout path")

print("main greenlet still alive at end")
os._exit(0)