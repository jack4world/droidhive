"""Before the big run: what will it cost, and how good are the answers?

    estimate      a rough token count for the whole file. No key, no cluster.
    label_sheet   a random sample as a spreadsheet for a person to fill in.
    load_gold     read the filled-in sheet back (or the older JSONL form).

How to measure a real model on your own data:
    1. extract label-sheet --input posts.csv --sample 200 --out labels.csv
    2. fill in the empty columns by hand, without looking at any model output
    3. extract run --input labels.csv --gold labels.csv --out check
The report then shows, per field, how often the model agrees with you, with
a 95% interval (200 rows cannot pin the figure down to the percent), and
disagreements.csv lists every row where it does not.
"""
import csv
import hashlib
import json
import os
import random

from .. import media
from .run import InputError, text_key
from .schema import _one, system_prompt, user_message, validate_schema


def label_sheet(source, schema, out_path, n=200, seed=0, id_field="id", text_field="text",
                image_field=None, video_field=None, max_chars=2000):
    """Pick n different rows at random and write them with one empty column per field.
    -> number of rows written"""
    validate_schema(schema)
    r = random.Random(seed)
    picked, seen, count = [], set(), 0
    keep = [f for f in (image_field, video_field) if f]
    for row in source():
        text = str(row.get(text_field) or "")
        refs = [str(row.get(f) or "").strip() for f in keep]
        if not text.strip() and not any(refs):
            continue
        key = text_key(text, "|".join(refs))
        if key in seen:                              # no point labelling the same text twice
            continue
        seen.add(key)
        count += 1
        rec = [str(row.get(id_field, "")).strip(), text[:max_chars]] + refs
        if len(picked) < n:
            picked.append(rec)
        else:                                        # reservoir sampling: one pass, any file size
            j = r.randrange(count)
            if j < n:
                picked[j] = rec
    if not picked:
        raise InputError("no rows with content to label")
    names = [f["name"] for f in schema["fields"]]
    with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow([id_field, text_field] + keep + names)
        for rec in picked:
            w.writerow(rec + [""] * len(names))
    guide = os.path.splitext(out_path)[0] + ".guide.txt"
    with open(guide, "w", encoding="utf-8") as f:
        f.write("每一行填上后面几列，空着的格子不参与比较。不要参考任何模型的输出。\n\n")
        for fd in schema["fields"]:
            how = {"enum": "只能填：" + " | ".join(fd.get("options", [])), "bool": "填 是 或 否",
                   "number": "填数字", "string": "填一句话（这一列只在完全相同时才算一致，通常不必填）",
                   "list": "填若干个词，用顿号隔开"}[fd["type"]]
            f.write(f"{fd['name']}：{fd.get('description', '')}。{how}\n")
    return len(picked)


def load_gold(path, schema, id_field="id"):
    """Hand labels -> [{id, fields}]. CSV (a filled-in label sheet) or JSONL ({id, fields})."""
    if not path.lower().endswith(".csv"):
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    by_name = {f["name"]: f for f in schema["fields"]}
    gold, bad = [], []
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = csv.DictReader(f)
        if id_field not in (rows.fieldnames or []):
            raise InputError(f"{path}: no column {id_field!r}")
        if not set(by_name) & set(rows.fieldnames):
            raise InputError(f"{path}: none of the schema's fields ({', '.join(by_name)}) is a column")
        for line, row in enumerate(rows, 2):
            fields = {}
            for name, fd in by_name.items():
                cell = (row.get(name) or "").strip()
                if not cell:
                    continue
                value, problem = _one(fd, cell)
                if problem:
                    bad.append(f"第 {line} 行 {problem}")
                else:
                    fields[name] = value
            if fields:
                gold.append({"id": str(row[id_field]).strip(), "fields": fields})
    if bad:
        raise InputError(f"{path}: {len(bad)} 个格子填得不对，例如：" + "；".join(bad[:5]))
    if not gold:
        raise InputError(f"{path}: 标注表里还没有填任何标签")
    return gold


def _tokens(text):
    """(low, high) guess at the token count of a text. Tokenisers differ a lot on
    Chinese: roughly 0.6 to 1.5 tokens per character, against about 0.25 to 0.4 for
    Latin text. Without the model's own tokeniser this range is the honest answer."""
    cjk = sum(1 for ch in text if ord(ch) >= 0x2E80)
    other = len(text) - cjk
    return cjk * 0.6 + other * 0.25, cjk * 1.5 + other * 0.4


def estimate(source, schema, text_field="text", image_field=None, video_field=None, frames=media.FRAMES,
             max_chars=2000, price_in=None, price_out=None):
    """Read the whole file once and guess what analysing it would cost."""
    validate_schema(schema)
    sys_lo, sys_hi = _tokens(system_prompt(schema))
    answer = {}
    for f in schema["fields"]:
        answer[f["name"]] = {"enum": max(f.get("options", [""]), key=len), "bool": False, "number": 12345,
                             "string": "一" * 30, "list": ["关键词"] * int(f.get("max_items", 5))}[f["type"]]
    out_lo, out_hi = _tokens(json.dumps(answer, ensure_ascii=False))
    rows = distinct = images = videos = 0
    in_lo = in_hi = 0.0
    seen = set()
    for row in source():
        rows += 1
        text = str(row.get(text_field) or "")
        img = str(row.get(image_field) or "").strip() if image_field else ""
        vid = str(row.get(video_field) or "").strip() if video_field else ""
        if not text.strip() and not img and not vid:
            continue
        key = int.from_bytes(hashlib.sha256(text_key(text, img + "|" + vid).encode()).digest()[:8], "big")
        if key in seen:
            continue
        seen.add(key)
        distinct += 1
        lo, hi = _tokens(user_message(text, max_chars))
        in_lo, in_hi = in_lo + sys_lo + lo, in_hi + sys_hi + hi
        images += bool(img)
        videos += bool(vid)
    n_frames = max(1, min(int(frames), media.MAX_FRAMES))
    pic = lambda side: (media.visual_tokens(side, side * 9 // 16), media.visual_tokens(side, side))
    in_lo += images * pic(media.IMAGE_SIDE)[0] + videos * n_frames * pic(media.FRAME_SIDE)[0]
    in_hi += images * pic(media.IMAGE_SIDE)[1] + videos * n_frames * pic(media.FRAME_SIDE)[1]
    est = {"rows": rows, "distinct": distinct, "images": images, "videos": videos,
           "frames_per_video": n_frames if videos else 0,
           "tokens_in": [int(in_lo), int(in_hi)], "tokens_out": [int(out_lo * distinct), int(out_hi * distinct)]}
    est["tokens"] = [est["tokens_in"][0] + est["tokens_out"][0], est["tokens_in"][1] + est["tokens_out"][1]]
    if price_in is not None and price_out is not None:      # prices per million tokens, in any currency
        est["cost"] = [round((est["tokens_in"][i] * price_in + est["tokens_out"][i] * price_out) / 1e6, 2)
                       for i in (0, 1)]
    return est
