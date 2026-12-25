"""Turn result rows into numbers (aggregate) and the numbers into a page (render_html).

The numbers are descriptive: counts, shares, medians, each with its sample
size. Categories with few rows are marked and never ranked as 'best'. The page
is a single self-contained HTML file with no scripts, safe to open anywhere:
every piece of user text in it is escaped.
"""
import html
import math
import re
import statistics
from array import array
from collections import Counter
from datetime import datetime

MIN_N = 30
Z_MIN, LIFT_MIN = 3.0, 1.15     # what it takes for a difference to be called a difference
UNKNOWN = "（未判断）"
_HOUR = re.compile(r"[T ](\d{1,2}):\d{2}")


def _num(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "").strip())
    except ValueError:
        return None


def _stat(values):
    return {"n": len(values), "median": round(statistics.median(values), 2) if values else None,
            "mean": round(statistics.fmean(values), 2) if values else None}


def rank_z(a, b):
    """Do values in `a` tend to be larger than in `b`? Mann-Whitney U as a z-score
    (rank based, so a few viral posts cannot fake a difference). About 0 means no
    visible difference; beyond +-3 is very unlikely to be luck."""
    na, nb = len(a), len(b)
    if na < 2 or nb < 2:
        return 0.0
    both = sorted([(v, 0) for v in a] + [(v, 1) for v in b])
    ra, i, n = 0.0, 0, na + nb
    while i < n:
        j, in_a = i, 0
        while j < n and both[j][0] == both[i][0]:
            in_a += both[j][1] == 0
            j += 1
        ra += in_a * (i + j + 1) / 2.0          # tied values share the average rank
        i = j
    sd = (na * nb * (n + 1) / 12.0) ** 0.5
    return round((ra - na * (na + 1) / 2.0 - na * nb / 2.0) / sd, 2) if sd else 0.0


def z_threshold(tests, alpha=0.05):
    """A report makes dozens of comparisons, and each extra one is another chance
    for luck to look like a result. The bar rises with the number of comparisons
    (Bonferroni), and never drops below Z_MIN."""
    if tests <= 0:
        return Z_MIN
    return round(max(Z_MIN, statistics.NormalDist().inv_cdf(1 - alpha / (2 * tests))), 2)


def _notable(st, z_min):
    """+1 clearly higher than the rest, -1 clearly lower, 0 not distinguishable."""
    if st.get("lift") is None:
        return 0
    if st["z"] >= z_min and st["lift"] >= LIFT_MIN:
        return 1
    if st["z"] <= -z_min and st["lift"] <= 1 / LIFT_MIN:
        return -1
    return 0


def _hour(v):
    try:
        return datetime.fromisoformat(str(v).strip().replace("Z", "+00:00")).hour
    except ValueError:
        m = _HOUR.search(str(v))
        return int(m.group(1)) if m and 0 <= int(m.group(1)) <= 23 else None


def _label(v):
    return UNKNOWN if v is None else ("是" if v is True else "否" if v is False else str(v))


def detect_metrics(rows, exclude):
    """Columns that are numbers in (almost) every row: likes, shares, plays ..."""
    out = []
    for col in (rows[0] if rows else {}):
        if col in exclude:
            continue
        vals = [_num(r.get(col)) for r in rows]
        if rows and sum(v is not None for v in vals) >= 0.9 * len(rows):
            out.append(col)
    return out[:4]


def average_ranks(values):
    """Rank of every value among the non-missing ones (1-based, ties share the
    average rank); 0.0 where the value is missing (NaN). One sort for the whole
    column, so testing every category afterwards costs a single pass."""
    idx = [i for i, v in enumerate(values) if v == v]
    idx.sort(key=values.__getitem__)
    ranks = array("d", bytes(8 * len(values)))
    i, n = 0, len(idx)
    while i < n:
        j = i
        while j < n and values[idx[j]] == values[idx[i]]:
            j += 1
        r = (i + j + 1) / 2.0
        for k in range(i, j):
            ranks[idx[k]] = r
        i = j
    return ranks, n


