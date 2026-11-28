"""Introspect gevent 25.9.1 source: AsyncResult.wait/get, ThreadPool.kill, worker daemon."""

import inspect

import gevent
import gevent.event
import gevent.threadpool as tp

print("gevent:", gevent.__version__)
print()
print("=== AsyncResult.wait ===")
print(inspect.getsource(gevent.event.AsyncResult.wait))
print("=== AsyncResult.get ===")
print(inspect.getsource(gevent.event.AsyncResult.get))
print("=== ThreadPool.kill ===")
print(inspect.getsource(tp.ThreadPool.kill))
print("=== ThreadPoolWorker.__init__ ===")
print(inspect.getsource(tp.ThreadPoolWorker.__init__))
print("=== ThreadPoolWorker MRO ===")
print([c.__name__ for c in tp.ThreadPoolWorker.__mro__])