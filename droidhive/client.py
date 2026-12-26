"""Submit work to the cluster and build heavy jobs out of phone-sized pieces."""
import time

from .protocol import HiveError, Http


class Client:
    def __init__(self, url, token):
        self.http = Http(url, token)

    def submit(self, name, tasks, meta=None):
        return self.http.post("/submit", {"name": name, "tasks": tasks, "meta": meta or {}})["job_id"]

    def job(self, job_id, results=True):
        return self.http.post("/job", {"job_id": job_id, "results": results})

    def forget(self, job_id):
        return self.http.post("/forget", {"job_id": job_id})

    def rest(self, name, reason=None):
        """Give the phone called `name` no new work (reason: a few words); None: let it work again."""
        return self.http.post("/rest", {"name": name, "reason": reason})

    def iter_outputs(self, job_id, page=200):
        """Yield {key, state, result, error} for every finished output task, paged."""
        after = 0
        while True:
            r = self.http.post("/outputs", {"job_id": job_id, "after": after, "limit": page})
            yield from r["rows"]
            if not r["rows"]:
                return
            after = r["next"]

    def cancel(self, job_id):
        return self.http.post("/cancel", {"job_id": job_id})

    def workers(self):
        return self.http.post("/workers")["workers"]

    def jobs(self):
        return self.http.post("/jobs")["jobs"]

    def stats(self):
        return self.http.post("/stats")

    def events(self, limit=100, type=None):
        return self.http.post("/events", {"limit": limit, "type": type})["events"]

    def wait(self, job_id, timeout=None, poll=0.5, on_progress=None):
        """Block until the job finishes. Long-polls the coordinator, so the caller
        learns the moment the last task lands instead of on the next poll tick."""
        t0, last = time.time(), None
        while True:
            try:
                wait = min(poll, 20) if on_progress else 20
                j = self.http.post("/job", {"job_id": job_id, "results": False, "wait": wait},
                                   timeout=wait + 30)
            except HiveError as e:
                if e.code != "network":
                    raise
                time.sleep(2)
                continue
            if on_progress and j["counts"] != last:
                last = j["counts"]
                on_progress(j)
            if j["state"] != "running":
                return self.job(job_id)
            if timeout and time.time() - t0 > timeout:
                raise TimeoutError(job_id)

    # ------------------------------------------------------- heavy helpers
    def map_reduce(self, name, chunks, map_code, reduce_code, weight=1.0, timeout=600):
        """One `python` task per chunk on whatever phones are free, then one
        reduce task that receives every map result as `inputs`."""
        tasks = [{"key": f"map{i}", "kind": "python", "weight": weight, "timeout": timeout,
                  "payload": {"code": map_code, "args": c}} for i, c in enumerate(chunks)]
        tasks.append({"key": "reduce", "kind": "python", "output": True, "timeout": timeout,
                      "deps": [t["key"] for t in tasks],
                      "payload": {"code": reduce_code, "args": {"n": len(chunks)}}})
        return self.submit(name, tasks)

    def agent(self, prompt, harness=None, llm="proxy", budget_tokens=None, tools=None,
              name="agent", extra=None):
        """One agent. Give it the `delegate` tool and it can split its own work
        across the cluster."""
        payload = {"prompt": prompt, "llm": llm}
        if harness:
            payload["harness"] = harness
        if tools:
            h = dict(payload.get("harness") or {})
            h["agent"] = dict(h.get("agent", {}), tools=list(tools))
            payload["harness"] = h
        payload.update(extra or {})
        meta = {"budget_tokens": budget_tokens} if budget_tokens else {}
        return self.submit(name, [{"key": "root", "kind": "agent", "payload": payload,
                                   "output": True, "requires": {"no_spec": True}}], meta)

    def ui(self, goal, apps, start=None, llm="proxy", max_steps=25, script=None, phone=None, gap=1.0,
           budget_tokens=None, name="ui", read_only=False, trace=False, deny=None):
        """Have one phone operate its own screen towards `goal`, inside `apps` only (see ui.py).
        phone: run on the worker with this name. It is never run twice: if the phone goes away
        part-way, the task fails instead of starting again somewhere else."""
        payload = {"goal": goal, "apps": list(apps), "start": start, "llm": llm, "max_steps": max_steps, "gap": gap,
                   "read_only": bool(read_only)}
        if trace:
            payload["trace"] = True                    # every step also records the screen the model was shown
        if deny:
            payload["deny"] = list(deny)               # more words whose buttons this task must not tap
        if script:
            payload["script"] = script
        requires = {"caps": ["ui"], "no_spec": True, "once": True}
        if phone:
            requires["name"] = phone
        return self.submit(name, [{"key": "ui", "kind": "ui", "payload": payload, "output": True,
                                   "max_attempts": 1, "requires": requires}],
                           {"budget_tokens": budget_tokens} if budget_tokens else {})

    def agents(self, prompts, harness=None, llm="proxy", budget_tokens=None, name="agents"):
        """Many independent agents in parallel, one per prompt."""
        tasks = [{"key": f"a{i}", "kind": "agent", "requires": {"no_spec": True},
                  "payload": dict({"prompt": p, "llm": llm}, **({"harness": harness} if harness else {}))}
                 for i, p in enumerate(prompts)]
        return self.submit(name, tasks, {"budget_tokens": budget_tokens} if budget_tokens else {})