def wilson(hits, n, z=1.96):
    """95% interval for a share measured on n rows."""
    if not n:
        return None
    p = hits / n
    mid = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return [round(max(0.0, mid - half), 4), round(min(1.0, mid + half), 4)]


class Aggregator:
    """Feed it result rows one at a time; it keeps a few small numbers per row
    (category codes, metric values), never the rows themselves, so a
    million-row run is summarised in tens of megabytes."""

    def __init__(self, schema, metrics=None, time_field=None, text_field="text", id_field="id",
                 gold=None, min_n=MIN_N):
        self.schema, self.min_n = schema, min_n
        self.time_field, self.text_field, self.id_field = time_field, text_field, id_field
        self.names = [f["name"] for f in schema["fields"]]
        self.cat = [f for f in schema["fields"] if f["type"] in ("enum", "bool")]
        self.listf = [f for f in schema["fields"] if f["type"] == "list"]
        enums = [f for f in schema["fields"] if f["type"] == "enum"]
        self.enums = {f["name"]: f for f in enums}
        self.pair = tuple(schema.get("cross") or (enums[0]["name"], enums[1]["name"])) if len(enums) >= 2 else None
        self.codes = {f["name"]: array("H") for f in self.cat}
        self.labels = {f["name"]: [] for f in self.cat}
        self.index = {f["name"]: {} for f in self.cat}
        self.exclude = set(self.names) | {id_field, text_field, time_field, "status", "duplicate_of", "problems"}
        self.metrics = list(metrics) if metrics is not None else None
        self.vals = {m: array("d") for m in (self.metrics or [])}
        self.hour = array("b")
        self.listc = {f["name"]: Counter() for f in self.listf}
        self.status, self.problems = Counter(), Counter()
        self.rows = self.n_ok = 0
        self.truth = {str(g["id"]): g["fields"] for g in gold} if gold else None
        self.acc = {n: [0, 0] for n in self.names}
        self.acc_both = self.acc_all = 0
        self.differ = []                     # the first rows where model and person disagree
        self.confused = Counter()            # (field, label, model's answer) -> how often
        self.buffer, self.best = [], {}

    def add(self, r):
        self.rows += 1
        self.status[r["status"]] += 1
        if r.get("problems"):
            for p in r["problems"].split("；"):
                if ": " not in p:              # not about one field ("no JSON object", an unreadable file)
                    self.problems[p.split("（")[0]] += 1
                else:
                    field, what = p.split(": ", 1)
                    self.problems[field + ": " + ("不在可选值里" if "可选值" in what else what)] += 1
        if r["status"] != "ok":
            return
        if self.metrics is None:               # decide which columns are metrics from the first rows
            self.buffer.append(r)
            if len(self.buffer) >= 2000:
                self._detect()
            return
        self._ok(r)

    def _detect(self):
        self.metrics = detect_metrics(self.buffer, self.exclude)
        self.vals = {m: array("d") for m in self.metrics}
        buffered, self.buffer = self.buffer, []
        for r in buffered:
            self._ok(r)

    def _ok(self, r):
        self.n_ok += 1
        for f in self.cat:
            label = _label(r.get(f["name"]))
            ix = self.index[f["name"]].get(label)
            if ix is None:
                ix = self.index[f["name"]][label] = len(self.labels[f["name"]])
                self.labels[f["name"]].append(label)
            self.codes[f["name"]].append(ix)
        for m in self.metrics:
            x = _num(r.get(m))
            self.vals[m].append(float("nan") if x is None else x)
        if self.time_field:
            h = _hour(r.get(self.time_field))
            self.hour.append(-1 if h is None else h)
        for f in self.listf:
            self.listc[f["name"]].update(r.get(f["name"]) or [])
        if self.cat and self.metrics:
            x = _num(r.get(self.metrics[0]))
            if x is not None:
                top = self.best.setdefault(self.codes[self.cat[0]["name"]][-1], [])
                if len(top) < 2 or x > top[-1][0]:
                    top.append((x, str(r[self.id_field]), str(r.get(self.text_field, ""))[:90]))
                    top.sort(key=lambda t: -t[0])
                    del top[2:]
        if self.truth is not None:
            t = self.truth.get(str(r[self.id_field]))
            if t is not None:
                self.acc_both += 1
                hit = True
                for n in self.names:
                    if n not in t:
                        continue
                    a, b = r.get(n), t[n]
                    same = set(a or []) == set(b or []) if isinstance(b, list) else a == b
                    self.acc[n][0] += same
                    self.acc[n][1] += 1
                    hit &= same
                    if not same and not isinstance(b, list):
                        self.confused[(n, b, a)] += 1
                    if not same and len(self.differ) < 2000:
                        self.differ.append({"id": str(r[self.id_field]), "field": n, "model": a, "human": b,
                                            "text": str(r.get(self.text_field) or "")[:300]})
                self.acc_all += hit

    def finish(self, run=None):
        if self.metrics is None:
            self._detect()
        metrics, n_ok, min_n = self.metrics, self.n_ok, self.min_n
        primary = metrics[0] if metrics else None
        overall = {m: _stat([v for v in self.vals[m] if v == v]) for m in metrics}
        ranked = {m: average_ranks(self.vals[m]) for m in metrics}
        tested = []                          # every comparison this report makes

        def categories(codes, labels, test=True, only=None):
            k = len(labels)
            counts = [0] * k
            for c in codes:
                if 0 <= c < k:
                    counts[c] += 1
            recs = [{"value": labels[c], "n": counts[c], "share": round(counts[c] / n_ok, 4) if n_ok else 0,
                     "small": counts[c] < min_n, "metrics": {}} for c in range(k)]
            for m in metrics:
                vals, (ranks, total) = self.vals[m], ranked[m]
                groups, rsum = [[] for _ in range(k)], [0.0] * k
                for i, c in enumerate(codes):
                    v = vals[i]
                    if 0 <= c < k and v == v:
                        groups[c].append(v)
                        rsum[c] += ranks[i]
                base = overall[m]["median"]
                for c in range(k):
                    st = _stat(groups[c])
                    st["lift"] = round(st["median"] / base, 2) if st["median"] is not None and base else None
                    st["z"], st["notable"] = 0.0, 0
                    na, nb = len(groups[c]), total - len(groups[c])
                    if test and not recs[c]["small"] and (only is None or m == only):
                        if na >= 2 and nb >= 2:
                            sd = (na * nb * (total + 1) / 12.0) ** 0.5
                            st["z"] = round((rsum[c] - na * (total + 1) / 2.0) / sd, 2) if sd else 0.0
                        tested.append(st)
                    recs[c]["metrics"][m] = st
            return sorted((r for r in recs if r["n"]), key=lambda r: (-r["n"], str(r["value"])))

        fields = [{"name": f["name"], "description": f.get("description", f["name"]),
                   "categories": categories(self.codes[f["name"]], self.labels[f["name"]])} for f in self.cat]
        lists = [{"name": f["name"], "description": f.get("description", f["name"]),
                  "top": [{"value": v, "n": n, "share": round(n / n_ok, 4) if n_ok else 0}
                          for v, n in self.listc[f["name"]].most_common(20)]} for f in self.listf]

        cross = crosstab = None
        if self.pair:
            a, b = self.pair
            la, lb, ca, cb = self.labels[a], self.labels[b], self.codes[a], self.codes[b]
            columns = list(self.enums[b]["options"]) + ([UNKNOWN] if UNKNOWN in lb else [])
            tally = {}
            for x, y in zip(ca, cb):
                tally.setdefault(la[x], Counter())[lb[y]] += 1
            crosstab = {"a": a, "b": b, "columns": columns, "rows": [
                {"value": v, "n": sum(c.values()), "small": sum(c.values()) < min_n,
                 "counts": {col: c.get(col, 0) for col in columns}}
                for v, c in sorted(tally.items(), key=lambda kv: (-sum(kv[1].values()), kv[0]))]}
            if primary:
                combo_ix, combo_labels, codes = {}, [], array("l")
                for x, y in zip(ca, cb):
                    if la[x] == UNKNOWN or lb[y] == UNKNOWN:
                        codes.append(-1)
                        continue
                    key = (x, y)
                    if key not in combo_ix:
                        combo_ix[key] = len(combo_labels)
                        combo_labels.append(f"{la[x]} × {lb[y]}")
                    codes.append(combo_ix[key])
                combos = [c for c in categories(codes, combo_labels, test=False)
                          if not c["small"] and c["metrics"][primary]["median"] is not None]
                combos.sort(key=lambda c: -c["metrics"][primary]["median"])
                cross = {"a": a, "b": b, "metric": primary, "top": combos[:5],
                         "bottom": combos[-5:][::-1] if len(combos) > 5 else []}

        hours = None
        if self.time_field and primary and any(h >= 0 for h in self.hour):
            cats = {c["value"]: c for c in categories(self.hour, list(range(24)), only=primary)}
            hours = []
            for h in range(24):
                st = cats[h]["metrics"][primary] if h in cats else {"n": 0, "median": None, "notable": 0}
                hours.append({"hour": h, "n": st["n"], "median": st["median"], "small": st["n"] < min_n, "stat": st})

        examples = []
        if fields and primary:
            first = self.cat[0]["name"]
            for c in fields[0]["categories"][:3]:
                rows = self.best.get(self.index[first][c["value"]], [])
                examples.append({"value": c["value"], "rows": [{"id": i, "text": t, "metric": x} for x, i, t in rows]})

        accuracy = None
        if self.truth is not None:
            accuracy = {"labelled": len(self.truth), "compared": self.acc_both,
                        "all_fields": round(self.acc_all / self.acc_both, 4) if self.acc_both else None,
                        "fields": {n: round(c / t, 4) for n, (c, t) in self.acc.items() if t},
                        "counts": {n: [c, t] for n, (c, t) in self.acc.items() if t},
                        "interval": {n: wilson(c, t) for n, (c, t) in self.acc.items() if t},
                        # what the disagreements are made of: which label was taken for what, and how
                        # often the model gave no answer at all (it is told to leave unknowable fields empty)
                        "unanswered": {n: sum(k for (f, _, a), k in self.confused.items() if f == n and a is None)
                                       for n in self.acc if self.acc[n][1]},
                        "patterns": [{"field": f, "human": h, "model": a, "n": k}
                                     for (f, h, a), k in self.confused.most_common(12)],
                        "disagreements": self.differ}

        z_min = z_threshold(len(tested))
        for st in tested:
            st["notable"] = _notable(st, z_min)
        for h in hours or []:
            h["notable"] = h.pop("stat")["notable"]

        st = self.status
        summary = {
            "title": self.schema.get("name", "extract"), "rows": self.rows, "status": dict(st),
            "valid_rate": round(st["ok"] / max(1, st["ok"] + st["invalid"]), 4),
            "metrics": metrics, "primary": primary, "overall": overall, "fields": fields, "lists": lists,
            "cross": cross, "crosstab": crosstab, "hours": hours, "examples": examples, "accuracy": accuracy,
            "problems": [{"what": k, "n": v} for k, v in self.problems.most_common(6)],
            "run": run or {}, "min_n": min_n, "comparisons": len(tested), "z_min": z_min}
        summary["findings"] = findings(summary)
        return summary


