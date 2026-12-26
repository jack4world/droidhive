"""The Celery side of bench/same_job.py: one task that counts the primes in one chunk.
Broker and result store: the Redis that same_job.py starts on this machine (DH_REDIS)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from celery import Celery

from droidhive.simcluster import MAP_CODE

URL = os.environ.get("DH_REDIS", "redis://127.0.0.1:6379/0")
app = Celery("same_job", broker=URL, backend=URL)
# Long tasks: a worker takes one at a time instead of reserving several ahead (Celery's own
# advice for long tasks); otherwise the last chunks wait behind a busy process while others idle.
app.conf.update(worker_prefetch_multiplier=1, task_acks_late=True, broker_connection_retry_on_startup=True,
                task_serializer="json", result_serializer="json", accept_content=["json"])


@app.task
def count(r):
    scope = {}
    exec(MAP_CODE, scope)
    return scope["main"](r, {})["count"]
