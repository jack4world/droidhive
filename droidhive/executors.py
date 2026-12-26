"""Task kinds a worker can run. Add your own with @task("name") in a plugin file.

A phone only advertises the kinds its owner enabled, so the coordinator never
sends `python` or `shell` work to a phone started without --allow-code /
--allow-shell.
"""
import json
import os
import subprocess
import sys
import tempfile
import time

from .agent.loop import DEFAULT_HARNESS, Cancelled, Delegate, agent_loop
from .protocol import HiveError

REGISTRY = {}  # kind -> (fn, required capability or None)


def task(kind, cap=None):
    def deco(fn):
        REGISTRY[kind] = (fn, cap)
        return fn
    return deco


class Yield(Exception):
    """Pause this task, run `spawn` first, then resume from `state` on any phone."""
    def __init__(self, spawn, state):
        self.spawn, self.state = spawn, state


class Fatal(Exception):
    """An error that retrying on another phone cannot fix."""


def _subprocess(ctx, argv, stdin_text, timeout):
    with tempfile.TemporaryDirectory() as d:
        with open(os.path.join(d, "in"), "w") as f:
            f.write(stdin_text)
        out, err = open(os.path.join(d, "out"), "w+"), open(os.path.join(d, "err"), "w+")
        p = subprocess.Popen(argv, stdin=open(os.path.join(d, "in")), stdout=out, stderr=err, cwd=d)
        t0 = time.time()
        try:
            while p.poll() is None:
                if ctx.cancelled():
                    raise Cancelled()
                if time.time() - t0 > timeout:
                    raise RuntimeError(f"timed out after {timeout}s")
                time.sleep(0.05)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
        out.seek(0), err.seek(0)
        return p.returncode, out.read(), err.read()


_RUNNER = r'''
import json, sys
req = json.load(sys.stdin)
ns = {"__name__": "__task__"}
exec(compile(req["code"], "<task>", "exec"), ns)
sys.stdout.write("\n@@RESULT@@" + json.dumps(ns["main"](req.get("args"), req.get("inputs"))))
'''


@task("python", cap="code")
def run_python(ctx, p):
    """payload: {code: "def main(args, inputs): ...", args: any}. Runs in its own process."""
    req = json.dumps({"code": p["code"], "args": p.get("args"), "inputs": ctx.inputs})
    rc, out, err = _subprocess(ctx, [sys.executable, "-c", _RUNNER], req,
                               ctx.task.get("timeout") or p.get("timeout") or 600)
    if rc != 0 or "@@RESULT@@" not in out:
        raise RuntimeError("python task failed: " + err[-1500:])
    return json.loads(out.rsplit("@@RESULT@@", 1)[1])


@task("shell", cap="shell")
def run_shell(ctx, p):
    rc, out, err = _subprocess(ctx, ["sh", "-c", p["cmd"]], p.get("stdin", ""),
                               ctx.task.get("timeout") or p.get("timeout") or 600)
    return {"rc": rc, "stdout": out[-20000:], "stderr": err[-4000:]}


@task("echo")
def run_echo(ctx, p):
    return {"echo": p.get("value"), "inputs": ctx.inputs, "worker": ctx.worker_name}


@task("sleep")
def run_sleep(ctx, p):
    end = time.time() + float(p.get("seconds", 1))
    while time.time() < end:
        if ctx.cancelled():
            raise Cancelled()
        time.sleep(0.05)
    return {"slept": p.get("seconds", 1), "worker": ctx.worker_name}


