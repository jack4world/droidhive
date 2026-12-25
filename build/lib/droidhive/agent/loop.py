"""The agent loop. Its whole state is one JSON-serialisable dict, checkpointed
after every step, so when a phone dies another one continues from the last
step instead of starting over (and without paying for the same tokens twice).
"""
import json

from .tools import parse_action, protocol_block, run_tool

DEFAULT_HARNESS = {
    "agent": {"max_steps": 8, "temperature": 0.0, "max_tokens": 1024, "tools": ["calc"],
              "self_check": False, "pass_task_metadata": False, "context_chars": 24000},
    "system_prompt": ("You are a careful assistant working as one node of a cluster. "
                      "Use the calc tool for any arithmetic. Work step by step. "
                      "When done, output only the final answer."),
}
SELF_CHECK = ("Check your answer against the question once more, then reply with only "
              'the JSON {"final": <answer>} and no other text.')


MAX_DELEGATE = 32   # sub-tasks per delegate call


class Delegate(Exception):
    def __init__(self, tasks, state):
        self.tasks, self.state = tasks, state


class Cancelled(Exception):
    pass


def compact(messages, limit, keep_last=4, stub=200):
    """Long agents resend their whole history on every step, so cost grows with
    the square of the step count. Once the history passes `limit` characters,
    old tool results are cut down to a stub (oldest first); the task itself and
    the most recent turns are never touched."""
    size = sum(len(m["content"]) for m in messages)
    for m in messages[1:max(1, len(messages) - keep_last)]:
        if size <= limit:
            break
        c = m["content"]
        if m["role"] == "user" and c.startswith("TOOL_RESULT") and len(c) > stub + 40:
            m["content"] = c[:stub] + f" ...[{len(c) - stub} chars dropped to save context]"
            size -= len(c) - len(m["content"])
    return messages


def new_state():
    return {"messages": [], "step": 0, "tin": 0, "tout": 0, "trace": [], "waiting": 0}


def agent_loop(llm, harness, prompt, *, meta=None, state=None, caps=(), llm_meta=None,
               delegate_results=None, checkpoint=None, should_stop=None, allow_delegate=True):
    a = dict(DEFAULT_HARNESS["agent"], **harness.get("agent", {}))
    tools = [t for t in a["tools"] if t != "delegate" or allow_delegate]
    system = harness.get("system_prompt", "") + "\n\n" + protocol_block(tools)
    st = state or new_state()

    def ask(messages):
        r = llm.complete(system, messages, max_tokens=a["max_tokens"],
                         temperature=a["temperature"], meta=llm_meta)
        st["tin"] += r.get("tokens_in", 0)
        st["tout"] += r.get("tokens_out", 0)
        return r["text"]

    def done(answer, error=None):
        return {"answer": None if answer is None else str(answer), "error": error,
                "steps": st["step"], "tokens_in": st["tin"], "tokens_out": st["tout"],
                "trace": st["trace"]}

    if not st["messages"]:
        user = prompt
        if a["pass_task_metadata"] and meta:
            user += "\n[metadata] " + json.dumps(meta, ensure_ascii=False)
        st["messages"].append({"role": "user", "content": user})
    if st.get("waiting"):
        st["messages"].append({"role": "user", "content": "TOOL_RESULT delegate: " +
                               json.dumps(delegate_results, ensure_ascii=False)[:8000]})
        st["waiting"] = 0

    while st["step"] < a["max_steps"]:
        if should_stop and should_stop():
            raise Cancelled()
        text = ask(compact(st["messages"], a["context_chars"]))
        st["messages"].append({"role": "assistant", "content": text})
        st["step"] += 1
        act = parse_action(text)
        if "final" in act:
            answer = act["final"]
            if a["self_check"]:
                again = parse_action(ask(st["messages"] + [{"role": "user", "content": SELF_CHECK}]))
                if "final" in again:
                    answer = again["final"]
            return done(answer)
        name, args = str(act.get("tool")), act.get("args") or {}
        if name == "delegate" and "delegate" in tools:
            subs = [s for s in (args.get("tasks") or []) if s]
            if 0 < len(subs) <= MAX_DELEGATE:
                st["waiting"] = len(subs)
                st["trace"].append("delegate x%d" % len(subs))
                raise Delegate(subs, st)
            # Never drop work silently: tell the model, so it can split the call.
            obs = (f"ERROR: delegate takes 1 to {MAX_DELEGATE} tasks per call, got {len(subs)}; "
                   "nothing was started. Split them over several calls.")
        else:
            obs = run_tool(name, args, tools, caps)
        st["trace"].append(f"{name} -> {obs[:60]}")
        st["messages"].append({"role": "user", "content": f"TOOL_RESULT {name}: {obs[:4000]}"})
        if checkpoint:
            checkpoint(st)
    return done(None, "max_steps")
