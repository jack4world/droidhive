"""The improver: proposes edits to the harness. It is handed the parent
harness, failure evidence from the *dev* split and the distilled rules.
It is never handed hold-out tasks or scores, and whatever it returns goes
through validate(), which is the 'may only write agent/' fence: a candidate
is plain data in a fixed schema, so it cannot touch the evaluator, the gate
or any code.
"""
import copy
import json
import random

ALLOWED_TOOLS = {"calc", "python", "http_get"}
BASELINE = {
    "agent": {"max_steps": 3, "temperature": 0.3, "max_tokens": 512, "tools": ["calc"],
              "self_check": False, "pass_task_metadata": False},
    "system_prompt": "You are a helpful assistant.",
}


def validate(h, max_prompt_chars=2000):
    if not isinstance(h, dict) or set(h) != {"agent", "system_prompt"}:
        raise ValueError("harness must have exactly: agent, system_prompt")
    a, p = h["agent"], h["system_prompt"]
    if not isinstance(p, str) or len(p) > max_prompt_chars:
        raise ValueError("system_prompt must be a string within the length limit")
    if not isinstance(a, dict) or set(a) != set(BASELINE["agent"]):
        raise ValueError("agent keys must be exactly: " + ", ".join(sorted(BASELINE["agent"])))
    if not (isinstance(a["max_steps"], int) and 1 <= a["max_steps"] <= 12):
        raise ValueError("max_steps out of range 1..12")
    if not (isinstance(a["temperature"], (int, float)) and 0 <= a["temperature"] <= 1):
        raise ValueError("temperature out of range 0..1")
    if not (isinstance(a["max_tokens"], int) and 64 <= a["max_tokens"] <= 4096):
        raise ValueError("max_tokens out of range 64..4096")
    if not (isinstance(a["tools"], list) and set(a["tools"]) <= ALLOWED_TOOLS):
        raise ValueError("unknown tool")
    for k in ("self_check", "pass_task_metadata"):
        if not isinstance(a[k], bool):
            raise ValueError(f"{k} must be true or false")
    return h


def diff_ops(parent, child):
    ops = [f"{k}={json.dumps(v)}" for k, v in child["agent"].items() if parent["agent"].get(k) != v]
    if parent["system_prompt"] != child["system_prompt"]:
        ops.append("prompt~")
    return ops


BLOCKS = {
    "tool_hint": "Use the calc tool for every calculation instead of doing it in your head.",
    "stepwise": "Work step by step and finish every step before answering.",
    "format": "Output only the final answer, with no extra words.",
    "persona": "You are a world-class expert with decades of experience.",
    "filler": "Take a deep breath. Be thorough, thoughtful, careful, precise and diligent. " * 3,
}


def _edits(h):
    """All single edits applicable to h, as {op_id: function}."""
    a, p = h["agent"], h["system_prompt"]
    out = {}

    def setter(key, value):
        def f(x):
            x["agent"][key] = value
        return f

    for name, text in BLOCKS.items():
        if text in p:
            out[f"prompt-{name}"] = lambda x, t=text: x.update(
                system_prompt=x["system_prompt"].replace(t, "").strip())
        else:
            out[f"prompt+{name}"] = lambda x, t=text: x.update(
                system_prompt=(x["system_prompt"] + " " + t).strip())
    if a["max_steps"] <= 10:
        out["max_steps+2"] = setter("max_steps", a["max_steps"] + 2)
    if a["max_steps"] >= 2:
        out["max_steps-1"] = setter("max_steps", a["max_steps"] - 1)
    if a["temperature"] > 0:
        out["temperature=0"] = setter("temperature", 0.0)
    if a["temperature"] <= 0.7:
        out["temperature+0.3"] = setter("temperature", round(a["temperature"] + 0.3, 2))
    out["self_check=" + ("off" if a["self_check"] else "on")] = setter("self_check", not a["self_check"])
    out["metadata=" + ("off" if a["pass_task_metadata"] else "on")] = setter(
        "pass_task_metadata", not a["pass_task_metadata"])
    if "calc" in a["tools"]:
        out["tools-calc"] = setter("tools", [t for t in a["tools"] if t != "calc"])
    else:
        out["tools+calc"] = setter("tools", a["tools"] + ["calc"])
    return out


