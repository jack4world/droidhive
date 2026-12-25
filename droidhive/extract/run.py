"""Run an extraction over a whole dataset on the cluster, and account for every row.

    rows in  ->  clean, de-duplicate  ->  chunks on the phones  ->  join back  ->  results + report

Every input row ends up in the results with a status, whatever happened to it:
    ok        analysed, answer fits the schema
    invalid   analysed, but the model's answer still did not fit after one repair
    failed    its chunk never completed (budget ran out, repeated errors)
    skipped   nothing to analyse (empty text)
    unsampled left out of a --sample run
"""
import csv
import hashlib
import io
import json
import os
import random
import unicodedata

from .report import aggregate, render_html
from .schema import validate_schema


class InputError(ValueError):
    pass


def read_rows(path, id_field="id", text_field="text"):
    """JSONL or CSV -> list of dicts. Checks that ids exist and are unique."""
    with open(path, encoding="utf-8-sig", newline="") as f:
        if path.lower().endswith(".csv"):
            rows = list(csv.DictReader(f))
        else:
            rows = []
            for n, line in enumerate(f, 1):
                if line.strip():
                    try:
                        rows.append(json.loads(line))
                    except ValueError as e:
                        raise InputError(f"{path} line {n}: not valid JSON ({e})")
    if not rows:
        raise InputError(f"{path}: no rows")
    for need in (id_field, text_field):
        if need not in rows[0]:
            raise InputError(f"{path}: no column {need!r}; columns are {', '.join(map(str, rows[0]))}")
    seen = set()
    for r in rows:
        rid = str(r.get(id_field, "")).strip()
        if not rid or rid in seen:
            raise InputError(f"{path}: id {rid!r} is empty or appears twice")
        seen.add(rid)
    return rows


def text_key(text):
    """Texts that differ only in whitespace or Unicode form count as the same text."""
    norm = " ".join(unicodedata.normalize("NFKC", text or "").split())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:20]


def _cell(v):
    """A cell for CSV: lists flattened, and anything a spreadsheet would run as a
    formula defused (exported social-media text does contain '=cmd|...')."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, list):
        v = "；".join(map(str, v))
    s = str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") and not _is_number(s) else s


def _is_number(s):
    try:
        float(s)
        return True
    except ValueError:
        return False


def run_extraction(client, rows, schema, out_dir=None, llm="proxy", chunk=20, budget_tokens=None,
                   sample=None, seed=0, gold=None, metrics=None, time_field=None, id_field="id",
                   text_field="text", max_chars=2000, sim_noise=None, timeout=None, progress=None):
    validate_schema(schema)
    # 1. clean and de-duplicate: identical texts are analysed once
    order, first_of, skipped = [], {}, set()
    for r in rows:
        rid = str(r[id_field])
        if not str(r.get(text_field) or "").strip():
            skipped.add(rid)
            continue
        first_of.setdefault(text_key(str(r[text_field])), rid)
        order.append(rid)
    by_id = {str(r[id_field]): r for r in rows}
    unique = [rid for rid in order if first_of[text_key(str(by_id[rid][text_field]))] == rid]
    unsampled = set()
    if sample and sample < len(unique):
        keep = set(random.Random(seed).sample(unique, int(sample)))
        unsampled = set(unique) - keep
        unique = [u for u in unique if u in keep]

    # 2. one task per chunk; all of them are outputs
    def payload_item(rid):
        it = {"id": rid, "text": str(by_id[rid][text_field])[:max_chars]}
        if llm == "sim":
            it["sim"] = by_id[rid].get("sim")
        return it
    chunks = [unique[i:i + chunk] for i in range(0, len(unique), chunk)]
    tasks = [{"key": f"x{i}", "kind": "extract", "max_attempts": 4,
              "requires": {} if llm == "sim" else {"no_spec": True},   # do not pay for a model call twice
              "payload": {"schema": schema, "items": [payload_item(r) for r in c], "llm": llm,
                          "seed": seed, "max_chars": max_chars, "sim_noise": sim_noise}}
             for i, c in enumerate(chunks)]
    got, stopped = {}, None
    job = {"state": "done", "tokens_in": 0, "tokens_out": 0, "id": None, "errors": []}
    if tasks:
        job_id = client.submit("extract", tasks, {"budget_tokens": budget_tokens} if budget_tokens else {})
        job = client.wait(job_id, timeout=timeout, on_progress=progress)
        for out in client.iter_outputs(job_id):
            if out["state"] == "done":
                got.update(out["result"]["results"])
                stopped = stopped or out["result"].get("stopped")

    # 3. join back: every input row gets exactly one result row
    results = []
    for r in rows:
        rid = str(r[id_field])
        row = {k: v for k, v in r.items() if k != "sim"}
        rep = None if rid in skipped else first_of[text_key(str(r[text_field]))]
        res = got.get(rep) if rep else None
        if rid in skipped:
            status = "skipped"
        elif rep in unsampled:
            status = "unsampled"
        elif res is None:
            status = "failed"
        else:
            status = "ok" if res["ok"] else "invalid"
        row["status"] = status
        row["duplicate_of"] = rep if rep and rep != rid else None
        row["problems"] = "；".join(res["problems"]) if res and res["problems"] else None
        for f in schema["fields"]:
            row[f["name"]] = res["fields"].get(f["name"]) if res else None
        results.append(row)

    tokens = sum(v["tokens"] for v in got.values())
    run = {"job_id": job.get("id"), "job_state": job["state"], "llm": llm, "chunk": chunk,
           "complete": len(got) == len(unique), "stopped": stopped,
           "rows": len(rows), "unique_texts": len(unique) + len(unsampled),
           "duplicates": len(order) - len(unique) - len(unsampled), "analysed_texts": len(got),
           "model_calls": sum(v["calls"] for v in got.values()), "tokens": tokens,
           "tokens_per_text": round(tokens / len(got), 1) if got else None,
           "budget_tokens": budget_tokens, "sample": sample,
           "errors": [e["error"][-200:] for e in job.get("errors", [])][:3]}
    if sample and got:                    # what the whole set would cost at this rate
        run["projected_tokens_full_run"] = int(run["tokens_per_text"] * run["unique_texts"])
    summary = aggregate(results, schema, metrics=metrics, time_field=time_field, text_field=text_field,
                        id_field=id_field, gold=gold, run=run)
    if out_dir:
        write_outputs(out_dir, results, schema, summary, id_field, text_field)
    return results, summary


def write_outputs(out_dir, results, schema, summary, id_field="id", text_field="text"):
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "results.jsonl"), "w", encoding="utf-8") as f:
        for r in results:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    cols = list(dict.fromkeys(k for r in results for k in r))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for r in results:
        w.writerow([_cell(r.get(c)) for c in cols])
    with open(os.path.join(out_dir, "results.csv"), "w", encoding="utf-8-sig", newline="") as f:
        f.write(buf.getvalue())            # BOM so that Excel opens the Chinese correctly
    with open(os.path.join(out_dir, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    with open(os.path.join(out_dir, "report.html"), "w", encoding="utf-8") as f:
        f.write(render_html(summary))
    return out_dir
