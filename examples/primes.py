"""CPU-heavy map-reduce: count primes below N on every phone that allows code.

    DROIDHIVE_URL=http://<coordinator>:8787 DROIDHIVE_TOKEN=... python examples/primes.py 20000000
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from droidhive.client import Client  # noqa: E402
from droidhive.simcluster import MAP_CODE, REDUCE_CODE  # noqa: E402

n = int(sys.argv[1]) if len(sys.argv) > 1 else 5_000_000
chunk = 50_000
c = Client(os.environ.get("DROIDHIVE_URL", "http://127.0.0.1:8787"), os.environ["DROIDHIVE_TOKEN"])
ranges = [{"lo": lo, "hi": min(n, lo + chunk)} for lo in range(0, n, chunk)]
job = c.wait(c.map_reduce("primes", ranges, MAP_CODE, REDUCE_CODE),
             on_progress=lambda j: print(j["counts"]))
print(job["state"], job["outputs"], job["errors"])
