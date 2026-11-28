"""Third check: with an abandoned (non-killed) stuck worker, does the process
exit naturally? Also verify wait(timeout) semantics with a correct worker-tid probe.
"""

import time

from gevent import monkey

monkey.patch_all()

import gevent
import gevent.threadpool
from gevent import monkey as gmonkey

real_sleep = gmonkey.get_original("time", "sleep")
orig_get_native_id = gmonkey.get_original("threading", "get_native_id")
main_tid = orig_get_native_id()
worker_tid = {}


def stuck_forever():
    worker_tid["tid"] = orig_get_native_id()
    while True:
        real_sleep(0.05)


pool = gevent.threadpool.ThreadPool(1)
result = pool.spawn(stuck_forever)
gevent.sleep(0.3)
print("worker is a real native thread:", worker_tid.get("tid") not in (None, main_tid))
print("ready before wait:", result.ready())
t0 = time.monotonic()
result.wait(timeout=0.5)
elapsed = time.monotonic() - t0
print(f"wait(0.5) returned after {elapsed:.2f}s without raising")
print("ready after wait:", result.ready())
print("main done; exiting naturally (no kill, no os._exit)")