@task("ui", cap="ui")
def run_ui(ctx, p):
    """Operate the phone this worker is attached to: see ui.py.
    payload: {goal, apps: [package, ...], start?: package, llm?: proxy|local, max_steps?, gap?,
              read_only?: also refuse typing and switches, trace?: keep what the model saw at every step,
              deny?: [more words whose buttons must not be tapped],
              script?: [...]}
    (script: a fixed list of actions instead of a model)"""
    from . import ui
    worker = getattr(ctx, "worker", None)
    phone = ui.Adb(getattr(worker, "adb_serial", None))
    decide = ui.Script(p["script"]) if p.get("script") else ui.llm_decider(ctx.llm(p.get("llm", "proxy")))
    lock = getattr(worker, "ui_lock", None)
    if lock:
        lock.acquire()                         # one goal at a time per screen
    try:
        return _llm_errors(lambda: ui.operate(
            phone, decide, str(p.get("goal", "")), p.get("apps"), p.get("max_steps", 25), p.get("gap", 1.0),
            p.get("start"), on_step=lambda steps: ctx.checkpoint({"steps": steps[-5:]}),
            should_stop=ctx.cancelled, read_only=bool(p.get("read_only")), trace=bool(p.get("trace")),
            deny=p.get("deny")))
    except ui.Refused as e:                    # the task itself is not acceptable (no apps named, ...)
        raise Fatal(str(e))
    except ui.UiError as e:
        raise Fatal(f"这台手机现在操作不了：{e}")
    finally:
        if lock:
            lock.release()


def _llm_errors(fn):
    try:
        return fn()
    except HiveError as e:
        if e.code in ("budget_exceeded", "no_llm"):
            raise Fatal(str(e))
        raise


@task("agent")
def run_agent(ctx, p):
    """payload: {prompt, harness?, llm?: proxy|local|sim, depth?}"""
    harness = p.get("harness") or DEFAULT_HARNESS
    depth = int(p.get("depth", 0))
    state = ctx.checkpoint_state
    sub_answers = None
    if state and state.get("waiting"):
        sub_answers = [(ctx.inputs.get(k) or {}).get("answer") for k in state["waiting_keys"]]
    meta = {"sim": p.get("sim"), "seed": p.get("seed", 0), "task_id": ctx.task["key"],
            "harness": harness}
    try:
        return _llm_errors(lambda: agent_loop(
            ctx.llm(p.get("llm", "proxy")), harness, p["prompt"], meta=p.get("meta"),
            state=state, caps=ctx.caps, llm_meta=meta, delegate_results=sub_answers,
            checkpoint=ctx.checkpoint, should_stop=ctx.cancelled, allow_delegate=depth < 2))
    except Delegate as d:
        spawn = []
        for i, sub in enumerate(d.tasks):
            sub = sub if isinstance(sub, dict) else {"prompt": str(sub)}
            payload = {k: v for k, v in p.items() if k not in ("prompt", "sim", "meta")}
            payload.update(prompt=sub["prompt"], sim=sub.get("sim"), depth=depth + 1)
            spawn.append({"key": f"d{d.state['step']}_{i}", "kind": "agent", "payload": payload,
                          "requires": {"no_spec": True}})
        d.state["waiting_keys"] = [f"{ctx.task['key']}/{s['key']}" for s in spawn]
        raise Yield(spawn, d.state)


def solve_bench(llm, harness, t, seed, caps=(), trace=False, should_stop=None):
    r = agent_loop(llm, harness, t["prompt"], meta=t.get("meta"), caps=caps,
                   llm_meta={"sim": t.get("sim"), "seed": seed, "task_id": t["id"],
                             "harness": harness},
                   allow_delegate=False, should_stop=should_stop)
    out = {"answer": r["answer"], "tokens": r["tokens_in"] + r["tokens_out"], "steps": r["steps"]}
    if trace:
        out["trace"] = r["trace"]
    return out


@task("bench")
def run_bench(ctx, p):
    """Evaluate a harness on a chunk of benchmark tasks. The phone gets the
    questions, never the expected answers: scoring happens on the coordinator
    side, in the frozen evaluator."""
    done = dict((ctx.checkpoint_state or {}).get("done", {}))
    llm = ctx.llm(p.get("llm", "sim"))
    for t in p["tasks"]:
        if t["id"] not in done:
            done[t["id"]] = _llm_errors(lambda: solve_bench(
                llm, p["harness"], t, p.get("seed", 0), ctx.caps, p.get("trace", False),
                ctx.cancelled))
            ctx.checkpoint({"done": done})
    return {"results": done}