def aggregate(results, schema, metrics=None, time_field=None, text_field="text", id_field="id",
              gold=None, run=None, min_n=MIN_N):
    agg = Aggregator(schema, metrics, time_field, text_field, id_field, gold, min_n)
    for r in results:
        agg.add(r)
    return agg.finish(run)


def findings(s):
    """Plain sentences read off the numbers. A category is only named when it is
    large enough and clearly different from the rest; when nothing stands out,
    that is said too, because 'no difference' is also a finding."""
    out = []
    if not s["primary"] or not s["fields"]:
        return out
    P = s["primary"]

    def standouts(f, m, sign):
        cs = [c for c in f["categories"] if c["value"] != UNKNOWN and c["metrics"][m]["notable"] == sign]
        return sorted(cs, key=lambda c: -sign * c["metrics"][m]["median"])

    for f in s["fields"]:
        hi, lo = standouts(f, P, 1), standouts(f, P, -1)
        if not hi and not lo:
            out.append(f"按「{f['description']}」分，各类别的 {P} 没有明显差别。")
            continue
        parts = []
        if hi:
            st = hi[0]["metrics"][P]
            parts.append(f"「{hi[0]['value']}」的 {P} 明显更高：中位数 {st['median']:g}，"
                         f"是整体的 {st['lift']:g} 倍（{hi[0]['n']} 条）")
        if lo:
            st = lo[0]["metrics"][P]
            parts.append(f"「{lo[0]['value']}」明显更低：中位数 {st['median']:g}（{lo[0]['n']} 条）")
        out.append(f"按「{f['description']}」分，" + "；".join(parts) + "。")
    for m in s["metrics"][1:]:
        best = None
        for f in s["fields"]:
            for c in standouts(f, m, 1)[:1]:
                if best is None or c["metrics"][m]["lift"] > best[1]["metrics"][m]["lift"]:
                    best = (f, c)
        if best:
            f, c = best
            out.append(f"{m} 上最突出的是「{f['description']}」里的「{c['value']}」："
                       f"中位数是整体的 {c['metrics'][m]['lift']:g} 倍（{c['n']} 条）。")
    if s.get("hours"):
        hs = sorted((h for h in s["hours"] if h["notable"] == 1), key=lambda h: -h["median"])[:3]
        if hs:
            out.append("发布时间上，" + "、".join(f"{h['hour']} 点" for h in sorted(hs, key=lambda h: h["hour"]))
                       + f" 发布的内容 {P} 明显更高。")
        else:
            out.append(f"不同发布时间的 {P} 没有明显差别。")
    out.append(f"“明显”指：该类别不少于 {s['min_n']} 条，中位数与整体相差 15% 以上，且秩和检验 "
               f"|z| ≥ {s['z_min']:g}（门槛已按本报告的 {s['comparisons']} 次比较校正）。这些是相关性，不是因果。")
    return out


