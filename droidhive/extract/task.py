"""The `extract` task kind: a chunk of items in, one structured record per item out.

One model call per item, plus at most one repair call when the answer does not
fit the schema. Progress is checkpointed per item, so a phone that dies in the
middle of a chunk costs the next phone only the unfinished items.
"""
import threading
from concurrent.futures import ThreadPoolExecutor

from .. import media
from ..agent.loop import Cancelled
from ..executors import Fatal, _llm_errors, task
from .schema import (batch_system_prompt, batch_user_message, normalize, parse_json_array, parse_json_object,
                     system_prompt, user_message)

REPAIR = "你的输出不符合要求：{problems}。请只输出修正后的 JSON 对象，不要其他文字。"


def extract_one(llm, schema, item, system=None, meta=None, max_chars=2000, max_tokens=400,
                images=None, note="", keep_raw=False):
    """-> {fields, ok, problems, tokens, calls}
    images: content parts from media.prepare(); they go in front of the text."""
    system = system or system_prompt(schema)
    text = user_message(item.get("text"), max_chars) + ("\n" + note if note else "")
    messages = [{"role": "user", "content": list(images) + [{"type": "text", "text": text}] if images else text}]
    tokens = calls = tin = tout = 0
    fields, problems = None, []
    for attempt in (0, 1):
        r = llm.complete(system, messages, max_tokens=max_tokens, temperature=0.0, meta=meta)
        tin, tout = tin + r.get("tokens_in", 0), tout + r.get("tokens_out", 0)
        tokens = tin + tout
        calls += 1
        raw = r.get("text", "")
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
    out = {"fields": fields, "ok": not problems, "problems": problems, "tokens": tokens, "calls": calls,
           "tokens_in": tin, "tokens_out": tout}
    if keep_raw or problems:          # what the model actually wrote: to see why an answer did not fit, or how long it is
        out["raw"] = raw[:3000]
    return out


def extract_batch(llm, schema, items, system=None, batch_system=None, metas=None, max_chars=2000, keep_raw=False):
    """Several texts in one model call. -> {item id: result}

    The description of the fields is sent once for the whole batch instead of once per text,
    which is where most of the tokens of a short text go. Every answer is still checked on
    its own; a text whose answer is missing or does not fit is asked again by itself, with
    the usual repair turn, so a batch can cost more than planned but cannot lower the bar."""
    metas = metas or [None] * len(items)
    meta = None
    if metas[0] is not None:
        meta = dict(metas[0], mode="extract_batch", sims=[m["sim"] for m in metas],
                    task_id="+".join(str(it["id"]) for it in items))
    r = llm.complete(batch_system or batch_system_prompt(schema),
                     [{"role": "user", "content": batch_user_message([it.get("text") for it in items], max_chars)}],
                     max_tokens=min(8000, 200 * len(items) + 200), temperature=0.0, meta=meta)
    tin, tout = r.get("tokens_in", 0), r.get("tokens_out", 0)
    answers = parse_json_array(r.get("text", ""))
    share_in, share_out = tin / len(items), tout / len(items)
    out = {}
    for n, (item, m) in enumerate(zip(items, metas), 1):
        fields, problems = normalize(schema, answers.get(n))
        if problems:                               # not answered properly in the batch: ask for this one alone
            one = extract_one(llm, schema, item, system, m, max_chars, keep_raw=keep_raw)
            one["tokens_in"] += share_in
            one["tokens_out"] += share_out
            one["tokens"] = one["tokens_in"] + one["tokens_out"]
            one["calls"] += 1.0 / len(items)
            one["alone"] = True
            out[item["id"]] = one
        else:
            out[item["id"]] = {"fields": fields, "ok": True, "problems": [], "tokens": share_in + share_out,
                               "tokens_in": share_in, "tokens_out": share_out, "calls": 1.0 / len(items)}
    if keep_raw:                      # the whole reply, once, with the first text of the batch
        out[items[0]["id"]]["raw_batch"] = r.get("text", "")[:12000]
    return out


@task("extract")
def run_extract(ctx, p):
    """payload: {schema, items: [{id, text, media?: {image?, video?}, sim?}], llm, seed?,
    max_chars?, sim_noise?, frames?, image_side?, frame_side?,
    batch?: texts per model call (default 1), parallel?: model calls in flight (default 1),
    terse?: ask for compact output, keep_raw?: keep what the model wrote}"""
    schema, llm_kind = p["schema"], p.get("llm", "proxy")
    terse, keep_raw = bool(p.get("terse")), bool(p.get("keep_raw"))
    system, batch_system = system_prompt(schema, terse), batch_system_prompt(schema, terse)
    llm = ctx.llm(llm_kind)
    size = max(1, min(int(p.get("batch", 1)), 50))
    lanes = max(1, min(int(p.get("parallel", 1)), 16))
    max_chars = p.get("max_chars", 2000)
    done = dict((ctx.checkpoint_state or {}).get("done", {}))
    lock, stop = threading.Lock(), threading.Event()

    def sim_meta(item):
        if llm_kind != "sim":
            return None
        if "sim" not in item:
            raise Fatal("llm=sim needs items that carry their own scripted answer ('sim')")
        return {"mode": "extract", "sim": item["sim"], "schema": schema, "seed": p.get("seed", 0),
                "task_id": item["id"], "noise": p.get("sim_noise")}

    def one(item):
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
                return {item["id"]: {"error": "媒体读取失败：" + str(e)[:200]}}
        return {item["id"]: extract_one(llm, schema, item, system, sim_meta(item), max_chars, images=images, note=note,
                                        keep_raw=keep_raw)}

    def several(items):
        return extract_batch(llm, schema, items, system, batch_system, [sim_meta(it) for it in items], max_chars,
                             keep_raw=keep_raw)

    # What is left to do, as units of work: texts go `size` to a call, anything with a picture or video goes alone.
    todo = [it for it in p["items"] if it["id"] not in done]
    plain = [it for it in todo if not it.get("media")] if size > 1 else []
    units = [(several, plain[i:i + size]) for i in range(0, len(plain), size)]
    units = [(one, group[0]) if len(group) == 1 else (fn, group) for fn, group in units]
    units += [(one, it) for it in todo if size == 1 or it.get("media")]

    def work(unit):
        fn, arg = unit
        if getattr(ctx, "cancelled", lambda: False)():      # the job was cancelled, or this phone is shutting down
            raise Cancelled()
        if stop.is_set():
            return
        try:
            got = _llm_errors(lambda: fn(arg))
        except Fatal as e:
            if "budget_exceeded" not in str(e):
                raise
            stop.set()            # out of budget: keep what has been paid for, start nothing new
            return
        with lock:
            done.update(got)
            ctx.checkpoint({"done": dict(done)})

    if lanes == 1 or len(units) <= 1:
        for unit in units:
            work(unit)
    else:                         # waiting for a model is idle time: several calls can be out at once
        with ThreadPoolExecutor(max_workers=lanes) as pool:
            for f in [pool.submit(work, unit) for unit in units]:
                f.result()
    return {"results": done, "stopped": "budget"} if stop.is_set() else {"results": done}
