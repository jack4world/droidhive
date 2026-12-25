"""The `extract` task kind: a chunk of items in, one structured record per item out.

One model call per item, plus at most one repair call when the answer does not
fit the schema. Progress is checkpointed per item, so a phone that dies in the
middle of a chunk costs the next phone only the unfinished items.
"""
from .. import media
from ..executors import Fatal, _llm_errors, task
from .schema import normalize, parse_json_object, system_prompt, user_message

REPAIR = "你的输出不符合要求：{problems}。请只输出修正后的 JSON 对象，不要其他文字。"


def extract_one(llm, schema, item, system=None, meta=None, max_chars=2000, max_tokens=400,
                images=None, note=""):
    """-> {fields, ok, problems, tokens, calls}
    images: content parts from media.prepare(); they go in front of the text."""
    system = system or system_prompt(schema)
    text = user_message(item.get("text"), max_chars) + ("\n" + note if note else "")
    messages = [{"role": "user", "content": list(images) + [{"type": "text", "text": text}] if images else text}]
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
    """payload: {schema, items: [{id, text, media?: {image?, video?}, sim?}], llm, seed?,
    max_chars?, sim_noise?, frames?, image_side?, frame_side?}"""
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
        images, note = None, ""
        if item.get("media"):
            try:
                images, note = media.prepare(
                    item["media"], getattr(ctx, "http", None), ctx.caps, getattr(ctx, "scratch", None),
                    p.get("frames", media.FRAMES), p.get("image_side", media.IMAGE_SIDE),
                    p.get("frame_side", media.FRAME_SIDE))
            except media.MediaError as e:
                # This one file is unusable. Say so and go on: the row is reported as failed
                # with the reason, and a later run tries it again.
                done[item["id"]] = {"error": "媒体读取失败：" + str(e)[:200]}
                ctx.checkpoint({"done": done})
                continue
        try:
            done[item["id"]] = _llm_errors(lambda: extract_one(
                llm, schema, item, system, meta, p.get("max_chars", 2000), images=images, note=note))
        except Fatal as e:
            if "budget_exceeded" not in str(e):
                raise
            # Out of budget: hand back what this chunk already paid for instead of
            # failing the task and throwing those answers away.
            return {"results": done, "stopped": "budget"}
        ctx.checkpoint({"done": done})
    return {"results": done}
