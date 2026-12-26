"""Run an extraction over a whole dataset on the cluster, and account for every row.

    rows in  ->  clean, de-duplicate  ->  chunks on the phones  ->  join back  ->  results + report

The input is read as a stream, three times, and never held in memory: once to
index it, once (in windows) to send it out, once to write the results. What
has been analysed is kept in a small SQLite file next to the results
(work.db), so a run that stops for any reason, such as a spent budget, a
dead coordinator or a closed laptop, continues where it left off when the
same command is run again.

Every input row ends up in the results with a status, whatever happened to it:
    ok        analysed, answer fits the schema
    invalid   analysed, but the model's answer still did not fit after one repair
    failed    its chunk never completed (budget ran out, repeated errors)
    skipped   nothing to analyse (empty text and no media)
    unsampled left out of a --sample run
"""
import codecs
import csv
import hashlib
import json
import os
import random
import shutil
import sqlite3
import tempfile
import time
import unicodedata

from ..protocol import HiveError
from .report import Aggregator, render_html
from .schema import validate_schema


class InputError(ValueError):
    pass


def open_text(path):
    """Open a data file as text, saying plainly what is wrong when it cannot be read.
    A CSV saved by Excel on Chinese Windows is GBK rather than UTF-8; both are accepted."""
    try:
        with open(path, "rb") as f:
            head = f.read(1 << 20)
    except FileNotFoundError:
        raise InputError(f"找不到文件 {path!r}。这里要写你自己的数据文件的路径（不在当前目录时写完整路径）；"
                         "仓库里有一个 3 行的样例：examples/sample_posts.csv")
    except IsADirectoryError:
        raise InputError(f"{path!r} 是一个文件夹，不是数据文件")
    except OSError as e:
        raise InputError(f"打不开 {path!r}：{e.strerror}")
    encoding = "utf-8-sig"
    try:
        codecs.getincrementaldecoder("utf-8")().decode(head)      # a character cut off at the end is fine
    except UnicodeDecodeError:
        encoding = "gb18030"
    return open(path, encoding=encoding, newline="")


def iter_rows(path, id_field="id", text_field="text", need_text=True):
    """Yield the rows of a JSONL or CSV file one at a time."""
    with open_text(path) as f:
        if path.lower().endswith(".csv"):
            rows = csv.DictReader(f)
        else:
            def jsonl():
                for n, line in enumerate(f, 1):
                    if line.strip():
                        try:
                            yield json.loads(line)
                        except ValueError as e:
                            raise InputError(f"{path} line {n}: not valid JSON ({e})")
            rows = jsonl()
        first = True
        try:
            for r in rows:
                if first:
                    for need in ((id_field, text_field) if need_text else (id_field,)):
                        if need not in r:
                            raise InputError(f"{path}: no column {need!r}; columns are {', '.join(map(str, r))}")
                    first = False
                yield r
        except UnicodeDecodeError:
            raise InputError(f"{path}: 文件的文字编码既不是 UTF-8 也不是 GBK，读不了。"
                             "请在 Excel 里另存为“CSV UTF-8”再试")
        if first:
            raise InputError(f"{path}: no rows")


def read_rows(path, id_field="id", text_field="text"):
    """The whole file as a list (small inputs, tests). Checks ids are unique."""
    rows, seen = list(iter_rows(path, id_field, text_field)), set()
    for r in rows:
        rid = str(r.get(id_field, "")).strip()
        if not rid or rid in seen:
            raise InputError(f"{path}: id {rid!r} is empty or appears twice")
        seen.add(rid)
    return rows


def text_key(text, media=""):
    """Texts that differ only in whitespace or Unicode form count as the same text."""
    norm = " ".join(unicodedata.normalize("NFKC", text or "").split())
    return hashlib.sha256((norm + ("\x00" + media if media else "")).encode("utf-8")).hexdigest()[:20]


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