# ------------------------------------------------------------------ the page
CSS = """
:root{color-scheme:light;--surface:#ffffff;--panel:#f6f6f6;--text:#191919;--muted:#666666;--rule:#e3e3e3;--bar:#257de0}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--surface:#191919;--panel:#232323;--text:#efefef;--muted:#9c9c9c;--rule:#333333;--bar:#338ced}}
*{box-sizing:border-box}body{margin:0;background:var(--surface);color:var(--text);font:15px/1.55 system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
main{max-width:780px;margin:0 auto;padding:20px 16px 48px}h1{font-size:22px;margin:0 0 2px}h2{font-size:17px;margin:34px 0 10px}h3{font-size:15px;margin:22px 0 8px}
.sub,.muted{color:var(--muted)}.sub{margin:0 0 18px;font-size:13px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px}
.tile{background:var(--panel);border-radius:10px;padding:12px 14px}.tile b{display:block;font-size:22px;font-weight:600}.tile span{color:var(--muted);font-size:12.5px}
ul.find{padding-left:20px;margin:0}ul.find li{margin:0 0 8px}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px}
th{font-weight:500;color:var(--muted);text-align:right;padding:5px 8px;white-space:nowrap;border-bottom:1px solid var(--rule)}
th:first-child,td:first-child{text-align:left}td{padding:6px 8px;text-align:right;white-space:nowrap;border-bottom:1px solid var(--rule);font-variant-numeric:tabular-nums}
td.name{white-space:normal;min-width:76px}td.barcell{width:26%;min-width:56px;text-align:left}
td b{font-weight:650}
.bar{display:block;height:12px;min-width:2px;background:var(--bar);border-radius:0 4px 4px 0}
.tag{font-size:11.5px;color:var(--muted);border:1px solid var(--rule);border-radius:4px;padding:0 4px;margin-left:4px;white-space:nowrap}
.hours{display:flex;align-items:flex-end;gap:2px;height:130px;border-bottom:1px solid var(--rule)}
.hours div{flex:1;background:var(--bar);border-radius:4px 4px 0 0;min-height:1px}.hours div.small{opacity:.35}
.hx{display:flex;justify-content:space-between;color:var(--muted);font-size:12px;margin-top:3px}
blockquote{margin:6px 0;padding:6px 10px;border-left:3px solid var(--rule);font-size:13.5px;overflow-wrap:anywhere}
footer{margin-top:36px;color:var(--muted);font-size:12.5px}
"""


