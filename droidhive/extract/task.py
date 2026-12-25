"""The `extract` task kind: a chunk of items in, one structured record per item out.

One model call per item, plus at most one repair call when the answer does not
fit the schema. Progress is checkpointed per item, so a phone that dies in the
middle of a chunk costs the next phone only the unfinished items.
"""
from ..executors import Fatal, _llm_errors, task
from .schema import normalize, parse_json_object, system_prompt, user_message

REPAIR = "你的输出不符合要求：{problems}。请只输出修正后的 JSON 对象，不要其他文字。"


def extract_one(llm, schema, item, system=None, meta=None, max_chars=2000, max_tokens=400):
    """-> {fields, ok, problems, tokens, calls}"""
    system = system or system_prompt(schema)
    messages = [{"role": "user", "content": user_message(item.get("text"), max_chars)}]
    tokens = calls = 0
    fields, problems = None, []
    for attempt in (0, 1):
        r = llm.complete(system, messages, max_tokens=max_tokens, temperature=0.0, meta=meta)
        tokens += r.get("tokens_in", 0) + r.get("tokens_out", 0)
        calls += 1
        got, problems = normalize(schema, parse_json_object(r.get("text", "")))
        if fields is None:
            fields = got
        else:                                   # keep what was already good, take what got fixed
            fields = {k: (got[k] if got[k] is not None else fields[k]) for k in fields}
        if not problems:
            break
        if attempt == 0:
            messages = messages + [
                {"role": "assistant", "content": r.get("text", "") or "(空)"},
                {"role": "user", "content": REPAIR.format(problems="；".join(problems)[:500])}]
    return {"fields": fields, "ok": not problems, "problems": problems, "tokens": tokens, "calls": calls}


@task("extract")
def run_extract(ctx, p):
    """payload: {schema, items: [{id, text, sim?}], llm, seed?, max_chars?, sim_noise?}"""
    schema, llm_kind = p["schema"], p.get("llm", "proxy")
    system = system_prompt(schema)
    llm = ctx.llm(llm_kind)
    done = dict((ctx.checkpoint_state or {}).get("done", {}))
    for item in p["items"]:
        if item["id"] in done:
            continue
        meta = None
        if llm_kind == "sim":
            if "sim" not in item:
                raise Fatal("llm=sim needs items that carry their own scripted answer ('sim')")
            meta = {"mode": "extract", "sim": item["sim"], "schema": schema, "seed": p.get("seed", 0),
                    "task_id": item["id"], "noise": p.get("sim_noise")}
        try:
            done[item["id"]] = _llm_errors(lambda: extract_one(
                llm, schema, item, system, meta, p.get("max_chars", 2000)))
        except Fatal as e:
            if "budget_exceeded" not in str(e):
                raise
            # Out of budget: hand back what this chunk already paid for instead of
            # failing the task and throwing those answers away.
            return {"results": done, "stopped": "budget"}
        ctx.checkpoint({"done": done})
    return {"results": done}