class ResultWriter:
    """Writes results.jsonl and results.csv row by row."""

    def __init__(self, out_dir, columns=None):
        os.makedirs(out_dir, exist_ok=True)
        self.dir, self.columns = out_dir, columns
        self.jsonl = open(os.path.join(out_dir, "results.jsonl"), "w", encoding="utf-8")
        self.csvf = open(os.path.join(out_dir, "results.csv"), "w", encoding="utf-8-sig", newline="")
        self.csv = None                 # BOM above so that Excel opens the Chinese correctly

    def write(self, row):
        self.jsonl.write(json.dumps(row, ensure_ascii=False) + "\n")
        if self.csv is None:
            self.columns = self.columns or list(row)
            self.csv = csv.writer(self.csvf)
            self.csv.writerow(self.columns)
        self.csv.writerow([_cell(row.get(c)) for c in self.columns])

    def close(self, summary):
        self.jsonl.close()
        self.csvf.close()
        with open(os.path.join(self.dir, "summary.json"), "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=1)
        with open(os.path.join(self.dir, "report.html"), "w", encoding="utf-8") as f:
            f.write(render_html(summary))
        differ = (summary.get("accuracy") or {}).get("disagreements")
        if differ:                      # where the model and the hand labels part ways, to read through
            with open(os.path.join(self.dir, "disagreements.csv"), "w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow(["id", "field", "model", "human", "text"])
                for d in differ:
                    w.writerow([_cell(d[k]) for k in ("id", "field", "model", "human", "text")])


def write_outputs(out_dir, results, schema, summary, id_field="id", text_field="text"):
    w = ResultWriter(out_dir, list(dict.fromkeys(k for r in results for k in r)))
    for r in results:
        w.write(r)
    w.close(summary)
    return out_dir


class Work:
    """The run's memory on disk: which texts exist, which have an answer."""

    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.executescript("""
            PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;
            CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS texts(tkey TEXT PRIMARY KEY, rep TEXT, payload TEXT, result TEXT,
                                             sampled INTEGER DEFAULT 1, tried INTEGER DEFAULT 0, error TEXT);
            CREATE TABLE IF NOT EXISTS rows(id TEXT PRIMARY KEY, tkey TEXT) WITHOUT ROWID;""")

    def meta(self, k, v=None):
        if v is not None:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, str(v)))
        r = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return r[0] if r else None

    def one(self, sql, args=()):
        return self.db.execute(sql, args).fetchone()[0]


def run_stream(client, source, schema, out_dir=None, llm="proxy", chunk=None, budget_tokens=None,
               sample=None, seed=0, gold=None, metrics=None, time_field=None, id_field="id",
               text_field="text", max_chars=2000, sim_noise=None, timeout=None, progress=None,
               window=400, fresh=False, collect=False, forget=True, image_field=None, video_field=None,
               frames=4, batch=1, parallel=None, terse=False, keep_raw=False):
    """`source` is a function returning a fresh iterator over the input rows."""
    validate_schema(schema)
    # texts go 20 to a task; a picture or a video is much more work, so those go 5 to a task
    chunk = int(chunk or (5 if image_field or video_field else 20))
    batch = max(1, min(int(batch or 1), 50))         # texts per model call
    # model calls in flight per task: waiting for a model costs the phone nothing
    parallel = max(1, min(int(parallel or (1 if llm == "sim" else 4)), 16))
    chunk = max(chunk, batch * parallel) if batch > 1 else chunk
    tmp = None
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        work_path = os.path.join(out_dir, "work.db")
        if fresh:
            for ext in ("", "-wal", "-shm"):
                if os.path.exists(work_path + ext):
                    os.remove(work_path + ext)
    else:
        tmp = tempfile.mkdtemp(prefix="dh-extract-")
        work_path = os.path.join(tmp, "work.db")
    W = Work(work_path)
    try:
        return _run(W, client, source, schema, out_dir, llm, chunk, budget_tokens, sample, seed, gold, metrics,
                    time_field, id_field, text_field, max_chars, sim_noise, timeout, progress, window, collect,
                    forget, image_field, video_field, frames, batch, parallel, terse, keep_raw)
    finally:
        W.db.close()
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