def _e(x):
    return html.escape(str(x), quote=True)


def _n(x):
    if x is None:
        return "—"
    return f"{x:,.0f}" if abs(x) >= 100 or float(x).is_integer() else f"{x:,.1f}"


def _pct(x):
    return f"{100 * x:.1f}%"


def render_html(s):
    run, st, P = s["run"], s["status"], []
    add = P.append
    add(f"<!doctype html><html lang=zh><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{_e(s['title'])} 内容分析报告</title><style>{CSS}</style><main>")
    add(f"<h1>内容分析报告</h1><p class=sub>{_e(s['title'])} · 共 {s['rows']:,} 行"
        + (f" · 抽样 {run['sample']:,} 条" if run.get("sample") else "")
        + (" · 模拟模型，数字仅用于验证流程" if run.get("llm") == "sim" else "") + "</p>")
    tiles = [("已分析", f"{st.get('ok', 0) + st.get('invalid', 0):,}"), ("答案合规率", _pct(s["valid_rate"])),
             ("重复文本（未重复计费）", f"{run.get('duplicates', 0):,}"), ("模型调用", f"{run.get('model_calls', 0):,}"),
             ("token 总量", f"{run.get('tokens', 0):,}")]
    if run.get("projected_tokens_full_run"):
        tiles.append(("全量预计 token", f"{run['projected_tokens_full_run']:,}"))
    add("<div class=tiles>" + "".join(f"<div class=tile><b>{_e(v)}</b><span>{_e(k)}</span></div>" for k, v in tiles) + "</div>")
    if not run.get("complete", True):
        why = "预算用尽" if run.get("stopped") == "budget" else "有批次反复出错"
        add(f"<p><b>这次运行没有跑完</b>（{why}）：{st.get('failed', 0):,} 行没有结果，"
            "下面的统计只覆盖已完成的部分。</p>")

    if s["findings"]:
        add("<h2>主要发现</h2><ul class=find>" + "".join(f"<li>{_e(x)}</li>" for x in s["findings"]) + "</ul>")

    for f in s["fields"]:
        top = max((c["share"] for c in f["categories"]), default=0) or 1
        add(f"<h2>{_e(f['description'])}</h2><div class=scroll><table><tr><th>类别<th style='text-align:left'>占比<th>条数"
            + "".join(f"<th>{_e(m)} 中位数" for m in s["metrics"]) + "</tr>")
        for c in f["categories"]:
            tip = f"{c['value']}：{c['n']:,} 条，占 {_pct(c['share'])}"
            add(f"<tr title='{_e(tip)}'><td class=name>{_e(c['value'])}"
                + ("<span class=tag>样本少</span>" if c["small"] else "")
                + f"<td class=barcell><span class=bar style='width:{100 * c['share'] / top:.1f}%'></span>"
                + f"<td>{c['n']:,} <span class=muted>{_pct(c['share'])}</span>"
                + "".join("<td>" + ("<b>" if c['metrics'][m]['notable'] else "") + _n(c['metrics'][m]['median'])
                          + (f" <span class=muted>×{c['metrics'][m]['lift']:g}</span>" if c['metrics'][m]['lift'] else "")
                          + ("</b>" if c['metrics'][m]['notable'] else "")
                          for m in s["metrics"]) + "</tr>")
        add("</table></div>")
        if s["metrics"]:
            add("<p class=muted>加粗：与其余内容相比差别明显。×后面是相对整体中位数的倍数。</p>")

    if s["cross"] and s["cross"]["top"]:
        x = s["cross"]
        add(f"<h2>组合表现（{_e(x['a'])} × {_e(x['b'])}，按 {_e(x['metric'])} 中位数）</h2><div class=scroll><table>"
            f"<tr><th>组合<th>条数<th>中位数<th>相对整体</tr>")
        for label, rows in (("最高", x["top"]), ("最低", x["bottom"])):
            for c in rows:
                m = c["metrics"][x["metric"]]
                add(f"<tr><td class=name>{_e(c['value'])} <span class=tag>{label}</span><td>{c['n']:,}"
                    f"<td>{_n(m['median'])}<td>×{m['lift']:g}</tr>")
        add(f"</table></div><p class=muted>只列出不少于 {s['min_n']} 条的组合。</p>")

    if s.get("crosstab") and s["crosstab"]["rows"]:
        x = s["crosstab"]
        add(f"<h2>交叉分布（{_e(x['a'])} × {_e(x['b'])}）</h2><div class=scroll><table><tr><th>{_e(x['a'])}<th>条数"
            + "".join(f"<th>{_e(c)}" for c in x["columns"]) + "</tr>")
        for r in x["rows"]:
            add(f"<tr><td class=name>{_e(r['value'])}" + ("<span class=tag>样本少</span>" if r["small"] else "")
                + f"<td>{r['n']:,}" + "".join(
                    f"<td>{r['counts'][c]:,} <span class=muted>{_pct(r['counts'][c] / r['n'])}</span>"
                    for c in x["columns"]) + "</tr>")
        add("</table></div><p class=muted>百分比是每一行内部的占比。</p>")

    if s["hours"]:
        top = max((h["median"] or 0 for h in s["hours"]), default=0) or 1
        add(f"<h2>发布时间（各小时的 {_e(s['primary'])} 中位数）</h2><div class=hours>")
        for h in s["hours"]:
            tip = f"{h['hour']} 点：中位数 {_n(h['median'])}，{h['n']:,} 条" + ("（样本少）" if h["small"] else "")
            add(f"<div class='{'small' if h['small'] else ''}' title='{_e(tip)}' "
                f"style='height:{100 * (h['median'] or 0) / top:.1f}%'></div>")
        add("</div><div class=hx><span>0 点</span><span>6</span><span>12</span><span>18</span><span>23 点</span></div>"
            "<div class=scroll><table><tr><th>小时" + "".join(f"<th>{h['hour']}" for h in s["hours"])
            + "</tr><tr><td>中位数" + "".join(f"<td>{_n(h['median'])}" for h in s["hours"])
            + "</tr><tr><td>条数" + "".join(f"<td>{h['n']:,}" for h in s["hours"]) + "</tr></table></div>"
            "<p class=muted>颜色浅的柱子样本少。</p>")

    for l in s["lists"]:
        if not l["top"]:
            continue
        top = l["top"][0]["n"] or 1
        add(f"<h2>{_e(l['description'])}（前 {len(l['top'])}）</h2><div class=scroll><table><tr><th>词<th style='text-align:left'>出现<th>条数</tr>")
        for t in l["top"]:
            add(f"<tr title='{_e(t['value'])}：{t['n']:,} 条'><td class=name>{_e(t['value'])}"
                f"<td class=barcell><span class=bar style='width:{100 * t['n'] / top:.1f}%'></span>"
                f"<td>{t['n']:,} <span class=muted>{_pct(t['share'])}</span></tr>")
        add("</table></div>")

    if s["examples"]:
        add(f"<h2>代表内容（各类别里 {_e(s['primary'])} 最高的）</h2>")
        for ex in s["examples"]:
            add(f"<p><b>{_e(ex['value'])}</b></p>" + "".join(
                f"<blockquote>{_e(r['text'])}<br><span class=muted>{_e(r['id'])} · {_e(s['primary'])} {_n(r['metric'])}</span></blockquote>"
                for r in ex["rows"]))

    add("<h2>数据质量</h2><div class=scroll><table><tr><th>状态<th>行数<th>说明</tr>")
    for key, what in (("ok", "已分析，答案符合字段要求"), ("invalid", "已分析，但修正一次后答案仍不合规，未计入统计"),
                      ("failed", "没有结果：所在批次没有完成，或图片、视频读不了（原因见 problems 列）；再跑一次同样的命令只会重试这些行"),
                      ("skipped", "既没有文字也没有图片、视频，未分析"),
                      ("unsampled", "抽样运行中未被抽到")):
        if st.get(key):
            add(f"<tr><td>{key}<td>{st[key]:,}<td style='text-align:left;white-space:normal'>{what}</tr>")
    add("</table></div>")
    if s["problems"]:
        add("<p class=muted>模型答案里最常见的问题：" + "；".join(f"{_e(p['what'])}（{p['n']} 次）" for p in s["problems"]) + "</p>")
    if s["accuracy"]:
        a = s["accuracy"]
        iv, ct = a.get("interval", {}), a.get("counts", {})
        add(f"<h2>与人工标注对比（{a['compared']:,} 条）</h2>")
        if a.get("labelled", a["compared"]) > a["compared"]:
            add(f"<p class=muted>标注了 {a['labelled']:,} 条，其中 {a['labelled'] - a['compared']:,} 条没有参与比较"
                "（模型答案不合规、没有结果，或不在这次的输入里）。一致率只按参与比较的行计算。</p>")
        add("<div class=scroll><table><tr><th>字段<th>条数<th>一致率<th>95% 区间</tr>"
            + "".join(f"<tr><td>{_e(k)}<td>{ct[k][1]:,}<td>{_pct(v)}<td>"
                      + (f"{_pct(iv[k][0])} – {_pct(iv[k][1])}" if iv.get(k) else "—") + "</tr>"
                      if k in ct else f"<tr><td>{_e(k)}<td>—<td>{_pct(v)}<td>—</tr>"
                      for k, v in a["fields"].items())
            + f"<tr><td>所有字段都一致<td>{a['compared']:,}<td>{_pct(a['all_fields'])}<td>—</tr></table></div>")
        if a.get("patterns"):
            show = lambda v: "（没有作答）" if v is None else ("是" if v is True else "否" if v is False else str(v))
            add("<h3>不一致主要出在哪</h3><div class=scroll><table><tr><th>字段<th>标注<th>模型<th>次数</tr>"
                + "".join(f"<tr><td>{_e(x['field'])}<td>{_e(show(x['human']))}<td>{_e(show(x['model']))}<td>{x['n']:,}</tr>"
                          for x in a["patterns"]) + "</table></div>")
            blank = {k: v for k, v in a.get("unanswered", {}).items() if v}
            if blank:
                add("<p class=muted>其中模型没有作答的：" + "；".join(f"{_e(k)} {v:,} 条" for k, v in blank.items())
                    + "。提示词要求“确实无法判断就留空”，所以留空往往说明内容里没有这项信息，不一定是模型错了。</p>")
        add("<p class=muted>区间的意思：样本只有这么多条，真实的一致率大概率落在这个范围里；样本越小范围越宽。"
            + (f"不一致的 {len(a['disagreements']):,} 处逐条列在 disagreements.csv 里，值得看一遍："
               "有时是模型错了，有时是标注或字段定义本身有歧义。" if a.get("disagreements") else "") + "</p>")
    add(f"<footer>由 DroidHive 生成 · 任务 {_e(run.get('job_id') or '—')} · 每批 {run.get('chunk', '—')} 条 · "
        f"每条文本平均 {_n(run.get('tokens_per_text'))} token</footer></main></html>")
    return "".join(P)
