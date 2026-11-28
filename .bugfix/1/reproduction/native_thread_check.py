"""Decisive check: is get_original("threading", "Thread") a real OS thread,
and is get_original("time", "sleep") really blocking? Uses the original
get_native_id (Win32 TID) as ground truth.
"""

import sys
import time

from gevent import monkey

monkey.patch_all()

import threading

import gevent

RealThread = monkey.get_original("threading", "Thread")
orig_get_native_id = monkey.get_original("threading", "get_native_id")
orig_sleep = monkey.get_original("time", "sleep")

print("orig_sleep repr:", orig_sleep)
t0 = time.monotonic()
orig_sleep(0.3)
print(f"orig_sleep(0.3) took {time.monotonic() - t0:.2f}s on main greenlet")

done = []
info = {}


def worker():
    info["tid"] = orig_get_native_id()
    s = time.monotonic()
    orig_sleep(2)
    info["slept"] = round(time.monotonic() - s, 2)
    done.append(1)


main_tid = orig_get_native_id()
t = RealThread(target=worker, daemon=True)
t.start()
gevent.sleep(0.5)
print("main tid:", main_tid, "| worker tid:", info.get("tid"))
print("worker on same OS thread as main:", info.get("tid") == main_tid)
print("at t=0.5s worker finished:", bool(done), "| worker sleep duration:", info.get("slept"))
gevent.sleep(3)
print("at t=3.5s worker finished:", bool(done), "| worker sleep duration:", info.get("slept"))
sys.stdout.flush()