def _run(W, client, source, schema, out_dir, llm, chunk, budget_tokens, sample, seed, gold, metrics,
         time_field, id_field, text_field, max_chars, sim_noise, timeout, progress, window, collect,
         forget, image_field, video_field, frames, per_call, parallel, terse, keep_raw):
    started = time.time()
    settings = [schema, llm, max_chars, id_field, text_field, image_field, video_field, frames]
    if per_call > 1:                  # answers given in batches are a different experiment from answers given singly
        settings.append({"batch": per_call})
    if terse:                         # so are answers to a differently worded request
        settings.append({"terse": True})
    finger = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()[:16]
    if W.meta("fingerprint") not in (None, finger):
        raise InputError("this output folder holds a run with a different schema or settings; "
                         "use another --out, or --fresh to start over")
    W.meta("fingerprint", finger)
    run_no = int(W.meta("runs") or 0) + 1
    W.meta("runs", run_no)

    # ---- pass 1: index the input. Identical texts are analysed once.
    db = W.db
    db.execute("BEGIN")
    db.execute("DELETE FROM rows")
    n_rows = n_skipped = 0
    uses_media = uses_url = False
    for r in source():
        rid = str(r.get(id_field, "")).strip()
        if not rid:
            db.execute("ROLLBACK")
            raise InputError(f"row {n_rows + 1}: empty {id_field!r}")
        text = str(r.get(text_field) or "")
        refs = {k: str(r.get(f) or "").strip() for k, f in (("image", image_field), ("video", video_field)) if f}
        refs = {k: v for k, v in refs.items() if v}
        uses_media = uses_media or bool(refs)
        uses_url = uses_url or any(v.startswith(("http://", "https://")) for v in refs.values())
        tkey = None
        if text.strip() or refs:
            tkey = text_key(text, json.dumps(refs, sort_keys=True) if refs else "")
            if not db.execute("SELECT 1 FROM texts WHERE tkey=?", (tkey,)).fetchone():
                item = {"text": text[:max_chars]}
                if llm == "sim":
                    item["sim"] = r.get("sim")
                if refs:
                    item["media"] = refs
                db.execute("INSERT INTO texts(tkey, rep, payload) VALUES(?,?,?)",
                           (tkey, rid, json.dumps(item, ensure_ascii=False)))
        else:
            n_skipped += 1
        try:
            db.execute("INSERT INTO rows VALUES(?,?)", (rid, tkey))
        except sqlite3.IntegrityError:
            db.execute("ROLLBACK")
            raise InputError(f"id {rid!r} appears twice")
        n_rows += 1
        if n_rows % 50000 == 0:
            db.execute("COMMIT")
            db.execute("BEGIN")
    db.execute("COMMIT")
    if not n_rows:
        raise InputError("no rows")
    # only texts that occur in this input take part (the folder may remember more from earlier runs)
    db.execute("BEGIN")
    db.execute("CREATE TEMP TABLE IF NOT EXISTS here(tkey TEXT PRIMARY KEY)")
    db.execute("DELETE FROM here")
    db.execute("INSERT OR IGNORE INTO here SELECT tkey FROM rows WHERE tkey IS NOT NULL")
    db.execute("UPDATE texts SET sampled = tkey IN (SELECT tkey FROM here)")
    db.execute("COMMIT")
    unique_total = W.one("SELECT COUNT(*) FROM texts WHERE sampled=1")
    if sample and sample < unique_total:
        keys = [k for (k,) in db.execute("SELECT tkey FROM texts WHERE sampled=1 ORDER BY rowid")]
        keep = random.Random(seed).sample(keys, int(sample))
        db.execute("BEGIN")
        db.execute("UPDATE texts SET sampled=0")
        db.executemany("UPDATE texts SET sampled=1 WHERE tkey=?", ((k,) for k in keep))
        db.execute("COMMIT")
    target = W.one("SELECT COUNT(*) FROM texts WHERE sampled=1")

    # ---- pass 2: send what is still unanswered, a window of chunks at a time
    spent = coordinator_tokens = jobs = 0
    stopped, errors, last_job = None, [], None
    requires = {} if llm == "sim" else {"no_spec": True}       # do not pay for a model call twice
    if uses_media:                    # pictures are shrunk and video frames cut on the phone, with ffmpeg
        requires = dict(requires, caps=["media"] + (["net"] if uses_url else []))
        able = [w for w in client.workers() if w["alive"] and set(requires["caps"]) <= set(w["info"].get("caps", []))]
        if not able:
            raise InputError("没有能处理图片/视频的手机在线：需要手机上装有 ffmpeg（Termux 里 pkg install ffmpeg）"
                             + ("，并且用 --allow-net 启动（数据里是网址）" if uses_url else ""))

    def collect_job(job_id):
        nonlocal spent, coordinator_tokens, jobs, stopped, errors
        job = client.wait(job_id, timeout=timeout, on_progress=progress)
        jobs += 1
        db.execute("BEGIN")
        for out in client.iter_outputs(job_id):
            if out["state"] != "done":
                continue
            stopped = stopped or out["result"].get("stopped")
            for k, res in out["result"]["results"].items():
                if "error" in res:        # e.g. a picture that could not be read: no answer, but a reason
                    db.execute("UPDATE texts SET error=? WHERE tkey=?", (res["error"], k))
                    continue
                db.execute("UPDATE texts SET result=?, error=NULL WHERE tkey=?",
                           (json.dumps(res, ensure_ascii=False), k))
                spent += res["tokens"]
        spent = round(spent)
        db.execute("DELETE FROM meta WHERE k='open_job'")
        db.execute("COMMIT")
        coordinator_tokens += job["tokens_in"] + job["tokens_out"]
        errors += [e["error"][-200:] for e in job.get("errors", [])][:max(0, 3 - len(errors))]
        if forget:
            client.forget(job_id)         # the answers are safe on this side; free the coordinator

    left_open = W.meta("open_job")        # the last run was cut off while a window was out on the phones:
    if left_open:                         # the phones carried on, so take those answers; do not pay again
        try:
            last_job = left_open
            collect_job(left_open)
            stopped = None                # that budget was the old run's
        except HiveError as e:
            if e.code != "not_found":
                raise
            db.execute("DELETE FROM meta WHERE k='open_job'")
    resumed = W.one("SELECT COUNT(*) FROM texts WHERE sampled=1 AND result IS NOT NULL")
    while stopped is None:
        batch = db.execute("SELECT tkey, payload FROM texts WHERE sampled=1 AND result IS NULL AND tried<? "
                           "ORDER BY rowid LIMIT ?", (run_no, window * chunk)).fetchall()
        if not batch:
            break
        if budget_tokens and coordinator_tokens >= budget_tokens:
            stopped = "budget"
            break
        tasks = []
        for i in range(0, len(batch), chunk):
            items = [dict(json.loads(p), id=k) for k, p in batch[i:i + chunk]]
            tasks.append({"key": f"x{i // chunk}", "kind": "extract", "max_attempts": 4, "requires": requires,
                          "payload": {"schema": schema, "items": items, "llm": llm, "seed": seed,
                                      "max_chars": max_chars, "sim_noise": sim_noise, "frames": frames,
                                      "batch": per_call, "parallel": parallel, "terse": bool(terse),
                                      "keep_raw": bool(keep_raw)}})
        meta = {"budget_tokens": budget_tokens - coordinator_tokens} if budget_tokens else {}
        last_job = client.submit("extract", tasks, meta)
        db.execute("BEGIN")
        db.executemany("UPDATE texts SET tried=? WHERE tkey=?", ((run_no, k) for k, _ in batch))
        W.meta("open_job", last_job)
        db.execute("COMMIT")
        collect_job(last_job)
    analysed = W.one("SELECT COUNT(*) FROM texts WHERE sampled=1 AND result IS NOT NULL")

    # ---- pass 3: join back. Every input row gets exactly one result row.
    agg = Aggregator(schema, metrics, time_field, text_field, id_field, gold)
    writer, results, raw_file = None, [], None
    names = [f["name"] for f in schema["fields"]]
    tokens = calls = tokens_in = tokens_out = alone = 0
    for (raw,) in db.execute("SELECT result FROM texts WHERE sampled=1 AND result IS NOT NULL"):
        res = json.loads(raw)
        tokens += res["tokens"]
        calls += res["calls"]
        tokens_in += res.get("tokens_in", 0)
        tokens_out += res.get("tokens_out", 0)
        alone += bool(res.get("alone"))
    tokens, calls, tokens_in, tokens_out = round(tokens), round(calls), round(tokens_in), round(tokens_out)
    for r in source():
        rid = str(r[id_field]).strip()
        tkey, rep, raw, sampled, error = db.execute(
            "SELECT r.tkey, t.rep, t.result, t.sampled, t.error FROM rows r LEFT JOIN texts t ON t.tkey=r.tkey "
            "WHERE r.id=?", (rid,)).fetchone()
        row = {k: v for k, v in r.items() if k != "sim"}
        res = None
        if tkey is None:
            status = "skipped"
        else:
            if not sampled:
                status = "unsampled"
            elif raw is None:
                status = "failed"
            else:
                res = json.loads(raw)
                status = "ok" if res["ok"] else "invalid"
        row["status"] = status
        if res and out_dir and (res.get("raw") is not None or res.get("raw_batch") is not None):
            raw_file = raw_file or open(os.path.join(out_dir, "raw_replies.jsonl"), "w", encoding="utf-8")
            raw_file.write(json.dumps({"id": rid, "status": status, "tokens_out": round(res.get("tokens_out", 0)),
                                       "reply": res.get("raw"), "batch_reply": res.get("raw_batch")},
                                      ensure_ascii=False) + "\n")
        row["duplicate_of"] = rep if rep and rep != rid else None
        row["problems"] = ("；".join(res["problems"]) if res and res["problems"]
                           else error if status == "failed" else None)
        for n in names:
            row[n] = res["fields"].get(n) if res else None
        agg.add(row)
        if out_dir:
            writer = writer or ResultWriter(out_dir)
            writer.write(row)
        if collect:
            results.append(row)

    run = {"job_id": last_job, "jobs": jobs, "llm": llm, "chunk": chunk, "rows": n_rows,
           "unique_texts": unique_total, "duplicates": n_rows - n_skipped - unique_total,
           "analysed_texts": analysed, "resumed_texts": resumed, "complete": analysed == target,
           "stopped": stopped, "model_calls": calls, "tokens": tokens, "tokens_this_run": spent,
           "coordinator_tokens_this_run": coordinator_tokens,
           "tokens_per_text": round(tokens / analysed, 1) if analysed else None,
           "tokens_in": tokens_in, "tokens_out": tokens_out, "batch": per_call, "parallel": parallel,
           "terse": bool(terse),
           "asked_again_alone": alone, "seconds": round(time.time() - started, 1),
           "budget_tokens": budget_tokens, "sample": sample, "errors": errors}
    if sample and analysed:               # what the whole set would cost at this rate
        run["projected_tokens_full_run"] = int(run["tokens_per_text"] * unique_total)
    summary = agg.finish(run)
    if raw_file:
        raw_file.close()
    if writer:
        writer.close(summary)
    return results, summary


def run_extraction(client, rows, schema, out_dir=None, **kw):
    """Convenience for data that is already in memory: returns (result rows, summary)."""
    return run_stream(client, lambda: iter(rows), schema, out_dir, collect=True, **kw)