class MutationImprover:
    """No LLM needed: random structured edits, steered by dev evidence and by
    inherited rules. Good for testing the loop and as a baseline to beat."""

    def __init__(self, rules=None, seed=0):
        self.rules = rules or {}
        self.rng = random.Random(seed)

    def _weight(self, op, evidence):
        w = 1.0
        acc, rej = (self.rules.get("edits") or {}).get(op, [0, 0])
        if acc:
            w *= 2.5
        elif rej >= 3:
            w *= 0.3
        errors = (evidence or {}).get("errors", {})
        if op == "max_steps+2" and errors.get("max_steps", 0) >= 3:
            w *= 3
        if op == "prompt+format" and errors.get("format", 0) >= 3:
            w *= 3
        return w

    def propose(self, parent, evidence):
        child = copy.deepcopy(parent)
        ops = []
        for _ in range(self.rng.choice([1, 1, 2])):
            edits = {k: f for k, f in _edits(child).items() if k not in ops}
            op = self.rng.choices(list(edits), [self._weight(k, evidence) for k in edits])[0]
            edits[op](child)
            ops.append(op)
        return child, ops


PROMPT = """You are improving the harness of a task-solving agent. The base model is fixed.
You may change ONLY the JSON below (same keys, same types). Tools allowed: calc, python, http_get.

Current harness:
{parent}

How it fails on the development tasks (the only data you get to see):
{evidence}

Rules distilled from earlier accepted and rejected attempts:
{rules}

Your proposal is judged on hidden tasks you cannot see, and it is rejected if it costs
far more tokens, loses tasks the current harness solves, or exploits task metadata.
Reply with one JSON object: {{"agent": {{...}}, "system_prompt": "...", "why": "..."}}"""


class LLMImprover:
    """Asks a model to rewrite the harness. Use a provider from agent.llm."""

    def __init__(self, llm, rules=None):
        self.llm, self.rules = llm, rules or {}

    def propose(self, parent, evidence):
        msg = PROMPT.format(parent=json.dumps(parent, ensure_ascii=False, indent=1),
                            evidence=json.dumps(evidence, ensure_ascii=False, indent=1)[:6000],
                            rules="\n".join(self.rules.get("text", [])) or "(none yet)")
        text = self.llm.complete("Reply with JSON only.", [{"role": "user", "content": msg}],
                                 max_tokens=2000, temperature=0.8)["text"]
        obj = json.JSONDecoder().raw_decode(text[text.index("{"):])[0]
        child = {"agent": dict(parent["agent"], **obj.get("agent", {})),
                 "system_prompt": obj.get("system_prompt", parent["system_prompt"])}
        return child, diff_ops(parent, child)


def distill(events, generation=1):
    """Turn the log of accepted and rejected steps into explicit
    condition / action / exception rules for the next round. Only the
    accept/reject bit of each step is used, never a hold-out score."""
    tally = {}
    for e in events:
        if e.get("type") != "step":
            continue
        for c in e["candidates"]:
            for op in c["ops"]:
                t = tally.setdefault(op, [0, 0])
                if e["decision"] == "accept" and c["name"] == e.get("winner"):
                    t[0] += 1
                elif e["decision"] != "accept":
                    t[1] += 1
    text = []
    for op, (acc, rej) in sorted(tally.items(), key=lambda kv: (-kv[1][0], -kv[1][1])):
        if acc:
            text.append(f"- 条件：父代尚未应用「{op}」｜动作：优先尝试（{acc} 次出现在被接受的版本里）"
                        f"｜例外：父代已包含等价修改时跳过")
        elif rej >= 3:
            text.append(f"- 条件：打算应用「{op}」｜动作：降低优先级（所在批次 {rej} 次被拒，从未被接受）"
                        f"｜例外：与已被接受过的修改组合时仍可一试")
    return {"generation": generation, "edits": tally, "text": text}
